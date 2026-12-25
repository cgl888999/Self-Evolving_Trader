"""一局引擎：抽行情、画区间、逐根推进、挂单/撤单/成交、算 R。

AI 决策通过 Decider 接口注入，引擎不关心 AI 怎么来的。
"""
from __future__ import annotations
import random
import math
import threading
from copy import deepcopy
from dataclasses import dataclass, field, asdict
from typing import Protocol
import numpy as np
import pandas as pd

from . import config as C
from . import data as D
from . import entry_filter
from . import market_setup
from . import prompt as P
from . import rules


# ---------- 决策协议 ----------

_clock = threading.local()


def set_epoch_shift(seconds: float) -> None:
    """设置"行情时钟"与真实 epoch 的差（秒），按线程生效。

    实盘 MT5 的 K 线时间戳是券商服务器时间（当 UTC 编码），而 `time.time()` 是本机时钟；
    两者直接混用会让时间线里"成交@09:04"和"挂单@11:00"对不上。凡是记进步骤的
    "现在几点"，都统一走 now_epoch()。
    """
    _clock.shift = float(seconds or 0.0)


def epoch_shift() -> float:
    return float(getattr(_clock, "shift", 0.0))


def now_epoch() -> int:
    import time as _time
    return int(_time.time() + epoch_shift())


@dataclass
class ZonePlan:
    """开局 AI 给出的上下价和周期。skip>0 表示这段没机会、快进 skip 根再重判。"""
    cycle: str
    upper: float          # 上方价（阻力）
    lower: float          # 下方价（支撑）
    reason: str = ""
    skip: int = 0         # 0=正常做；>0=跳过这么多根 K 线再重新判


@dataclass
class BarDecision:
    """逐根决策。action 之一：
    hold（不动）/ place_stop（挂突破单）/ place_limit（挂限价单）/
    cancel（撤单）/ modify（持仓时把止损向盈利方向移动、延伸未触发的止盈）/
    close（按当前收盘价主动平仓）。
    下单必须给 tp1 和 tp2（tp1 可等于 tp2）；盈亏比由 rules 锁在 [1.0,1.5]。
    """
    action: str
    side: str = ""        # buy / sell（下单时必填）
    entry: float = 0.0
    sl: float = 0.0
    tp1: float = 0.0
    tp2: float = 0.0
    reason: str = ""
    cycle: str = ""       # 这一根 AI 判断的周期
    upper: float = 0.0    # 这一根 AI 重判的上方阻力（0=没给，不更新）
    lower: float = 0.0    # 这一根 AI 重判的下方支撑（0=没给，不更新）
    market_context: dict = field(default_factory=dict)
    flow_effect: str = ""


class Decider(Protocol):
    def plan(self, warmup: pd.DataFrame) -> ZonePlan: ...
    def decide(self, ctx: pd.DataFrame, state: "EpisodeState") -> BarDecision: ...


# ---------- 订单与持仓 ----------

@dataclass
class Order:
    kind: str             # stop / limit
    side: str             # buy / sell
    entry: float
    sl: float
    tp1: float
    tp2: float

@dataclass
class Position:
    side: str
    entry: float
    sl: float
    tp1: float
    tp2: float
    half_closed: bool = False   # tp1 是否已平掉一半
    realized_R: float = 0.0     # 已平部分贡献的 R（半仓口径）
    initial_risk: float = 0.0   # 入场风险，延伸目标不改变 R 的分母
    tp1_t: int | None = None          # TP1 平半仓所在 K 线开盘时间戳
    tp1_settled_at: int | None = None # 盘中实时触发 TP1 平半仓的时间戳
    pre_be_sl: float | None = None    # 保本（移到入场价）之前的原始止损，TP1 当根仍用它
    be_armed_t: int | None = None     # 保本起始生效的 K 线开盘时间（TP1 所在那根）
    time_exit_checked: bool = False   # 小周期时间止损是否已在到达/越过第 N 根时检查过（防漏检）
    closed_frac: float = 0.0          # 已平掉的原始仓位比例（TP1 半仓 0.5、均线走平减仓等累计）
    trimmed: bool = False             # 是否已因“均线走平+拒绝/破结构”减过仓

    @property
    def closed_fraction(self) -> float:
        """已平仓位比例；兼容旧存档/测试里手工只设 half_closed=True 的情况（按 0.5 算）。"""
        if self.closed_frac > 0:
            return min(1.0, float(self.closed_frac))
        return 0.5 if self.half_closed else 0.0


@dataclass
class EpisodeState:
    pending: Order | None = None
    position: Position | None = None
    risk: float = 0.0     # 入场时 |entry-sl|，用于算 R


# ---------- 一局 ----------

@dataclass
class Episode:
    episode_id: str
    start_index: int
    real_time_start: int
    cycle: str
    upper: float
    lower: float
    atr: float
    zone_plan_reason: str = ""
    steps: list = field(default_factory=list)
    result_R: float | None = None
    outcome: str = ""     # 止盈 / 止损 / 超时平仓 / 未触发作废
    review: str = ""
    gross_R: float | None = None
    cost_R: float | None = None
    net_R: float | None = None
    cost_bps: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionCosts:
    """每笔成交按名义金额估算摩擦，不改变原有 OHLC 触发规则。"""
    spread: float = field(default_factory=lambda: C.SPREAD_BPS)
    slippage: float = field(default_factory=lambda: C.SLIPPAGE_BPS)
    commission: float = field(default_factory=lambda: C.COMMISSION_BPS)

    def __post_init__(self):
        if any(not math.isfinite(x) or x < 0 for x in asdict(self).values()):
            raise ValueError("交易成本必须为有限非负基点数")

    def cost_R(self, pos: Position, exit_px: float, risk: float) -> float:
        if risk <= 0:
            return 0.0
        avg_exit = (pos.tp1 + exit_px) / 2 if pos.half_closed else exit_px
        rate = (self.spread / 2 + self.slippage + self.commission) / 10000
        return (pos.entry + avg_exit) * rate / risk


def _touches_zone(bar, upper_band, lower_band) -> bool:
    """K 线是否进入上带或下带区间。"""
    lo, hi = bar["low"], bar["high"]
    up_lo, up_hi = upper_band
    dn_lo, dn_hi = lower_band
    hit_up = lo <= up_hi and hi >= up_lo
    hit_dn = lo <= dn_hi and hi >= dn_lo
    return hit_up or hit_dn


def _entry_triggers_up(order: Order) -> bool:
    return (order.kind == "stop") == (order.side == "buy")


def _fill_pending(order: Order, bar) -> bool:
    """挂单在这根 K 线是否成交（用 OHLC 判断）。"""
    if _entry_triggers_up(order):
        return bar["high"] >= order.entry
    return bar["low"] <= order.entry


def _entry_bar_exit(pos: Position, order: Order, bar, bar_time: int, *,
                    use_ticks: bool, settled_at: int | None = None):
    """成交当根只用确知不早于成交的价格推进出场。"""
    up = _entry_triggers_up(order)

    buy = pos.side == "buy"

    def triggered(price):
        return price >= order.entry if up else price <= order.entry

    def at_price(price):
        return _exit_hit(pos, {"low": price, "high": price}, bar_time,
                         use_ticks=False, settled_at=settled_at)

    lo, hi, close = bar["low"], bar["high"], bar["close"]
    at_open = triggered(bar["open"])
    if at_open:
        # 开盘已成交：先处理开盘就越过的出场价，剩下整根都在成交之后。
        result = at_price(bar["open"])
        if result[0]:
            return result
        after_lo, after_hi = lo, hi
    else:
        # 只有触发方向的极值必然不早于成交；另一侧只用确定在之后的收盘价。
        after_lo, after_hi = (close, hi) if up else (lo, close)

    target = pos.tp2 if pos.half_closed else pos.tp1
    sl_certain = after_lo <= pos.sl if buy else after_hi >= pos.sl
    if at_open:
        needs_ticks = sl_certain and (hi >= target if buy else lo <= target)
    else:
        opposite = pos.sl if order.kind == "stop" else target
        needs_ticks = lo <= opposite if up else hi >= opposite
    if needs_ticks and use_ticks and C.USE_TICK_FOR_SAME_BAR:
        seg = D.ticks_in_bar(bar_time)
        if seg is not None:
            prices = seg["bid"].values  # ticks_in_bar 按时间升序
            prices = prices[(lo <= prices) & (prices <= hi)]
            if not at_open:
                hits = np.flatnonzero(triggered(prices))
                prices = prices[hits[0]:] if len(hits) else prices[:0]
            stops = prices <= pos.sl if buy else prices >= pos.sl
            # 缺失的 tick 不能把 K 线已证实的止损排到止盈之后。
            if not sl_certain or stops.any():
                targets = prices >= target if buy else prices <= target
                for price in prices[stops | targets]:
                    result = at_price(price)
                    if result[0]:
                        return result

    if not at_open:
        # 先处理触发方向极值，再处理收盘；不假定另一侧极值在成交之后。
        result = at_price(hi if up else lo)
        return result if result[0] else at_price(close)

    # 开盘之后两侧都确认触及却无法排序时，沿用止损优先。
    return _exit_hit(pos, bar, bar_time, use_ticks=False, settled_at=settled_at)


