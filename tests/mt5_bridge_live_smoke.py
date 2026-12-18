"""桥接层的实盘端到端冒烟：**会真的下 0.01 手**，只允许手动运行。

    python tests/mt5_bridge_live_smoke.py

走一遍：挂单 → 撤单 → 市价开仓 → TP1 半仓 → 移动止损 → 平仓，
全部通过 TradingBridge（真实券商），最后确保不留任何单据。

先确认没有别的进程在下这个账户的单，再跑。
"""
from __future__ import annotations

import collections
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sim.engine import EpisodeState, Order, Position            # noqa: E402
from web import mt5_trade as T                                   # noqa: E402
from web.trading_bridge import TradingBridge                     # noqa: E402

SYMBOL = "XAUUSD"
INTERVAL = "15m"


class Ep:
    episode_id = "smoke-ep"


class Runner:
    def __init__(self):
        self.state = EpisodeState()
        self.ep = Ep()
        self.done = False
        self.filled = []

    def fill_live_pending(self, j, bar):
        self.filled.append((j, bar))
        self.state.position = self.state.pending
        self.state.pending = None
        return True

    def _finish_auto_exit(self, j, bar, exit_px, outcome, *, intrabar=False):
        self.state.position = None
        self.done = True

    def _finish(self, outcome, *, exit_px=None):
        self.done = True


class Engine:
    source = "mt5"
    symbol = SYMBOL
    interval = INTERVAL
    trade_market_on = True
    _restored_id = None
    _passive_now = False
    queue = collections.deque()

    def __init__(self):
        self.runner = Runner()
        self.lock = threading.RLock()
        self.m15 = None
        self.forming = {"time": 0, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0}

    def _save_active(self):
        pass


def show(title, obj):
    print(f"\n== {title} ==")
    if isinstance(obj, dict):
        for k, v in obj.items():
            print(f"  {k}: {v}")
    else:
        print(f"  {obj}")


def broker_state():
    magic = T.magic_for(SYMBOL, INTERVAL)
    orders = [{k: o.get(k) for k in ("ticket", "kind", "side", "price_open", "sl", "tp", "volume")}
              for o in T.pending_orders(magic)]
    positions = [{k: p.get(k) for k in ("ticket", "side", "volume", "price_open", "sl", "tp")}
                 for p in T.open_positions(magic)]
    return {"orders": orders, "positions": positions}


def check(name, cond):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}")
    return cond


def main():
    T.set_trading(True)
    T.set_trade_config(risk_pct=1.0)
    acc = T.active_account()
    show("账户", {k: acc.get(k) for k in ("login", "server", "currency", "balance", "margin_free")})
    if not acc.get("connected"):
        print("终端未连接")
        return 1
    magic = T.magic_for(SYMBOL, INTERVAL)
    tick = T.terminal().symbol_info_tick(SYMBOL)
    print(f"  {SYMBOL} bid={tick.bid} ask={tick.ask} magic={magic}")

    eng = Engine()
    bridge = TradingBridge(eng)
    ok = True

    # ---------- 1. 挂单 / 撤单 ----------
    entry = round(tick.ask - 150.0, 2)
    eng.runner.state.pending = Order("limit", "buy", entry, round(entry - 20, 2), 0, round(entry + 40, 2))
    bridge.sync()
    st = broker_state()
    show("① 挂单后券商状态", st)
    ok &= check("券商侧出现 1 张挂单", len(st["orders"]) == 1)
    ok &= check("注释含周期 15m", bool(st["orders"]) and "15m" in
                str([o for o in T.pending_orders(magic)][0].get("comment")))
    ok &= check("挂单不会重复下", (bridge.sync() or len(broker_state()["orders"]) == 1))

    eng.runner.state.pending = None
    bridge.sync()
    st = broker_state()
    show("② 撤单后券商状态", st)
    ok &= check("挂单已撤掉", len(st["orders"]) == 0)

    # ---------- 2. 市价开仓 ----------
    entry = round(tick.ask, 2)
    eng.runner.state.position = Position("buy", entry, round(entry - 20.0, 2), 0, round(entry + 40.0, 2))
    bridge.sync()
    st = broker_state()
    show("③ 开仓后券商状态", st)
    ok &= check("券商侧出现 1 笔持仓", len(st["positions"]) == 1)
    if not st["positions"]:
        print("开仓失败，终止")
        return 1
    ticket = st["positions"][0]["ticket"]
    vol = st["positions"][0]["volume"]
    print(f"  ticket={ticket} volume={vol}")

    # 桥接不能再重复开仓
    bridge.sync()
    ok &= check("幂等：不会重复开仓", len(broker_state()["positions"]) == 1)

    # ---------- 3. 移动止损 ----------
    eng.runner.state.position.sl = round(entry - 25.0, 2)
    bridge.sync()
    st = broker_state()
    show("④ 改止损后券商状态", st)
    ok &= check("券商侧止损已更新", bool(st["positions"]) and
                abs(float(st["positions"][0]["sl"]) - round(entry - 25.0, 2)) < 1e-6)

    # ---------- 4. TP1 半仓 ----------
    eng.runner.state.position.half_closed = True
    bridge.sync()
    st = broker_state()
    show("⑤ 半仓后券商状态", st)
    if vol >= 0.02:
        ok &= check("手数已减半", bool(st["positions"]) and
                    abs(float(st["positions"][0]["volume"]) - vol / 2) < 1e-6)
    else:
        ok &= check("最小手下不开半仓，仓位保持不变（应当如此）",
                    bool(st["positions"]) and abs(float(st["positions"][0]["volume"]) - vol) < 1e-6)

    # ---------- 5. 平仓 ----------
    eng.runner.state.position = None
    bridge.sync()
    st = broker_state()
    show("⑥ 平仓后券商状态", st)
    ok &= check("券商侧已无持仓", len(st["positions"]) == 0)

    # ---------- 6. 收尾保险 ----------
    bridge.flush("收尾")
    st = broker_state()
    ok &= check("收尾后没有任何残留单据", not st["orders"] and not st["positions"])

    show("最近错误", T.last_errors()[-3:] or "无")
    print("\n结果：", "全部通过" if ok else "有失败项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
