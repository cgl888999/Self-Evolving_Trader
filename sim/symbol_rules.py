"""按品种适配的止损/ATR 规则。

不同品种的波动结构、跳空、点差/最小止损距离不同，不能所有品种共用同一组
“止损距离 / ATR”倍数。这里集中维护每个品种的初始止损 ATR 目标与允许范围，
引擎在入场过滤里按最终止损距离 |entry - sl| / ATR 校验，提示词也会给出该品种
的参考范围（不暴露具体品种名，保持跨品种通用）。

数值来源：episodes_live 历史实盘订单的初始止损 ATR 分布（中位数/p90/最大值）
与盈利单最大不利回撤（MAE/ATR），并留出一定余量。表中没有的品种使用 DEFAULT_RULES。
"""
from __future__ import annotations

import re

DEFAULT_RULES = {
    "stop_atr_target": 2.5,   # 提示词建议的初始止损距离（ATR 倍数）
    "stop_atr_min": 1.8,      # 允许的最小初始止损距离（ATR），过窄容易被正常波动扫掉
    "stop_atr_max": 4.0,      # 允许的最大初始止损距离（ATR），过宽说明结构/波动不匹配
}

# 键是大写规范品种名；可扩展，未列出的品种自动用 DEFAULT_RULES。
SYMBOL_ATR_RULES = {
    "XAUUSD": {"stop_atr_target": 2.6, "stop_atr_min": 1.8, "stop_atr_max": 3.8},
    "XAGUSD": {"stop_atr_target": 2.2, "stop_atr_min": 1.6, "stop_atr_max": 3.2},
    "BTCUSD": {"stop_atr_target": 2.3, "stop_atr_min": 1.8, "stop_atr_max": 4.0},
    "ETHUSD": {"stop_atr_target": 2.3, "stop_atr_min": 1.8, "stop_atr_max": 4.0},
    "SOLUSD": {"stop_atr_target": 2.5, "stop_atr_min": 1.8, "stop_atr_max": 4.0},
    "NAS100": {"stop_atr_target": 2.9, "stop_atr_min": 2.0, "stop_atr_max": 4.0},
    "DAX": {"stop_atr_target": 2.9, "stop_atr_min": 2.0, "stop_atr_max": 4.0},
    "DOW": {"stop_atr_target": 2.4, "stop_atr_min": 1.8, "stop_atr_max": 3.2},
    "NIKKEI": {"stop_atr_target": 2.1, "stop_atr_min": 1.8, "stop_atr_max": 2.8},
    "USOIL": {"stop_atr_target": 2.2, "stop_atr_min": 1.8, "stop_atr_max": 3.2},
    "UKOIL": {"stop_atr_target": 2.1, "stop_atr_min": 1.8, "stop_atr_max": 3.0},
    "USDX": {"stop_atr_target": 2.5, "stop_atr_min": 1.8, "stop_atr_max": 3.8},
}

# 常见券商/交易所别名 -> 规范名
ALIASES = {
    "US30": "DOW", "US30USD": "DOW", "DJ30": "DOW", "DOWJONES": "DOW",
    "USTEC": "NAS100", "US100": "NAS100", "NAS100USD": "NAS100", "NDX": "NAS100",
    "JP225": "NIKKEI", "NIKKEI225": "NIKKEI",
    "GER40": "DAX", "DE40": "DAX", "DAX40": "DAX",
    "XTIUSD": "USOIL", "WTI": "USOIL", "WTIUSD": "USOIL", "CRUDE": "USOIL",
    "XBRUSD": "UKOIL", "BRENT": "UKOIL", "BRENTUSD": "UKOIL",
    "DXY": "USDX", "USDOLLAR": "USDX",
}


def normalize_symbol(symbol: str) -> str:
    """把 XAUUSD.a / XAUUSDm / XAUUSDT / US30 等归一成配置里的规范名。"""
    s = str(symbol or "").strip().upper()
    if not s:
        return ""
    if s in ALIASES:
        return ALIASES[s]
    base = re.split(r"[.\-_#/\s]", s)[0]
    if base in ALIASES:
        return ALIASES[base]
    if base in SYMBOL_ATR_RULES:
        return base
    for key in sorted(SYMBOL_ATR_RULES, key=len, reverse=True):
        if base.startswith(key):
            return key
    return base


def rules_for(symbol: str) -> dict:
    """返回该品种的止损/ATR 规则（缺失字段用默认值补齐）。"""
    out = dict(DEFAULT_RULES)
    key = normalize_symbol(symbol)
    if key in SYMBOL_ATR_RULES:
        out.update(SYMBOL_ATR_RULES[key])
    return out


def describe(symbol: str) -> str:
    """给提示词用的品种止损/ATR 参考文本；没有品种时返回空串。"""
    if not normalize_symbol(symbol):
        return ""
    r = rules_for(symbol)
    return (f"【品种止损/ATR 参考】按该品种波动适配：初始止损距离建议约 "
            f"{r['stop_atr_target']:.1f} ATR，允许范围 {r['stop_atr_min']:.1f}~{r['stop_atr_max']:.1f} ATR"
            f"（程序按 |entry−sl|/ATR 校验，超出会被拒绝；不同品种范围不同，"
            f"止损应放在结构位外侧并落在该范围内）。")
