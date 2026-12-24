"""交易桥接的单元测试：用假的 mt5_trade 模块验证"模拟状态 → 券商动作"的映射。

这些测试不连终端、不发单，只检查调用序列和幂等性。
真正的券商交互由 tests/test_mt5_trade.py 用假 MT5 模块覆盖。
"""
from __future__ import annotations

import logging
import threading
import types

import pytest

from sim.engine import EpisodeState, Order, Position
from web import trading_bridge
from web.mt5_trade import fit_stops, _snap_stop_to_legal


class FakeTrade:
    """记录所有调用，并维护一份假的券商侧单据。"""

    def __init__(self):
        self.calls = []
        self.pending = {}          # ticket -> {'ticket','symbol','entry','sl','tp','volume'}
        self.positions = {}        # ticket -> {'ticket','symbol','volume'}
        self.next_ticket = 1000
        self.enabled = True
        self.risk_pct = 1.0
        self.balance = 1000.0
        self.volume = 0.10
        self.capped = False
        self.fail = set()          # 方法名 -> 让它失败
        self.modify_error = None   # 非空时 modify_order 返回这个错误（模拟 stops_level 拒单）
        self.entry_wait = None     # 非空时 pending_entry_ready 返回 (False, 该原因)
        self.bid = None            # 有值时 fit_market_stops 按它算最小止损距离
        self.ask = None
        self.close_deal = None     # position_close_deal 的返回值（None=查不到）

    # --- 契约 API ---
    def trading_enabled(self):
        return self.enabled

    def trade_config(self):
        return {"enabled": self.enabled, "risk_pct": self.risk_pct, "comment_prefix": "SET"}

    def active_account(self):
        return {"login": 1, "balance": self.balance, "equity": self.balance, "currency": "USD"}

    def symbol_spec(self, symbol):
        return {"digits": 2, "point": 0.01, "vol_min": 0.01, "vol_step": 0.01,
                "stops_level": 20, "contract_size": 100.0}

    def fit_pending_stops(self, symbol, side, entry, sl, tp):
        spec = self.symbol_spec(symbol)
        return fit_stops(side, entry, sl, tp,
                         spec["stops_level"] * spec["point"], spec["digits"])

    def fit_market_stops(self, symbol, side, sl, tp):
        if self.bid is None or self.ask is None:
            return sl, tp, []
        spec = self.symbol_spec(symbol)
        ref = self.ask if side == "buy" else self.bid
        return fit_stops(side, ref, sl, tp,
                         spec["stops_level"] * spec["point"], spec["digits"])

    def fit_position_stops(self, symbol, side, sl, tp):
        if self.bid is None or self.ask is None:
            return sl, tp, []
        spec = self.symbol_spec(symbol)
        buy = side == "buy"
        ref = self.bid if buy else self.ask
        dist = spec["stops_level"] * spec["point"]
        return (_snap_stop_to_legal(float(sl or 0), ref, buy, dist, spec["digits"]),
                _snap_stop_to_legal(float(tp or 0), ref, not buy, dist, spec["digits"]), [])

    def calc_volume(self, symbol, sl_distance, risk_money):
        self.calls.append(("calc_volume", symbol, sl_distance, risk_money))
        return {"volume": self.volume, "risk_money": risk_money,
                "actual_risk": risk_money, "capped": self.capped, "reason": ""}

    def comment_for(self, interval, symbol, tag=""):
        return f"{tag} {interval} {symbol}"[:31]

    def magic_for(self, symbol, interval):
        return 770100

    def pending_entry_ready(self, symbol, kind, side, entry):
        self.calls.append(("pending_entry_ready", symbol, kind, side, entry))
        if self.entry_wait:
            return False, self.entry_wait
        return True, ""

    def place_pending(self, symbol, kind, side, entry, sl, tp, volume, comment, magic):
        self.calls.append(("place_pending", symbol, kind, side, entry, sl, tp, volume, comment))
        if "place_pending" in self.fail:
            return {"ok": False, "error": "rejected", "retcode": 10013}
        self.next_ticket += 1
        self.pending[self.next_ticket] = {"ticket": self.next_ticket, "symbol": symbol,
                                          "kind": kind, "side": side, "entry": entry,
                                          "sl": sl, "tp": tp, "volume": volume}
        return {"ok": True, "ticket": self.next_ticket, "retcode": 10009}

    def modify_order(self, ticket, entry=None, sl=None, tp=None):
        self.calls.append(("modify_order", ticket, entry, sl, tp))
        if self.modify_error:
            return {"ok": False, "error": self.modify_error, "retcode": None}
        if "modify_order" in self.fail:
            return {"ok": False, "error": "rejected", "retcode": 10013}
        if ticket in self.pending:
            self.pending[ticket].update(entry=entry, sl=sl, tp=tp)
        return {"ok": True, "ticket": ticket}

    def cancel_order(self, ticket):
        """与真实 mt5_trade.cancel_order 一致：单据已经不在时同样返回成功。"""
        self.calls.append(("cancel_order", ticket))
        self.pending.pop(ticket, None)
        return {"ok": True, "ticket": ticket}

    def close_position(self, ticket, volume=None, comment=""):
        self.calls.append(("close_position", ticket, volume, comment))
        if "close_position" in self.fail:
            return {"ok": False, "error": "rejected", "retcode": 10013}
        pos = self.positions.get(ticket)
        if pos is None:
            return {"ok": False, "error": "no position", "retcode": 10013}
        if volume is None or volume >= pos["volume"]:
            self.positions.pop(ticket, None)
        else:
            pos["volume"] = round(pos["volume"] - volume, 2)
        return {"ok": True, "ticket": ticket}

    def open_market(self, symbol, side, volume, sl, tp, comment, magic):
        self.calls.append(("open_market", symbol, side, volume, sl, tp, comment))
        if "open_market" in self.fail:
            return {"ok": False, "error": "rejected", "retcode": 10013}
        self.next_ticket += 1
        self.positions[self.next_ticket] = {"ticket": self.next_ticket, "symbol": symbol,
                                            "volume": volume, "side": side}
        return {"ok": True, "ticket": self.next_ticket, "retcode": 10009}

    def pending_orders(self, magic=None):
        return list(self.pending.values())

    def open_positions(self, magic=None):
        return list(self.positions.values())

    def position_close_deal(self, ticket, days=3):
        self.calls.append(("position_close_deal", ticket))
        return self.close_deal

    def last_errors(self):
        return []


