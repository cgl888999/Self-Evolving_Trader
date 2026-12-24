"""AI 决策器：做 plan 和逐根 decide。

卡片来源通过 card_provider 注入（可为 None）：
  card_provider(cycle, around_time) -> str  返回拼好的经验卡文本。
"""
from __future__ import annotations
import logging
import inspect
import math
import re
import threading
import time
import pandas as pd
from . import llm, prompt as P, config as C
from . import market_setup
from . import symbol_rules
from .engine import ZonePlan, BarDecision, EpisodeState


_LOG = logging.getLogger(__name__)


def interval_priority(interval: str) -> int:
    """排队的优先键：周期秒数，越小越优先（5m=300 排在 15m=900、30m=1800、1h=3600 前面）。

    认不出的周期排最后（10^9），不要因为缺省值 0 冒到最前面。
    """
    iv = str(interval or "").strip().lower()
    if not iv:
        return 10 ** 9
    sec = C.TF_SECONDS.get(iv)
    if sec:
        return int(sec)
    m = re.fullmatch(r"(\d+)\s*([smhd])", iv)
    if m:
        unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
        return int(m.group(1)) * unit
    return 10 ** 9


class _AIGate:
    """全局 AI 分析队列 + 并发闸门。

    - 同时最多跑 C.MAX_CONCURRENT_AI 个分析，0 表示不限制。
    - 排队按“周期小优先”：整点时 5m/15m/30m/1h 往往一起收盘，先分析 5m，
      再 15m、30m、1h……同一周期内先到先得。
    - 第一个请求会先等一个很短的汇总窗口（AI_QUEUE_BATCH_SEC），把同一时刻收盘的
      各市场攒进同一个队列，再按周期顺序派发名额。
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._running = 0
        self._waiters = []          # [[优先级, 到达序号], ...]；列表对象本身就是票据
        self._seq = 0
        self._collect_until = 0.0   # 汇总窗口截止时刻（time.monotonic）

    def acquire(self, priority: int = 0, cancel=None, on_wait=None, window: float = 0.0) -> bool:
        """拿一个名额；cancel() 为真时放弃并返回 False。on_wait 在因并发上限排队时通知一次。"""
        with self._cond:
            self._seq += 1
            ticket = [int(priority), self._seq]
            self._waiters.append(ticket)
            if window > 0 and not self._collect_until:
                self._collect_until = time.monotonic() + float(window)
            notified = False
            try:
                while True:
                    limit = int(getattr(C, "MAX_CONCURRENT_AI", 0) or 0)
                    if self._collect_until and time.monotonic() >= self._collect_until:
                        self._collect_until = 0.0
                    head = min(self._waiters, key=lambda t: (t[0], t[1]))
                    free = limit <= 0 or self._running < limit
                    if head is ticket and free and not self._collect_until:
                        self._running += 1
                        return True
                    if cancel is not None and cancel():
                        return False
                    if not free and not notified and on_wait is not None:
                        notified = True
                        try:
                            on_wait()
                        except Exception:
                            pass
                    self._cond.wait(timeout=0.02 if self._collect_until else 0.2)
            finally:
                self._waiters = [t for t in self._waiters if t is not ticket]
                if not self._waiters:
                    self._collect_until = 0.0
                # 拿走名额后立刻叫醒下一个等待者（不用等它自己超时轮询）
                self._cond.notify_all()

    def release(self) -> None:
        with self._cond:
            if self._running > 0:
                self._running -= 1
            self._cond.notify_all()

    @property
    def running(self) -> int:
        with self._cond:
            return self._running

    def waiting(self) -> int:
        with self._cond:
            return len(self._waiters)


_AI_GATE = _AIGate()


def ai_running() -> int:
    """当前正在执行的 AI 分析数量（不含排队中的）。"""
    return _AI_GATE.running


def ai_waiting() -> int:
    """当前在队列里等名额的分析数量。"""
    return _AI_GATE.waiting()


class _Slot:
    """with 语法占一个 AI 并发名额，退出时归还。"""

    def __init__(self, decider: "AIDecider"):
        self.decider = decider
        self.held = False

    def __enter__(self):
        d = self.decider
        if not _AI_GATE.acquire(
                interval_priority(getattr(d, "interval", "")),
                cancel=d.cancel_check, on_wait=d._note_wait,
                window=float(getattr(d, "batch_window", 0.0) or 0.0)):
            raise InterruptedError("监控已停止")
        self.held = True
        return self

    def __exit__(self, *exc):
        if self.held:
            self.held = False
            _AI_GATE.release()
        return False


class AIDecider:
    def __init__(self, card_provider=None, around_time: int | None = None,
                 max_tokens_plan=None, max_tokens_decide=None, temperature=0.3):
        self.card_provider = card_provider
        self.around_time = around_time
        self.mtp = max_tokens_plan
        self.mtd = max_tokens_decide
        self.temp = temperature
        self.usage = {"prompt": 0, "completion": 0, "calls": 0,
                      "cache_hit": 0, "cache_miss": 0}
        self.symbol = ""                 # AIDecider 不依赖品种，但交易日按品种/周期开盘偏移
        self.interval = ""
        # 排队优先级按 interval 秒数算（越小越优先）；batch_window 是实盘攒队列窗口，默认 0=不等
        self.batch_window = 0.0
        self.last_cycle = "震荡区间"   # 上一根模型报告的周期，用于选 seed/卡
        self.last_trace = None          # 最近一次调用的回放数据(prompt/卡/原始输出)
        # 经验卡按周期段落冻结：同一周期内多根 K 线复用同一段卡文本，缓存前缀才稳定。
        self._cards_text = ""
        self._cards_cycle = None
        self._cards_age = 0
        self._cards_ids: list[str] = []      # 当前冻结卡片对应的卡 id（供反馈归因）
        # 一局内的对话历史（含完整经验卡 + 历次决策）。每根只追加新数据，
        # 使每次请求都是上一次的超集，前缀缓存能覆盖卡片和全部历史。
        self._convo: list[dict] = []
        self._convo_ready = False
        self._convo_system = ""
        self._convo_cycle = None
        self._convo_cards = ""
        self._convo_bars = 0
        # 会话级轮数：只在整个“会话”结束时（手动全量重置 / 新交易日 / 新一局）滚动，
        # 和上面按上下文段计数的 _convo_bars 分开——自动上下文压缩重置不该动它们。
        self._session_rounds = 0
        self._last_session_rounds = 0
        self._session_seq = 0             # 会话代次：每次滚动 +1，用来识别“请求期间被重置”
        self._last_bar_time = None
        self._last_h1_time = None
        self._session_key = None
        self._last_extra = None
        self._last_pivots = None
        self._last_state = None
        self._setup_snapshot = {}       # 程序算的客观行情快照（趋势六条件+EMA/区间指标）
        self.last_cards_used = []       # 本次决策实际发出去的经验卡 id（用于效果归因/自动进化）
        self.extra_context = None       # 兼容原有文字回调
        self.market_provider = None
        self.market_context = {}
        self.flow_enabled = None        # 可选 callable()->bool，控制 K 线表是否附带 净量/cvd
        self.stream_sink = None         # 兼容旧接口：callable(piece,kind)
        self.stream_open = None         # 实盘：callable(phase)，一根K线决策开始时开一段
        self.stream_factory = None      # 实盘：callable(phase, try_idx)->sink，写入当前段
        self.stream_end = None          # 实盘：callable()，一段结束
        self.cancel_check = None        # 实盘：callable()->bool，排队等 AI 名额时用来响应停止
        self.on_wait = None             # 实盘：callable()，因并发上限需要排队时通知一次
        self._turn_try = 0              # 本段内第几次调用模型（0=首次，>0=重试）

    def _note_wait(self):
        cb = self.on_wait
        if cb is not None:
            cb()

    def _chat(self, system, user, max_tokens, phase="decide", *, diagnostics=None,
              stable_user: str = "", history: list[dict] | None = None):
        options = {"candidate_parser": _parse_plan_json} if phase == "plan" else {}
        if self.stream_factory is not None:
            # 同一根 K 线内的多次调用（空输出重试 / TP1 重挑 / 区间重画）并进一段，
            # 由 _begin_turn/_end_turn 控制段边界；这里只在重试时插一个分隔标记。
            sink = self.stream_factory(phase, self._turn_try)
            self._turn_try += 1
            return llm.chat_stream(system, user, max_tokens=max_tokens,
                                   temperature=self.temp, on_piece=sink,
                                   diagnostics=diagnostics, stable_user=stable_user,
                                   history=history, **options)
        if self.stream_sink is not None:
            return llm.chat_stream(system, user, max_tokens=max_tokens,
                                   temperature=self.temp, on_piece=self.stream_sink,
                                   diagnostics=diagnostics, stable_user=stable_user,
                                   history=history, **options)
        return llm.chat(system, user, max_tokens=max_tokens, temperature=self.temp,
                        diagnostics=diagnostics, stable_user=stable_user,
                        history=history, **options)

    def _begin_turn(self, phase: str, system: str, user: str, cards_text: str = "",
                    stable_user: str = "", history_len: int = 0, delta: bool = False):
        """一根 K 线的决策开始：开一段流（之后的重试都并进这一段）。"""
        self.last_trace = {"phase": phase, "system": system, "user": user,
                           "stable_user": stable_user, "cards_text": cards_text,
                           "history_len": history_len, "delta": delta,
                           "raw_output": "", "attempts": [], "market_context": self.market_context}
        self._turn_try = 0
        if self.stream_open is not None:
            self.stream_open(phase)

    def _end_turn(self):
        if self.stream_end is not None:
            self.stream_end()

    def _acc(self, usage):
        # 老检查点恢复的 usage 可能没有 cache_hit/cache_miss 键，不能直接累加。
        for key in ("prompt", "completion", "calls", "cache_hit", "cache_miss"):
            self.usage.setdefault(key, 0)
        self.usage["prompt"] += usage.get("prompt_tokens", 0)
        self.usage["completion"] += usage.get("completion_tokens", 0)
        hit, miss = llm.cache_tokens(usage)
        self.usage["cache_hit"] += hit
        self.usage["cache_miss"] += miss
        self.usage["calls"] += 1

    def _observe(self, frame):
        from .data import replay_market
        self.market_context = {}
        try:
            if self.market_provider:
                self.market_context = self.market_provider(frame) or {}
            elif (market := replay_market()):
                from microstructure.context import at_close
                # 当前主周期是线程内配置，不能写死 15m/900 秒。
                cutoff = (int(frame['time'].iloc[-1]) + C.BASE_TF_SEC) * 1000
                self.market_context = at_close(*market, C.BASE_TF_LABEL, cutoff, C.BASE_TF_SEC)
        except Exception:
            _LOG.exception('市场快照不可用，本次仅使用价格行为')
        try:
            self._setup_snapshot = market_setup.evaluate(frame) or {}
        except Exception:
            self._setup_snapshot = {}

    def _extra(self, phase: str) -> str:
        if self.market_context:
            from microstructure.context import describe
            return describe(self.market_context, phase)
        if self.extra_context is None:
            return ""
        try:
            return self.extra_context(phase) or ""
        except Exception:
            return ""

    def _include_flow(self) -> bool:
        fn = getattr(self, "flow_enabled", None)
        if fn is None:
            return True
        try:
            return bool(fn())
        except Exception:
            return True

    def reset_conversation(self, *, refresh_cards: bool = True) -> None:
        """手动“全量分析”：丢掉当前会话的增量历史，下一根重新发完整上下文。

        整个会话重置：本会话已走的轮数滚到“上次会话轮数”，本会话从 0 重新数。
        卡片默认也重新选（使用当前最新卡池）；后续仍按增量更新。
        """
        self._roll_session()
        self._convo = []
        self._convo_ready = False
        self._convo_system = ""
        self._convo_cycle = None
        self._convo_cards = ""
        self._convo_bars = 0
        self._last_bar_time = None
        self._last_h1_time = None
        self._session_key = None
        self._last_extra = None
        self._last_pivots = None
        self._last_state = None
        if refresh_cards:
            self._cards_text = ""
            self._cards_cycle = None
            self._cards_age = 0
            self._cards_ids = []

    def _roll_session(self) -> None:
        """会话边界：把本会话轮数记为“上次”，本会话清零。

        本会话还没走过轮数（比如连点两次“全量分析”）时保留原来的“上次”值，不要清成 0。
        """
        if self._session_rounds > 0:
            self._last_session_rounds = int(self._session_rounds)
        self._session_rounds = 0
        self._session_seq += 1

    def session_rounds(self) -> int:
        """当前会话已经走过的决策轮数（全量/交易日重置后从 0 开始）。"""
        return int(self._session_rounds)

    def last_session_rounds(self) -> int:
        """上一段会话的轮数（全量/交易日重置前）。"""
        return int(self._last_session_rounds)

    def _cards_for(self, cycle: str) -> str:
        """按周期段落冻结经验卡：同周期内 CARD_REFRESH_BARS 根复用同一段文本。

        卡片是 prompt 里最大的一块；每根重选会让 user 前缀每根都变，缓存完全命中
        不了。冻结后同一段里 system + 卡片都是稳定前缀，只有后面的行情/持仓在变。
        注意：不要按空仓/持仓切换卡片文本（会让前缀失效、强制全量重置）；
        动作类型的使用提示放在每根动态消息里（见 _cards_hint）。
        """
        if self.card_provider is None:
            return ""
        refresh = int(getattr(C, "CARD_REFRESH_BARS", 0) or 0)
        if self._cards_text and self._cards_cycle == cycle and refresh > 0 \
                and self._cards_age < refresh:
            self._cards_age += 1
            return self._cards_text
        kwargs = {}
        if 'market_context' in inspect.signature(self.card_provider).parameters:
            ctx = dict(self.market_context or {})
            if self._setup_snapshot:
                ctx['setup'] = self._setup_snapshot
            if ctx:
                kwargs['market_context'] = ctx
        text = self.card_provider(cycle, self.around_time, **kwargs) or ""
        try:
            from . import cards as _CARDS
            self._cards_ids = _CARDS.last_picked_ids()
        except Exception:
            self._cards_ids = []
        self._cards_text, self._cards_cycle, self._cards_age = text, cycle, 0
        return text

    @staticmethod
    def _cards_hint(state: EpisodeState) -> str:
        """动态经验卡使用提示（放在每根变化的消息里，不改卡片前缀）。"""
        if state.position is not None:
            return ("【经验卡使用提示】当前持仓：优先参考上文 modify 类经验卡的止损移动/止盈延伸；"
                    "入场卡只作结构参考。")
        return ("【经验卡使用提示】当前空仓：优先参考上文 place_stop/place_limit 入场经验卡；"
                "modify/cancel 卡只作持仓管理参考。")

    def plan(self, warmup: pd.DataFrame) -> ZonePlan:
        with _Slot(self):
            return self._plan(warmup)

    def _plan(self, warmup: pd.DataFrame) -> ZonePlan:
        self._observe(warmup)
        atr = float(warmup["atr"].iloc[-1])
        min_width = C.MIN_TP1_ATR * atr          # 区间上下价距离至少这么宽（点数）
        # 程序先算好"至少间隔多少点"，直接写进提示词，AI 不用自己估 ATR。
        inc_flow = self._include_flow()
        plan_kw = {"min_gap": min_width, "atr": atr, "extra": self._extra("plan")}
        if "include_flow" in inspect.signature(P.build_plan_prompt).parameters:
            plan_kw["include_flow"] = inc_flow
        system, user = P.build_plan_prompt(warmup, **plan_kw)       # 辅助数据放在最新K线之前

        self._begin_turn("plan", system, user)
        d, raw = self._ask_json(system, user, self.mtp, "plan")
        extra_user = user
        self.last_trace["raw_output"] = raw
        if d is None:
            # 兜底：用 warmup 高低点，周期默认震荡
            upper = float(warmup["high"].tail(50).max())
            lower = float(warmup["low"].tail(50).min())
            self.last_cycle = "震荡区间"
            self._end_turn()
            return ZonePlan("震荡区间", upper, lower, reason="模型两次未返回有效区间，使用近期高低点")

        def _parse(dd):
            cyc = dd.get("cycle", "震荡区间")
            cyc = cyc if cyc in C.CYCLES else "震荡区间"
            up, lo = float(dd.get("upper")), float(dd.get("lower"))
            if up < lo:
                up, lo = lo, up
            return cyc, up, lo, _clip_skip(dd.get("skip", 0))

        cycle, upper, lower, skip = _parse(d)

        # 区间宽度 < TP1 最小 ATR -> 打回让 AI 重画区间（最多 MAX_TP1_RETRY 次）。
        # AI 主动跳过的不校验宽度（它已选择不做）。
        if skip == 0 and atr > 0:
            for _ in range(C.MAX_TP1_RETRY):
                if (upper - lower) >= min_width:
                    break
                width_pts = upper - lower
                extra_user = (extra_user +
                    f"\n\n【重画区间】你上次给的区间只有 {P.fmt_price(width_pts)} 点宽"
                    f"（阻力 {P.fmt_price(upper)} - 支撑 {P.fmt_price(lower)}），太窄。规则要求支撑与阻力的距离"
                    f"至少 {P.fmt_price(min_width)} 点（={C.MIN_TP1_ATR} 个 ATR，当前 ATR≈{P.fmt_price(atr)}），"
                    f"否则 TP1 放到对侧也到不了最小盈利。请重新给出更宽的支撑阻力；"
                    f"若这段确实没有足够宽的结构，就判为铁丝网、给 skip 跳过。只输出 JSON。")
                d2, raw2 = self._ask_json(system, extra_user, self.mtp, "plan")
                if d2 is None:
                    break
                d, raw = d2, raw2
                cycle, upper, lower, skip = _parse(d2)
                self.last_trace["user"] = extra_user
                self.last_trace["raw_output"] = raw
                if skip > 0:
                    break
            # 重画后仍太窄且 AI 没主动跳 -> 当铁丝网跳过
            if skip == 0 and (upper - lower) < min_width:
                skip = C.SKIP_MIN
                d = dict(d)
                d["reason"] = (f"区间仅 {P.fmt_price(upper - lower)} 点宽，"
                               f"不足 {P.fmt_price(min_width)} 点({C.MIN_TP1_ATR} ATR)，按铁丝网跳过")

        self.last_cycle = cycle
        self._end_turn()
        return ZonePlan(cycle=cycle, upper=upper, lower=lower,
                        reason=str(d.get("reason", "")), skip=skip)

    def decide(self, ctx: pd.DataFrame, state: EpisodeState, *, phase: str = "decide") -> BarDecision:
        with _Slot(self):
            return self._decide(ctx, state, phase=phase)

    def _decide(self, ctx: pd.DataFrame, state: EpisodeState, *, phase: str = "decide") -> BarDecision:
        # 用上一根模型报告的周期选 seed 和卡（第一根用开局 plan 的周期）。
        cycle = self.last_cycle
        self._observe(ctx)
        mode = 'manage' if state.position is not None else 'decide'
        bar_t = int(ctx["time"].iloc[-1])
        delta_mode = bool(getattr(C, "PROMPT_DELTA_MODE", False))
        session_now = C.session_key(bar_t, getattr(self, "symbol", ""),
                                    getattr(self, "interval", "") or C.BASE_TF_LABEL)
        session_changed = (bool(getattr(C, "PROMPT_SESSION_RESET", False))
                           and self._session_key is not None
                           and session_now != self._session_key)
        max_gap = int(getattr(C, "PROMPT_DELTA_MAX_GAP_BARS", 0) or 0)
        gap_bars = (0 if self._last_bar_time is None else
                    max(0, (bar_t - self._last_bar_time) // C.BASE_TF_SEC))
        gap_reset = (self._last_bar_time is not None and max_gap > 0
                     and gap_bars > max_gap)
        if session_changed:
            # 新交易日：重新选最新卡池，并从全新会话开始，不带上一天的对话。
            self._roll_session()
            self._cards_text = ""
            self._cards_cycle = None
            self._cards_age = 0
            self._cards_ids = []
        seq = self._session_seq        # 本次决策归属的会话；请求期间被重置就不算进新会话
        cycle_changed = bool(self._cards_text) and self._cards_cycle != cycle
        cards_text = self._cards_for(cycle)
        self.last_cards_used = list(self._cards_ids) if cards_text else []
        state_text = P.state_to_text(state)
        if cards_text:
            state_text = state_text + "\n" + self._cards_hint(state)
        # 当前 ATR，用来量 TP1 够不够 MIN_TP1_ATR
        atr = 0.0
        try:
            atr = float(ctx["atr"].iloc[-1])
        except Exception:
            atr = 0.0
        min_tp1_pts = C.MIN_TP1_ATR * atr        # 程序先算好 TP1 至少离入场多少点
        # 把"至少多少点"直接写进提示词，AI 不用自己估 ATR。
        inc_flow = self._include_flow()
        extra_text = self._extra(mode)
        pivots_text = P.cvd_pivots_text(ctx, C.CONTEXT_BARS) if inc_flow else ""
        # 客观行情快照（趋势六条件 + EMA 斜率/距离/区间位置），趋势与入场过滤都按它来判断。
        h1_setup = None
        try:
            h1_df = P.h1_frame(int(ctx["time"].iloc[-1]) + C.BASE_TF_SEC)
            if h1_df is not None and len(h1_df):
                h1_setup = market_setup.evaluate(h1_df)
        except Exception:
            h1_setup = None
        snapshot_text = market_setup.describe(self._setup_snapshot, h1_setup,
                                              htf_label=C.HIGH_TF_LABEL)
        sym_note = symbol_rules.describe(getattr(self, "symbol", ""))
        if sym_note:
            snapshot_text = (snapshot_text + "\n" + sym_note) if snapshot_text else sym_note
        dec_kw = {"min_tp1_pts": min_tp1_pts, "atr": atr, "extra": extra_text}
        if "include_flow" in inspect.signature(P.build_decide_prompt).parameters:
            dec_kw["include_flow"] = inc_flow
        flow_prefix = ('在决策JSON中增加 flow_effect 字符串，简述市场证据如何影响本次动作；'
                       '没有影响写 none。\n') if self.market_context else ""
        history = None
        stable = ""
        new_t = int(ctx["time"].iloc[-1])
        new_h1 = None
        delta = False
        if delta_mode:
            try:
                new_h1 = P.h1_last_time(new_t + C.BASE_TF_SEC)
            except Exception:
                new_h1 = None
            # 一局内只发一次完整卡片和起始行情，之后每根只追加新数据。
            system = P.decide_system()
            reset_bars = int(getattr(C, "PROMPT_DELTA_RESET_BARS", 0) or 0)
            window_start = int(ctx["time"].iloc[0])
            max_chars = int(getattr(C, "PROMPT_DELTA_MAX_CHARS", 0) or 0)
            max_tokens = int(getattr(C, "PROMPT_DELTA_MAX_TOKENS", 0) or 0)
            cpt = float(getattr(C, "PROMPT_DELTA_CHARS_PER_TOKEN", 1.66) or 1.66)
            convo_chars = sum(len(m.get("content") or "") for m in self._convo)
            est_tokens = int((len(system) + convo_chars) / max(cpt, 0.1))
            cycle_changed = bool(self._convo_ready and self._convo_cycle != cycle)
            reset = (not self._convo_ready
                     or self._convo_system != system
                     or (self._last_bar_time is not None and new_t < self._last_bar_time)
                     or (not cycle_changed and self._convo_cards != cards_text)
                     or (reset_bars > 0 and self._convo_bars >= reset_bars)
                     or (max_tokens > 0 and est_tokens > max_tokens)
                     or (max_chars > 0 and len(system) + convo_chars > max_chars)
                     or session_changed
                     or gap_reset
                     or (self._last_bar_time is not None and self._last_bar_time < window_start))
            if reset:
                _, user = P.build_decide_prompt(ctx, state_text, cycle, "",
                                                snapshot_text=snapshot_text, **dec_kw)
                self._convo = []
                cards_block = P.cards_text_block(cards_text)
                if cards_block:
                    self._convo.append({"role": "user", "content": cards_block})
                self._convo_system = system
                self._convo_cycle = cycle
                self._convo_cards = cards_text
                self._convo_ready = True
                self._convo_bars = 0
                self._session_key = session_now
                self._last_bar_time = new_t
                self._last_h1_time = new_h1
                self._last_extra = extra_text
                self._last_pivots = pivots_text
                self._last_state = state_text
                history = self._convo
            else:
                user, new_t, new_h1 = P.build_decide_delta(
                    ctx, state_text, min_tp1_pts=min_tp1_pts, atr=atr, extra=extra_text,
                    since_time=self._last_bar_time, h1_since_time=self._last_h1_time,
                    bar_no=self._convo_bars + 1, pivots_text=pivots_text,
                    extra_repeat=bool(extra_text) and extra_text == self._last_extra,
                    pivots_repeat=bool(pivots_text) and pivots_text == self._last_pivots,
                    state_repeat=state_text == self._last_state,
                    extra_cleared=bool(self._last_extra) and not extra_text,
                    pivots_cleared=bool(self._last_pivots) and not pivots_text,
                    include_flow=inc_flow, snapshot_text=snapshot_text)
                self._last_extra = extra_text
                self._last_pivots = pivots_text
                self._last_state = state_text
                if cycle_changed:
                    # 周期判定变了：不重置对话（保住前缀缓存），把新周期的卡片作为本根补充发一次。
                    block = P.cards_text_block(cards_text)
                    if block:
                        user = (block + "\n\n【周期判断已更新为 " + str(cycle)
                                + "，以上为本周期参考案例；之前的对话和行情继续有效。】\n\n" + user)
                    self._convo_cycle = cycle
                    self._convo_cards = cards_text
                history = self._convo
                delta = True
            if flow_prefix:
                user = flow_prefix + user
        else:
            # 兼容旧模式：每根都发完整卡片和完整窗口（只有 system+卡片能命中缓存）。
            # 清掉增量对话，避免中途切回增量模式时把两段历史拼在一起。
            self._convo = []
            self._convo_ready = False
            self._session_key = session_now
            system, user = P.build_decide_prompt(ctx, state_text, cycle, "",
                                                 snapshot_text=snapshot_text, **dec_kw)
            if flow_prefix:
                user = flow_prefix + user
            stable = P.cards_text_block(cards_text)
        self._begin_turn(phase, system, user, cards_text, stable_user=stable,
                         history_len=len(history or []), delta=delta)
        d, raw = self._ask_json(system, user, self.mtd, phase,
                                stable_user=stable, history=history)
        # TP1 最小 ATR 校验（仅空仓开新单时校验；持仓反向单仅作平仓触发，不校验 TP1）
        extra_user = user
        convo_ok = True
        if d is not None and atr > 0 and state.position is None:
            for _ in range(C.MAX_TP1_RETRY):
                a = d.get("action")
                if a not in ("place_stop", "place_limit"):
                    break
                entry, tp1 = _f(d.get("entry")), _f(d.get("tp1"))
                if not entry or not tp1:
                    break
                tp1_pts = abs(tp1 - entry)
                if tp1_pts >= min_tp1_pts:
                    break
                extra_user = (extra_user +
                    f"\n\n【重挑 TP1】你上次给的 TP1={P.fmt_price(tp1)}，离入场只有 {P.fmt_price(tp1_pts)} 点，"
                    f"不够。规则要求 TP1 距入场至少 {P.fmt_price(min_tp1_pts)} 点"
                    f"（={C.MIN_TP1_ATR} 个 ATR，当前 ATR≈{P.fmt_price(atr)}）。"
                    f"请把 TP1 放到更远的结构目标重做这次决策，其它字段照常，只输出 JSON。")
                d2, raw2 = self._ask_json(system, extra_user, self.mtd, phase,
                                          stable_user=stable, history=history)
                if d2 is None:
                    # 重挑失败：最后一次模型的回答对应的是带纠正的 user，不能和
                    # 第一条回答一起塞进历史；这根结束后重置对话。
                    convo_ok = False
                    break
                d, raw = d2, raw2

        self.last_trace.update(user=extra_user, raw_output=raw)
        self._end_turn()
        if d is None:
            if delta_mode:
                self._convo = []      # 没有成功的 assistant，重置对话，避免留下半截历史
                self._convo_ready = False
                self._last_extra = self._last_pivots = self._last_state = None
            return BarDecision("hold", reason="模型两次无JSON，保守不动", market_context=self.market_context)
        if delta_mode:
            if self._session_seq != seq:
                pass                      # 请求期间被“全量分析”重置过：结果不并入新会话
            elif not convo_ok:
                self._convo = []
                self._convo_ready = False
                self._last_extra = self._last_pivots = self._last_state = None
            else:
                # 把这一根的 user 和模型输出并入历史，下一次请求就是本次的超集。
                self._convo.append({"role": "user", "content": extra_user})
                self._convo.append({"role": "assistant", "content": raw})
                self._convo_bars += 1
                self._last_bar_time = new_t
                self._last_h1_time = new_h1
        # 会话轮数：只要这一根真的做出了决策（有可用 JSON）就 +1，与上下文是否增量无关
        if self._session_seq == seq:
            self._session_rounds += 1
        action = d.get("action", "hold")
        if action not in ("hold", "place_stop", "place_limit", "cancel", "modify", "close"):
            action = "hold"      # close(主动平仓)已禁用：AI 不能主动平，只靠止盈/止损/超时出场
        rep_cycle = d.get("cycle", "") or ""
        if rep_cycle in C.CYCLES:
            self.last_cycle = rep_cycle
        norm_cycle = rep_cycle if rep_cycle in C.CYCLES else cycle
        return BarDecision(
            action=action,
            market_context=self.market_context,
            flow_effect=str(d.get('flow_effect') or 'none')[:240] if self.market_context else '',
            side=d.get("side", "") or "",
            entry=_f(d.get("entry")),
            sl=_f(d.get("sl")),
            tp1=_f(d.get("tp1")),
            tp2=_f(d.get("tp2")),
            cycle=norm_cycle,
            upper=_f(d.get("upper")),
            lower=_f(d.get("lower")),
            reason=str(d.get("reason", "")),
        )

    def _ask_json(self, system, user, max_tokens, phase, *, stable_user: str = "",
                  history: list[dict] | None = None):
        """调一次模型，取 JSON；偶发空输出重试一次。返回 (dict|None, 原始文本)。"""
        d, raw = None, ""
        attempts = self.last_trace["attempts"]
        for _ in range(2):
            diag = {"attempt": len(attempts) + 1, "finish_reason": None, "reasoning_chars": 0,
                    "content_chars": 0, "termination": "error", "json_parsed": False,
                    "cache_hit": 0, "cache_miss": 0}
            try:
                txt, usage = self._chat(system, user, max_tokens, phase, diagnostics=diag,
                                        stable_user=stable_user, history=history)
                self._acc(usage)
                diag["cache_hit"], diag["cache_miss"] = llm.cache_tokens(usage)
                raw = txt
                try:
                    d = _parse_plan_json(txt) if phase == "plan" else llm.extract_json(txt)
                    diag["json_parsed"] = True
                    break
                except ValueError:
                    continue
            except Exception as exc:
                diag["error_type"] = type(exc).__name__
                self._convo = []          # 请求异常：丢弃对话历史，下一根重新发完整上下文
                self._convo_ready = False
                self._last_extra = self._last_pivots = self._last_state = None
                self._end_turn()
                raise
            finally:
                attempts.append(diag)
                if not diag["json_parsed"] or diag["finish_reason"] == "length":
                    _LOG.warning("AI %s attempt=%d finish_reason=%r termination=%s reasoning_chars=%d "
                                 "content_chars=%d json_parsed=%s error_type=%s", phase, diag["attempt"],
                                 diag["finish_reason"], diag["termination"], diag["reasoning_chars"],
                                 diag["content_chars"], diag["json_parsed"], diag.get("error_type"))
        return d, raw


def _parse_plan_json(text: str) -> dict:
    data = llm.extract_json(text)
    if not isinstance(data, dict):
        raise ValueError("开局区间必须是 JSON 对象")
    for field in ("upper", "lower"):
        value = data.get(field)
        try:
            price = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("开局区间缺少有效价位") from None
        if isinstance(value, bool) or not math.isfinite(price) or price <= 0:
            raise ValueError("开局区间缺少有效价位")
    return data


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _clip_skip(v) -> int:
    """AI 给的 skip 根数，夹在 [SKIP_MIN, SKIP_MAX]；0 或非法=不跳。"""
    try:
        sv = int(v or 0)
    except (TypeError, ValueError):
        return 0
    return max(C.SKIP_MIN, min(C.SKIP_MAX, sv)) if sv > 0 else 0


if __name__ == "__main__":
    import random
    from . import data as D
    from .engine import run_episode
    df = D.load_m15()
    rng = random.Random(2026)
    ai = AIDecider()
    ep = run_episode(df, ai, "ep_ai_0001", rng, train_only=True)
    print("周期:", ep.cycle, "上下价:", round(ep.upper, 2), round(ep.lower, 2))
    print("plan理由:", ep.zone_plan_reason)
    print("步数:", len(ep.steps), "结局:", ep.outcome, "R:", ep.result_R)
    print("token用量:", ai.usage)
    # 打印前几步决策看看
    for s in ep.steps[:6]:
        d = s["decision"]
        print(f"  bar{s['bar_index']} {d['action']} {d.get('side','')} "
              f"理由={d['reason'][:40]}")
