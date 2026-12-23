"""回测实验方案定义（全部基于当前生产代码，只通过参数开关做差异；经验卡一律不写回卡库）。

所有方案共用：黄金 XAUUSD 15m 数据、seed=42（同一组 10 个开局点）、10 局、不传 --write-cards。
S1 是当前综合规则（入场过滤+趋势条件+贴脸突破过滤+移动止损节奏+8根挂单超时+close平仓）。
"""
from __future__ import annotations

SCHEMES = {
    "S1_current": {
        "desc": "当前综合规则（对照基准）",
        "args": {},
    },
    "S2_tp1_1.5": {
        "desc": "TP1 距离 MIN_TP1_ATR 3.0 → 1.5 ATR（尝试更早半仓落袋，其他同 S1）",
        "args": {"--min-tp1-atr": "1.5"},
    },
    "S3_tp1_2.0": {
        "desc": "TP1 距离 MIN_TP1_ATR 3.0 → 2.0 ATR（其他同 S1）",
        "args": {"--min-tp1-atr": "2.0"},
    },
    "S4_loose_entry": {
        "desc": "放宽入场过滤：趋势≥3/6、EMA斜率≥0.3、距EMA≥0.3、突破距收盘≥0.3 ATR（其他同 S1）",
        "args": {"--trend-min-score": "3", "--ema-slope-min": "0.3",
                 "--ema-dist-min": "0.3", "--stop-min-dist": "0.3"},
    },
    "S5_no_cards": {
        "desc": "不发经验卡（其他同 S1）",
        "args": {"--no-cards": None},
    },
    "S6_no_filter": {
        "desc": "关闭程序硬性入场过滤（趋势/EMA/贴脸突破全部不拦，其他同 S1）",
        "args": {"--no-filter": None},
    },
    "S7_wide_trail": {
        "desc": "更宽的移动止损缓冲：浮盈≥0.75R 才动、留 0.75R 缓冲、步长 0.25R（其他同 S1）",
        "args": {"--trail-start": "0.75", "--trail-buffer": "0.75"},
    },
    "S8_tp1_1.5_loose": {
        "desc": "组合：TP1 1.5 ATR + 放宽入场过滤（趋势≥3/6、EMA斜率≥0.3、距EMA≥0.3、突破距≥0.3）",
        "args": {"--min-tp1-atr": "1.5", "--trend-min-score": "3",
                 "--ema-slope-min": "0.3", "--ema-dist-min": "0.3", "--stop-min-dist": "0.3"},
    },
    "S9_stop_only": {
        "desc": "在 S4 基础上禁止新限价单 place_limit（只允许突破单 place_stop）",
        "args": {"--no-limit": None},
    },
    "S10_stop_only_no_cards": {
        "desc": "组合：S9 只做突破单 + 不发经验卡",
        "args": {"--no-limit": None, "--no-cards": None},
    },
    "S11_stop_only_wide_trail": {
        "desc": "组合：S9 只做突破单 + 移动止损缓冲放宽到 0.75R（浮盈≥0.75R 才动）",
        "args": {"--no-limit": None, "--trail-start": "0.75", "--trail-buffer": "0.75"},
    },
    "S12_no_close": {
        "desc": "在 S4 基础上禁用 AI 主动平仓 close（只靠止盈/止损/移动止损/反向平仓触发单出场）",
        "args": {"--no-close": None},
    },
    "S13_no_close_no_limit": {
        "desc": "组合：S12 禁用 close + 禁止新限价单（只做突破单）",
        "args": {"--no-close": None, "--no-limit": None},
    },
}