def _reverse_exit_price(exit_order: Order, bar) -> float:
    """反向平仓单的实际触发价：突破单若开盘已越过触发价，按开盘价成交，避免虚优成交。"""
    px = float(exit_order.entry)
    if exit_order.kind == "stop" and "open" in bar:
        bar_open = float(bar["open"])
        if _entry_triggers_up(exit_order):
            return max(px, bar_open)
        return min(px, bar_open)
    return px


def _exit_hit(pos: Position, bar, bar_time: int, *, use_ticks: bool = True,
              exit_order: Order | None = None, settled_at: int | None = None):
    """处理持仓在这根 K 线的出场推进，支持半仓 tp1 + tp2 及持仓反向平仓挂单。
    返回 (done, exit_price_for_log, outcome)：
      done=True 表示整单已出场；done=False 表示还有半仓在场（已平 tp1）。
    """
    lo, hi = bar["low"], bar["high"]
    buy = pos.side == "buy"

    # 若存在反向平仓挂单，按触发方向并入对应一侧（仅平仓，不反手开新仓）：
    # - 反向突破单（stop）与止损同侧：更靠近现价的那一个先触发；
    # - 反向限价单（limit）与止盈同侧：更靠近现价的那一个先触发。
    sl_px, sl_outcome = pos.sl, "止损"
    if (pos.half_closed and pos.pre_be_sl
            and pos.be_armed_t is not None and bar_time is not None
            and int(bar_time) == int(pos.be_armed_t)):
        # 触发 TP1 的同一根 K 线：价格多半先经过入场价再冲到 TP1，
        # 本根的极值可能出现在保本之前，所以本根仍按保本前的原止损判定，
        # 保本止损从下一根 K 线起生效。
        sl_px = pos.pre_be_sl
    rev_target_px = None
    if exit_order is not None and exit_order.side != pos.side:
        rev_px = _reverse_exit_price(exit_order, bar)
        if exit_order.kind == "stop":
            if (buy and rev_px > sl_px) or (not buy and rev_px < sl_px):
                sl_px, sl_outcome = rev_px, "反向平仓"
        else:
            rev_target_px = rev_px

    # 未平半仓前：可能本根同时碰保护侧（止损/反向突破平仓）和目标侧（TP1/反向限价平仓）
    if not pos.half_closed:
        hit_sl = (lo <= sl_px) if buy else (hi >= sl_px)
        rev_before_tp1 = (
            rev_target_px is not None
            and ((rev_target_px <= pos.tp1) if buy else (rev_target_px >= pos.tp1))
        )
        if rev_before_tp1:
            hit_rev = (hi >= rev_target_px) if buy else (lo <= rev_target_px)
            if hit_sl and hit_rev:
                first = _which_first(pos, bar_time, sl_px, rev_target_px) if use_ticks else "sl"
                if first == "sl":
                    return True, sl_px, sl_outcome
                return True, rev_target_px, "反向平仓"
            if hit_sl:
                return True, sl_px, sl_outcome
            if hit_rev:
                return True, rev_target_px, "反向平仓"
            return False, None, ""

        hit_tp1 = (hi >= pos.tp1) if buy else (lo <= pos.tp1)
        if hit_sl and hit_tp1:
            first = _which_first(pos, bar_time, sl_px, pos.tp1) if use_ticks else "sl"
            if first == "sl":
                return True, sl_px, sl_outcome
            # tp1 先到：平半仓，继续看剩半仓
            _do_half_tp1(pos, bar_time=bar_time, settled_at=settled_at)
        elif hit_sl:
            return True, sl_px, sl_outcome
        elif hit_tp1:
            _do_half_tp1(pos, bar_time=bar_time, settled_at=settled_at)
        else:
            return False, None, ""

    # 已平半仓（或本根刚平）：剩半仓止损已移到入场价（保本），扛到目标侧（tp2/反向限价平仓）
    # 注意本根刚触发 TP1 时 sl_px 仍是保本前的原止损（见函数开头），保本从下一根起生效。
    hit_sl = (lo <= sl_px) if buy else (hi >= sl_px)
    if pos.tp2 == pos.tp1:
        # tp2 等于 tp1：剩半仓也在 tp1 出，本根若已到 tp1 直接全平
        return True, pos.tp2, "止盈"

    tp_px, tp_outcome = pos.tp2, "止盈"
    if rev_target_px is not None:
        if (buy and rev_target_px < pos.tp2) or (not buy and rev_target_px > pos.tp2):
            tp_px, tp_outcome = rev_target_px, "反向平仓"

    hit_tp = (hi >= tp_px) if buy else (lo <= tp_px)
    if hit_sl and hit_tp:
        first = _which_first(pos, bar_time, sl_px, tp_px) if use_ticks else "sl"
        if first == "sl":
            return True, sl_px, sl_outcome
        return True, tp_px, tp_outcome
    if hit_tp:
        return True, tp_px, tp_outcome
    if hit_sl:
        return True, sl_px, sl_outcome
    return False, None, ""


def _do_half_tp1(pos: Position, *, bar_time: int | None = None,
                 settled_at: int | None = None):
    """tp1 平半仓：记 0.5 * rr1 的 R，并把剩半仓的止损移到入场价（保本）。

    保本从**下一根** K 线起生效：触发 TP1 的同一根里，价格通常先经过入场价再冲到 TP1，
    用本根的 low/high 判保本会把剩半仓误杀（_exit_hit 里按 be_armed_t 判断）。
    """
    risk = pos.initial_risk or abs(pos.entry - pos.sl)
    rr1 = abs(pos.tp1 - pos.entry) / risk if risk > 0 else 0.0
    # TP1 平掉“当前剩余仓位的一半”：没减过仓时就是原仓位 50%；若之前均线走平减过仓，
    # 再平剩余的一半（累计比例记在 closed_frac，_final_R 按比例结算）。
    frac = 0.5 * max(0.0, 1.0 - pos.closed_fraction)
    pos.realized_R += frac * rr1
    pos.closed_frac = min(1.0, pos.closed_fraction + frac)
    pos.half_closed = True
    if bar_time is not None and pos.tp1_t is None:
        pos.tp1_t = int(bar_time)
    if settled_at is not None and pos.tp1_settled_at is None:
        pos.tp1_settled_at = int(settled_at)
    # 剩半仓止损移到入场价（保本）；如果 AI 之前已经把止损移到更有利的位置
    # （多单高于入场价 / 空单低于入场价），保留更有利的那个，保本不能倒退回撤。
    if pos.pre_be_sl is None:
        pos.pre_be_sl = pos.sl
        pos.be_armed_t = int(bar_time) if bar_time is not None else None
    if pos.side == "buy":
        pos.sl = max(pos.sl, pos.entry)
    else:
        pos.sl = min(pos.sl, pos.entry)


def _which_first(pos: Position, bar_time: int, sl_price: float, tp_price: float) -> str:
    """同根 K 线同时触及两价，用 tick 找先到的。缺 tick 保守按 sl 先。"""
    if not C.USE_TICK_FOR_SAME_BAR:
        return "sl"
    seg = D.ticks_in_bar(bar_time)
    if seg is None:
        return "sl"
    for p in seg["bid"].values:
        if pos.side == "buy":
            if p <= sl_price:
                return "sl"
            if p >= tp_price:
                return "tp"
        else:
            if p >= sl_price:
                return "sl"
            if p <= tp_price:
                return "tp"
    return "sl"


