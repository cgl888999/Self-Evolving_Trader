"""引擎 → 交易桥接 → 真实券商 的整链路冒烟。**会真的挂一张单再撤掉**（不会成交）。

    python tests/live_engine_bridge_live_smoke.py

它复用真实的 `LiveEngine._worker_step()` 路径：AI 决策 → `commit_decision` →
`_notify_step_events` → `TradingBridge.sync()` → MT5。用假 AI（固定挂一张远价限价单），
不依赖模型 Key，也不会成交。
"""
from __future__ import annotations

import sys
import threading
from collections import deque
from pathlib import Path
from unittest.mock import Mock

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sim.engine import BarDecision, EpisodeRunner, ZonePlan      # noqa: E402
from web import live as L                                        # noqa: E402
from web import mt5_feed as F                                    # noqa: E402
from web import mt5_trade as T                                   # noqa: E402

SYMBOL, INTERVAL = "XAUUSD", "15m"


def bar(t, price, atr=6.0):
    return dict(time=t, open=price, high=price + 2, low=price - 2, close=price, atr=atr)


def build_engine(price, atr, t):
    e = L.LiveEngine.__new__(L.LiveEngine)
    e.lock = threading.RLock()
    e.queue = deque()
    e.source, e.symbol, e.interval, e.tf_sec = "mt5", SYMBOL, INTERVAL, 900
    e.paused, e.switch_req = False, None
    e._decision_requested = True
    e._last_action_time = e._order_window = e._intrabar_fill = None
    e.trade_market_on = True
    e._passive_now = False
    e._offline_end = -1
    e.feishu_webhook_url = ""
    e.m15 = pd.DataFrame([bar(t, price, atr)])
    e.forming = bar(t + 900, price, atr)
    e.price = price
    # 假 AI：固定挂一张离市价很远的 sell limit（不会成交）
    e.ai = Mock(last_trace=None)
    e.ai.usage = {"calls": 0, "prompt": 0}
    e.ai.plan.return_value = ZonePlan("震荡区间", price + 60, price - 60)
    entry = round(price + 120, 2)
    e.ai.decide.return_value = BarDecision("place_limit", side="sell", entry=entry,
                                           sl=round(entry + 40, 2), tp1=round(entry - 60, 2),
                                           tp2=round(entry - 120, 2))
    e.runner = EpisodeRunner(e.ai, "smoke-ep", use_ticks=False)
    e.runner.begin(e.m15, 0)
    return e


def check(name, cond):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}")
    return cond


def main():
    T.set_trading(True)
    acc = T.active_account()
    print(f"账户 {acc.get('login')} · 余额 {acc.get('balance')} · 连接 {acc.get('connected')}")
    if not acc.get("connected"):
        return 1

    df, forming = F.klines(SYMBOL, INTERVAL, 5)
    price = float(forming["close"])
    atr = float(df["close"].iloc[-1]) and 6.0
    print(f"{SYMBOL} 现价 {price}")

    e = build_engine(price, atr, int(df["time"].iloc[-1]))
    magic = T.magic_for(SYMBOL, INTERVAL)
    ok = True
    try:
        e._worker_step()        # 真实路径：决策 → commit → 通知 → 桥接 → 券商
        orders = T.pending_orders(magic)
        print("\n券商侧挂单：")
        for o in orders:
            print(f"  #{o['ticket']} {o['side']} {o['kind']} @{o['price_open']} "
                  f"sl={o['sl']} tp={o['tp']} 注释={o.get('comment')!r}")
        ok &= check("引擎决策被桥接成真实挂单", len(orders) == 1)
        if orders:
            ok &= check("注释含周期 15m", INTERVAL in str(orders[0].get("comment")))
            ok &= check("magic 正确", int(orders[0].get("magic") or 0) == magic)
        # 再跑几轮，确认不会重复下单
        for _ in range(3):
            e._worker_step()
        ok &= check("重复推进不会重复下单", len(T.pending_orders(magic)) == 1)
    finally:
        e.bridge.flush("冒烟结束")
    ok &= check("收尾后无残留", not T.pending_orders(magic) and not T.open_positions(magic))
    print("\n结果：", "全部通过" if ok else "有失败项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