class FakeRunner:
    def __init__(self):
        self.state = EpisodeState()
        self.ep = None
        self.done = False
        self.filled = []
        self.finished = []

    def _finish_auto_exit(self, j, bar, exit_px, outcome, *, intrabar=False):
        self.finished.append((j, exit_px, outcome, intrabar))
        self.done = True

    def _finish(self, outcome, *, exit_px=None):
        self.finished.append((-1, exit_px, outcome, False))
        self.done = True

    def fill_live_pending(self, j, bar):
        self.filled.append((j, bar))
        return True


class FakeEngine:
    source = "mt5"
    symbol = "XAUUSD"
    interval = "15m"

    def __init__(self):
        self.runner = FakeRunner()
        self.lock = threading.RLock()
        self.m15 = None
        self.forming = {"time": 1, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0}
        self.trade_market_on = True
        self.saved = 0

    def _save_active(self):
        self.saved += 1


@pytest.fixture
def env(monkeypatch):
    fake = FakeTrade()
    monkeypatch.setattr(trading_bridge, "mt5_trade", fake)
    engine = FakeEngine()
    bridge = trading_bridge.TradingBridge(engine)
    return types.SimpleNamespace(fake=fake, engine=engine, bridge=bridge)


def _order(kind="limit", side="buy", entry=3600.0, sl=3580.0, tp1=3640.0, tp2=3680.0):
    return Order(kind=kind, side=side, entry=entry, sl=sl, tp1=tp1, tp2=tp2)


def _position(side="buy", entry=3600.0, sl=3580.0, tp2=3680.0, half=False):
    return Position(side=side, entry=entry, sl=sl, tp1=3640.0, tp2=tp2, half_closed=half)


# ---------------- 开关 ----------------
def test_disabled_does_nothing(env):
    env.fake.enabled = False
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    assert env.fake.calls == []


def test_non_mt5_source_is_noop(env):
    env.engine.source = "binance"
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    assert env.fake.calls == []


def test_market_switch_off_is_noop(env):
    env.engine.trade_market_on = False
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    assert env.fake.calls == []


def test_passive_replay_never_trades(env):
    """断线补抓的历史 K 线只补模拟局，绝不能据此发真实订单。"""
    env.engine._passive_now = True
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    assert env.fake.calls == []


# ---------------- 挂单 ----------------
def test_place_pending_once(env):
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    env.bridge.sync()
    places = [c for c in env.fake.calls if c[0] == "place_pending"]
    assert len(places) == 1
    # 下单价位、止损、以及 server 侧 TP 用的是 tp2
    assert places[0][4:7] == (3600.0, 3580.0, 3680.0)
    # 注释必须带周期
    assert "15m" in places[0][8]


