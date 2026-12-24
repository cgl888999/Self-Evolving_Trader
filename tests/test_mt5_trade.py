import json
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from web import mt5_feed, mt5_trade


class FakeMT5:
    """进程内假 MT5 模块：只在内存里模拟下单/持仓，绝不碰真实终端。"""

    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TYPE_BUY_LIMIT = 2
    ORDER_TYPE_SELL_LIMIT = 3
    ORDER_TYPE_BUY_STOP = 4
    ORDER_TYPE_SELL_STOP = 5
    ORDER_TYPE_BUY_STOP_LIMIT = 6
    ORDER_TYPE_SELL_STOP_LIMIT = 7
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    ORDER_TIME_GTC = 0
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_PENDING = 5
    TRADE_ACTION_SLTP = 6
    TRADE_ACTION_MODIFY = 7
    TRADE_ACTION_REMOVE = 8
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_DONE_PARTIAL = 10010
    TRADE_RETCODE_PLACED = 10008
    TRADE_RETCODE_INVALID_FILL = 10030

    def __init__(self):
        self.connected = False
        self.current_path = None
        self.initialize_calls = []
        self.shutdown_calls = 0
        self.fail_paths = set()
        self.accounts = {}          # path -> dict
        self.symbols = {}
        self.ticks = {}
        self.select_fail = set()
        self.orders = []
        self.positions = []
        self.requests = []
        self.orders_error = False
        self.positions_error = False
        self.accept_fill = None     # 设了就只接受这种 type_filling，其余返回 INVALID_FILL
        self.check_result = None
        self.deals = []             # history_deals_get 返回的成交记录（假）
        self.remove_race = False    # 撤单时挂单刚好消失（返回 10013 Invalid request）
        self.remove_fail = False    # 撤单确实失败（挂单还在，返回 10013 Invalid request）
        self._next_ticket = 1000
        self._last_error = (0, "ok")

    # -- 会话 --
    def add_account(self, path, **info):
        self.accounts[path] = info

    def initialize(self, path=None, timeout=3000):
        self.initialize_calls.append((path, timeout))
        if path in self.fail_paths:
            self._last_error = (-6, "terminal not found")
            return False
        self.current_path = path
        self.connected = True
        return True

    def shutdown(self):
        self.shutdown_calls += 1
        self.connected = False
        return True

    def terminal_info(self):
        return SimpleNamespace(connected=self.connected, path=self.current_path)

    def account_info(self):
        info = self.accounts.get(self.current_path)
        if info is None:
            return None
        return SimpleNamespace(
            login=info.get("login"), server=info.get("server", "KVBPlusMU-Real"),
            currency=info.get("currency", "USC"), balance=info.get("balance", 744.25),
            equity=info.get("equity", 744.25), margin_free=info.get("margin_free", 700.0),
            leverage=info.get("leverage", 1000), company=info.get("company", "KVB"),
            trade_mode=info.get("trade_mode", 2),
        )

    def last_error(self):
        return self._last_error

    # -- 行情/品种 --
    def set_symbol(self, name, **kw):
        # 字段名与真实 MT5 一致：只有 trade_stops_level，没有 stops_level
        spec = dict(digits=2, point=0.01, volume_min=0.01, volume_step=0.01,
                    volume_max=100.0, trade_stops_level=20, trade_freeze_level=0,
                    trade_contract_size=100.0, filling_mode=3)
        spec.update(kw)
        self.symbols[name] = SimpleNamespace(**spec)
        if name not in self.ticks:
            self.ticks[name] = SimpleNamespace(bid=2000.0, ask=2000.2)

    def symbol_info(self, symbol):
        return self.symbols.get(symbol)

    def symbol_select(self, symbol, select=True):
        if symbol in self.select_fail:
            self._last_error = (-1, "symbol select failed")
            return False
        return symbol in self.symbols

    def symbol_info_tick(self, symbol):
        return self.ticks.get(symbol)

    def symbols_get(self):
        return [SimpleNamespace(name=n) for n in self.symbols]

    # -- 订单/持仓 --
    def orders_get(self, symbol=None, ticket=None, group=None):
        if self.orders_error:
            return None
        items = list(self.orders)
        if symbol is not None:
            items = [o for o in items if o.symbol == symbol]
        if ticket is not None:
            items = [o for o in items if o.ticket == int(ticket)]
        return items

    def positions_get(self, symbol=None, ticket=None, group=None):
        if self.positions_error:
            return None
        items = list(self.positions)
        if symbol is not None:
            items = [p for p in items if p.symbol == symbol]
        if ticket is not None:
            items = [p for p in items if p.ticket == int(ticket)]
        return items

    def history_deals_get(self, start=None, end=None):
        return list(self.deals)

    def _ticket(self):
        self._next_ticket += 1
        return self._next_ticket

    def order_send(self, request):
        self.requests.append(dict(request))
        if self.accept_fill is not None and request.get("type_filling") != self.accept_fill:
            return SimpleNamespace(retcode=self.TRADE_RETCODE_INVALID_FILL,
                                   comment="Invalid fill", order=0, deal=0)
        action = request.get("action")
        ticket = self._ticket()
        if action == self.TRADE_ACTION_PENDING:
            self.orders.append(SimpleNamespace(
                ticket=ticket, symbol=request["symbol"], type=request["type"],
                volume_current=request["volume"], volume_initial=request["volume"],
                price_open=request["price"], price_current=request["price"],
                sl=request.get("sl", 0.0), tp=request.get("tp", 0.0),
                magic=request.get("magic", 0), comment=request.get("comment", ""),
                time_setup=1, state=1,
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_PLACED, comment="Request executed",
                                   order=ticket, deal=0)
        if action == self.TRADE_ACTION_DEAL:
            pos_ticket = request.get("position")
            if pos_ticket:
                pos = next((p for p in self.positions if p.ticket == int(pos_ticket)), None)
                if pos is None:
                    return SimpleNamespace(retcode=10013, comment="Position not found", order=0, deal=0)
                if request["volume"] >= pos.volume - 1e-9:
                    self.positions.remove(pos)
                else:
                    pos.volume = round(pos.volume - request["volume"], 8)
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, comment="Done",
                                       order=ticket, deal=ticket)
            self.positions.append(SimpleNamespace(
                ticket=ticket, symbol=request["symbol"], type=request["type"],
                volume=request["volume"], price_open=request["price"],
                price_current=request["price"], sl=request.get("sl", 0.0),
                tp=request.get("tp", 0.0), magic=request.get("magic", 0),
                comment=request.get("comment", ""), time=1, profit=0.0, swap=0.0,
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, comment="Done",
                                   order=ticket, deal=ticket)
        if action == self.TRADE_ACTION_MODIFY:
            order = next((o for o in self.orders if o.ticket == int(request["order"])), None)
            if order is None:
                return SimpleNamespace(retcode=10013, comment="Order not found", order=0, deal=0)
            if (order.price_open == request["price"] and order.sl == request["sl"]
                    and order.tp == request["tp"]):
                return SimpleNamespace(retcode=10025, comment="No changes",
                                       order=order.ticket, deal=0)
            order.price_open = request["price"]
            order.sl = request["sl"]
            order.tp = request["tp"]
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, comment="Done",
                                   order=order.ticket, deal=0)
        if action == self.TRADE_ACTION_SLTP:
            pos = next((p for p in self.positions if p.ticket == int(request["position"])), None)
            if pos is None:
                return SimpleNamespace(retcode=10013, comment="Position not found", order=0, deal=0)
            if pos.sl == request["sl"] and pos.tp == request["tp"]:
                return SimpleNamespace(retcode=10025, comment="No changes",
                                       order=pos.ticket, deal=0)
            pos.sl = request["sl"]
            pos.tp = request["tp"]
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, comment="Done",
                                   order=pos.ticket, deal=0)
        if action == self.TRADE_ACTION_REMOVE:
            order = next((o for o in self.orders if o.ticket == int(request["order"])), None)
            if self.remove_race:
                if order is not None:
                    self.orders.remove(order)       # 下单瞬间刚好成交/被撤，挂单已不在
                return SimpleNamespace(retcode=10013, comment="Invalid request", order=0, deal=0)
            if self.remove_fail:
                return SimpleNamespace(retcode=10013, comment="Invalid request", order=0, deal=0)
            if order is None:
                return SimpleNamespace(retcode=10013, comment="Order not found", order=0, deal=0)
            self.orders.remove(order)
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, comment="Done",
                                   order=order.ticket, deal=0)
        return SimpleNamespace(retcode=10013, comment="Invalid action", order=0, deal=0)

    def order_check(self, request):
        if self.check_result is not None:
            return self.check_result
        return SimpleNamespace(retcode=0, margin=10.0, margin_free=690.0,
                               balance=744.25, equity=744.25, profit=0.0, comment="Done")