def pick_start(df: pd.DataFrame, rng: random.Random, train_only=True) -> int:
    """随机挑一个开局点（warmup 之后还要留够推进空间）。
    开局时间限定在配置的左闭右开采样窗口内。"""
    lo = C.WARMUP_BARS + C.ATR_PERIOD + 1
    hi = len(df) - C.MAX_BARS - 2
    s_lo = getattr(C, "SAMPLE_START", None)
    s_hi = getattr(C, "SAMPLE_END", None)
    for _ in range(500):
        i = rng.randint(lo, hi)
        ts = int(df["time"].iloc[i])
        if s_lo is not None and not (s_lo <= ts < s_hi):
            continue
        if train_only and not D.is_train(ts):
            continue
        if np.isnan(df["atr"].iloc[i]):
            continue
        return i
    raise RuntimeError("找不到合适的开局点（检查 SAMPLE_START/END 是否在数据范围内）")


class EpisodeRunner:
    """逐根推进的一局。回测和实盘共用这一套逻辑，保证规则完全一样。

    用法：
        r = EpisodeRunner(decider, episode_id)
        r.begin(df, last_idx)          # last_idx = 当前最新已收盘那根的下标
        每收盘一根新 K 线 j：r.feed(df, j)   # 返回 True 表示这局结束
    df 必须含到 j 为止的全部已收盘 K 线（含 atr/ema20 列），下标单调递增不变。
    """

    def __init__(self, decider: Decider, episode_id: str, *, use_ticks: bool = True,
                 costs: ExecutionCosts | None = None):
        self.costs = costs or ExecutionCosts()
        self._reviews = []
        self._bars = []
        self.decider = decider
        self.use_ticks = use_ticks
        self.episode_id = episode_id
        self.ep: Episode | None = None
        self.done = False
        self.plan: ZonePlan | None = None
        self.skip_events: list = []
        self.skip_count = 0
        self.skip_left = 0
        self.active = False          # 区间已激活(不在跳过中)
        self.i0: int | None = None   # 激活后的开局根下标
        self.step = 0                # 激活后已处理的根数(对应回测的 MAX_BARS 计数)
        self.state = EpisodeState()
        self.rezone_count = 0
        self.engaged = False
        self.atr: float | None = None
        self.upper_band = None
        self.lower_band = None

    # ---------- 阶段 ----------
    @property
    def phase(self) -> str:
        if self.done:
            return "done"
        if self.plan is None:
            return "planning"
        if self.skip_left > 0:
            return "skipping"
        if not self.engaged:
            return "waiting"
        return "engaged"

    def begin(self, df: pd.DataFrame, last_idx: int):
        warmup = df.iloc[last_idx + 1 - C.WARMUP_BARS:last_idx + 1].reset_index(drop=True)
        self.plan = self.decider.plan(warmup)
        self._after_plan(df, last_idx)

    def _after_plan(self, df: pd.DataFrame, last_idx: int):
        nxt = last_idx + 1
        if self.plan.skip > 0 and self.skip_count < C.MAX_SKIP:
            self.skip_count += 1
            self.skip_left = int(self.plan.skip)
            t = int(df["time"].iloc[last_idx]) + C.BASE_TF_SEC
            self.skip_events.append({"event": "skip", "from_bar": int(nxt), "n": int(self.plan.skip),
                                     "to_bar": int(nxt + self.plan.skip), "reason": self.plan.reason,
                                     "t": t})
            return
        if self.plan.skip > 0:      # 跳满 MAX_SKIP 次还在说跳 -> 作废
            row = df.iloc[min(nxt, len(df) - 1)]
            self._make_ep(nxt, int(row["time"]), float(row["atr"]))
            self.ep.outcome = "多次跳过无机会"
            self.ep.steps.append(self._zone_event(int(row["time"])))
            self.done = True
            return
        self.active = True          # 区间在下一根到来时激活

    def _make_ep(self, i0: int, t0: int, atr: float):
        self.i0 = i0
        self.atr = atr
        half = C.ATR_MULT * atr
        self.upper_band = (self.plan.upper - half, self.plan.upper + half)
        self.lower_band = (self.plan.lower - half, self.plan.lower + half)
        self.ep = Episode(
            episode_id=self.episode_id, start_index=i0, real_time_start=t0,
            cycle=self.plan.cycle, upper=self.plan.upper, lower=self.plan.lower,
            atr=atr, zone_plan_reason=self.plan.reason, cost_bps=asdict(self.costs),
        )
        self.ep.steps.extend(self.skip_events)

    def _zone_event(self, t: int) -> dict:
        return {"event": "init_zone", "upper": self.plan.upper, "lower": self.plan.lower,
                "cycle": self.plan.cycle, "reason": self.plan.reason, "t": t}

    def _finish(self, outcome: str, *, exit_px: float | None = None):
        self.ep.outcome = outcome
        if exit_px is not None:
            st = self.state
            self.ep.gross_R = _final_R(st.position, exit_px, st.risk, outcome)
            self.ep.cost_R = self.costs.cost_R(st.position, exit_px, st.risk)
            self.ep.result_R = self.ep.net_R = self.ep.gross_R - self.ep.cost_R
        self.done = True
        if self.state.position is None or exit_px is not None:
            self._review_actions()

    def _review_actions(self):
        """局末复盘单动作 vs 不动；两支此后均不再决策，截止本局末根。"""
        for i, (offset, step, before, after) in enumerate(self._reviews):
            bars = self._bars[offset:]
            if not bars:
                continue
            # 行情反应相对决策收盘价，不等于实际持仓浮盈。只看下一次决策前的行情。
            origin = step['bar'][3]
            step['extra']['reaction'] = {
                'next_close_change': float(bars[0]['close']) - origin,
                'next_high_change': float(bars[0]['high']) - origin,
                'next_low_change': float(bars[0]['low']) - origin,
                'through': int(bars[-1]['time']) + C.BASE_TF_SEC,
            }
            hold = self._passive_R(before, bars)
            # 最后一次有效动作后未再干预，直接复用实际净值，避免重复读取同根 tick。
            action = (self.ep.net_R or 0.0) if i == len(self._reviews) - 1 else self._passive_R(after, bars)
            step['extra']['counterfactual'] = {
                'action_R': action, 'hold_R': hold, 'delta_R': action - hold, 'bars': len(bars)}
            if after.pending and not before.pending and len(bars) > 1:
                delayed = self._passive_R(after, bars[1:])
                step['extra']['counterfactual'].update(delayed_R=delayed, timing_delta_R=action - delayed)
            if before.position and after.position:
                step['extra']['counterfactual']['changes'] = {
                    field: [getattr(before.position, field), getattr(after.position, field)]
                    for field in ('sl', 'tp1', 'tp2') if getattr(before.position, field) != getattr(after.position, field)}

    def _passive_R(self, st, bars):
        st = deepcopy(st)  # 分支间不能共享半仓和风险状态
        pos, order = st.position, st.pending
        if not (pos or order):
            return 0.0
        for bar in bars:
            t = int(bar['time'])
            if pos is None:
                if not _fill_pending(order, bar):
                    continue
                st.risk = abs(order.entry - order.sl)
                pos = Position(order.side, order.entry, order.sl, order.tp1, order.tp2,
                               initial_risk=st.risk)
                entry_order, order = order, None
                result = _entry_bar_exit(pos, entry_order, bar, t, use_ticks=self.use_ticks)
            else:
                exit_order = order if (order is not None and order.side != pos.side) else None
                result = _exit_hit(pos, bar, t, use_ticks=self.use_ticks, exit_order=exit_order)
            done, px, outcome = result
            if done:
                break
        else:
            if pos is None:
                return 0.0
            px, outcome = float(bars[-1]['close']), '超时平仓'
        return _final_R(pos, px, st.risk, outcome) - self.costs.cost_R(pos, px, st.risk)

    def _finish_auto_exit(self, j, bar, exit_px, outcome, *, intrabar: bool = False):
        import time as _time
        st = self.state
        extra = {"exit": exit_px, "outcome": outcome,
                 "half_closed": st.position.half_closed}
        if intrabar:
            extra["intrabar"] = True
            extra["settled_at"] = now_epoch()
        self.ep.steps.append(_snap(j, bar, st, BarDecision("auto_exit"), extra=extra))
        self._finish(outcome, exit_px=exit_px)

    def fill_live_pending(self, j: int, bar: dict) -> bool:
        """实盘盘中检测开仓挂单触价成交，并按成交后可确认行情立即检查盘中止盈止损。"""
        import time as _time
        st = self.state
        if (not self.active or self.done or self.skip_left or self.ep is None
                or st.position is not None or st.pending is None):
            return False
        if not _fill_pending(st.pending, bar):
            return False
        o = st.pending
        st.risk = abs(o.entry - o.sl)
        st.position = Position(o.side, o.entry, o.sl, o.tp1, o.tp2, initial_risk=st.risk)
        st.pending = None
        now_ts = now_epoch()
        fill = _snap(j, bar, st, BarDecision("filled"),
                     extra={"filled_at": o.entry, "intrabar": True, "settled_at": now_ts})
        self.ep.steps.append(fill)
        done, exit_px, outcome = _entry_bar_exit(
            st.position, o, bar, int(bar["time"]), use_ticks=False, settled_at=now_ts
        )
        if done:
            self._bars.append({k: float(bar[k]) if k != "time" else int(bar[k])
                               for k in ("time", "open", "high", "low", "close")})
            self._finish_auto_exit(j, bar, exit_px, outcome, intrabar=True)
        elif st.position.half_closed:
            fill["position"] = asdict(st.position)
        return True

    def check_live_exit(self, j: int, bar: dict, *, allow_exit_order: bool = True) -> bool:
        """实盘盘中检测止盈/止损/反向平仓触发，不等当前 K 线收盘。返回是否有状态变化。"""
        st = self.state
        if not self.active or self.done or self.skip_left or self.ep is None or st.position is None:
            return False
        prev_half = st.position.half_closed
        exit_order = (st.pending if (allow_exit_order and st.pending is not None
                                     and st.pending.side != st.position.side) else None)
        import time as _time
        bar_time = int(bar["time"])
        done, exit_px, outcome = _exit_hit(
            st.position, bar, bar_time, use_ticks=False,
            exit_order=exit_order, settled_at=now_epoch(),
        )
        if done:
            st.pending = None
            self._bars.append({k: float(bar[k]) if k != "time" else int(bar[k])
                               for k in ("time", "open", "high", "low", "close")})
            self._finish_auto_exit(j, bar, exit_px, outcome, intrabar=True)
            return True
        if st.position.half_closed and not prev_half:
            for step in reversed(self.ep.steps):
                dec = step.get("decision") or {}
                ex = step.get("extra") or {}
                if dec.get("action") == "filled" and ex.get("intrabar") and step.get("t") == bar_time:
                    step["position"] = asdict(st.position)
                    break
            return True
        return False

    def drop_pending(self, reason: str = "") -> bool:
        """券商明确拒单时把模拟挂单撤掉。

        否则模拟局会继续按"这根 K 线穿了触发价"判定成交，开出一笔券商根本没有的仓位
        （幽灵持仓）：页面上有浮盈浮亏，账户里什么都没有。
        """
        st = self.state
        if st.pending is None:
            return False
        st.pending = None
        if self.ep is not None:
            self.ep.steps.append({"event": "reject", "t": now_epoch(),
                                  "reason": reason or "券商拒单，已撤销该挂单"})
        return True

    def _do_rezone(self, df, j, bar_time):
        self.plan, self.upper_band, self.lower_band, self.atr = _rezone(df, self.decider, j, self.atr)
        self.rezone_count += 1
        self.ep.steps.append({"event": "rezone", "bar_index": int(j),
                              "upper": self.plan.upper, "lower": self.plan.lower,
                              "cycle": self.plan.cycle, "reason": self.plan.reason,
                              "count": self.rezone_count, "t": bar_time})

    # ---------- 喂一根已收盘 K 线 ----------
    def feed(self, df: pd.DataFrame, j: int, *, execution_bar=None, passive=False,
             already_filled: bool = False) -> bool:
        if self.done:
            return True
        # 跳过中：只数根数，数满就重新判
        if self.skip_left > 0:
            if self.skip_left > 1:
                self.skip_left -= 1
                return self.done
            if passive:
                return self.done        # 恢复在线后再重新规划（skip_left 保持 1）
            # 最后一根跳完：让 AI 重新判区间。plan 抛异常时 skip_left 保持 1，
            # 分析失败后重喂同一根会重做这次规划，不会把局卡死在“跳过中”。
            warmup = df.iloc[j + 1 - C.WARMUP_BARS:j + 1].reset_index(drop=True)
            new_plan = self.decider.plan(warmup)
            self.skip_left = 0
            self.plan = new_plan
            self._after_plan(df, j)
            return self.done
        if not self.active:
            return self.done
        # 盘中手动挂单的首根仅用挂单后观测到的行情撮合，AI 仍看完整收盘线。
        closed_bar = df.iloc[j]
        bar = closed_bar if execution_bar is None else execution_bar
        rec_bar = closed_bar if already_filled else bar
        bar_time = int(bar["time"])
        # 同一根重试（例如上一次 AI 调用失败后 worker 重喂这根）不能重复记进 _bars
        if not (self._bars and int(self._bars[-1]['time']) == bar_time):
            self._bars.append({k: rec_bar[k] for k in ('time', 'open', 'high', 'low', 'close')})
        if self.ep is None:         # 激活后的第一根：建局，画区间
            self._make_ep(j, bar_time, float(closed_bar["atr"]))
            self.ep.steps.append(self._zone_event(bar_time))
        if not passive or self.state.position or self.state.pending:
            self._process(df, j, bar, bar_time, passive=passive, already_filled=already_filled)
        if not self.done:
            self.step += 1
            if self.step >= C.MAX_BARS:
                if self.state.position is not None:
                    exit_px = float(closed_bar["close"])
                    self._finish("超时平仓", exit_px=exit_px)
                else:
                    self._finish("未成交超时")
        return self.done

    def _process(self, df, j, bar, bar_time, *, passive=False, already_filled: bool = False):
        st = self.state
        plan = self.plan
        if not self.engaged:
            if _touches_zone(bar, self.upper_band, self.lower_band):
                self.engaged = True
            else:
                # 还没碰到区间、价格已走远且无单无仓 -> 换区间
                mid = (plan.upper + plan.lower) / 2
                half_span = abs(plan.upper - plan.lower) / 2
                if abs(bar["close"] - mid) > (half_span + C.REZONE_LEAVE_ATR * self.atr) \
                        and st.pending is None and st.position is None:
                    if self.rezone_count >= C.MAX_REZONE:
                        self._finish("多次换区间未触发")
                        return
                    self._do_rezone(df, j, bar_time)
                return

        # 已碰过区间：若无单无仓且价格又走远，也让 AI 换区间
        if self.engaged and st.pending is None and st.position is None:
            mid = (plan.upper + plan.lower) / 2
            half_span = abs(plan.upper - plan.lower) / 2
            if abs(bar["close"] - mid) > (half_span + C.REZONE_LEAVE_ATR * self.atr):
                if self.rezone_count >= C.MAX_REZONE:
                    self._finish("多次换区间未成交")
                    return
                self._do_rezone(df, j, bar_time)
                self.engaged = False  # 换了新区间，重新等它被碰到
                return

        fill_step = None
        if already_filled and self.ep is not None:
            closed_bar = df.iloc[j]
            for step in reversed(self.ep.steps):
                dec = step.get("decision") or {}
                ex = step.get("extra") or {}
                if dec.get("action") == "filled" and ex.get("intrabar") and step.get("t") == bar_time:
                    step["bar_index"] = int(j)
                    step["bar"] = [float(closed_bar["open"]), float(closed_bar["high"]),
                                   float(closed_bar["low"]), float(closed_bar["close"])]
                    fill_step = step
                    break

        # 先判已有持仓是否出场（持仓本根之前已存在，本根极值可判；含反向平仓挂单）
        if st.position is not None:
            exit_order = st.pending if (st.pending is not None and st.pending.side != st.position.side) else None
            done, exit_px, outcome = _exit_hit(
                st.position, bar, bar_time, use_ticks=self.use_ticks, exit_order=exit_order
            )
            if done:
                st.pending = None
                self._finish_auto_exit(j, df.iloc[j] if already_filled else bar, exit_px, outcome)
                return
            if already_filled:
                if fill_step is not None and st.position.half_closed:
                    fill_step["position"] = asdict(st.position)
                return

        # 再判挂单是否成交；只用成交后可确认的走势推进当根出场。
        if st.position is None and st.pending is not None and _fill_pending(st.pending, bar):
            o = st.pending
            st.risk = abs(o.entry - o.sl)
            st.position = Position(o.side, o.entry, o.sl, o.tp1, o.tp2, initial_risk=st.risk)
            st.pending = None
            fill = _snap(j, bar, st, BarDecision("filled"), extra={"filled_at": o.entry})
            self.ep.steps.append(fill)
            done, exit_px, outcome = _entry_bar_exit(st.position, o, bar, bar_time,
                                                     use_ticks=self.use_ticks)
            if done:
                self._finish_auto_exit(j, bar, exit_px, outcome)
            elif st.position.half_closed:
                # 本根没有单独的出场步，成交步保留收盘时剩半仓的状态。
                fill["position"] = asdict(st.position)
            return

        # 空仓开仓挂单超过 PENDING_CANCEL_BARS 根已收盘 K 线还没触发 -> 自动撤单。
        # 本根的成交判定已在上方做完：挂单已有完整的 N 根机会，第 N 根仍未触发才撤。
        if st.position is None and st.pending is not None:
            limit_bars = int(getattr(C, "PENDING_CANCEL_BARS", 8) or 0)
            if limit_bars > 0 and self._pending_age_bars(j) >= limit_bars:
                self._expire_pending(j, bar_time, limit_bars)
        # 均线走平 + 拒绝/破结构K线：先减仓一部分保住利润（再看行情决定继续持有或全平）。
        if st.position is not None and self._weak_signal_trim(df, j):
            return
        # 已平半仓/已减仓后收盘跌回均线另一侧：全平剩余。
        if st.position is not None and self._ema_lose_exit(df, j):
            return
        # 小周期时间管理：持仓到期仍没有走出最低浮盈 -> 按收盘价离场，换下一次小周期机会。
        if st.position is not None and self._small_tf_time_exit(df, j):
            return
        if passive:
            # 停机时只执行已有指令，不用事后行情伪造当时的 AI 决策。
            self.ep.steps.append(_snap(j, bar, st, BarDecision('hold', reason='离线补算，仅执行原订单'),
                                       extra={'offline': True}))
            return
        # 逐根决策（基于到当前根为止的上下文）
        ctx = df.iloc[max(0, j - C.CONTEXT_BARS + 1):j + 1].reset_index(drop=True)
        dec = self.decider.decide(ctx, st)
        self.commit_decision(df, j, dec)

    def commit_decision(self, df, j, dec, *, manual=False):
        """手动和自动共用同一个动作入口。手动决策不重复撮合、计时或推进跳过期。"""
        if not self.active or self.done or self.skip_left:
            return False
        bar = df.iloc[j]
        if self.ep is None:
            self._make_ep(j, int(bar['time']), float(bar['atr']))
            self.ep.steps.append(self._zone_event(int(bar['time'])))
        if not manual and any(s.get('bar_index') == j and 'decision' in s
                              for s in reversed(self.ep.steps)):
            return False                    # 同一根的正常流程只决策一次；手动“立即分析”可以再决策
        st = self.state
        before = deepcopy(st)
        trace = getattr(self.decider, "last_trace", None)
        zone = {"upper": self.plan.upper, "lower": self.plan.lower,
                "upper_band": list(self.upper_band), "lower_band": list(self.lower_band)}
        if dec.action == "close":
            # 主动平仓：按当前收盘价了结，结束本局（实盘由桥接在收尾时按市价平掉真实持仓）。
            if not getattr(C, "AI_CLOSE_ENABLED", True):
                dec.reason = '当前规则已禁用主动平仓 close。' + (dec.reason or '')
                self.ep.steps.append(_snap(j, bar, st, dec, extra={
                    "zone": zone, "trace": trace, "manual": manual, "applied": False}))
                return True
            if st.position is None:
                dec.reason = '未持仓，不能主动平仓。' + (dec.reason or '')
                self.ep.steps.append(_snap(j, bar, st, dec, extra={
                    "zone": zone, "trace": trace, "manual": manual, "applied": False}))
                return True
            close_block = self._close_blocked(st, df, j, bar)
            if close_block:
                dec.reason = f"主动平仓拦截：{close_block}。" + (dec.reason or '')
                self.ep.steps.append(_snap(j, bar, st, dec, extra={
                    "zone": zone, "trace": trace, "manual": manual, "applied": False}))
                return True
            st.pending = None
            self.ep.steps.append(_snap(j, bar, st, dec, extra={
                "zone": zone, "trace": trace, "manual": manual, "applied": True}))
            self.engaged = True
            self._finish_auto_exit(j, bar, float(bar['close']), "主动平仓")
            return True
        guard = self._pending_guard(dec, st, j)
        if guard:
            dec.reason = f"挂单频率限制：{guard}。" + (dec.reason or '')
        else:
            blocked = self._entry_blocked(dec, st, df, j)
            if blocked:
                dec.reason = f"入场过滤拦截：{blocked}。" + (dec.reason or '')
            else:
                _apply_decision(dec, st, ref_price=float(bar['close']))
        # 每根用 AI 重判的支撑/阻力更新区间带（只更新显示参考，不动已有挂单/持仓）。
        self._update_zone(dec, bar)
        reverse_exit = (
            before.position is not None
            and dec.action in ("place_stop", "place_limit")
            and st.pending is not None
            and st.pending.side != before.position.side
            and before != st
        )
        step_extra = {"zone": zone, "trace": trace, "manual": manual,
                      "applied": before != st, "reverse_exit": reverse_exit,
                      "cards_used": (lambda v: list(v) if isinstance(v, (list, tuple)) else [])(
                          getattr(self.decider, "last_cards_used", None))}
        if dec.action == "cancel" and before.pending is not None:
            # 记录被撤挂单的方向，供后续挂单冷却判断（同方向撤单后 N 根内不得再挂）。
            step_extra["cancelled_order"] = asdict(before.pending)
        self.ep.steps.append(_snap(j, bar, st, dec, extra=step_extra))
        if before != st:
            self.engaged = True
            self._reviews.append((len(self._bars), self.ep.steps[-1], before, deepcopy(st)))
        return True

    def _pending_age_bars(self, j) -> int:
        """当前挂单从最近一次下/改单的 K 线算起，已经过了多少根已收盘 K 线。"""
        if self.ep is None:
            return 0
        for s in reversed(self.ep.steps):
            if "event" in s:
                continue
            dec = s.get("decision") or {}
            if dec.get("action") in ("place_stop", "place_limit") and s.get("pending"):
                try:
                    return max(0, int(j) - int(s.get("bar_index", j)))
                except (TypeError, ValueError):
                    return 0
        return 0

    def _expire_pending(self, j, bar_time, limit_bars: int) -> bool:
        """挂单超时未触发：清掉挂单并记一条 expire 事件（桥接下一轮同步会撤销券商挂单）。"""
        st = self.state
        if st.pending is None:
            return False
        expired = st.pending
        st.pending = None
        if self.ep is not None:
            self.ep.steps.append({
                "event": "expire", "bar_index": int(j), "t": int(bar_time), "n": int(limit_bars),
                "side": expired.side, "entry": float(expired.entry),
                "reason": f"挂单超过 {int(limit_bars)} 根 K 线未触发，已自动撤单",
            })
        return True

    def _fill_age_bars(self, j) -> int | None:
        """距成交已经经过多少根已收盘 K 线（成交当根为 0）。"""
        if self.ep is None:
            return None
        for s in reversed(self.ep.steps):
            dec = s.get("decision") or {}
            if dec.get("action") == "filled":
                try:
                    return max(0, int(j) - int(s.get("bar_index", j)))
                except (TypeError, ValueError):
                    return None
        return None

    def _small_tf_time_exit(self, df, j) -> bool:
        """成交后第 N 根收盘仍没走出来（浮盈 < MIN_R）→ 小周期时间止损离场。

        大周期只负责方向，小周期只做小周期这一段；不达标就结束，不等它拖成亏损。
        已经达到 MIN_R 的单子不在此离场，继续交给移动止损/止盈。
        """
        if not getattr(C, "SMALL_TF_EXIT_ENABLED", True):
            return False
        st = self.state
        p = st.position
        if p is None or self.ep is None:
            return False
        bars = int(getattr(C, "SMALL_TF_EXIT_BARS", 10) or 0)
        hard = int(getattr(C, "SMALL_TF_HARD_EXIT_BARS", 0) or 0)
        if bars <= 0 and hard <= 0:
            return False
        age = self._fill_age_bars(j)
        if age is None:
            return False
        try:
            row = df.iloc[j]
            close = float(row["close"])
        except Exception:
            row, close = None, float(p.entry)
        risk = float(getattr(p, "initial_risk", 0) or st.risk or 0)
        direction = 1 if p.side == "buy" else -1
        profit_r = direction * (close - p.entry) / risk if risk > 0 else 0.0
        min_r = float(getattr(C, "SMALL_TF_EXIT_MIN_R", 0.25) or 0.0)
        # 到达/越过第 N 根时检查一次；用 age>=bars + 已检查标记，而不是 age==bars：
        # 重启恢复、补抓行情或 already_filled 提前返回都可能让 age 跳过 N，原来是漏检后就永不触发。
        stale_due = False
        if bars > 0 and age >= bars and not bool(getattr(p, "time_exit_checked", False)):
            if profit_r < min_r - 1e-9:
                stale_due = True
            else:
                p.time_exit_checked = True      # 达标不触发，之后也不再复查
        hard_due = hard > 0 and age >= hard
        if not (stale_due or hard_due):
            return False
        outcome = "小周期时间止损" if stale_due else "小周期持仓上限"
        st.pending = None
        bar = row if row is not None else {
            "time": int(self._bars[-1]["time"]) if self._bars else 0,
            "open": close, "high": close, "low": close, "close": close,
        }
        self._finish_auto_exit(j, bar, close, outcome)
        return True

    def _weak_signal_trim(self, df, j) -> bool:
        """均线走平 + 明显拒绝K线/破结构K线 → 先按收盘价减仓一部分保住利润（每局最多一次）。

        触发三条同时满足（不管有没有到 TP1）：
        - EMA20 顺势斜率走平/转弱（<= EMA_FLAT_EXIT_SLOPE_ATR，看 EMA_FLAT_EXIT_LOOKBACK 根）；
        - 明显拒绝K线（长上/下影 + 收盘回到逆势半边）或破结构K线（收盘跌破前 N 根低点/升破前高）；
        - 当前收盘浮盈 >= WEAK_TRIM_MIN_R（只在有浮盈时保护利润）。
        动作：平掉当前剩余仓位的 WEAK_TRIM_FRAC（默认 50%），剩余止损收到入场价保本；
        之后不强制全平，剩余仓位继续由 TP1/TP2/移动止损/AI 决策/跌破均线离场管理。
        """
        if not getattr(C, "EMA_FLAT_EXIT_ENABLED", True) or not getattr(C, "WEAK_TRIM_ENABLED", True):
            return False
        st = self.state
        p = st.position
        if p is None or self.ep is None:
            return False
        if getattr(C, "WEAK_TRIM_ONCE", True) and getattr(p, "trimmed", False):
            return False
        look = int(getattr(C, "EMA_FLAT_EXIT_LOOKBACK", 5) or 5)
        sbars = max(1, int(getattr(C, "WEAK_TRIM_STRUCT_BARS", 3) or 3))
        need = max(look, sbars)
        try:
            if "ema20" not in df.columns or "atr" not in df.columns or j - need < 0 or j >= len(df):
                return False
            row = df.iloc[j]
            o, h, l, c = (float(row["open"]), float(row["high"]),
                          float(row["low"]), float(row["close"]))
            ema_now = float(df["ema20"].iloc[j])
            ema_prev = float(df["ema20"].iloc[j - look])
            atr = float(df["atr"].iloc[j])
        except Exception:
            return False
        if not all(math.isfinite(x) for x in (o, h, l, c, ema_now, ema_prev, atr)) or atr <= 0:
            return False
        risk = float(getattr(p, "initial_risk", 0) or st.risk or 0)
        if risk <= 0:
            return False
        direction = 1 if p.side == "buy" else -1
        profit_r = direction * (c - p.entry) / risk
        if profit_r < float(getattr(C, "WEAK_TRIM_MIN_R", 0.3) or 0.0) - 1e-9:
            return False
        slope_atr = direction * (ema_now - ema_prev) / atr
        flat = slope_atr <= float(getattr(C, "EMA_FLAT_EXIT_SLOPE_ATR", 0.1) or 0.0) + 1e-9
        if not flat:
            return False
        wick_atr = float(getattr(C, "WEAK_TRIM_REJECTION_WICK_ATR", 0.5) or 0.0)
        rng = h - l
        rej = False
        if rng > 1e-12 and wick_atr > 0:
            if direction > 0:
                wick = h - max(o, c)
                rej = wick >= wick_atr * atr - 1e-9 and c <= l + 0.5 * rng + 1e-9
            else:
                wick = min(o, c) - l
                rej = wick >= wick_atr * atr - 1e-9 and c >= l + 0.5 * rng - 1e-9
        sb = False
        try:
            prev = df.iloc[j - sbars:j]
            if direction > 0:
                sb = c < float(prev["low"].min()) - 1e-9
            else:
                sb = c > float(prev["high"].max()) + 1e-9
        except Exception:
            sb = False
        if not (rej or sb):
            return False
        frac_cfg = float(getattr(C, "WEAK_TRIM_FRAC", 0.5) or 0.0)
        remaining = max(0.0, 1.0 - p.closed_fraction)
        close_frac = min(remaining, frac_cfg * remaining)
        if close_frac <= 1e-9:
            return False
        p.realized_R += close_frac * (direction * (c - p.entry) / risk)
        p.closed_frac = min(1.0, p.closed_fraction + close_frac)
        p.trimmed = True
        # 先保住已落袋的利润：剩余仓位止损收到入场价保本（已有更有利的止损则保留）
        if direction > 0:
            p.sl = max(p.sl, p.entry)
        else:
            p.sl = min(p.sl, p.entry)
        label = "均线走平+拒绝K线减仓" if rej else "均线走平+破结构减仓"
        dec = BarDecision("auto_trim", side=p.side,
                          reason=f"{label}：收盘浮盈 {profit_r:.2f}R，按收盘价减仓 "
                                 f"{close_frac * 100:.0f}% 保住利润，剩余止损收到入场价保本。")
        extra = {"applied": True, "outcome": label, "trim_frac": round(close_frac, 4),
                 "exit": c, "realized_R": round(p.realized_R, 4)}
        self.ep.steps.append(_snap(j, df.iloc[j], st, dec, extra=extra))
        return True

    def _ema_lose_exit(self, df, j) -> bool:
        """跌破均线离场：已 TP1 平半仓或已减过仓（有利润保护）后，收盘跌回 EMA20 另一侧 → 全平剩余。"""
        if not getattr(C, "EMA_FLAT_EXIT_ENABLED", True):
            return False
        if not getattr(C, "EMA_FLAT_EXIT_LOSE_EMA", True):
            return False
        st = self.state
        p = st.position
        if p is None or self.ep is None:
            return False
        if not (p.half_closed or getattr(p, "trimmed", False)):
            return False
        try:
            if "ema20" not in df.columns or j < 0 or j >= len(df):
                return False
            ema_now = float(df["ema20"].iloc[j])
            close = float(df["close"].iloc[j])
        except Exception:
            return False
        if not (math.isfinite(ema_now) and math.isfinite(close)):
            return False
        direction = 1 if p.side == "buy" else -1
        if direction * (close - ema_now) >= 0:
            return False
        st.pending = None
        self._finish_auto_exit(j, df.iloc[j], close, "跌破均线离场")
        return True

    def _close_blocked(self, st, df, j, bar) -> str:
        """主动平仓 close 的防守限制；返回拒绝原因（空串=通过）。"""
        p = st.position
        if p is None:
            return ""
        risk = float(getattr(p, "initial_risk", 0) or st.risk or 0)
        if risk > 0:
            direction = 1 if p.side == "buy" else -1
            profit_r = direction * (float(bar["close"]) - p.entry) / risk
            max_abs = float(getattr(C, "AI_CLOSE_MAX_ABS_R", 0.3) or 0)
            if max_abs > 0 and abs(profit_r) > max_abs + 1e-9:
                if profit_r < 0:
                    return (f"当前浮亏 {profit_r:.2f}R 已超过 {max_abs:g}R，"
                            f"交给止损/移动止损，不用 close")
                return (f"当前浮盈 {profit_r:.2f}R 已超过 {max_abs:g}R，"
                        f"交给移动止损/止盈，不用 close")
        if getattr(C, "AI_CLOSE_REQUIRE_REVERSAL", True) and 1 <= j < len(df):
            rows = [df.iloc[j - 1], df.iloc[j]]
            if p.side == "buy":
                rev = all(float(r["close"]) < float(r["open"]) for r in rows)
            else:
                rev = all(float(r["close"]) > float(r["open"]) for r in rows)
            if not rev:
                side_name = "收阴" if p.side == "buy" else "收阳"
                return f"最近 2 根不是连续反向 K 线（需连续{side_name}），不满足 close 防守条件"
        return ""

    def _pending_guard(self, dec, state, j) -> str:
        """开仓挂单频率限制：限制单局挂单次数 + 撤单/超时后的同方向冷却，防止反复挂撤。"""
        if dec.action not in ("place_stop", "place_limit") or state.position is not None:
            return ""
        if self.ep is None:
            return ""
        max_places = int(getattr(C, "PENDING_MAX_PLACEMENTS", 3) or 0)
        cooldown = int(getattr(C, "PENDING_CANCEL_COOLDOWN_BARS", 4) or 0)
        if max_places <= 0 and cooldown <= 0:
            return ""
        places = 0
        last_cancel_bar = None
        last_cancel_side = ""
        for s in self.ep.steps:
            if "event" in s:
                if s.get("event") == "expire":
                    last_cancel_bar = s.get("bar_index")
                    last_cancel_side = str(s.get("side") or "")
                continue
            if s.get("position") is not None:
                continue                    # 持仓后的反向平仓单不算空仓开仓挂单
            d = s.get("decision") or {}
            ex = s.get("extra") or {}
            act = str(d.get("action") or "")
            if act in ("place_stop", "place_limit") and ex.get("applied"):
                places += 1
            elif act == "cancel" and ex.get("applied"):
                last_cancel_bar = s.get("bar_index")
                co = ex.get("cancelled_order") or {}
                last_cancel_side = str(co.get("side") or "")
        if max_places > 0 and places >= max_places:
            return f"本局已提交 {places} 次开仓挂单（上限 {max_places}），不再反复挂撤"
        if cooldown > 0 and last_cancel_bar is not None:
            try:
                diff = int(j) - int(last_cancel_bar)
            except (TypeError, ValueError):
                diff = cooldown
            side = str(dec.side or "").strip().lower()
            same_side = (not last_cancel_side) or (not side) or (side == last_cancel_side)
            if 0 <= diff < cooldown and same_side:
                return (f"上次撤单/超时后还需等待 {cooldown - diff} 根 K 线再挂同方向单"
                        f"（冷却 {cooldown} 根，不要反复试探）")
        return ""

    def _entry_blocked(self, dec, state, df, j) -> str:
        """空仓开新单前的硬性入场过滤；返回拒绝原因（空串=通过）。"""
        if dec.action not in ("place_stop", "place_limit") or state.position is not None:
            return ""
        if not getattr(C, "ENTRY_FILTER_ENABLED", True):
            return ""
        side = str(dec.side or "").strip().lower()
        if side not in ("buy", "sell"):
            return ""                       # 方向非法交给 _apply_decision 按原规则拒绝
        try:
            setup = market_setup.evaluate(df.iloc[max(0, j - C.CONTEXT_BARS + 1):j + 1])
            close = float(df["close"].iloc[j])
        except Exception:
            setup, close = {}, None
        htf_setup = None
        htf_label = str(getattr(C, "HIGH_TF_LABEL", "") or "")
        try:
            htf_df = P.h1_frame(int(df["time"].iloc[j]) + C.BASE_TF_SEC)
            if htf_df is not None and len(htf_df):
                htf_setup = market_setup.evaluate(htf_df)
        except Exception:
            htf_setup = None
        # 品种止损/ATR 校验用“按盈亏比规则修正后的最终止损”，避免 AI 原始止损
        # 太窄/太宽但会被 rules.enforce 改掉，导致校验口径与实际挂单不一致。
        final_sl = None
        try:
            fsl, _, _ = rules.enforce(side, float(dec.entry), float(dec.sl),
                                      float(dec.tp1), float(dec.tp2))
            final_sl = fsl
        except Exception:
            final_sl = None
        symbol = str(getattr(self.decider, "symbol", "") or "")
        ok, why = entry_filter.check(setup, side, action=dec.action,
                                     entry=float(dec.entry or 0) or None, close=close,
                                     htf_setup=htf_setup, htf_label=htf_label,
                                     cycle=getattr(dec, "cycle", ""),
                                     sl=final_sl, symbol=symbol)
        return "" if ok else why

    def _update_zone(self, dec: "BarDecision", bar):
        """AI 每根给的 upper/lower 重判支撑阻力：更新 plan 和区间带（显示用）。
        两个价都要有效(>0)、上>下、且宽度 >= MIN_TP1_ATR*ATR 才更新；
        否则保持上一根（和开局 plan 的区间宽度下限一致，避免突然变得太窄）。
        不碰 st.pending/st.position。"""
        # 周期判断和理由每根都可能变：跟着最新一次分析走，页面上的趋势标签才是"实时"的
        if getattr(dec, "cycle", ""):
            self.plan.cycle = dec.cycle
        if getattr(dec, "reason", ""):
            self.plan.reason = dec.reason
        up, lo = dec.upper, dec.lower
        if up and lo:
            if up < lo:
                up, lo = lo, up
            if up == lo:
                return
            atr = self.atr or float(bar["atr"])
            min_width = C.MIN_TP1_ATR * atr
            if atr > 0 and (up - lo) < min_width:
                return                      # 太窄，不足 2 个 ATR -> 保持上一根
            half = C.ATR_MULT * atr
            self.plan.upper, self.plan.lower = up, lo
            self.upper_band = (up - half, up + half)
            self.lower_band = (lo - half, lo + half)

    def finish_data_end(self):
        """数据用完还没结束（回测尾部边界）。"""
        if self.done:
            return
        if self.ep is None:
            return
        if self.state.position is not None and self._bars:
            self._finish("数据结束平仓", exit_px=float(self._bars[-1]['close']))
        else:
            self._finish("未成交超时")


