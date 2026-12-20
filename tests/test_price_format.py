"""价格按 MT5 品种精度（digits）格式化：不同品种/线程的小数位互不串台。"""
import threading

import pandas as pd
import pytest

from sim import cards as K, config as C, prompt as P
from sim import engine as E
from web import live


@pytest.fixture(autouse=True)
def _reset_digits():
    C.set_price_digits(2)
    yield
    C.set_price_digits(2)


def _eurusd_df(n=30):
    rows = []
    for i in range(n):
        base = 1.08500 + i * 0.00001
        rows.append({"open": base, "high": base + 0.00012, "low": base - 0.00008,
                     "close": base + 0.00005, "ema20": base + 0.00002, "atr": 0.00050,
                     "tick_volume": 100.0})
    return pd.DataFrame(rows)


def test_fmt_price_uses_configured_digits():
    assert P.fmt_price(3663.3) == "3663.30"
    C.set_price_digits(5)
    assert P.fmt_price(1.08523) == "1.08523"
    assert P.fmt_price(0.00091) == "0.00091"
    C.set_price_digits(3)
    assert P.fmt_price(148.1234) == "148.123"
    assert P.fmt_price(float("nan")) == "-"
    assert P.fmt_price(None) == "-"
    assert P.fmt_price_signed(0.00042) == "+0.000"
    C.set_price_digits(5)
    assert P.fmt_price_signed(0.00042) == "+0.00042"
    assert P.fmt_price_signed(-0.00042) == "-0.00042"


def test_infer_price_digits_from_sample_prices():
    assert P.infer_price_digits([1.08523, 1.08531, 1.08498]) == 5
    assert P.infer_price_digits([3663.3, 3665.45, 3660.0]) == 2
    assert P.infer_price_digits([148.123, 148.456]) == 3
    assert P.infer_price_digits([0.00001234, 0.00001236]) == 8
    assert P.infer_price_digits([65000.0, 65001.0]) == 2   # 至少保留默认 2 位
    assert P.infer_price_digits([]) == 2


def test_bars_state_and_cards_follow_price_digits():
    df = _eurusd_df(4)
    C.set_price_digits(5)
    lines = P.bars_to_text(df, include_flow=False).splitlines()
    assert lines[1].startswith("-3 1.08500 1.08512 1.08492 1.08505 1.08502")

    st = E.EpisodeState(
        pending=E.Order("stop", "sell", 1.08523, 0.0, 0.0, 0.0),
        position=E.Position("buy", 1.08501, 1.08350, 1.08750, 1.09000, initial_risk=0.00151),
        risk=0.00151,
    )
    txt = P.state_to_text(st)
    assert "入场1.08501" in txt and "止损1.08350" in txt
    assert "tp1=1.08750 tp2=1.09000" in txt
    assert "触发价1.08523" in txt

    card_bars = K._bars_text(df).split(";")
    assert card_bars[0].startswith("1.08500,1.08512,1.08492,1.08505,1.08502")
    struct = K.structure_text(_eurusd_df(20), n_total=40)
    assert "高1.08531" in struct and "低1.08492" in struct
    zone, zone_txt = K._zone_text(
        {"bar": [1, 1.08505, 1.0852, 1.0849, 1.08505], "extra": {"zone": {"upper": 1.08600, "lower": 1.08400}}},
        {}, 0.0005)
    assert "阻力 1.08600" in zone_txt and "支撑 1.08400" in zone_txt


def test_live_engine_price_digits_from_mt5_symbol_spec(monkeypatch):
    calls = []

    def fake_spec(symbol):
        calls.append(symbol)
        return {"digits": 5} if symbol == "EURUSD" else {"digits": 2}

    from web import mt5_trade
    monkeypatch.setattr(mt5_trade, "symbol_spec", fake_spec)
    monkeypatch.setattr(live.MT5, "clock_skew", lambda: 0.0)

    e = live.LiveEngine.__new__(live.LiveEngine)
    e.source, e.symbol, e.interval = "mt5", "EURUSD", "15m"
    e.m15 = None
    assert e._price_digits() == 2          # 未缓存前只读缓存/推断，不访问终端
    assert calls == []
    assert e._resolve_price_digits() == 5
    assert e._resolve_price_digits() == 5   # 按品种缓存，不反复打终端
    assert e._price_digits() == 5
    assert calls == ["EURUSD"]

    e.symbol = "XAUUSD"
    assert e._resolve_price_digits() == 2
    assert calls == ["EURUSD", "XAUUSD"]


