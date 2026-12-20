"""system 提示词排布：参考资料(seed) 在前、规则在后，让稳定大块成为缓存前缀。"""
from unittest.mock import patch

import pandas as pd

from sim import config as C, prompt as P


def _df(n=30):
    rows = []
    for i in range(n):
        base = 3300 + i * 0.1
        rows.append({"time": i * 900, "open": base, "high": base + 0.5, "low": base - 0.5,
                     "close": base + 0.2, "ema20": base + 0.1, "atr": 2.0,
                     "tick_volume": 100.0})
    return pd.DataFrame(rows)


def _systems():
    df = _df()
    with patch.object(P.D, "h1_closed_before", return_value=pd.DataFrame()):
        plan = P.build_plan_prompt(df)[0]
        decide = P.build_decide_prompt(df, "空仓，无挂单。", "震荡区间", "")[0]
    return plan, decide


def test_seed_comes_before_rules_in_both_phases():
    seed_prefix = P._seed_prefix()
    for system in _systems():
        assert system.startswith(seed_prefix)
        # 规则（必须执行的决策规则模板）在资料之后
        assert system.find("【本次决策规则（必须执行）】") > len(seed_prefix)
        assert system.find("你是价格行为交易分析师") > len(seed_prefix)
        # 人设/检查单/EMA20 在前，且不再自称“可以不用”；五类周期文档在后
        assert "【交易思维与逐棒检查单（每次决策按这个流程执行，不是可选参考）】" in system
        assert "00 人设与思维" in system
        assert system.find("00 人设与思维") < system.find("cycle_极速上涨")
        assert "【五类周期文档（判断当前市场周期时参考，不硬套" in system
        # 模板里指向资料的措辞已改成“上面的五类周期文档”
        assert "上面的五类周期文档" in system
        assert "下面的资料和" not in system


def test_seed_prefix_survives_setting_and_timeframe_changes():
    seed_prefix = P._seed_prefix()
    df = _df()
    old_atr = C.MIN_TP1_ATR
    try:
        with patch.object(P.D, "h1_closed_before", return_value=pd.DataFrame()):
            C.MIN_TP1_ATR = 3.0
            a = P.build_decide_prompt(df, "空仓，无挂单。", "震荡区间", "")[0]
            C.MIN_TP1_ATR = 5.0
            b = P.build_decide_prompt(df, "空仓，无挂单。", "震荡区间", "")[0]
            C.set_timeframe("5m")
            c, user_c = P.build_decide_prompt(df, "空仓，无挂单。", "震荡区间", "")
    finally:
        C.MIN_TP1_ATR = old_atr
        C.set_timeframe("15m")
    for system in (a, b, c):
        assert system.startswith(seed_prefix)
    # 可变内容只影响规则段；seed 前缀逐字相同
    assert a[:len(seed_prefix)] == b[:len(seed_prefix)] == c[:len(seed_prefix)]
    assert a != b
    # system 现在与周期无关（跨周期可共用缓存）；当前周期标签只在 user 里
    assert "5m" not in c and "30m" not in c
    assert "5m" in user_c