def test_prices_rounded_to_digits_and_no_churn(env):
    """价格必须按品种 digits 归一化，且归一化后不能每轮判成"变了"去反复改单。"""
    env.engine.runner.state.pending = _order(entry=3600.123456, sl=3579.876543, tp1=3640.0,
                                             tp2=3680.4444)
    env.bridge.sync()
    places = [c for c in env.fake.calls if c[0] == "place_pending"]
    assert places and places[0][4:7] == (3600.12, 3579.88, 3680.44)
    env.fake.calls.clear()
    for _ in range(3):
        env.bridge.sync()
    assert not any(c[0] in ("modify_order", "place_pending") for c in env.fake.calls)


def test_cancel_when_back_to_market(env):
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    env.engine.runner.state.pending = None
    env.bridge.sync()
    assert any(c[0] == "cancel_order" for c in env.fake.calls)
    assert env.fake.pending == {}


def test_modify_when_price_changes(env):
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    env.fake.calls.clear()
    env.engine.runner.state.pending = _order(entry=3602.0, sl=3582.0, tp2=3682.0)
    env.bridge.sync()
    mods = [c for c in env.fake.calls if c[0] == "modify_order"]
    assert len(mods) == 1
    assert mods[0][2:5] == (3602.0, 3582.0, 3682.0)


def test_pending_stops_too_close_are_widened_and_no_churn(env):
    """止损止盈离入场价太近（小于 stops_level）时向外推，而不是被券商拒单后撤掉模拟挂单。"""
    # 最小距离 20 × 0.01 = 0.2，SL 只有 0.1
    env.engine.runner.state.pending = _order(kind="limit", side="buy", entry=3600.0,
                                             sl=3599.9, tp1=3600.5, tp2=3600.15)
    env.engine.runner.drop_pending = lambda reason="": pytest.fail("不能撤掉模拟挂单")
    env.bridge.sync()
    places = [c for c in env.fake.calls if c[0] == "place_pending"]
    assert len(places) == 1
    assert places[0][5] == 3599.79          # 入场价 - 0.2 - 一个最小步长
    assert places[0][6] == 3600.21          # 止盈同样向外推
    # 手数按调整后的止损距离算，风险金额不变
    calcs = [c for c in env.fake.calls if c[0] == "calc_volume"]
    assert abs(calcs[0][2] - (3600.0 - 3599.79)) < 1e-9
    # 之后不再反复改单（历史记录的是调整后的止损止盈）
    env.fake.calls.clear()
    for _ in range(3):
        env.bridge.sync()
    assert not any(c[0] in ("modify_order", "place_pending", "cancel_order")
                   for c in env.fake.calls)
    assert env.engine.runner.state.pending is not None


def test_pending_modify_uses_widened_stops(env):
    """模拟局把止损挪得离入场价太近时，改单同样用放宽后的价位。"""
    env.engine.runner.state.pending = _order(kind="limit", side="buy", entry=3600.0,
                                             sl=3580.0, tp1=3640.0, tp2=3680.0)
    env.bridge.sync()
    env.fake.calls.clear()
    env.engine.runner.state.pending = _order(kind="limit", side="buy", entry=3600.0,
                                             sl=3599.9, tp1=3640.0, tp2=3680.0)
    env.bridge.sync()
    mods = [c for c in env.fake.calls if c[0] == "modify_order"]
    assert len(mods) == 1
    assert mods[0][3] == 3599.79


def test_position_stops_too_close_to_market_are_widened(env):
    """持仓止损离现价太近（小于 stops_level）时向外推，避免每轮改单都被券商拒。"""
    env.fake.bid, env.fake.ask = 3599.8, 3600.0
    env.engine.runner.state.position = _position(side="buy", entry=3600.0,
                                                 sl=3599.9, tp2=3680.0)
    env.bridge.sync()
    opens = [c for c in env.fake.calls if c[0] == "open_market"]
    assert len(opens) == 1
    assert opens[0][4] == 3599.79           # 卖价 3600.0 - 0.2 - 一个最小步长
    env.fake.calls.clear()
    for _ in range(3):
        env.bridge.sync()
    assert not any(c[0] in ("modify_order", "open_market") for c in env.fake.calls)


