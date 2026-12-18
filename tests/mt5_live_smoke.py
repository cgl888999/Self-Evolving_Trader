"""实盘冒烟测试：**会真的往 MT5 账户下单**，只允许手动运行。

    python tests/mt5_live_smoke.py                # 只读：账户信息 + order_check 干跑
    python tests/mt5_live_smoke.py --roundtrip    # 真发：0.01 手开仓 → 改止损 → 平仓

不带 --roundtrip 时不会产生任何真实成交。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web import mt5_trade as T   # noqa: E402

SYMBOL = "XAUUSD"
INTERVAL = "15m"


def _show(title, obj):
    print(f"\n== {title} ==")
    if isinstance(obj, dict):
        for k, v in obj.items():
            print(f"  {k}: {v}")
    else:
        print(f"  {obj}")


def preflight():
    acc = T.active_account()
    _show("当前账户", {k: acc.get(k) for k in
                    ("key", "login", "server", "currency", "balance", "equity",
                     "margin_free", "connected", "trade_mode")})
    spec = T.symbol_spec(SYMBOL)
    _show(f"{SYMBOL} 合约规格", spec)
    cfg = T.trade_config()
    _show("下单配置", cfg)
    return acc, spec


def dry_run(acc, spec):
    """用 order_check 验证请求合法，不发送。"""
    tick = None
    import MetaTrader5 as mt5
    tick = mt5.symbol_info_tick(SYMBOL)
    req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": SYMBOL, "volume": 0.01,
           "type": mt5.ORDER_TYPE_BUY, "price": tick.ask,
           "sl": round(tick.ask - 20.0, 2), "tp": round(tick.ask + 40.0, 2),
           "deviation": 20, "magic": T.magic_for(SYMBOL, INTERVAL),
           "comment": T.comment_for(INTERVAL, SYMBOL, "干跑"),
           "type_time": mt5.ORDER_TIME_GTC,
           "type_filling": mt5.ORDER_FILLING_IOC}
    _show("order_check（不发送）", T.order_check(req))


def pending_lifecycle(acc, spec):
    """挂单生命周期：挂一张远低于市价的限价单，改价、再撤掉。**不会成交**，风险为零。"""
    magic = T.magic_for(SYMBOL, INTERVAL)
    comment = T.comment_for(INTERVAL, SYMBOL, "挂单")
    import MetaTrader5 as mt5
    tick = mt5.symbol_info_tick(SYMBOL)
    entry = round(tick.ask - 200.0, 2)      # 远离市价，绝不会被触发
    print(f"\n>>> 挂单生命周期测试：{SYMBOL} buy limit @ {entry}（距市价 200 美元，不会成交）")
    r = T.place_pending(SYMBOL, "limit", "buy", entry, round(entry - 20, 2), round(entry + 40, 2),
                        0.01, comment, magic)
    _show("挂单", r)
    if not r.get("ok"):
        return
    ticket = r["ticket"]
    live = [o for o in T.pending_orders(magic) if o["ticket"] == ticket]
    _show("券商侧挂单（核对注释含周期、magic 正确）",
          {k: live[0].get(k) for k in ("ticket", "symbol", "type", "price_open", "sl", "tp",
                                       "volume_current", "magic")} if live else "未找到")
    _show("注释校验", {"comment": (live[0].get("comment") if live else None),
                     "含周期": bool(live and INTERVAL in str(live[0].get("comment")))})
    r2 = T.modify_order(ticket, entry=round(entry - 10, 2))
    _show("改挂单价", r2)
    r3 = T.cancel_order(ticket)
    _show("撤单", r3)
    _show("剩余挂单", T.pending_orders(magic))


def roundtrip(acc, spec):
    magic = T.magic_for(SYMBOL, INTERVAL)
    comment = T.comment_for(INTERVAL, SYMBOL, "冒烟")
    print(f"\n>>> 即将真实下单：{SYMBOL} 0.01 手，magic={magic}，comment={comment!r}")
    assert T.trading_enabled(), "全局下单开关未打开"

    r = T.open_market(SYMBOL, "buy", 0.01, 0, 0, comment, magic)
    _show("开仓", r)
    if not r.get("ok"):
        return
    ticket = r["ticket"]

    positions = [p for p in T.open_positions(magic) if p["ticket"] == ticket]
    _show("券商侧持仓", positions[0] if positions else "未找到")
    if positions:
        price = positions[0].get("price_open") or positions[0].get("price_current")
        r2 = T.modify_order(ticket, sl=round(float(price) - 20.0, 2))
        _show("改止损", r2)

    r3 = T.close_position(ticket, None, T.comment_for(INTERVAL, SYMBOL, "平仓"))
    _show("平仓", r3)

    _show("剩余持仓", T.open_positions(magic))
    _show("最近错误", T.last_errors()[-3:])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pending", action="store_true",
                    help="真的挂一张远价限价单再撤掉（不会成交，风险为零）")
    ap.add_argument("--roundtrip", action="store_true", help="真的市价开仓再平仓（0.01 手）")
    args = ap.parse_args()
    acc, spec = preflight()
    if not acc.get("connected"):
        print("\n终端未连接，停止。")
        return 1
    dry_run(acc, spec)
    if args.pending:
        pending_lifecycle(acc, spec)
    if args.roundtrip:
        roundtrip(acc, spec)
    else:
        print("\n（只读模式：没有产生任何真实订单）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