def run_episode(df: pd.DataFrame, decider: Decider, episode_id: str,
                rng: random.Random, train_only=True, start_index: int | None = None,
                *, costs: ExecutionCosts | None = None) -> Episode:
    """回测一局：用 EpisodeRunner 逐根喂历史 K 线（与实盘同一套逻辑）。"""
    i0 = start_index if start_index is not None else pick_start(df, rng, train_only)
    r = EpisodeRunner(decider, episode_id, costs=costs)
    r.begin(df, i0 - 1)
    j = i0
    while not r.done and j < len(df):
        r.feed(df, j)
        j += 1
    r.finish_data_end()
    if r.ep is None:                 # 极端边界：一直在跳过直到数据尽头
        row = df.iloc[min(i0, len(df) - 1)]
        r._make_ep(i0, int(row["time"]), float(row["atr"]))
        r._finish("多次跳过无机会")
    return r.ep


def _rezone(df, decider, j, prev_atr):
    """价格走远时让 AI 重新给上下价。用到当前根为止的最近 K 线当 warmup。"""
    recent = df.iloc[max(0, j - C.WARMUP_BARS):j].reset_index(drop=True)
    new_plan = decider.plan(recent)
    new_atr = float(df["atr"].iloc[j]) if not np.isnan(df["atr"].iloc[j]) else prev_atr
    half = C.ATR_MULT * new_atr
    upper_band = (new_plan.upper - half, new_plan.upper + half)
    lower_band = (new_plan.lower - half, new_plan.lower + half)
    return new_plan, upper_band, lower_band, new_atr