def test_position_modify_stops_level_fits_against_bid_ask_by_side(env):
    """持仓改止损：买单按 bid、卖单按 ask 校验 stops_level（和 modify_order 一致）。

    买卖价差 > 最小步长时，若仍用开仓的 ask/bid 反着算，推出来的止损改单时依然会被拒。
    """
    env.fake.bid, env.fake.ask = 100.0, 100.10
    pos = _position(side="buy", entry=99.0, sl=98.0, tp2=105.0)
    env.engine.runner.state.position = pos
    env.bridge.sync()                       # 开仓
    env.fake.calls.clear()
    pos.sl = 99.95                          # 距 bid 100.0 只有 0.05 < 0.2（stops_level）
    env.bridge.sync()
    mods = [c for c in env.fake.calls if c[0] == "modify_order"]
    assert len(mods) == 1
    assert mods[0][3] == 99.79              # bid 100.0 - 0.2 - 0.01，而不是 ask 口径的 99.89
    assert env.bridge.snapshot()["position"]["sl"] == 99.79


def test_rejected_pending_is_not_remembered(env):
    env.fake.fail.add("place_pending")
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    assert env.bridge.snapshot()["order"] is None
    assert env.bridge.state_note()["text"]


def test_entry_past_market_waits_instead_of_dropping(env):
    """现价已越过突破单触发价（stops_level 不满足）时先不挂，绝不能撤掉模拟挂单。"""
    env.fake.entry_wait = "买入突破单入场价 60.42 需高于现价卖价 60.69 至少 0.5（stops_level）"
    env.engine.runner.state.pending = _order(kind="stop", side="buy", entry=60.42, sl=59.0, tp2=64.0)
    env.engine.runner.drop_pending = lambda reason="": pytest.fail("不能撤掉模拟挂单")
    env.fake.calls.clear()
    for _ in range(5):
        env.bridge.sync()
    assert not any(c[0] == "place_pending" for c in env.fake.calls)
    assert env.engine.runner.state.pending is not None
    assert "暂不能下" in env.bridge.state_note()["text"]
    # 价格回到有效区间、券商能收单了就正常挂上
    env.fake.entry_wait = None
    env.bridge.sync()
    assert any(c[0] == "place_pending" for c in env.fake.calls)
    assert env.bridge.snapshot()["order"] is not None


def test_entry_past_market_fills_sim_then_opens_market(env):
    """等价格回不来、模拟按触发价成交后，桥接按市价补单，交易不能丢。"""
    env.fake.entry_wait = "买入突破单入场价 60.42 需高于现价卖价 60.69 至少 0.5（stops_level）"
    env.engine.runner.state.pending = _order(kind="stop", side="buy", entry=60.42, sl=59.0, tp2=64.0)
    env.bridge.sync()
    env.engine.runner.state.pending = None
    env.engine.runner.state.position = _position(entry=60.42, sl=59.0, tp2=64.0)
    env.bridge.sync()
    opens = [c for c in env.fake.calls if c[0] == "open_market"]
    assert len(opens) == 1
    assert not any(c[0] == "place_pending" for c in env.fake.calls)


def test_modify_entry_past_market_waits(env):
    """改挂单价时同样先预检：不满足 stops_level 就先不改，也不能撤单重挂。"""
    env.engine.runner.state.pending = _order(kind="stop", side="buy", entry=61.0, sl=59.0, tp2=64.0)
    env.bridge.sync()
    env.fake.calls.clear()
    env.fake.entry_wait = "买入突破单入场价 60.42 需高于现价卖价 60.69 至少 0.5（stops_level）"
    env.engine.runner.state.pending = _order(kind="stop", side="buy", entry=60.42, sl=59.0, tp2=64.0)
    env.bridge.sync()
    assert not any(c[0] in ("modify_order", "place_pending", "cancel_order") for c in env.fake.calls)
    assert env.fake.pending, "原有券商挂单不能被撤掉"


def test_stops_only_modify_does_not_resend_unchanged_entry(env):
    """只改止损/止盈时不要把没变的入场价再传给 modify_order。

    否则现价贴近触发价（距入场价不足 stops_level）时，纯止损/止盈修改也会被本地校验拒掉，
    每轮同步都失败并刷日志。
    """
    env.engine.runner.state.pending = _order(kind="stop", side="sell", entry=3560.0,
                                             sl=3580.0, tp1=3520.0, tp2=3480.0)
    env.bridge.sync()
    env.fake.calls.clear()
    env.engine.runner.state.pending = _order(kind="stop", side="sell", entry=3560.0,
                                             sl=3580.0, tp1=3520.0, tp2=3470.0)
    env.bridge.sync()
    mods = [c for c in env.fake.calls if c[0] == "modify_order"]
    assert len(mods) == 1
    assert mods[0][2] is None               # 入场价没变：传 None，只改止损/止盈
    assert mods[0][4] == 3470.0
    assert env.bridge.snapshot()["order"]["entry"] == 3560.0
    assert env.bridge.snapshot()["order"]["tp"] == 3470.0