def test_live_engine_price_digits_inferred_for_non_mt5_and_thread_local(monkeypatch):
    monkeypatch.setattr(live.MT5, "clock_skew", lambda: 0.0)
    e = live.LiveEngine.__new__(live.LiveEngine)
    e.source, e.symbol, e.interval = "binance_spot", "EURUSDT", "15m"
    e.m15 = _eurusd_df(30)
    e.h1 = None
    live.LiveEngine._activate_context(e)
    assert C.PRICE_DIGITS == 5

    # 另起线程（相当于另一路市场）不会被这一路设置的精度影响
    seen = {}

    def other():
        seen["before"] = C.PRICE_DIGITS
        C.set_price_digits(3)
        seen["after"] = C.PRICE_DIGITS

    t = threading.Thread(target=other)
    t.start()
    t.join(5)
    assert seen == {"before": 2, "after": 3}
    assert C.PRICE_DIGITS == 5             # 主线程仍是自己的 5 位


def test_feishu_messages_use_price_digits():
    C.set_price_digits(5)
    order = E.Order("stop", "buy", 1.08523, 1.08350, 1.08750, 1.09000)
    txt = live._format_feishu_order("EURUSD", "15m", order, "突破")
    assert "入场：1.08523 | 止损：1.08350" in txt
    assert "止盈 1：1.08750 | 止盈 2：1.09000" in txt
    pos = E.Position("buy", 1.08523, 1.08350, 1.08750, 1.09000, initial_risk=0.00173)
    fill = live._format_feishu_fill("EURUSD", "15m", pos, "stop")
    assert "成交入场：1.08523 | 止损：1.08350" in fill
    mod = live._format_feishu_modify("EURUSD", "15m", pos,
                                     E.Position("buy", 1.08523, 1.08350, 1.08780, 1.09000))
    assert "止盈 1 1.08750 → 1.08780" in mod
    ex = live._format_feishu_exit("EURUSD", "15m", pos, "止盈", 1.08750, 1.5)
    assert "入场：1.08523 | 平仓：1.08750" in ex


def test_mt5_messages_use_symbol_digits():
    from web import mt5_trade
    # digits=5：挂单入场价离现价太近的报错按 5 位小数显示
    with pytest.raises(RuntimeError) as err:
        mt5_trade._check_entry("stop", "buy", 1.08523, 1.08520, 1.08523, 0.00010, 5)
    assert "入场价 1.08523" in str(err.value)
    assert "卖价 1.08523" in str(err.value)
    sl, tp, notes = mt5_trade.fit_stops("buy", 1.08523, 1.08522, 1.08524, 0.00010, 5)
    assert (sl, tp) == (1.08512, 1.08534)
    assert notes[0] == "止损 1.08522→1.08512" and notes[1] == "止盈 1.08524→1.08534"


def test_profile_and_heat_text_use_price_digits():
    from microstructure.profile import dynamic_profile
    from web.heat import HeatFeed

    C.set_price_digits(5)
    bar = lambda p, v=1: (p, p, v, p)
    bars = [bar(1.08520)] * 20 + [bar(1.08530, 500), bar(1.08510, 500)]
    p = dynamic_profile(bars, 1.08510, 0.0005, step=0.0001)
    assert "POC/VAH/VAL 1.08515/1.08540/1.08510" in p["text"]
    assert "[1.08520,1.08530]" in p["text"]

    hf = HeatFeed(None)
    vp = {"hours": 72, "bin": 0.0001, "poc": 1.08500, "val": 1.08450, "vah": 1.08550,
          "rows": [[10850, 10.0], [10852, 5.0]]}
    hf.profile = lambda hours=72: vp if hours == 72 else None
    txt = hf._vp_text(1.08523, 0.0005)
    assert "现价1.08523" in txt
    assert "距POC +0.00023" in txt


def test_live_state_and_bars_expose_price_digits(monkeypatch):
    monkeypatch.setattr(live, "_bridge_view",
                        lambda e: {"enabled": False, "order": None, "position": None, "note": {}})
    e = live.LiveEngine(symbol="EURUSDT", interval="15m", settings_path=None, heat_cache=None)
    df = _eurusd_df(5).assign(time=[i * 900 for i in range(5)], tick_volume=10.0)
    e.m15, e.h1 = df, df.copy()
    e.forming = e.forming_h1 = None
    e.price = 1.08523
    assert e.state()["digits"] == 5
    bars = e.bars()
    assert bars["digits"] == 5
    assert bars["m15"][-1]["ema20"] == 1.08506   # 按 5 位保留，不再被 round(,3) 截成 1.085