class MT5TradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.p1 = self.root / "kvb" / "terminal64.exe"
        self.p2 = self.root / "kvb2" / "terminal64.exe"
        for p in (self.p1, self.p2):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("", encoding="utf-8")
        self.accounts_file = self.root / ".mt5_accounts.json"
        self.cfg_file = self.root / ".trade_cfg.json"
        self.accounts_file.write_text(json.dumps({
            "active": "kvb",
            "accounts": [
                {"key": "kvb", "path": str(self.p1), "label": "kvb"},
                {"key": "kvb2", "path": str(self.p2), "label": "kvb2"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        self.patches = [
            patch.object(mt5_trade, "ACCOUNTS_FILE", self.accounts_file),
            patch.object(mt5_trade, "TRADE_CFG_FILE", self.cfg_file),
            patch.object(mt5_trade, "DEFAULT_TERMINALS", (str(self.p1), str(self.p2))),
        ]
        for p in self.patches:
            p.start()
        self._saved_callbacks = list(mt5_trade._callbacks)
        self._saved_before_callbacks = list(mt5_trade._before_callbacks)
        mt5_trade._errors.clear()
        mt5_trade._account_cache.clear()
        self.fake = self._make_fake()
        mt5_trade.set_module_for_tests(self.fake)

    def tearDown(self):
        mt5_trade.set_module_for_tests(None)
        mt5_trade._callbacks[:] = self._saved_callbacks
        mt5_trade._before_callbacks[:] = self._saved_before_callbacks
        mt5_trade._account_cache.clear()
        mt5_trade._errors.clear()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _make_fake(self):
        fake = FakeMT5()
        fake.add_account(str(self.p1), login=50019988, balance=744.25)
        fake.add_account(str(self.p2), login=50165397, balance=1000.0)
        fake.set_symbol("XAUUSD")
        return fake

    # ---------------------------------------------------------- 手数 / 注释 / magic

    def test_calc_volume_floor_and_capped(self):
        res = mt5_trade.calc_volume("XAUUSD", 10, 100)
        self.assertEqual(res["volume"], 0.1)
        self.assertEqual(res["actual_risk"], 100.0)
        self.assertFalse(res["capped"])
        self.assertEqual(res["risk_money"], 100.0)

        # 0.155 手向下取整到 0.15
        res = mt5_trade.calc_volume("XAUUSD", 10, 155)
        self.assertEqual(res["volume"], 0.15)
        self.assertEqual(res["actual_risk"], 150.0)
        self.assertFalse(res["capped"])

        # 0.001 手低于 vol_min，按 0.01 手并标 capped
        res = mt5_trade.calc_volume("XAUUSD", 10, 1)
        self.assertEqual(res["volume"], 0.01)
        self.assertTrue(res["capped"])
        self.assertEqual(res["actual_risk"], 10.0)
        self.assertIn("最小手数", res["reason"])

        # 止损距离非法不抛异常
        res = mt5_trade.calc_volume("XAUUSD", 0, 100)
        self.assertEqual(res["volume"], 0.0)
        self.assertTrue(res["reason"])

    def test_comment_for_length_and_interval(self):
        self.assertEqual(mt5_trade.comment_for("15m", "XAUUSD"), "SET 15m XAUUSD")
        self.assertEqual(mt5_trade.comment_for("15m", "XAUUSD", "ABC"), "ABC 15m XAUUSD")
        long_sym = "VERYLONGSYMBOLNAME1234567890ABCDEF"
        text = mt5_trade.comment_for("15m", long_sym)
        self.assertLessEqual(len(text), 31)
        self.assertIn("15m", text)
        self.assertTrue(text.startswith("SET 15m "))
        self.assertTrue(text.endswith(long_sym[:len(text) - len("SET 15m ")]))
        # 超长前缀不能挤掉周期
        text = mt5_trade.comment_for("15m", "XAUUSD", "VERYLONGPREFIXABCDEFGHIJKLMNOPQRSTUVWXYZ")
        self.assertLessEqual(len(text), 31)
        self.assertIn("15m", text)

    def test_magic_for_stable_and_distinct(self):
        m1 = mt5_trade.magic_for("XAUUSD", "15m")
        self.assertEqual(m1, mt5_trade.magic_for("XAUUSD", "15m"))
        self.assertEqual(m1, zlib.crc32(b"XAUUSD|15m") % 100000 + 770100)
        self.assertNotEqual(m1, mt5_trade.magic_for("XAUUSD", "1h"))
        self.assertNotEqual(m1, mt5_trade.magic_for("EURUSD", "15m"))

    # ---------------------------------------------------------- 下单与校验

    def test_place_pending_success_and_idempotent_reject(self):
        magic = mt5_trade.magic_for("XAUUSD", "15m")
        res = mt5_trade.place_pending(
            "XAUUSD", "stop", "buy", 2010.0, 2005.0, 2020.0, 0.01,
            mt5_trade.comment_for("15m", "XAUUSD"), magic)
        self.assertTrue(res["ok"], res)
        self.assertIsNotNone(res["ticket"])
        self.assertEqual(res["retcode"], 10008)
        req = res["request"]
        self.assertEqual(req["action"], FakeMT5.TRADE_ACTION_PENDING)
        self.assertEqual(req["type"], FakeMT5.ORDER_TYPE_BUY_STOP)
        self.assertEqual(req["magic"], magic)
        self.assertEqual(req["comment"], "SET 15m XAUUSD")
        self.assertEqual(req["type_filling"], FakeMT5.ORDER_FILLING_IOC)
        self.assertEqual(req["volume"], 0.01)
        self.assertEqual(len(mt5_trade.pending_orders(magic)), 1)
        self.assertEqual(mt5_trade.pending_orders(magic)[0]["side"], "buy")
        self.assertEqual(mt5_trade.pending_orders(magic)[0]["kind"], "stop")

        sent_before = len(self.fake.requests)
        dup = mt5_trade.place_pending(
            "XAUUSD", "stop", "buy", 2010.0, 2005.0, 2020.0, 0.01, "SET 15m XAUUSD", magic)
        self.assertFalse(dup["ok"])
        self.assertIn("幂等保护", dup["error"])
        self.assertEqual(len(self.fake.requests), sent_before)
        self.assertTrue(any("幂等保护" in e["error"] for e in mt5_trade.last_errors()))

    def test_open_market_idempotent_and_positions(self):
        magic = mt5_trade.magic_for("XAUUSD", "5m")
        res = mt5_trade.open_market("XAUUSD", "buy", 0.01, 2000.0, 2010.0,
                                    mt5_trade.comment_for("5m", "XAUUSD"), magic)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["retcode"], 10009)
        self.assertEqual(res["request"]["type"], FakeMT5.ORDER_TYPE_BUY)
        self.assertEqual(res["request"]["price"], 2000.2)
        self.assertEqual(len(mt5_trade.open_positions(magic)), 1)

        dup = mt5_trade.open_market("XAUUSD", "buy", 0.01, 2000.0, 2010.0, "SET 5m XAUUSD", magic)
        self.assertFalse(dup["ok"])
        self.assertIn("幂等保护", dup["error"])

    def test_symbol_spec_reads_trade_stops_level(self):
        # 真实 MT5 SymbolInfo 的字段是 trade_stops_level，不是 stops_level
        self.assertFalse(hasattr(self.fake.symbols["XAUUSD"], "stops_level"))
        spec = mt5_trade.symbol_spec("XAUUSD")
        self.assertEqual(spec["stops_level"], 20)
        self.assertEqual(spec["point"], 0.01)
        self.assertEqual(spec["contract_size"], 100.0)
        self.assertEqual(spec["vol_min"], 0.01)
        self.assertEqual(spec["vol_step"], 0.01)
        self.assertEqual(spec["digits"], 2)

    def test_stops_level_rejects(self):
        # trade_stops_level=20, point=0.01 => 最小距离 0.2
        res = mt5_trade.place_pending("XAUUSD", "stop", "buy", 2010.0, 2009.95, 2020.0,
                                      0.01, "SET 15m XAUUSD", 770101)
        self.assertFalse(res["ok"])
        self.assertIn("stops_level", res["error"])
        self.assertEqual(self.fake.requests, [])

        res = mt5_trade.open_market("XAUUSD", "buy", 0.01, 2000.1, 2010.0,
                                    "SET 15m XAUUSD", 770102)
        self.assertFalse(res["ok"])
        self.assertIn("stops_level", res["error"])
        self.assertEqual(self.fake.requests, [])

        # 止盈太近同样拒绝
        res = mt5_trade.open_market("XAUUSD", "buy", 0.01, 1990.0, 2000.3,
                                    "SET 15m XAUUSD", 770103)
        self.assertFalse(res["ok"])
        self.assertIn("stops_level", res["error"])
        self.assertEqual(self.fake.requests, [])
        self.assertGreaterEqual(len(mt5_trade.last_errors()), 3)

    def test_pending_entry_ready_is_quiet(self):
        # bid=2000.0 / ask=2000.2，stops_level=20 × point 0.01 => 最小距离 0.2
        self.assertEqual(mt5_trade.pending_entry_ready("XAUUSD", "stop", "buy", 2010.0), (True, ""))
        ok, why = mt5_trade.pending_entry_ready("XAUUSD", "stop", "buy", 2000.3)
        self.assertFalse(ok)
        self.assertIn("stops_level", why)
        # 现价已经越过买入突破单触发价：此刻不能挂，但这是暂时状态，不该记成错误
        self.assertEqual(mt5_trade.pending_entry_ready("XAUUSD", "limit", "buy", 1999.5), (True, ""))
        ok, why = mt5_trade.pending_entry_ready("XAUUSD", "limit", "buy", 2000.1)
        self.assertFalse(ok)
        self.assertIn("stops_level", why)
        self.assertEqual(mt5_trade.last_errors(), [])
        self.assertEqual(self.fake.requests, [])

    def test_fit_stops_only_widens_when_too_close(self):
        # 最小距离 0.2、digits=2：离得太近就向外推一个最小步长
        sl, tp, notes = mt5_trade.fit_stops("buy", 2000.0, 1999.95, 2000.05, 0.2, 2)
        self.assertEqual((sl, tp), (1999.79, 2000.21))
        self.assertEqual(notes, ["止损 1999.95→1999.79", "止盈 2000.05→2000.21",
                                 "按券商 stops_level 最小距离 0.2"])
        # 已经合法就不动
        self.assertEqual(mt5_trade.fit_stops("buy", 2000.0, 1990.0, 2010.0, 0.2, 2),
                         (1990.0, 2010.0, []))
        # 止损/止盈在入场价错误的一侧属于数据错误：原样返回，交给校验拒单，不能悄悄改成合法
        self.assertEqual(mt5_trade.fit_stops("buy", 2000.0, 2001.0, 1999.0, 0.2, 2),
                         (2001.0, 1999.0, []))
        # 卖单方向反过来
        sl, tp, _ = mt5_trade.fit_stops("sell", 2000.0, 2000.05, 1999.9, 0.2, 2)
        self.assertEqual((sl, tp), (2000.21, 1999.79))

    def test_fit_position_stops_uses_bid_for_buy_and_ask_for_sell(self):
        # 默认行情 bid=2000.0 / ask=2000.2，stops_level 20×0.01=0.2
        # 多头持仓止损按 bid 校验：1999.95 距 bid 太近 → 推到 1999.79
        self.assertEqual(mt5_trade.fit_position_stops("XAUUSD", "buy", 1999.95, 2010.0)[:2],
                         (1999.79, 2010.0))
        self.assertEqual(mt5_trade.fit_position_stops("XAUUSD", "buy", 1999.5, 2010.0)[:2],
                         (1999.5, 2010.0))
        # 空头持仓止损按 ask 校验：2000.25 距 ask 太近 → 推到 2000.41
        self.assertEqual(mt5_trade.fit_position_stops("XAUUSD", "sell", 2000.25, 1990.0)[:2],
                         (2000.41, 1990.0))
        # 买卖价差拉大：fit_market_stops（开仓用 ask）和 fit_position_stops（持仓用 bid）给出不同结果
        self.fake.ticks["XAUUSD"] = SimpleNamespace(bid=100.0, ask=100.10)
        self.assertEqual(mt5_trade.fit_position_stops("XAUUSD", "buy", 99.95, 105.0)[:2],
                         (99.79, 105.0))
        # 用持仓口径推出来的止损必须能通过 modify_order 的本地校验
        opened = mt5_trade.open_market("XAUUSD", "buy", 0.01, 99.0, 105.0,
                                       "SET 15m XAUUSD", 770333)
        self.assertTrue(opened["ok"], opened)
        ticket = opened["ticket"]
        self.fake.ticks["XAUUSD"] = SimpleNamespace(bid=100.0, ask=100.10)
        # 该品种最小距离 0.2（point .01 * 20）；99.95 会被拒，fit 后 99.79 应通过
        self.assertEqual(mt5_trade.fit_position_stops("XAUUSD", "buy", 99.95, 105.0)[0], 99.79)
        mod = mt5_trade.modify_order(ticket, sl=99.79, tp=105.0)
        self.assertTrue(mod["ok"], mod)

    def test_fit_stops_lets_pending_and_market_orders_place(self):
        # AI 给的止损只离入场价 0.17（小于 stops_level 的 0.2）：原样发会被拒
        res = mt5_trade.place_pending("XAUUSD", "stop", "buy", 2010.0, 2009.83, 2020.0,
                                      0.01, "SET 15m XAUUSD", 770105)
        self.assertFalse(res["ok"])
        sl, tp, notes = mt5_trade.fit_pending_stops("XAUUSD", "buy", 2010.0, 2009.83, 2020.0)
        self.assertEqual(sl, 2009.79)
        self.assertTrue(notes)
        res = mt5_trade.place_pending("XAUUSD", "stop", "buy", 2010.0, sl, tp,
                                      0.01, "SET 15m XAUUSD", 770105)
        self.assertTrue(res["ok"], res)
        # 市价单/持仓：按当前价（买单 ask）校验，同样向外推
        self.assertEqual(mt5_trade.fit_market_stops("XAUUSD", "buy", 2000.15, 2010.0)[:2],
                         (1999.99, 2010.0))
        self.assertEqual(mt5_trade.fit_market_stops("XAUUSD", "buy", 1990.0, 2010.0)[:2],
                         (1990.0, 2010.0))

    def test_symbol_select_failure_rejected(self):
        self.fake.select_fail.add("XAUUSD")
        res = mt5_trade.open_market("XAUUSD", "buy", 0.01, 1990.0, 2010.0, "SET 15m XAUUSD", 770104)
        self.assertFalse(res["ok"])
        self.assertIn("无法选择品种", res["error"])
        self.assertEqual(self.fake.requests, [])

    def test_filling_mode_selection_and_fallback(self):
        # filling_mode=3 (KVB) -> 主选 IOC
        res = mt5_trade.place_pending("XAUUSD", "stop", "buy", 2010.0, 2005.0, 2020.0,
                                      0.01, "SET 15m XAUUSD", 770201)
        self.assertTrue(res["ok"])
        self.assertEqual(res["request"]["type_filling"], FakeMT5.ORDER_FILLING_IOC)

        self.fake.symbols["XAUUSD"].filling_mode = 1  # 只支持 FOK
        res = mt5_trade.place_pending("XAUUSD", "stop", "sell", 1990.0, 1995.0, 1980.0,
                                      0.01, "SET 15m XAUUSD", 770202)
        self.assertTrue(res["ok"])
        self.assertEqual(res["request"]["type_filling"], FakeMT5.ORDER_FILLING_FOK)

        self.fake.symbols["XAUUSD"].filling_mode = 0  # 未知 -> RETURN
        res = mt5_trade.place_pending("XAUUSD", "limit", "buy", 1990.0, 1985.0, 2000.0,
                                      0.01, "SET 15m XAUUSD", 770203)
        self.assertTrue(res["ok"])
        self.assertEqual(res["request"]["type_filling"], FakeMT5.ORDER_FILLING_RETURN)

        # filling_mode=3 但服务器只收 RETURN：IOC -> FOK -> RETURN 依次回退
        self.fake.symbols["XAUUSD"].filling_mode = 3
        self.fake.accept_fill = FakeMT5.ORDER_FILLING_RETURN
        before = len(self.fake.requests)
        res = mt5_trade.place_pending("XAUUSD", "limit", "sell", 2010.0, 2015.0, 2000.0,
                                      0.01, "SET 15m XAUUSD", 770204)
        self.assertTrue(res["ok"], res)
        fills = [r["type_filling"] for r in self.fake.requests[before:]]
        self.assertEqual(fills, [FakeMT5.ORDER_FILLING_IOC,
                                 FakeMT5.ORDER_FILLING_FOK,
                                 FakeMT5.ORDER_FILLING_RETURN])
        self.assertEqual(res["request"]["type_filling"], FakeMT5.ORDER_FILLING_RETURN)

    def test_modify_no_changes_is_success(self):
        # 券商返回 10025（No changes）说明价位已经是目标值，按成功处理，不记错误
        magic = mt5_trade.magic_for("XAUUSD", "15m")
        res = mt5_trade.place_pending("XAUUSD", "stop", "buy", 2010.0, 2005.0, 2020.0,
                                      0.01, "SET 15m XAUUSD", magic)
        self.assertTrue(res["ok"], res)
        same = mt5_trade.modify_order(res["ticket"], entry=2010.0, sl=2005.0, tp=2020.0)
        self.assertTrue(same["ok"], same)
        self.assertEqual(same["retcode"], 10025)
        self.assertEqual(same["ticket"], res["ticket"])
        self.assertEqual(mt5_trade.last_errors(), [])

        opened = mt5_trade.open_market("XAUUSD", "buy", 0.01, 1990.0, 2010.0,
                                       "SET 15m XAUUSD", magic + 1)
        self.assertTrue(opened["ok"], opened)
        pos_same = mt5_trade.modify_order(opened["ticket"], sl=1990.0, tp=2010.0)
        self.assertTrue(pos_same["ok"], pos_same)
        self.assertEqual(pos_same["retcode"], 10025)
        self.assertEqual(mt5_trade.last_errors(), [])

    def test_modify_pending_stops_only_ignores_entry_proximity(self):
        # 现价贴近卖出突破单触发价（不足 stops_level）时，只改止损/止盈仍应成功；
        # 但真要把入场价改到这个位置仍然按 stops_level 拒绝。
        magic = mt5_trade.magic_for("XAUUSD", "15m")
        res = mt5_trade.place_pending("XAUUSD", "stop", "sell", 1990.0, 1995.0, 1980.0,
                                      0.01, "SET 15m XAUUSD", magic)
        self.assertTrue(res["ok"], res)
        ticket = res["ticket"]
        self.fake.ticks["XAUUSD"] = SimpleNamespace(bid=1990.182, ask=1990.382)
        # 只改止损/止盈（入场价保持 1990 不变）—— 本地不再拿现价校验入场价
        mod = mt5_trade.modify_order(ticket, entry=1990.0, sl=1996.0, tp=1985.0)
        self.assertTrue(mod["ok"], mod)
        order = mt5_trade.pending_orders(magic)[0]
        self.assertEqual((order["price_open"], order["sl"], order["tp"]), (1990.0, 1996.0, 1985.0))
        # 改入场价则必须满足 stops_level
        bad = mt5_trade.modify_order(ticket, entry=1991.0, sl=1996.0, tp=1985.0)
        self.assertFalse(bad["ok"])
        self.assertIn("stops_level", bad["error"])

    def test_modify_cancel_close_flow(self):
        magic = mt5_trade.magic_for("XAUUSD", "15m")
        res = mt5_trade.place_pending("XAUUSD", "stop", "buy", 2010.0, 2005.0, 2020.0,
                                      0.01, "SET 15m XAUUSD", magic)
        self.assertTrue(res["ok"])
        ticket = res["ticket"]

        mod = mt5_trade.modify_order(ticket, entry=2011.0, sl=2006.0, tp=2021.0)
        self.assertTrue(mod["ok"], mod)
        self.assertEqual(mod["request"]["action"], FakeMT5.TRADE_ACTION_MODIFY)
        self.assertEqual(mod["request"]["magic"], magic)
        self.assertIn("comment", mod["request"])
        order = mt5_trade.pending_orders(magic)[0]
        self.assertEqual(order["price_open"], 2011.0)
        self.assertEqual(order["sl"], 2006.0)
        self.assertEqual(order["tp"], 2021.0)

        # 修改止损太近被拒
        bad = mt5_trade.modify_order(ticket, sl=2010.95)
        self.assertFalse(bad["ok"])
        self.assertIn("stops_level", bad["error"])

        cxl = mt5_trade.cancel_order(ticket)
        self.assertTrue(cxl["ok"], cxl)
        self.assertEqual(cxl["request"]["action"], FakeMT5.TRADE_ACTION_REMOVE)
        self.assertEqual(mt5_trade.pending_orders(magic), [])
        # 幂等撤销
        self.assertTrue(mt5_trade.cancel_order(ticket)["ok"])

        opened = mt5_trade.open_market("XAUUSD", "buy", 0.02, 2000.0, 2010.0,
                                       mt5_trade.comment_for("15m", "XAUUSD"), magic)
        self.assertTrue(opened["ok"], opened)
        pos_ticket = opened["ticket"]
        pos_mod = mt5_trade.modify_order(pos_ticket, sl=1999.0, tp=2012.0)
        self.assertTrue(pos_mod["ok"], pos_mod)
        self.assertEqual(pos_mod["request"]["action"], FakeMT5.TRADE_ACTION_SLTP)
        self.assertEqual(pos_mod["request"]["magic"], magic)
        pos = mt5_trade.open_positions(magic)[0]
        self.assertEqual(pos["sl"], 1999.0)
        self.assertEqual(pos["tp"], 2012.0)

        half = mt5_trade.close_position(pos_ticket, volume=0.01, comment="HALF")
        self.assertTrue(half["ok"], half)
        self.assertEqual(half["request"]["action"], FakeMT5.TRADE_ACTION_DEAL)
        self.assertEqual(half["request"]["volume"], 0.01)
        self.assertEqual(half["request"]["magic"], magic)
        self.assertIn("HALF", half["request"]["comment"])
        self.assertEqual(mt5_trade.open_positions(magic)[0]["volume"], 0.01)

        full = mt5_trade.close_position(pos_ticket, comment="CLOSE")
        self.assertTrue(full["ok"], full)
        self.assertEqual(mt5_trade.open_positions(magic), [])
        # 幂等平仓
        again = mt5_trade.close_position(pos_ticket)
        self.assertTrue(again["ok"])

    def test_cancel_order_race_returns_ok_without_error_log(self):
        """撤单瞬间挂单刚好成交/消失（10013 Invalid request）：按幂等成功，不刷错误日志。"""
        magic = mt5_trade.magic_for("XAUUSD", "15m")
        res = mt5_trade.place_pending("XAUUSD", "stop", "buy", 2010.0, 2005.0, 2020.0,
                                      0.01, "SET 15m XAUUSD", magic)
        self.assertTrue(res["ok"], res)
        ticket = res["ticket"]
        self.fake.remove_race = True
        mt5_trade._errors.clear()
        out = mt5_trade.cancel_order(ticket)
        self.assertTrue(out["ok"])
        self.assertIsNone(out["error"])
        self.assertEqual(out["comment"], "order already absent")
        self.assertEqual(mt5_trade.last_errors(), [])

    def test_cancel_order_real_failure_logs_retcode_once(self):
        magic = mt5_trade.magic_for("XAUUSD", "15m")
        res = mt5_trade.place_pending("XAUUSD", "stop", "buy", 2010.0, 2005.0, 2020.0,
                                      0.01, "SET 15m XAUUSD", magic)
        ticket = res["ticket"]
        self.fake.remove_fail = True
        mt5_trade._errors.clear()
        with self.assertLogs("web.mt5_trade", level="WARNING") as cm:
            out = mt5_trade.cancel_order(ticket)
        self.assertFalse(out["ok"])
        self.assertIn("Invalid request", out["error"])
        self.assertEqual(out["error"].count("retcode="), 1)
        joined = "\n".join(cm.output)
        self.assertEqual(joined.count("retcode=10013"), 1)

    def test_last_errors_ring_buffer_max_50(self):
        for i in range(60):
            res = mt5_trade.open_market("XAUUSD", "bad", 0.01, 1990.0, 2010.0,
                                        "SET 15m XAUUSD", 780000 + i)
            self.assertFalse(res["ok"])
        errors = mt5_trade.last_errors()
        self.assertEqual(len(errors), 50)
        self.assertEqual(errors[-1]["op"], "open_market")

    def test_trade_switch_and_config(self):
        self.assertTrue(mt5_trade.trading_enabled())
        mt5_trade.set_trading(False)
        self.assertFalse(mt5_trade.trading_enabled())
        self.assertTrue(self.cfg_file.exists())
        res = mt5_trade.open_market("XAUUSD", "buy", 0.01, 1990.0, 2010.0, "SET 15m XAUUSD", 770301)
        self.assertFalse(res["ok"])
        self.assertIn("开关", res["error"])
        # 平仓/撤单不受开关影响（风控优先）
        self.assertTrue(mt5_trade.close_position(999999)["ok"])
        mt5_trade.set_trading(True)

        cfg = mt5_trade.set_trade_config(risk_pct=2.5, comment_prefix="LIVE")
        self.assertEqual(cfg["risk_pct"], 2.5)
        self.assertEqual(cfg["comment_prefix"], "LIVE")
        self.assertEqual(mt5_trade.trade_config()["risk_pct"], 2.5)
        self.assertEqual(mt5_trade.comment_for("1h", "XAUUSD"), "LIVE 1h XAUUSD")

    def test_order_check(self):
        out = mt5_trade.order_check({"action": FakeMT5.TRADE_ACTION_PENDING})
        self.assertTrue(out["ok"])
        self.assertEqual(out["retcode"], 0)
        self.assertEqual(out["margin"], 10.0)
        self.fake.check_result = SimpleNamespace(retcode=10019, margin=999.0, comment="No money")
        out = mt5_trade.order_check({"action": FakeMT5.TRADE_ACTION_PENDING})
        self.assertFalse(out["ok"])
        self.assertEqual(out["retcode"], 10019)
        self.assertIn("No money", out["error"])

    def test_position_close_deal_returns_latest_close_price(self):
        # 同一仓位：开仓(0) → TP1 半仓平仓(200) → 剩余平仓(300)；应取最新的 300 那组
        self.fake.deals = [
            SimpleNamespace(position_id=77, entry=0, price=3600.0, volume=0.10, time=100, profit=0.0, reason=0),
            SimpleNamespace(position_id=77, entry=1, price=3630.0, volume=0.05, time=200, profit=10.0, reason=4),
            SimpleNamespace(position_id=77, entry=1, price=3610.0, volume=0.05, time=300, profit=5.0, reason=4),
            SimpleNamespace(position_id=88, entry=1, price=1.0, volume=0.05, time=400, profit=0.0, reason=4),
        ]
        info = mt5_trade.position_close_deal(77)
        self.assertTrue(info)
        self.assertEqual(info["price"], 3610.0)
        self.assertEqual(info["time"], 300)
        self.assertEqual(info["reason"], 4)
        self.assertAlmostEqual(info["volume"], 0.05)

    def test_position_close_deal_weights_same_timestamp(self):
        self.fake.deals = [
            SimpleNamespace(position_id=77, entry=1, price=3610.0, volume=0.02, time=300, profit=1.0, reason=4),
            SimpleNamespace(position_id=77, entry=1, price=3620.0, volume=0.03, time=300, profit=2.0, reason=4),
        ]
        info = mt5_trade.position_close_deal(77)
        self.assertAlmostEqual(info["price"], 3616.0)
        self.assertAlmostEqual(info["volume"], 0.05)
        self.assertAlmostEqual(info["profit"], 3.0)

    def test_position_close_deal_none_when_no_close_deal(self):
        self.fake.deals = []
        self.assertIsNone(mt5_trade.position_close_deal(77))
        self.assertIsNone(mt5_trade.position_close_deal(0))
        self.assertIsNone(mt5_trade.position_close_deal(None))
        # 只有开仓成交、没有平仓成交 → None
        self.fake.deals = [SimpleNamespace(position_id=77, entry=0, price=3600.0, volume=0.1, time=100)]
        self.assertIsNone(mt5_trade.position_close_deal(77))

    # ---------------------------------------------------------- 账户 / 会话

    def test_accounts_and_default_discovery(self):
        items = mt5_trade.accounts()
        self.assertEqual([i["key"] for i in items], ["kvb", "kvb2"])
        active = mt5_trade.active_account()
        self.assertEqual(active["key"], "kvb")
        self.assertEqual(active["login"], 50019988)
        self.assertTrue(active["connected"])
        self.assertEqual(active["currency"], "USC")
        self.assertEqual(active["trade_mode"], 2)
        # 非当前账户不连接，不带实时余额
        self.assertFalse(items[1]["connected"])
        self.assertIsNone(items[1]["login"])

        # 注册表不存在时按默认终端发现初始化
        self.accounts_file.unlink()
        self.fake.current_path = None
        mt5_trade.set_module_for_tests(self.fake)
        items = mt5_trade.accounts()
        self.assertEqual([i["key"] for i in items], ["kvb", "kvb2"])
        self.assertEqual(mt5_trade.active_account()["key"], "kvb")
        self.assertFalse(self.accounts_file.exists())  # 只读发现不落盘

    def test_add_account_registers_path_only(self):
        p3 = self.root / "kvb3" / "terminal64.exe"
        p3.parent.mkdir(parents=True)
        p3.write_text("", encoding="utf-8")
        res = mt5_trade.add_account(str(p3.parent))
        self.assertTrue(res["ok"])
        self.assertEqual(res["account"]["key"], "kvb3")
        self.assertEqual(res["account"]["path"], str(p3.resolve()))
        data = json.loads(self.accounts_file.read_text(encoding="utf-8"))
        self.assertEqual(len(data["accounts"]), 3)
        raw = self.accounts_file.read_text(encoding="utf-8")
        self.assertNotIn("password", raw.lower())
        self.assertNotIn("login", raw.lower())
        # 重复路径返回已有条目
        again = mt5_trade.add_account(str(p3))
        self.assertTrue(again["ok"])
        self.assertEqual(again["account"]["key"], "kvb3")
        # 不存在的路径拒绝
        bad = mt5_trade.add_account(str(self.root / "nope" / "terminal64.exe"))
        self.assertFalse(bad["ok"])

    def test_switch_account_callbacks_and_feed_cache_clear(self):
        mt5_trade.accounts()  # 先连上 kvb，切换时应 shutdown 旧会话
        calls = []
        mt5_trade.on_account_change(lambda key: calls.append(key))
        zero_arg = []
        mt5_trade.on_account_change(lambda: zero_arg.append(1))
        mt5_feed._names = ("XAUUSD", "EURUSD")

        res = mt5_trade.switch_account("kvb2")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["account"]["login"], 50165397)
        self.assertTrue(res["account"]["connected"])
        self.assertIn((str(self.p2), 3000), self.fake.initialize_calls)
        self.assertGreaterEqual(self.fake.shutdown_calls, 1)
        self.assertEqual(calls, ["kvb2"])
        self.assertEqual(zero_arg, [1])
        self.assertEqual(mt5_feed._names, ())  # mt5_feed 注册的回调清空了品种缓存
        data = json.loads(self.accounts_file.read_text(encoding="utf-8"))
        self.assertEqual(data["active"], "kvb2")
        self.assertEqual(mt5_trade.active_account()["key"], "kvb2")
        self.assertEqual(mt5_trade.active_account()["login"], 50165397)

    def test_before_account_change_runs_before_shutdown(self):
        seen = []
        mt5_trade.on_before_account_change(
            lambda key: seen.append((key, self.fake.connected, self.fake.current_path)))
        mt5_trade.accounts()  # 先连上 kvb
        self.assertTrue(self.fake.connected)
        res = mt5_trade.switch_account("kvb2")
        self.assertTrue(res["ok"], res)
        # 切换前回调执行时旧会话仍然有效（connected=True，路径还是 kvb）
        self.assertEqual(seen, [("kvb2", True, str(self.p1))])
        # 未知账户不会触发切换前回调
        seen.clear()
        self.assertFalse(mt5_trade.switch_account("nope")["ok"])
        self.assertEqual(seen, [])
        # 切换前回调抛异常也不能阻断切换
        mt5_trade.on_before_account_change(lambda key: (_ for _ in ()).throw(RuntimeError("boom")))
        self.assertTrue(mt5_trade.switch_account("kvb")["ok"])

    def test_account_change_callback_runs_outside_lock(self):
        done = {}

        def cb(key):
            # 若回调还在持锁状态下执行，另一个线程拿不到锁会超时
            t = threading.Thread(target=lambda: done.setdefault("items", mt5_trade.accounts()))
            t.start()
            t.join(timeout=2.0)
            done["finished"] = not t.is_alive()

        mt5_trade.on_account_change(cb)
        res = mt5_trade.switch_account("kvb2")
        self.assertTrue(res["ok"], res)
        self.assertTrue(done.get("finished"), "切换回调持锁执行，阻塞了其它线程")
        self.assertEqual([i["key"] for i in done["items"]], ["kvb", "kvb2"])

    def test_switch_failure_rolls_back(self):
        calls = []
        mt5_trade.on_account_change(lambda key: calls.append(key))
        self.assertTrue(mt5_trade.switch_account("kvb")["ok"])  # 先连上 kvb
        calls.clear()
        self.fake.initialize_calls.clear()

        self.fake.fail_paths.add(str(self.p2))
        res = mt5_trade.switch_account("kvb2")
        self.assertFalse(res["ok"])
        self.assertIn("连接失败", res["error"])
        self.assertEqual(res["account"]["key"], "kvb")
        self.assertEqual(res["account"]["login"], 50019988)
        # 依次尝试新路径，失败后回退原路径
        paths = [p for p, _ in self.fake.initialize_calls]
        self.assertEqual(paths, [str(self.p2), str(self.p1)])
        self.assertEqual(calls, [])  # 失败不触发切换回调
        self.assertEqual(mt5_trade.active_account()["key"], "kvb")
        data = json.loads(self.accounts_file.read_text(encoding="utf-8"))
        self.assertEqual(data["active"], "kvb")
        self.assertTrue(any(e["op"] == "switch_account" for e in mt5_trade.last_errors()))

        # 未知账户直接失败，不影响当前会话
        unknown = mt5_trade.switch_account("nope")
        self.assertFalse(unknown["ok"])
        self.assertEqual(mt5_trade.active_account()["key"], "kvb")

    def test_mt5_feed_reuses_trade_terminal(self):
        self.assertIs(mt5_feed._terminal(), self.fake)
        self.assertEqual(mt5_feed.resolve("XAUUSD"), "XAUUSD")
        self.assertEqual(mt5_feed._names, ("XAUUSD",))
        self.assertTrue(mt5_trade.switch_account("kvb2")["ok"])
        self.assertEqual(mt5_feed._names, ())
        self.assertIs(mt5_feed._terminal(), self.fake)

    def test_set_module_for_tests_accepts_magicmock(self):
        mock = MagicMock()
        mock.initialize.return_value = True
        mock.terminal_info.return_value = SimpleNamespace(connected=True)
        mt5_trade.set_module_for_tests(mock)
        self.assertIs(mt5_trade.terminal(), mock)
        mock.initialize.assert_called_once()
        mock.shutdown.assert_not_called()


if __name__ == "__main__":
    unittest.main()