def test_modify_stops_level_failure_backs_off_and_logs_once(env, caplog):
    """券商以 stops_level 拒改单：保留原挂单、退避期内不重复改单，提示只记一次。"""
    env.engine.runner.state.pending = _order(kind="stop", side="sell", entry=3560.0,
                                             sl=3580.0, tp1=3520.0, tp2=3480.0)
    env.bridge.sync()
    env.fake.calls.clear()
    env.fake.modify_error = ("卖出突破单入场价 3560.00 需低于现价买价 3560.15 至少 0.2"
                             "（stops_level）（retcode=None）")
    env.engine.runner.state.pending = _order(kind="stop", side="sell", entry=3560.0,
                                             sl=3580.0, tp1=3520.0, tp2=3470.0)
    with caplog.at_level(logging.INFO, logger="web.trading_bridge"):
        env.bridge.sync()
        # 买价在变（错误文本里的数字不同），但目标没变：退避期内不重复改单
        env.fake.modify_error = ("卖出突破单入场价 3560.00 需低于现价买价 3560.18 至少 0.2"
                                 "（stops_level）（retcode=None）")
        env.bridge.sync()
        env.bridge.sync()
    mods = [c for c in env.fake.calls if c[0] == "modify_order"]
    assert len(mods) == 1
    assert env.fake.pending[mods[0][1]]["tp"] == 3480.0      # 券商侧原挂单保留
    notes = [r for r in caplog.records if "暂不能改价" in r.getMessage()]
    assert len(notes) == 1


def test_position_modify_stops_level_failure_backs_off(env, caplog):
    """持仓新止损离现价太近被拒：保留券商原止损，退避期内不重复改单、提示只记一次。"""
    env.fake.bid, env.fake.ask = 3610.0, 3610.2
    pos = _position(side="buy", entry=3600.0, sl=3580.0, tp2=3680.0)
    env.engine.runner.state.position = pos
    env.bridge.sync()
    env.fake.calls.clear()
    env.fake.modify_error = ("持仓买入单止损 3609.79 距参考价 3610.00 仅 0.21，"
                             "小于 stops_level 要求的 0.5")
    pos.sl = 3609.95                     # 收紧到贴近现价的位置
    with caplog.at_level(logging.INFO, logger="web.trading_bridge"):
        env.bridge.sync()
        env.fake.modify_error = ("持仓买入单止损 3609.79 距参考价 3610.05 仅 0.26，"
                                 "小于 stops_level 要求的 0.5")
        env.bridge.sync()
        env.bridge.sync()
    mods = [c for c in env.fake.calls if c[0] == "modify_order"]
    assert len(mods) == 1
    assert env.bridge.snapshot()["position"]["sl"] == 3580.0
    notes = [r for r in caplog.records if "持仓改单失败" in r.getMessage()]
    assert len(notes) == 1


def test_say_once_ignores_changing_prices(env, caplog):
    with caplog.at_level(logging.INFO, logger="web.trading_bridge"):
        env.bridge._say_once("挂单暂不能下（买入突破单入场价 60.42 需高于现价卖价 60.69 至少 0.5（stops_level））")
        env.bridge._say_once("挂单暂不能下（买入突破单入场价 60.42 需高于现价卖价 60.71 至少 0.5（stops_level））")
    msgs = [r for r in caplog.records if "暂不能下" in r.getMessage()]
    assert len(msgs) == 1


# ---------------- 持仓 ----------------
def test_open_market_when_broker_has_no_position(env):
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    opens = [c for c in env.fake.calls if c[0] == "open_market"]
    assert len(opens) == 1
    assert opens[0][4] == 3580.0      # sl 一起带上去
    assert opens[0][5] == 3680.0      # tp = tp2


def test_breakeven_stop_mirrors_to_broker_after_tp1(env):
    """TP1 半仓后模拟局把止损移到入场价（保本），桥接要同步到券商持仓。"""
    env.fake.bid, env.fake.ask = 3610.0, 3610.2
    pos = _position(side="buy", entry=3600.0, sl=3580.0, tp2=3680.0)
    env.engine.runner.state.position = pos
    env.bridge.sync()
    env.fake.calls.clear()
    pos.half_closed = True
    pos.sl = pos.entry
    env.bridge.sync()
    mods = [c for c in env.fake.calls if c[0] == "modify_order"]
    assert len(mods) == 1
    assert mods[0][3] == 3600.0                # sl 改到入场价
    assert env.bridge.snapshot()["position"]["sl"] == 3600.0


