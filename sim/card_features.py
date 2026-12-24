"""经验卡的可比特征：只使用决策时可见、无价格单位的量；不使用动作或结果。"""
from __future__ import annotations
import math


def features(context: dict | None) -> dict:
    ctx = context or {}
    result = {}

    def take(prefix, data, names):
        for name in names.split():
            value = data.get(name)
            if isinstance(value, str) and value:
                result[f'{prefix}.{name}'] = value[:60]
            elif isinstance(value, (int, float)) and math.isfinite(value):
                result[f'{prefix}.{name}'] = value

    flow = ctx.get('flow') or {}
    if flow.get('available', True):
        take('flow', flow, 'imbalance divergence delta_zscore cvd_direction')
        for key in ('delta', 'cvd_slope'):
            value = flow.get(key)
            if isinstance(value, (float, int)) and math.isfinite(value):
                result[f'flow.{key}_sign'] = 'positive' if value > 0 else 'negative' if value < 0 else 'flat'
    take('profile', ctx.get('profile') or {},
         'location poc_migration value_area_shift event distance_poc_atr distance_vah_atr distance_val_atr')
    book = ctx.get('book') or {}
    if book.get('quality', 'live') == 'live':
        take('book', book, 'obi spread_bps')
        ofi = book.get('ofi_1m')
        if isinstance(ofi, (float, int)) and math.isfinite(ofi):
            result['book.ofi_sign'] = 'positive' if ofi > 0 else 'negative' if ofi < 0 else 'flat'
    snapshot = ctx.get('options') or {}
    options = snapshot.get('options') or snapshot
    expiries = options.get('expiries') or []
    take('options', expiries[0] if expiries else options, 'atm_iv rr25 hours_to_expiry pcr_oi')
    take('futures', ctx.get('futures') or snapshot.get('futures') or {}, 'oi_change_pct taker_ratio account_ratio')
    for event in (ctx.get('events') or [])[:8]:
        if isinstance(event, dict):
            event = event.get('event') or event.get('type')
        if isinstance(event, str) and event:
            result['event.' + event[:60]] = True
    # 通用行情结构特征（不依赖订单流/期权）：趋势、EMA 斜率/距离、区间位置、近3根涨跌。
    # 没有订单流的数据源（MT5/回测/经验卡）也能按行情相似度挑经验卡。
    setup = ctx.get('setup') or {}
    take('setup', setup, 'ema_dist_atr ema_slope_atr pos20 ret3_atr bull_count bear_count '
                          'range10_width_atr htf_bull_count htf_bear_count')
    for key in ('trend', 'htf_trend'):
        value = setup.get(key)
        if isinstance(value, str) and value:
            result[f'setup.{key}'] = value
    return result


# 差值达到此尺度按完全不相似计；各数据源先单独平均，避免字段较多的模块支配检索。
_SCALES = {'atm_iv': .25, 'rr25': .1, 'hours_to_expiry': 168, 'spread_bps': 10,
           'delta_zscore': 3, 'oi_change_pct': 5,
           'ema_dist_atr': 1.5, 'ema_slope_atr': 1.0, 'pos20': 0.5, 'ret3_atr': 1.5,
           'bull_count': 3, 'bear_count': 3, 'range10_width_atr': 1.5,
           'htf_bull_count': 3, 'htf_bear_count': 3}


def similarity(query: dict, candidate: dict) -> float:
    groups = {}
    for key, target in query.items():
        section, name = key.split('.', 1)
        other = candidate.get(key)
        score = float(target == other)
        if isinstance(target, (int, float)) and isinstance(other, (int, float)):
            score = max(0., 1 - abs(target - other) / _SCALES.get(name, 1))
        groups.setdefault(section, []).append(score)
    return sum(sum(v) / len(v) for v in groups.values()) / len(groups) if groups else 0.