def _apply_decision(dec: BarDecision, state: EpisodeState, ref_price: float | None = None):
    from . import rules
    a = dec.action
    if a in ("place_stop", "place_limit") and state.position is None:
        try:
            sl, tp1, tp2 = rules.enforce(dec.side, dec.entry, dec.sl, dec.tp1, dec.tp2)
        except rules.RuleError:
            return  # 非法下单 -> 当作不动
        dec.sl, dec.tp1, dec.tp2 = sl, tp1, tp2  # 回写，便于落盘记录修正后的值
        kind = "stop" if a == "place_stop" else "limit"
        state.pending = Order(kind, dec.side, dec.entry, sl, tp1, tp2)
    elif a in ("place_stop", "place_limit") and state.position is not None:
        p = state.position
        if dec.side not in ("buy", "sell") or dec.side == p.side:
            return  # 持仓同向不加仓 -> 当作不动
        if not math.isfinite(dec.entry) or dec.entry <= 0:
            return
        kind = "stop" if a == "place_stop" else "limit"
        # 持仓期间收到反向单：转为平仓触发单，触发后直接平仓结束本局，不反手开新仓。
        state.pending = Order(kind, dec.side, dec.entry, 0.0, 0.0, 0.0)
        dec.sl = dec.tp1 = dec.tp2 = 0.0
        tag = f"反向{'突破' if kind == 'stop' else '限价'}单转为平仓触发 @ {P.fmt_price(dec.entry)}（仅平仓，不反手开仓）。"
        dec.reason = tag + dec.reason
    elif a == "cancel":
        state.pending = None
    elif a == "modify":
        # 不再调用开仓的盈亏比修正，否则调整止损/止盈会连带改动风险分母。
        p = state.position
        requested = {'sl': dec.sl, 'tp1': dec.tp1, 'tp2': dec.tp2}
        notes = []
        # 快照和经验卡只记录实际变更；模型原始请求另存在 trace 中。
        dec.entry = dec.sl = dec.tp1 = dec.tp2 = 0.0
        if p is None:
            dec.reason = '未持仓，不能修改止损止盈。' + dec.reason
            return
        dec.side = p.side
        direction = 1 if p.side == 'buy' else -1
        # 止损：只能向盈利方向移动（收紧风险，多单上移/空单下移），不能放宽、
        # 不能越过现价（否则下一根必然立刻触发）。ref_price 是当前收盘价。
        if requested['sl']:
            try:
                sl_new = float(requested['sl'])
            except (TypeError, ValueError):
                sl_new = float('nan')
            if not math.isfinite(sl_new) or sl_new <= 0:
                notes.append('止损价无效')
            elif abs(sl_new - p.sl) <= 1e-9:
                pass                                    # 没变化
            elif direction * (sl_new - p.sl) < 0:
                notes.append('止损只能向盈利方向移动（不能放宽）')
            elif ref_price is not None and ref_price > 0 and direction * (float(ref_price) - sl_new) <= 0:
                notes.append('止损不能越过现价')
            else:
                # 盈利后慢慢上移止损的节奏校验（只有拿到当前收盘价才算浮盈）：
                # 1) 浮盈达到门槛才允许移动；2) 新止损至少给现价留缓冲；
                # 3) 每次至少上移一个最小步长，避免每根 K 线挪一点点被正常回调扫掉。
                trail_err = None
                clamp_note = None
                if ref_price is not None and ref_price > 0:
                    risk = float(getattr(p, 'initial_risk', 0) or state.risk or 0)
                    if risk > 0:
                        profit_r = direction * (float(ref_price) - p.entry) / risk
                        start_r = float(getattr(C, 'TRAIL_START_PROFIT_R', 0.5) or 0)
                        buffer_r = float(getattr(C, 'TRAIL_BUFFER_R', 0.5) or 0)
                        step_r = float(getattr(C, 'TRAIL_MIN_STEP_R', 0.25) or 0)
                        locked_new = direction * (sl_new - p.entry) / risk
                        locked_old = direction * (p.sl - p.entry) / risk
                        max_lock = profit_r - buffer_r
                        if profit_r < start_r - 1e-9:
                            trail_err = (f'浮盈 {profit_r:.2f}R 不足 {start_r:g}R，'
                                         f'暂不移动止损')
                        else:
                            # 报得比“现价留 buffer”上限还紧时不再整单作废：AI 常只多报
                            # 0.01~0.02R，整单拒绝会让止损卡在原地、利润一路回吐；
                            # 改为夹到当前允许的最高锁利位，夹紧后仍不满足最小步长才拒绝。
                            if locked_new > max_lock + 1e-9:
                                clamped_lock = max(0.0, max_lock)
                                clamped_sl = p.entry + direction * clamped_lock * risk
                                clamp_note = (f'新止损锁利 {locked_new:.2f}R 超过上限 '
                                              f'{clamped_lock:.2f}R（需给现价留 {buffer_r:g}R 回撤缓冲），'
                                              f'已夹到上限')
                                sl_new = clamped_sl
                                locked_new = clamped_lock
                            # 被夹紧后的止损不再要求 0.25R 大步长：只要比现有止损多锁
                            # 至少 TRAIL_CLAMP_MIN_STEP_R（默认 0.05R）就生效，避免 AI 只
                            # 多报一点点就被整单拒绝、止损失去上移机会（m40_0007/m26_0014）。
                            min_step = step_r
                            if clamp_note:
                                clamp_step_r = float(getattr(C, 'TRAIL_CLAMP_MIN_STEP_R', 0.05) or 0.0)
                                min_step = min(step_r, clamp_step_r)
                            if locked_new - locked_old < min_step - 1e-9:
                                step_text = (f'每次移动至少 {step_r:g}R'
                                             if not clamp_note or min_step >= step_r - 1e-9
                                             else f'每次移动至少 {step_r:g}R（夹到上限后至少 {min_step:g}R 即可）')
                                trail_err = (f'{step_text}'
                                             f'（本次仅 {locked_new - locked_old:.2f}R）'
                                             + (f'；{clamp_note}' if clamp_note else ''))
                if trail_err:
                    notes.append(trail_err)
                else:
                    old_sl = p.sl
                    p.sl = sl_new
                    dec.sl = sl_new
                    notes.append((clamp_note + '；' if clamp_note else '') + f'止损 {old_sl} → {sl_new}')
        # 止盈：先处理远端，允许一次将两个目标一起外移，但不自动移动未指定的目标。
        for field in ('tp2', 'tp1'):
            price = requested[field]
            old = getattr(p, field)
            if not price or price == old:
                continue
            label = field.upper()
            if field == 'tp1' and p.half_closed:
                notes.append('TP1 已触发')
            elif not math.isfinite(price) or price <= 0 or direction * (price - old) <= 0:
                notes.append(f'{label} 只能向盈利方向延伸')
            elif field == 'tp1' and direction * (price - p.tp2) > 0:
                notes.append('TP1 不可越过 TP2')
            else:
                setattr(p, field, price)
                setattr(dec, field, price)
                notes.append(f'{label} {old} → {price}')
        dec.reason = ('；'.join(notes) or '未提供有效的止损或止盈调整') + '。' + dec.reason
    # close 在 commit_decision 里按当前收盘价直接了结（结束本局）；hold 不动


def _final_R(pos: Position, exit_px: float, risk: float, outcome: str) -> float:
    """总 R。按已平仓位比例口径：
    - 未平过任何仓位：全仓按 exit_px 算；
    - 已平过一部分（TP1 半仓 / 均线走平减仓）：realized_R（各次已平部分按当时价格累计）
      + 剩余比例 × 剩余仓位的 R。"""
    if risk <= 0:
        return 0.0

    def leg_R(px):
        if pos.side == "buy":
            return (px - pos.entry) / risk
        return (pos.entry - px) / risk

    closed = pos.closed_fraction
    if closed <= 0:
        return leg_R(exit_px)
    return pos.realized_R + max(0.0, 1.0 - closed) * leg_R(exit_px)


def _snap(j, bar, state, dec: BarDecision, extra=None):
    e = extra or {}
    e.setdefault("cards_used", [])
    return {
        "bar_index": int(j),
        "t": int(bar["time"]),
        "bar": [float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])],
        "pending": asdict(state.pending) if state.pending else None,
        "position": asdict(state.position) if state.position else None,
        "decision": asdict(dec),
        "extra": e,
    }