def test_breakeven_never_loosens_broker_stop(env):
    """价格贴到保本价时，stops_level 调整只能收紧不能把券商止损往外推。"""
    env.fake.bid, env.fake.ask = 3599.0, 3599.2
    pos = _position(side="buy", entry=3600.0, sl=3599.0, tp2=3680.0)
    env.engine.runner.state.position = pos
    env.bridge.sync()                          # 券商侧止损 3599.0
    env.fake.calls.clear()
    pos.half_closed = True
    pos.sl = 3599.1                            # 想收紧到 3599.1，但离卖价只有 0.1 < 0.2
    env.bridge.sync()
    assert not any(c[0] == "modify_order" for c in env.fake.calls)
    assert env.bridge.snapshot()["position"]["sl"] == 3599.0


def test_no_market_order_while_pending_still_alive(env):
    """关键：模拟已成交但券商挂单还排着队时，绝不能另开市价单，否则会双倍仓位。"""
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    assert not any(c[0] == "open_market" for c in env.fake.calls)


def test_adopt_existing_broker_position(env):
    env.fake.positions[500] = {"ticket": 500, "symbol": "XAUUSD", "volume": 0.1}
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    assert not any(c[0] in ("open_market", "place_pending") for c in env.fake.calls)
    assert env.bridge.snapshot()["position"]["ticket"] == 500


def test_half_close_once(env):
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.fake.calls.clear()
    env.engine.runner.state.position = _position(half=True)
    env.bridge.sync()
    env.bridge.sync()
    closes = [c for c in env.fake.calls if c[0] == "close_position"]
    assert len(closes) == 1
    assert closes[0][2] == pytest.approx(0.05)


def test_half_close_impossible_at_min_lot(env):
    env.fake.volume = 0.01
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.fake.calls.clear()
    env.engine.runner.state.position = _position(half=True)
    env.bridge.sync()
    assert not any(c[0] == "close_position" for c in env.fake.calls)
    assert "TP1" in env.bridge.state_note()["text"]


def test_position_modify_not_repeated_for_raw_decimals(env):
    """持仓止损带长小数时，改一次之后不能每轮都再改。"""
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.engine.runner.state.position = _position(sl=3580.123456)
    env.bridge.sync()
    env.fake.calls.clear()
    for _ in range(3):
        env.bridge.sync()
    assert not any(c[0] == "modify_order" for c in env.fake.calls)


def test_modify_position_sl(env):
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.fake.calls.clear()
    env.engine.runner.state.position = _position(sl=3600.0)
    env.bridge.sync()
    mods = [c for c in env.fake.calls if c[0] == "modify_order"]
    assert len(mods) == 1 and mods[0][3] == 3600.0


def test_close_when_sim_position_gone(env):
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.engine.runner.state.position = None
    env.bridge.sync()
    assert any(c[0] == "close_position" for c in env.fake.calls)


# ---------------- 对账 ----------------
def test_reconcile_broker_close_feeds_back(env):
    """券商侧止损打掉持仓时，模拟局要跟着收尾。"""
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.fake.positions.clear()          # 券商侧被止损平掉
    env.bridge._next_reconcile = 0
    env.bridge.sync()
    assert env.engine.runner.finished or env.bridge.snapshot()["position"] is None


def test_broker_close_uses_real_deal_price(env):
    """券商侧止损打掉后要按真实成交价记账，而不是拿当前K线收盘价凑合。"""
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.fake.positions.clear()
    env.fake.close_deal = {"price": 3578.5, "time": 1, "volume": 0.1, "profit": 0.0, "reason": 4}
    env.engine.forming = {"time": 1, "open": 3595.0, "high": 3596.0, "low": 3590.0, "close": 3591.0}
    env.bridge._next_reconcile = 0
    env.bridge.sync()
    assert env.engine.runner.finished
    j, exit_px, outcome, _ = env.engine.runner.finished[-1]
    assert outcome == "券商平仓"
    assert exit_px == 3578.5, "要用券商平仓 deal 的真实成交价，不能用 current close 3591"
    assert any(c[0] == "position_close_deal" for c in env.fake.calls)


def test_broker_close_falls_back_to_forming_close(env):
    """查不到券商平仓成交价时退回原逻辑（用当前K线收盘价），不能崩。"""
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.fake.positions.clear()
    env.fake.close_deal = None
    env.engine.forming = {"time": 1, "open": 3595.0, "high": 3596.0, "low": 3590.0, "close": 3591.0}
    env.bridge._next_reconcile = 0
    env.bridge.sync()
    assert env.engine.runner.finished
    _, exit_px, outcome, _ = env.engine.runner.finished[-1]
    assert outcome == "券商平仓" and exit_px == 3591.0


def test_restored_episode_never_reopens_position(env):
    """重启后恢复的局：券商没有这笔持仓时绝不能按当前价补一手。"""
    env.engine.runner.ep = types.SimpleNamespace(episode_id="ep-1")
    env.engine._restored_id = "ep-1"
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.bridge.sync()
    assert not any(c[0] == "open_market" for c in env.fake.calls)
    assert "跳过补单" in env.bridge.state_note()["text"]


def test_cancel_race_with_filled_order_leaves_no_orphan(env):
    """模拟撤单时券商其实已成交：必须把那笔真实持仓处理掉，不能让它无人看管。"""
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    ticket = env.bridge.snapshot()["order"]["ticket"]
    # 券商侧：挂单消失，变成了持仓（撤单来不及）
    env.fake.pending.pop(ticket)
    env.fake.positions[ticket] = {"ticket": ticket, "symbol": "XAUUSD", "volume": 0.1}
    env.engine.runner.state.pending = None
    env.bridge.sync()
    assert env.fake.positions == {}, "模拟已无持仓，真实持仓必须被平掉，不能留成孤儿"
    assert env.bridge.snapshot()["position"] is None


def test_broker_close_does_not_reopen(env):
    """券商止损后绝不能立刻按市价反手重开（审查报告 🔴#1）。"""
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.fake.positions.clear()
    env.bridge._next_reconcile = 0
    env.bridge.sync()
    env.fake.calls.clear()
    for _ in range(3):
        env.bridge._next_reconcile = 0
        env.bridge.sync()
    assert not any(c[0] == "open_market" for c in env.fake.calls)
    assert env.engine.runner.state.position is None


def test_flush_still_closes_when_switch_off(env):
    """关掉开关不能把已有仓位丢在券商那边（审查 🔴#3/#12）。"""
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.fake.enabled = False
    env.fake.calls.clear()
    env.bridge.flush("收尾")
    assert any(c[0] == "close_position" for c in env.fake.calls)
    assert env.bridge.snapshot()["position"] is None


def test_flush_keeps_state_when_close_fails(env):
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.fake.fail.add("close_position")
    env.bridge.flush("收尾")
    assert env.bridge.snapshot()["position"] is not None, "平仓失败必须保留记录继续重试"


def test_adopt_sets_half_done_from_sim(env):
    """重启接管已半仓的持仓，不能再平一次半仓（审查 🔴#5）。"""
    env.fake.positions[500] = {"ticket": 500, "symbol": "XAUUSD", "volume": 0.05}
    env.engine.runner.state.position = _position(half=True)
    env.bridge.sync()
    assert not any(c[0] == "close_position" for c in env.fake.calls)
    assert env.bridge.snapshot()["position"]["half_done"] is True


def test_adopt_existing_order_uses_broker_values(env):
    """券商残留挂单接管后要按真实价位纠正，不能把旧的留在那里（审查 🔴#6）。"""
    env.fake.pending[900] = {"ticket": 900, "symbol": "XAUUSD", "kind": "limit", "side": "buy",
                             "entry": 3400.0, "sl": 3380.0, "tp": 3440.0, "volume": 0.1}
    env.engine.runner.state.pending = _order()      # 模拟想挂 3600
    env.bridge.sync()
    mods = [c for c in env.fake.calls if c[0] == "modify_order"]
    assert mods and mods[0][1] == 900
    assert env.fake.pending[900]["entry"] == 3600.0


def test_reverse_exit_order_not_sent_to_broker(env):
    """持仓期间的反向平仓触发单（sl=tp=0）不镜像成券商挂单（审查 🟠#11）。"""
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.fake.calls.clear()
    env.engine.runner.state.pending = Order(kind="stop", side="sell", entry=3560.0,
                                            sl=0.0, tp1=0.0, tp2=0.0)
    env.bridge.sync()
    assert not any(c[0] == "place_pending" for c in env.fake.calls)


def test_dropped_order_is_not_replaced(env):
    """券商把挂单丢了（成交后立刻被平/被拒），不能每轮自动重挂（审查 🟠#13）。"""
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    env.fake.pending.clear()          # 券商侧消失，且没有持仓
    env.bridge._next_reconcile = 0
    env.bridge.sync()
    env.fake.calls.clear()
    for _ in range(3):
        env.bridge._next_reconcile = 0
        env.bridge.sync()
    assert not any(c[0] == "place_pending" for c in env.fake.calls)


def test_passive_gap_blocks_trading(env):
    """补抓历史 K 线的根与根之间也不能发单（审查 🟠#9）。"""
    env.engine._offline_end = 100
    env.engine.queue = __import__("collections").deque([5, 6, 7])
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    assert env.fake.calls == []


def test_flush_cancels_and_closes(env):
    env.engine.runner.state.pending = _order()
    env.bridge.sync()
    env.engine.runner.state.pending = None
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    env.bridge.flush("局结束")
    assert env.fake.pending == {} and env.fake.positions == {}


def test_live_engine_notifies_bridge_on_state_change(monkeypatch):
    """验证 live.py 的状态变更出口真的会调桥接（防止钩子被删掉没人发现）。"""
    from web import live as live_mod
    calls = []

    def fake_sync(self, state=None):
        calls.append(state)

    monkeypatch.setattr(live_mod.TradingBridge, "sync", fake_sync)
    engine = live_mod.LiveEngine.__new__(live_mod.LiveEngine)
    engine.runner = None
    engine.feishu_webhook_url = ""
    live_mod.LiveEngine._notify_step_events(engine, None, None, False, False, 100.0)
    assert calls, "_notify_step_events 没有触发交易桥接"


def test_never_closes_ticket_it_does_not_own(env):
    """切换账户后旧 ticket 可能撞上别人的仓位编号：不属于本 magic 就绝不平仓。"""
    env.engine.runner.state.position = _position()
    env.bridge.sync()
    assert env.bridge.snapshot()["position"] is not None
    # 券商侧这笔持仓不见了（换账户/被别人平掉），同时模拟局也平了仓
    env.fake.positions.clear()
    env.engine.runner.state.position = None
    env.fake.calls.clear()
    env.bridge.sync()
    assert not any(c[0] == "close_position" for c in env.fake.calls)
    assert env.bridge.snapshot()["position"] is None


def test_orphan_position_is_not_closed_by_sim_absence(env):
    """重启前遗留的持仓被接管后，绝不能因为"模拟局没有仓位"就平掉（真金白银）。"""
    env.fake.positions[777] = {"ticket": 777, "symbol": "XAUUSD", "volume": 0.01,
                               "price_open": 3600.0, "sl": 3580.0, "tp": 3640.0, "side": "buy"}
    env.engine.runner.state.position = None
    env.engine.runner.ep = None            # 没有模拟局，只能被动监控
    for _ in range(3):
        env.bridge._next_orphan = 0
        env.bridge._next_reconcile = 0
        env.bridge.sync()
    assert not any(c[0] == "close_position" for c in env.fake.calls)
    assert env.bridge.snapshot()["position"]["orphan"] is True
    assert env.fake.positions, "遗留持仓必须还在券商侧"


def test_rejected_pending_drops_sim_order(env):
    """券商/本地校验拒单后，模拟局必须撤掉这笔挂单，否则会撮合出券商没有的幽灵仓。"""
    env.fake.fail.add("place_pending")
    env.engine.runner.state.pending = _order()
    env.engine.runner.drop_pending = lambda reason="": (
        setattr(env.engine.runner.state, "pending", None), True)[1]
    env.fake.calls.clear()
    for _ in range(3):
        env.bridge.sync()
    assert env.engine.runner.state.pending is None, "连续被拒后模拟挂单必须撤掉"
    assert "券商拒单" in env.bridge.state_note()["text"] or "拒单" in env.bridge.state_note()["text"]


def test_epoch_shift_feeds_timestamps(monkeypatch):
    """实盘时间戳必须和 K 线同一时基（MT5 的 bar 时间是服务器时间）。"""
    from sim import engine as E
    from web import live as L
    e = L.LiveEngine.__new__(L.LiveEngine)
    e.interval, e.source = "15m", "mt5"
    monkeypatch.setattr(L.MT5, "clock_skew", lambda: 7200.0)
    L.LiveEngine._activate_context(e)
    assert E.epoch_shift() == 7200.0
    E.set_epoch_shift(0.0)
