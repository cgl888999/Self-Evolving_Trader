"""提示词组装：K 线紧凑文本、seed 加载、plan/decide 两阶段提示。

时间一律隐藏：K 线只给相对序号和 OHLC，不给日期。
"""
from __future__ import annotations
import functools
import math
import pandas as pd
from . import config as C
from . import data as D


def fmt_vol(v) -> str:
    """自适应格式化成交量：大数取整省 token，小数保留有效位，避免高单价品种小周期被取整成 0。"""
    if pd.isna(v):
        return "-"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "-"
    if not math.isfinite(x):
        return "-"
    ax = abs(x)
    if ax == 0:
        return "0"
    if ax >= 10:
        return f"{x:.0f}"
    if ax >= 0.01:
        return f"{x:.2f}".rstrip("0").rstrip(".")
    return f"{x:.2g}"


def fmt_signed_vol(v) -> str:
    """带正负号的紧凑主动成交净量/CVD 格式化。"""
    if pd.isna(v):
        return "-"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "-"
    if not math.isfinite(x):
        return "-"
    s = fmt_vol(abs(x))
    if s in ("-", "0"):
        return s
    return f"+{s}" if x > 0 else f"-{s}"


def _price_digits(digits=None) -> int:
    d = C.PRICE_DIGITS if digits is None else digits
    try:
        return max(0, min(8, int(d)))
    except (TypeError, ValueError):
        return 2


def fmt_price(v, digits=None) -> str:
    """按当前市场的报价精度（MT5 digits）格式化价格/价差。

    例：XAUUSD digits=2 -> 3663.30；EURUSD digits=5 -> 1.08523；USDJPY digits=3 -> 148.123。
    """
    if pd.isna(v):
        return "-"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "-"
    if not math.isfinite(x):
        return "-"
    return f"{x:.{_price_digits(digits)}f}"


def fmt_price_signed(v, digits=None) -> str:
    """带正负号的价差格式化（如距现价 +0.42 / -0.00123）。"""
    if pd.isna(v):
        return "-"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "-"
    if not math.isfinite(x):
        return "-"
    d = _price_digits(digits)
    if x == 0:
        return f"{0:.{d}f}"
    return ("+" if x > 0 else "-") + f"{abs(x):.{d}f}"


def infer_price_digits(values, default: int = 2) -> int:
    """从价格样本的小数位推断显示精度：没有 MT5 digits 的数据源（币安/TradingView/回测）兜底。

    取样本中出现过的最大小数位（上限 8），至少 default 位，避免高单价品种被少显示精度。
    """
    best = 0
    seen = False
    for v in values:
        try:
            x = float(v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(x) or x == 0:
            continue
        seen = True
        s = f"{abs(x):.8f}".rstrip("0")
        dec = len(s.split(".")[1]) if "." in s else 0
        if dec > best:
            best = dec
        if best >= 8:
            break
    if not seen:
        return default
    return max(int(default), min(8, best))


def delta_cvd_series(df: pd.DataFrame) -> tuple[list[float], list[float]] | tuple[None, None]:
    """基于窗口内已有 taker_buy_volume / tick_volume 算逐根主动净量 Δ 与窗口归零累计 CVD。
    无主动买量列或全部无效时返回 (None, None)。"""
    if df is None or len(df) == 0:
        return None, None
    if "tick_volume" not in df.columns or "taker_buy_volume" not in df.columns:
        return None, None
    vols = pd.to_numeric(df["tick_volume"], errors="coerce").tolist()
    buys = pd.to_numeric(df["taker_buy_volume"], errors="coerce").tolist()
    deltas: list[float] = []
    cvds: list[float] = []
    acc = 0.0
    any_valid = False
    for v, b in zip(vols, buys):
        if (math.isfinite(v) and math.isfinite(b) and v >= 0 and b >= 0 and b <= v):
            d = 2.0 * b - v
            acc += d
            deltas.append(d)
            cvds.append(acc)
            any_valid = True
        else:
            deltas.append(math.nan)
            cvds.append(math.nan)
    if not any_valid:
        return None, None
    return deltas, cvds


def cvd_pivots_text(df: pd.DataFrame, last_n: int | None = None) -> str:
    """提取当前窗口内近期摆动高低点及其对应 CVD（纯客观数据，不下交易结论），
    帮助模型在读长表时快速核对价格与 CVD 是否背离。"""
    if df is None or len(df) < 10:
        return ""
    seg = df.tail(last_n) if last_n else df
    n = len(seg)
    if n < 10:
        return ""
    deltas, cvds = delta_cvd_series(seg)
    if cvds is None:
        return ""
    h = pd.to_numeric(seg["high"], errors="coerce").astype(float).tolist()
    l = pd.to_numeric(seg["low"], errors="coerce").astype(float).tolist()
    atr = 0.0
    if "atr" in seg.columns and seg["atr"].notna().any():
        atr = float(seg["atr"].dropna().iloc[-1])
    if not (math.isfinite(atr) and atr > 0):
        ranges = [hh - ll for hh, ll in zip(h, l) if math.isfinite(hh) and math.isfinite(ll)]
        atr = (sum(ranges) / len(ranges)) if ranges else 0.0
    if not (math.isfinite(atr) and atr > 0):
        return ""

    thr = 1.0 * atr
    k = 2
    cand = []
    for i in range(k, n - k):
        if h[i] >= max(h[i - k:i + k + 1]):
            cand.append((i, "H", h[i]))
        if l[i] <= min(l[i - k:i + k + 1]):
            cand.append((i, "L", l[i]))
    kept: list[tuple[int, str, float]] = []
    for i, t, p in cand:
        if not kept:
            kept.append((i, t, p))
            continue
        _, lt, lp = kept[-1]
        if t == lt:
            if (t == "H" and p > lp) or (t == "L" and p < lp):
                kept[-1] = (i, t, p)
        elif abs(p - lp) >= thr:
            kept.append((i, t, p))

    # 尾部最近 k 根尚无右侧确认，若创出更低低点或更高高点也纳入锚点，避免刚出背离时漏掉最新极值。
    lows = [(i, p) for i, t, p in kept if t == "L"]
    highs = [(i, p) for i, t, p in kept if t == "H"]
    tail_start = max(0, n - k - 1)
    tail_lo_i = min(range(tail_start, n), key=lambda i: l[i])
    tail_hi_i = max(range(tail_start, n), key=lambda i: h[i])
    if lows:
        last_li, last_lp = lows[-1]
        if tail_lo_i > last_li and (l[tail_lo_i] < last_lp or (tail_lo_i - last_li >= 4 and max(h[last_li:tail_lo_i + 1]) - l[tail_lo_i] >= thr)):
            lows.append((tail_lo_i, l[tail_lo_i]))
    elif n >= 10:
        prev_lo_i = min(range(0, tail_start), key=lambda i: l[i])
        lows = [(prev_lo_i, l[prev_lo_i]), (tail_lo_i, l[tail_lo_i])]
    if highs:
        last_hi, last_hp = highs[-1]
        if tail_hi_i > last_hi and (h[tail_hi_i] > last_hp or (tail_hi_i - last_hi >= 4 and h[tail_hi_i] - min(l[last_hi:tail_hi_i + 1]) >= thr)):
            highs.append((tail_hi_i, h[tail_hi_i]))
    elif n >= 10:
        prev_hi_i = max(range(0, tail_start), key=lambda i: h[i])
        highs = [(prev_hi_i, h[prev_hi_i]), (tail_hi_i, h[tail_hi_i])]

    lows = [(i, p) for i, p in lows if math.isfinite(cvds[i])][-4:]
    highs = [(i, p) for i, p in highs if math.isfinite(cvds[i])][-4:]
    if len(lows) < 2 and len(highs) < 2:
        return ""

    lab = lambda idx: idx - (n - 1)
    lines = []
    if len(lows) >= 2:
        row = " → ".join(f"{lab(i)}低{fmt_price(p)}(cvd {fmt_signed_vol(cvds[i])})" for i, p in lows)
        (i1, p1), (i2, p2) = lows[-2], lows[-1]
        if p2 < p1 and cvds[i2] > cvds[i1]:
            row += "（最近两低：价更低而CVD更高）"
        lines.append("近期波段低点：" + row)
    if len(highs) >= 2:
        row = " → ".join(f"{lab(i)}高{fmt_price(p)}(cvd {fmt_signed_vol(cvds[i])})" for i, p in highs)
        (i1, p1), (i2, p2) = highs[-2], highs[-1]
        if p2 > p1 and cvds[i2] < cvds[i1]:
            row += "（最近两高：价更高而CVD更低）"
        lines.append("近期波段高点：" + row)
    return "\n".join(lines)


@functools.lru_cache(maxsize=16)
def _read_seed(name: str) -> str:
    p = C.SEED_DIR / name
    return p.read_text(encoding="utf-8") if p.exists() else ""


_CORE_SEED_FILES = ("00_人设与思维.txt", "01_逐棒检查单.txt", "02_EMA20用法.txt")
_CYCLE_SEED_FILES = ("cycle_极速上涨.txt", "cycle_极速下跌.txt",
                     "cycle_上涨通道.txt", "cycle_下跌通道.txt", "cycle_震荡区间.txt")
_SEED_REF_LINE = "【参考资料，不是规则。可以不用。】"

_SEED_HEADER = "【交易资料（先通读；包含交易思维、逐棒检查单、EMA20 用法和五类周期文档）】\n"
_CORE_HEADER = "\n【交易思维与逐棒检查单（每次决策按这个流程执行，不是可选参考）】\n"
_CYCLE_HEADER = ("\n【五类周期文档（判断当前市场周期时参考，不硬套；"
                 "和当前行情不符时按你自己的判断来）】\n")
_RULES_HEADER = "\n\n【本次决策规则（必须执行）】\n"


@functools.lru_cache(maxsize=1)
def core_seed() -> str:
    """人设、逐棒检查单、EMA20 用法：属于交易流程，要照着执行。

    这三份文件自带的“参考资料，不是规则，可以不用”一句在这里去掉，避免和上面的
    分组标题冲突（五类周期文档仍保留该句，它们才是参考）。
    """
    parts = []
    for name in _CORE_SEED_FILES:
        txt = _read_seed(name)
        if txt.startswith(_SEED_REF_LINE):
            txt = txt[len(_SEED_REF_LINE):].lstrip("\n")
        if txt:
            parts.append(f"===== {name} =====\n{txt}")
    return "\n\n".join(parts)


@functools.lru_cache(maxsize=1)
def cycle_docs() -> str:
    """五类周期文档：判断周期时查阅，属于参考而不是硬规则。"""
    parts = []
    for name in _CYCLE_SEED_FILES:
        txt = _read_seed(name)
        if txt:
            parts.append(f"===== {name} =====\n{txt}")
    return "\n\n".join(parts)


@functools.lru_cache(maxsize=1)
def all_seed() -> str:
    """兼容旧接口：核心流程 + 五类周期文档。"""
    return "\n\n".join(p for p in (core_seed(), cycle_docs()) if p)


def _seed_prefix() -> str:
    """system 的稳定前缀：先资料（核心流程要执行，周期文档仅参考），最后才是规则。

    前缀缓存按字节从开头匹配，所以这段必须在所有阶段/周期/品种之间完全一致；
    MIN_TP1_ATR、周期名等可变内容放在 _RULES_HEADER 之后。
    """
    return (_SEED_HEADER + _CORE_HEADER + core_seed()
            + _CYCLE_HEADER + cycle_docs())


def _system_with_seed(rules: str) -> str:
    """system 固定排成「资料(seed) 在前 + 本次决策规则在后」。

    规则放最后是为了让指令贴近输出、注意力更高；同时 seed 成为所有阶段、所有周期、
    所有品种共用的缓存前缀，改设置或换周期都不会冲掉它。
    """
    return _seed_prefix() + _RULES_HEADER + rules


def persona_and_checklist() -> str:
    return _read_seed("00_人设与思维.txt") + "\n\n" + _read_seed("01_逐棒检查单.txt")


def cycle_seed(cycle: str) -> str:
    return _read_seed(f"cycle_{cycle}.txt")


def bars_to_text(df: pd.DataFrame, last_n: int | None = None, *, include_flow: bool = True) -> str:
    """M15 K 线转紧凑文本。隐藏时间，只给序号与 OHLC + EMA20 + 量（有主动买量时附净量与窗口 CVD）。"""
    return _bars_core(df, last_n, include_flow=include_flow)


def _bars_core(df: pd.DataFrame, last_n: int | None = None, *, include_flow: bool = True) -> str:
    if last_n:
        df = df.tail(last_n)
    has_ema = "ema20" in df.columns
    has_vol = "tick_volume" in df.columns
    deltas, cvds = delta_cvd_series(df) if include_flow else (None, None)
    has_flow = deltas is not None and cvds is not None
    head = ("序号 开 高 低 收"
            + (" ema20" if has_ema else "")
            + (" 量" if has_vol else "")
            + (" 净量 cvd" if has_flow else ""))
    lines = [head]
    base = len(df)
    for k, (_, r) in enumerate(df.iterrows()):
        idx = k - base + 1  # ...-2,-1,0（0=最新一根）
        row = (f"{idx} {fmt_price(r['open'])} {fmt_price(r['high'])} "
               f"{fmt_price(r['low'])} {fmt_price(r['close'])}")
        if has_ema and pd.notna(r["ema20"]):
            row += f" {fmt_price(r['ema20'])}"
        elif has_ema:
            row += " -"                      # 前面 K 线不够算 ema20，占位，保证列对齐
        if has_vol:
            row += f" {fmt_vol(r['tick_volume'])}"
        if has_flow:
            row += f" {fmt_signed_vol(deltas[k])} {fmt_signed_vol(cvds[k])}"
        lines.append(row)
    return "\n".join(lines)


def h1_text(m15_close_time: int, *, include_flow: bool = True) -> str:
    """给 AI 看的 H1 大周期文本：只含已收盘的 H1（无未来函数），最近 N 根。"""
    h1 = D.h1_closed_before(m15_close_time, C.H1_CONTEXT_BARS)
    if len(h1) == 0:
        return ""
    return _bars_core(h1, include_flow=include_flow)


# ---------- 阶段一：开局 plan ----------

PLAN_SYSTEM = """你是价格行为交易分析师。下面给你两个周期的 K 线（已隐藏日期和品种）：
大周期（已收盘，定大方向）和当前周期（找入场）。每根给了：序号 开 高 低 收 ema20 量（若开启订单流且数据源提供，末尾会附 净量 cvd）。
ema20 是20根指数均线（只用该根及之前的收盘价算，无未来信息）。
量 是这根 K 线的成交量，只用来和前后几根比大小（放量/缩量），不同品种单位不同，不要看绝对数。
净量 是主动买量减主动卖量（Δ），cvd 是当前窗口内净量的累计曲线，用于辅助观察主动买卖动能及价量背离。
先看大周期定大方向（多头/空头/震荡），再看当前周期的具体结构。
价格行为里 20EMA 很重要：强趋势里价格常沿 20EMA 走、回调到 20EMA 附近；震荡里价格在 20EMA 两侧反复穿越、均线走平。
你的任务：判断当前市场周期，并给出上下两个关键价格（上方阻力、下方支撑）。
市场周期只能是这五个之一：极速上涨、极速下跌、上涨通道、下跌通道、震荡区间。

重要：上方阻力和下方支撑之间的距离，至少要有 {MIN_TP1_ATR} 个 ATR 宽。
因为入场后 TP1 常放到区间对侧，区间太窄则 TP1 到不了最小盈利。
如果这段行情找不出这么宽的清晰结构，就不要硬画一个窄区间，直接判铁丝网、给 skip 跳过。

如果这段行情没有清晰结构、不值得做（例如铁丝网 barbwire：价格贴着 20EMA 来回缠、全是小实体和十字星、上下边界几乎重叠），
就不要硬给交易区间。此时把 skip 设为你想跳过的 K 线根数（5 到 50 之间），程序会快进这么多根，再让你重新判断。
有清晰的支撑阻力、值得等机会时，skip 填 0。

上面的五类周期文档和历史例子是参考，不是硬规则，可以不照做；
但人设、逐棒检查单和 EMA20 用法要按流程执行。如果你看到的行情和资料不一样，按你自己的判断来。

只输出一个 JSON，不要任何别的文字：
{"cycle":"五选一","upper":上方价(数字),"lower":下方价(数字),"skip":0或要跳过的根数,"reason":"为什么，一两句，说清大周期方向、是否跳过及原因"}
"""


def build_plan_prompt(warmup: pd.DataFrame, min_gap: float = 0.0,
                      atr: float = 0.0, extra: str = "", *, include_flow: bool = True) -> tuple[str, str]:
    base, high = C.BASE_TF_LABEL, C.HIGH_TF_LABEL
    system = _system_with_seed(
        PLAN_SYSTEM.replace("{MIN_TP1_ATR}", f"{C.MIN_TP1_ATR:g}"))
    m15_close = int(warmup["time"].iloc[-1]) + C.BASE_TF_SEC
    h1 = h1_text(m15_close, include_flow=include_flow)
    parts = []
    if min_gap > 0:
        # 程序已算好最小点距，直接告诉 AI，省得它自己估 ATR。
        parts.append(f"【硬性要求】阻力和支撑的距离（阻力 − 支撑）至少 {fmt_price(min_gap)} 点"
                     f"（当前 ATR≈{fmt_price(atr)}，={C.MIN_TP1_ATR:g} 个 ATR）。"
                     f"达不到就别画区间，判铁丝网给 skip 跳过。")
    if h1:
        parts.append(f"【大周期 {high}（已收盘，定大方向；0=最新已收盘的K线）】\n" + h1)
    if extra:      # 辅助数据放在最新 K 线之前
        parts.append("【辅助数据（订单流/期权/挂单墙/成交量分布，参考，不是规则）】\n" + extra)
    if include_flow:
        pv_txt = cvd_pivots_text(warmup, C.CONTEXT_BARS)
        if pv_txt:
            parts.append(f"【当前周期 {base} 近期波段与 CVD 对照（序号与下方 K 线一致，参考，不是规则）】\n" + pv_txt)
    parts.append(f"【当前周期 {base}（0=最新）】\n" + bars_to_text(warmup, C.CONTEXT_BARS, include_flow=include_flow))
    return system, "\n\n".join(parts)


# ---------- 阶段二：逐根 decide ----------

DECIDE_SYSTEM = """你是价格行为交易分析师，正在逐根 K 线做决策。日期和品种已隐藏。
给你两个周期：大周期（已收盘，定大方向）和当前周期（逐根决策）。每根给了：序号 开 高 低 收 ema20 量（若开启订单流且数据源提供，末尾会附 净量 cvd）。
ema20 是20根指数均线（只用该根及之前的收盘价算，无未来信息）。
量 是这根 K 线的成交量，只用来和前后几根比大小（放量/缩量），不同品种单位不同，不要看绝对数。
净量（Δ=主动买量−主动卖量）和 cvd（当前窗口内净量累计值）用于辅助观察主动买卖动能与 CVD 背离，不同品种绝对单位不同，只看同窗口内高低点相对变化和斜率。
先用大周期看大方向，再在当前周期上顺大方向找入场；结合 20EMA 看（收盘在均线哪一侧、是否回踩均线、均线斜率）。
价格已经碰到你标的支撑或阻力区，现在每根新 K 线你都要做一个决策。

你能选的动作（action）只有这些：
- hold：这一根不动。
- place_stop：挂突破单（价格突破某价才成交）。
- place_limit：挂限价单（价格回到某价才成交）。
- cancel：撤掉当前挂单。
- modify：仅持仓时可用：可以把止损向盈利方向移动（保本或追踪止损，只能收紧不能放宽、不能越过现价），也可以把尚未触发的止盈目标向盈利方向延伸。
- close：{CLOSE_ACTION_RULE}

新开仓订单类型偏好（仅针对空仓开新单；持仓期间的反向平仓触发单不受此限）：
- 趋势周期（极速上涨、极速下跌、上涨通道、下跌通道）：尽量多用突破单（place_stop），等价格顺势突破信号棒高/低点或关键结构确认再成交；尽量少用限价单（place_limit），不要为了拿更好价格或照搬参考资料里的“回调/均线挂限价”而逆势接单，没有清晰突破信号宁可 hold。
- 震荡区间：区间内部尽量别追突破单；只有当边界清晰、阻力/支撑防守有效且不易被突破时，才在区间下沿用限价单接多、上沿接空。如果你判断当前震荡区间容易被突破（容易打止损）——例如边界已被反复测试、价格贴边蓄力不回落、高低点单边挤压逼近边界、强趋势棒饱满收在边界缺少长影线拒绝、或大周期强单边顺推该边界——就不要挂限价单，改为 hold 观望，或等真突破确认/回踩后再用突破单（place_stop）顺势做。
- 若上方五类周期文档里的挂单习惯与以上开仓偏好冲突，以以上偏好为准；如果你破例在趋势里用限价单，或在震荡里挂限价单，必须在 reason 里说明原因（为何不用突破单 / 为何判断边界不易被突破）。

CVD 背离自主判断参考（仅当下方 K 线提供 净量/cvd 时结合价格行为自主判断，不是死规则）：
- 看涨底背离：价格创阶段新低（含下影线）但对应 cvd 未同步创新低、反而抬高或净量明显转正，往往说明下方卖压衰竭、存在被动买盘承接。此环境下慎继续顺旧跌势挂空或追空；若当前已有未成交空单且出现止跌或反抽迹象，应优先评估 cancel 撤掉空单。
- 看跌顶背离：价格创阶段新高（含上影线）但对应 cvd 未同步创新高、反而回落或净量明显转负，往往说明上方买盘乏力、存在被动抛压吸收。此环境下慎追多或挂多；若当前已有未成交多单且动能转弱，应优先评估 cancel 撤单。
- 极速单边强趋势中的短暂背离也可能继续被趋势碾压，请结合 20EMA、大周期方向与信号棒形态综合判断，并在 reason 里写清 CVD 是否有背离以及是否影响你的决策。

注意：持仓时可以用 close 按当前收盘价主动平仓（实盘按市价平掉真实持仓），也可以挂反向平仓触发单、移动止损、止盈/止损或到时间自动出场。
持仓期间若给出反向挂单（如持多单时下空单 place_stop/place_limit，或持空单时下多单），系统会自动将其转为当前持仓的反向平仓触发单：价格触及该挂单价即直接平仓结束本局，不会反手开新仓；也可以 cancel 撤掉该平仓挂单。
空仓开仓挂单（place_stop / place_limit）超过 {PENDING_CANCEL_BARS} 根已收盘 K 线仍未触发，程序会自动撤单；信号提前失效时你也可以主动 cancel。同一局最多允许提交 {PENDING_MAX_PLACEMENTS} 次空仓开仓挂单；挂单被撤单或超时后 {PENDING_CANCEL_COOLDOWN_BARS} 根 K 线内不得再挂同方向新单（程序硬性拦截）。不要反复挂撤试探，确定结构信号后再挂。
成交后止损可以按行情通过 modify 向盈利方向移动（多单往上移、空单往下移），用来保本或锁定利润；只能收紧风险，不能放宽，也不能移到现价另一侧。移动止损要跟着浮盈慢慢来（程序会校验：浮盈不足 {TRAIL_START_PROFIT_R}R 不允许移动；新止损至少给现价留 {TRAIL_BUFFER_R}R 回撤缓冲；每次至少上移 {TRAIL_MIN_STEP_R}R）；若你报的新止损锁利超过上限，程序会自动夹到当前允许的最高锁利位（现价±{TRAIL_BUFFER_R}R 缓冲）再执行，夹紧后只要比原止损多锁 ≥{TRAIL_CLAMP_MIN_STEP_R}R 就生效，只有浮盈不足或提升太小才会拒绝。TP1 触发平半仓时，程序会自动把剩余半仓的止损移到入场价（若你已把止损移到更有利的位置则保留更有利的那个）。
多单新目标必须高于该目标当前价，空单必须低于该目标当前价；TP1 不得比 TP2 更远。
TP1 平半仓后只能延伸 TP2。没有更远且合理的结构目标就 hold，禁止拉近止盈。

【开仓前必须通过的入场过滤（程序硬性拦截：不满足时挂单会被直接拒绝，不要硬挂）】
1. 趋势条件：按【客观指标】里的六项趋势条件（三均线依次排列、布林中轨斜率、价格在中轨同侧、近5根方向一致、布林带宽扩张、高低结构）判断，做多/做空必须本方满足至少 {ENTRY_TREND_MIN_SCORE}/6；大周期（程序按主周期自动对应的上一级周期计算，主周期不同时大周期也会变，具体见【客观指标】里的大周期标签）的趋势条件也必须本方满足至少 {ENTRY_HTF_MIN_SCORE}/6；大周期趋势相反/不确认时不做逆势单（大周期数据不足时不拦）。
2. EMA20 斜率：交易方向上 EMA20 最近5根斜率至少 {ENTRY_MIN_EMA_SLOPE_ATR} 个 ATR（均线走平或反向不做）。
3. 价格位置：收盘必须在 EMA20 顺势一侧、且距离至少 {ENTRY_MIN_EMA_DIST_ATR} 个 ATR（贴着均线或缠绕区不做）。
4. {CHASE_RULE}
5. {ENTRY_LIMIT_RULE}
   回调单企稳：place_limit 做多要求最新K线收盘位置（收盘在当根高低点区间中的百分比）≥ {ENTRY_LIMIT_STABLE_CLOSE_POS}，做空要求 ≤ {1-ENTRY_LIMIT_STABLE_CLOSE_POS}；没企稳就先 hold，等收出下影/阳线（空头为上影/阴线）回到顺势半边再挂，不要在还在下跌/上涨的K线里直接挂回调单。
6. 突破单不要贴脸假突破：place_stop 入场价必须比当前收盘价顺势再远至少 {ENTRY_STOP_MIN_DIST_ATR} 个 ATR（做多 entry ≥ 收盘+{ENTRY_STOP_MIN_DIST_ATR}ATR，做空 entry ≤ 收盘−{ENTRY_STOP_MIN_DIST_ATR}ATR）；震荡区间内这个距离要求提高到至少 {ENTRY_RANGE_STOP_MIN_DIST_ATR} 个 ATR；最近 10 根区间宽度不足 {ENTRY_RANGE_MIN_WIDTH_ATR} 个 ATR 的窄区间/铁丝网禁止挂突破单（等区间扩张或回踩确认）。否则程序会拒绝；等价格真突破这个距离，或突破后回踩确认再挂。
7. 止损与波动匹配：初始止损距离 |entry−sl| 必须落在【品种止损/ATR 参考】给出的该品种允许 ATR 范围内（不同品种范围不同，程序会按你的最终止损校验并拒绝超界单）。过窄容易被正常波动扫掉，过宽说明止损没有贴合结构；优先把止损放在结构位外侧并落在这个范围内。
8. {BREAKOUT_RULE}
9. {PRIOR_TOUCH_RULE}

持仓管理（按市场环境动态处理：符合就扩大止盈，不符合就离场/收紧止损）：
- 止盈越高越好：TP1/TP2 尽量放在更远的真实结构位（尤其趋势周期），不要为了容易触发而收近。TP1 平半仓后，只要趋势结构完好、动能强、价格顺势推进且接近或越过原 TP2，就继续用 modify 把 TP2 往下一个更远的结构目标延伸；回调或跌破 EMA20 期间不要乱拉远。
- 不符合市场环境时主动离场：出现趋势结构破坏/大周期方向反转（关键高低点失守、通道或均线结构反转、连续反向趋势棒、跌破关键支撑/突破关键阻力）且持仓依据不再成立时，用 close 按当前收盘价主动平仓；也可以用 modify 把止损上移/下移保护到更有利的位置，或用反向平仓触发单防守离场。{CLOSE_GUARD_NOTE}
- 移动止损（盈利后慢慢上移，不要过早/过频把赢单砍成小赚）：
  * 只有浮盈达到 {TRAIL_START_PROFIT_R}R 后才移动止损：浮盈 {TRAIL_START_PROFIT_R}R 时可把止损移到入场价保本；
  * 之后随浮盈扩大慢慢锁利，始终给现价留至少 {TRAIL_BUFFER_R}R 的回撤缓冲：浮盈 1.0R 时新止损最多锁 0.5R、浮盈 1.5R 时最多锁 1.0R（多单新止损 ≤ 入场价 + (浮盈−{TRAIL_BUFFER_R}R)，空单方向相反）；你直接按这个上限报即可，报得比上限还紧时程序会自动夹到上限再执行；
  * 每次移动至少上移 {TRAIL_MIN_STEP_R}R 才值得改，不要每根 K 线挪一点点；浮盈不足门槛的 modify 会被程序直接拒绝；报得比上限还紧时程序自动夹到上限，夹紧后只要比原止损多锁 ≥{TRAIL_CLAMP_MIN_STEP_R}R 就会生效；
  * 新止损优先放在最近摆动低/高点之外，但必须符合上面的浮盈门槛与缓冲；只能向盈利方向移动，不能放宽、不能越过现价；
  * TP1 半仓后程序已把止损移到入场价（若已更有利则保留），之后仍按同样节奏随浮盈继续慢慢上移。
- 减少无依据的频繁操作：不要因为单根 K 线的小背离、小十字星或轻微停顿就匆忙挂反向平仓单又撤单；没有明确的趋势破坏信号时优先 hold，也禁止用贴着现价的限价平仓单变相“微利保本”。
- 均线走平减仓（保住利润）：持仓期间不管有没有到 TP1、有没有平半仓，如果 EMA20 顺势斜率走平/转弱（≤ {EMA_FLAT_SLOPE_ATR} 个 ATR，看最近 {EMA_FLAT_LOOKBACK} 根），且当根出现**明显拒绝K线**（多单长上影且收盘在当根振幅下半区 / 空单长下影且收盘在上半区，影线 ≥ {WEAK_TRIM_REJECTION_WICK_ATR} 个 ATR）**或破结构K线**（多单收盘跌破前 {WEAK_TRIM_STRUCT_BARS} 根最低价 / 空单升破前 {WEAK_TRIM_STRUCT_BARS} 根最高价），并且当前收盘浮盈 ≥ {WEAK_TRIM_MIN_R}R：程序会先按收盘价平掉当前剩余仓位的 {WEAK_TRIM_FRAC}（每局最多一次）保住一部分利润，同时把剩余止损收到入场价保本；之后不强制全平，继续看行情——趋势恢复可继续持有，剩余仓位照常交给 TP1/TP2/移动止损/你的决策管理；若之后收盘跌回 EMA20 另一侧（已 TP1 平半仓或已减过仓），按“跌破均线离场”全平剩余。所以遇到“均线走平 + 拒绝/破结构”先接受减仓锁利，不要硬扛回吐。
- 小周期时间管理：大周期只定趋势方向，当前周期只做小周期这一段行情。成交后第 {SMALL_TF_EXIT_BARS} 根已收盘 K 线时，若按收盘价浮盈仍低于 +{SMALL_TF_EXIT_MIN_R}R（包括亏损、横盘），程序会自动按收盘价平仓（小周期时间止损）；已经走出足够浮盈的单子才继续持有，交给移动止损/止盈。不要因为大周期趋势还在就死拿滞涨单，平掉后等待下一次小周期机会。

开仓规则（仅 place_stop / place_limit，持仓后延伸止盈不重新调整盈亏比）：
1. 必须给 entry、sl、tp1、tp2 四个价。tp1 可以等于 tp2。
2. 买单：tp1>entry 且 sl<entry；卖单：tp1<entry 且 sl>entry。
3. tp1 的盈亏比会被程序锁在 1.0 到 1.5 之间，你不用自己卡。
4. TP1 距入场至少要 {MIN_TP1_ATR} 个 ATR（别太近）；不够程序会打回让你重挑更远的 TP1。

止损止盈怎么放（按 K 线结构，不要剥头皮）：
- 止损放在"结构位"：信号棒的另一侧、最近的摆动高/低点之外、或关键支撑阻力之外，让价格有正常波动的空间。
- 不要把止损贴着入场价放很小的止损（那是剥头皮）。止损离入场一般要有像样的空间，参考当前波动（ATR）：太小的止损很容易被正常波动扫掉。
- tp1 放在下一个结构目标：前一个摆动高/低点、测量移动(measured move)目标、或区间对侧。让这一单能吃到一段像样的行情，而不是赚几个点就跑。
  tp1 尽量往远挑，别贴着入场放近目标；在允许的盈亏比范围内优先选更远的结构位（盈亏比靠近上限而不是下限）。
  tp1 距入场至少 {MIN_TP1_ATR} 个 ATR 是硬底线，但能放更远就放更远，拿更多点数。
- tp2 放更远的结构目标，让趋势单能拿得更远。
  特别是明确的趋势周期（上涨通道/下跌通道/极速上涨/极速下跌）：tp2 不要卡在入场附近一两个结构，
  要放到趋势的下一个大目标（更远的摆动高低点、整数关口、通道对边、测量目标），让顺势单吃到一大段。
  tp1 平一半落袋后，剩半仓靠的就是 tp2——tp2 定太近，趋势走出去的利润就拿不到。
  只有震荡区间才把 tp2 收在区间对侧附近。
- 总之：止损和止盈都按你对 K 线结构的判断来定价位，追求吃到结构性的一段行情，不要做只赚几跳的剥头皮单。

每个决策都要写 reason（理由），说清你把止损止盈放在哪个结构位、为什么；
也要说一下你为什么把支撑阻力(upper/lower)放在现在这两个价位。

每一根都要重新给出当前你看到的上方阻力(upper)和下方支撑(lower)两个价位：
按最新这根 K 线重新判断，不要照搬开局或上一根的值。价格跌破原支撑就把 lower 下移到新的结构位，
突破原阻力就把 upper 上移。这两个价位只用来更新页面上的参考区间，不会动你已有的挂单或持仓。
upper 与 lower 的距离至少要 {MIN_TP1_ATR} 个 ATR（太窄的区间不会被采用，会保持上一根）。

上面的五类周期文档和历史案例是参考，不是硬规则，可以不照做；
但人设、逐棒检查单和 EMA20 用法要按流程执行。按你自己对这段行情的判断来。
在 reason 里写清楚：你参考了什么，或者为什么没参考。

只输出一个 JSON，不要任何别的文字：
{"action":"上面六选一","side":"buy或sell(下单才填)","entry":数字,"sl":数字,"tp1":数字,"tp2":数字,"upper":当前阻力价,"lower":当前支撑价,"cycle":"当前你判断的周期","reason":"理由"}
不下单的动作(hold/cancel/close)把 entry/sl/tp1/tp2 填 0，但 upper/lower 每根都要给真实价位。
modify 时 entry 必须填 0；要移动止损就填新的 sl，要延伸止盈就填新的 tp1 / tp2，未改动的字段填 0。
"""


def decide_system() -> str:
    """逐根决策的 system（seed + 规则），周期/参数替换后逐字稳定，可作缓存前缀。"""
    base, high = C.BASE_TF_LABEL, C.HIGH_TF_LABEL
    limit_rule = (f"限价单 place_limit 只在震荡区间边缘、出现明确拒绝 K 线（长影/吞没）并按结构放止损时才允许；"
                  f"回调限价单必须先等价格企稳：最新已收盘K线要收在当根振幅的顺势半边（做多收在上半区、做空收在下半区），"
                  f"还在收在最低/最高的趋势K线里直接挂限价单会被程序拒绝（接飞刀）；"
                  f"趋势周期优先突破确认 place_stop；没有清晰信号就 hold。"
                  f"收盘距 EMA20 已达 {C.ENTRY_LIMIT_MAX_EXT_ATR:g} ATR" +
                  (f" 或最近3根已沿交易方向走 ≥{C.ENTRY_MAX_CHASE_ATR:g} ATR" if float(C.ENTRY_MAX_CHASE_ATR or 0) > 0 else "") +
                  " 时禁止 place_limit（程序会拒绝）：急涨急跌后不要挂反向限价单接飞刀，等回踩/重新突破确认。"
                  if getattr(C, "ENTRY_ALLOW_LIMIT", True) else
                  "本方案禁止新的限价单 place_limit（程序会直接拒绝）：空仓开新仓只能用 place_stop 突破单；"
                  "没有清晰信号就 hold。")
    close_rule = (f"仅持仓时可用：当持仓浮盈/浮亏不超过 {C.AI_CLOSE_MAX_ABS_R:g}R、且最近 2 根连续反向 K 线（做多连续收阴/做空连续收阳）、市场结构已不符合持仓依据时，按当前收盘价主动平仓防守（实盘按市价平掉真实持仓）；浮亏超过限制交给止损/移动止损，浮盈超过限制交给移动止损/止盈；不满足会被程序拒绝。平仓后本局结束，不反手开新仓。"
                  if getattr(C, "AI_CLOSE_ENABLED", True) else
                  "本方案已禁用主动平仓 close（输出 close 会被程序拒绝）；"
                  "离场只能用止盈/止损/移动止损/反向平仓触发单或到时间自动出场。")
    breakout_rule = (
        f"顺势突破要真正突破前面几根K线：place_stop 做多入场价必须高于前 5 根K线最高价至少 "
        f"{C.ENTRY_BREAKOUT_MIN_PRIOR_ATR:g} 个 ATR，做空入场价必须低于前 5 根K线最低价至少 "
        f"{C.ENTRY_BREAKOUT_MIN_PRIOR_ATR:g} 个 ATR，否则程序会拒绝。回调还没结束、价格还在前高/前低之内"
        f"不算有效突破；强趋势里如果只是小幅回调，等价格重新突破前高/前低后再顺势挂突破单。限价单不受此条限制。"
        if getattr(C, "ENTRY_BREAKOUT_FILTER_ENABLED", True) else
        "当前方案不启用“突破前5根极值”的硬性过滤（不会因为入场价没超过前高/前低而拒绝）；"
        "但仍建议强趋势中优先等价格突破前高/前低或结构位再挂突破单，避免在回调未结束时追单。")
    chase_rule = (f"不追已经走完的行情：最近 3 根已沿交易方向走 ≥{C.ENTRY_MAX_CHASE_ATR:g} 个 ATR 时，"
                  f"程序会直接拦截所有新开仓（place_stop/place_limit 都不行），必须等回踩或整理后再启动；"
                  f"价格已在近 20 根区间 85% 以外时，只有在先回踩/整理（最近 3 根不是继续沿交易方向拉升）"
                  f"后再启动的二次突破才可做，不追连续拉升/连续下跌。"
                  if float(getattr(C, "ENTRY_MAX_CHASE_ATR", 3.0) or 0) > 0 else
                  "追单上限当前已关闭（最近3根大幅拉升/下跌不会由程序拦截）；但仍建议不要追在连续急涨/急跌末端，"
                  "优先等回踩或整理后的二次启动，价格在近20根区间85%以外的极端位置减少追单。")
    prior_touch_rule = (
        f"入场前看前面 {C.ENTRY_PRIOR_TOUCH_BARS} 根 K 线有没有在同一位置被拒绝过：如果入场价在最近 "
        f"{C.ENTRY_PRIOR_TOUCH_BARS} 根内曾被触及（高低点距入场价 ±{C.ENTRY_PRIOR_TOUCH_ATR:g} ATR 内），"
        f"且触及当根收盘反向收回至少 {C.ENTRY_PRIOR_TOUCH_REJECT_ATR:g} ATR（做多：冲高触及后回落收低=阻力有效；"
        f"做空：探底触及后反弹收高=支撑有效），程序会拒绝在这个位置重复挂单。遇到这种前面已触位拒绝的价位，"
        f"换一个更干净的结构位，或等真正突破/跌破该位置后再挂。"
        if getattr(C, "ENTRY_PRIOR_TOUCH_FILTER_ENABLED", True) else
        "当前方案不启用“前面N根触位拒绝”过滤；仍建议避开最近反复冲高回落/探底回升的同一价位。")
    close_guard_note = (f"（注意：close 有硬性限制：仅当 |浮盈/浮亏|≤{C.AI_CLOSE_MAX_ABS_R:g}R 且最近 2 根连续反向 K 线时才被程序允许，否则会被拒绝；深度浮亏交给止损，明显浮盈交给移动止损/止盈。）"
                        if getattr(C, "AI_CLOSE_ENABLED", True) and getattr(C, "AI_CLOSE_REQUIRE_REVERSAL", True)
                        else (f"（注意：close 有硬性限制：仅当 |浮盈/浮亏|≤{C.AI_CLOSE_MAX_ABS_R:g}R 时才被程序允许，否则会被拒绝。）"
                              if getattr(C, "AI_CLOSE_ENABLED", True) and float(getattr(C, "AI_CLOSE_MAX_ABS_R", 0.3) or 0) > 0 else ""))
    dist_rule = (f"收盘必须在 EMA20 顺势一侧、且距离至少 {C.ENTRY_MIN_EMA_DIST_ATR:g} 个 ATR（贴着均线或缠绕区不做）。"
                 if float(C.ENTRY_MIN_EMA_DIST_ATR or 0) > 0 else
                 "收盘在 EMA20 顺势一侧即可，当前方案不强制最小距离（距 EMA 0.3ATR 的硬门槛已关闭）。")
    text = (DECIDE_SYSTEM
            .replace("{MIN_TP1_ATR}", f"{C.MIN_TP1_ATR:g}")
            .replace("{ENTRY_TREND_MIN_SCORE}", f"{C.ENTRY_TREND_MIN_SCORE:g}")
            .replace("{ENTRY_HTF_MIN_SCORE}", f"{C.ENTRY_HTF_MIN_SCORE:g}")
            .replace("{ENTRY_MIN_EMA_SLOPE_ATR}", f"{C.ENTRY_MIN_EMA_SLOPE_ATR:g}")
            .replace("{ENTRY_MIN_EMA_DIST_ATR}", f"{C.ENTRY_MIN_EMA_DIST_ATR:g}")
            .replace("3. 价格位置：收盘必须在 EMA20 顺势一侧、且距离至少 "
                     f"{C.ENTRY_MIN_EMA_DIST_ATR:g} 个 ATR（贴着均线或缠绕区不做）。",
                     "3. 价格位置：" + dist_rule)
            .replace("{ENTRY_STOP_MIN_DIST_ATR}", f"{C.ENTRY_STOP_MIN_DIST_ATR:g}")
            .replace("{BREAKOUT_RULE}", breakout_rule)
            .replace("{PRIOR_TOUCH_RULE}", prior_touch_rule)
            .replace("{ENTRY_MAX_CHASE_ATR}", f"{C.ENTRY_MAX_CHASE_ATR:g}")
            .replace("{CHASE_RULE}", chase_rule)
            .replace("{ENTRY_RANGE_STOP_MIN_DIST_ATR}", f"{C.ENTRY_RANGE_STOP_MIN_DIST_ATR:g}")
            .replace("{ENTRY_RANGE_MIN_WIDTH_ATR}", f"{C.ENTRY_RANGE_MIN_WIDTH_ATR:g}")
            .replace("{ENTRY_LIMIT_RULE}", limit_rule)
            .replace("{ENTRY_LIMIT_STABLE_CLOSE_POS}", f"{getattr(C, 'ENTRY_LIMIT_STABLE_CLOSE_POS', 0.5):g}")
            .replace("{CLOSE_ACTION_RULE}", close_rule)
            .replace("{CLOSE_GUARD_NOTE}", close_guard_note)
            .replace("{TRAIL_START_PROFIT_R}", f"{C.TRAIL_START_PROFIT_R:g}")
            .replace("{TRAIL_BUFFER_R}", f"{C.TRAIL_BUFFER_R:g}")
            .replace("{TRAIL_MIN_STEP_R}", f"{C.TRAIL_MIN_STEP_R:g}")
            .replace("{TRAIL_CLAMP_MIN_STEP_R}", f"{C.TRAIL_CLAMP_MIN_STEP_R:g}")
            .replace("{EMA_FLAT_SLOPE_ATR}", f"{C.EMA_FLAT_EXIT_SLOPE_ATR:g}")
            .replace("{EMA_FLAT_LOOKBACK}", f"{C.EMA_FLAT_EXIT_LOOKBACK:g}")
            .replace("{WEAK_TRIM_REJECTION_WICK_ATR}", f"{C.WEAK_TRIM_REJECTION_WICK_ATR:g}")
            .replace("{WEAK_TRIM_STRUCT_BARS}", f"{C.WEAK_TRIM_STRUCT_BARS:g}")
            .replace("{WEAK_TRIM_MIN_R}", f"{C.WEAK_TRIM_MIN_R:g}")
            .replace("{WEAK_TRIM_FRAC}", f"{C.WEAK_TRIM_FRAC:g}")
            .replace("{SMALL_TF_EXIT_BARS}", f"{C.SMALL_TF_EXIT_BARS:g}")
            .replace("{SMALL_TF_EXIT_MIN_R}", f"{C.SMALL_TF_EXIT_MIN_R:g}")
            .replace("{PENDING_CANCEL_BARS}", f"{C.PENDING_CANCEL_BARS:g}")
            .replace("{PENDING_MAX_PLACEMENTS}", f"{C.PENDING_MAX_PLACEMENTS:g}")
            .replace("{PENDING_CANCEL_COOLDOWN_BARS}", f"{C.PENDING_CANCEL_COOLDOWN_BARS:g}"))
    if not getattr(C, "ENTRY_HTF_FILTER_ENABLED", True):
        text = text.replace(
            "大周期（程序按主周期自动对应的上一级周期计算，主周期不同时大周期也会变，具体见【客观指标】里的大周期标签）的趋势条件也必须本方满足至少 "
            f"{C.ENTRY_HTF_MIN_SCORE:g}/6；大周期趋势相反/不确认时不做逆势单（大周期数据不足时不拦）。",
            "大周期只作方向参考，当前方案不强制大周期趋势分门槛（大周期反向时也不由程序拦截）；仍建议优先顺势、别逆大周期强趋势。")
    if not getattr(C, "AI_CLOSE_ENABLED", True):
        text = (text
                .replace("注意：持仓时可以用 close 按当前收盘价主动平仓（实盘按市价平掉真实持仓），"
                         "也可以挂反向平仓触发单、移动止损、止盈/止损或到时间自动出场。",
                         "注意：本方案不能用 close 主动平仓，持仓时靠反向平仓触发单、移动止损、"
                         "止盈/止损或到时间自动出场。")
                .replace("用 close 按当前收盘价主动平仓；也可以用 modify 把止损上移/下移保护到更有利的位置，"
                         "或用反向平仓触发单防守离场。",
                         "用 modify 把止损上移/下移保护到更有利的位置，或用反向平仓触发单防守离场；"
                         "本方案不能 close 主动平仓。"))
    return _system_with_seed(text)


CARDS_BLOCK_HEADER = ("【历史案例：按当前行情特征（趋势条件/EMA斜率/距均线/区间位置）挑选的相似结构；"
                      "按动作相对不动的模拟净差评估，不把整局盈亏归给单步。"
                      "旧例贡献未知；各步净差不可相加，也不保证重现。"
                      "重点参考案例的结构、入场时机与止损保护；不要照搬案例价位，也不要因为卡里做多就机械做多，先按当前客观指标过滤。】\n")


def cards_text_block(cards_text: str) -> str:
    """把经验卡包装成独立的稳定消息（内容原样，不摘要、不压缩）。"""
    return (CARDS_BLOCK_HEADER + cards_text) if cards_text else ""


def h1_frame(m15_close_time: int) -> pd.DataFrame:
    """当前决策可见的、已收盘的大周期 K 线。"""
    return D.h1_closed_before(m15_close_time, C.H1_CONTEXT_BARS)


def h1_last_time(m15_close_time: int) -> int | None:
    h = h1_frame(m15_close_time)
    return int(h["time"].iloc[-1]) if len(h) else None


def _tail_lines(text: str, n: int) -> str:
    """保留表头 + 最后 n 行（在完整窗口上算完 CVD/列对齐后再裁）。"""
    lines = text.splitlines()
    if not lines:
        return ""
    n = max(1, n)
    return "\n".join([lines[0]] + lines[-n:])


def bars_delta_text(df: pd.DataFrame, since_time: int | None, *,
                    include_flow: bool = True) -> tuple[str, int | None]:
    """只发 since_time 之后的新 K 线；CVD 仍在完整窗口上算，避免增量段归零。"""
    if df is None or len(df) == 0:
        return "", since_time
    seg = df if since_time is None else df[df["time"] > since_time]
    if len(seg) == 0:                 # 同一根重复决策：仍把最新一根带上
        seg = df.tail(1)
    full = _bars_core(df, include_flow=include_flow)
    return _tail_lines(full, len(seg)), int(df["time"].iloc[-1])


def h1_delta_text(m15_close_time: int, since_time: int | None, *,
                  include_flow: bool = True) -> tuple[str, int | None]:
    h = h1_frame(m15_close_time)
    if len(h) == 0:
        return "", since_time
    seg = h if since_time is None else h[h["time"] > since_time]
    if len(seg) == 0:
        return "", since_time
    full = _bars_core(h, include_flow=include_flow)
    return _tail_lines(full, len(seg)), int(h["time"].iloc[-1])


def build_decide_delta(ctx: pd.DataFrame, state_text: str, min_tp1_pts: float = 0.0,
                       atr: float = 0.0, extra: str = "", *,
                       since_time: int | None = None, h1_since_time: int | None = None,
                       bar_no: int | None = None, pivots_text: str | None = None,
                       extra_repeat: bool = False, pivots_repeat: bool = False,
                       state_repeat: bool = False,
                       extra_cleared: bool = False, pivots_cleared: bool = False,
                       include_flow: bool = True,
                       snapshot_text: str = "") -> tuple[str, int | None, int | None]:
    """增量决策消息：只发新 K 线/新 H1/状态变化，经验卡和较早走势靠上文。

    辅助数据、CVD 波段、持仓状态和上一根完全相同的时候只写“同前”，不再重复发，
    进一步减少每根新增的 token。返回 (user 文本, 新的 last_bar_time, 新的 last_h1_time)。
    """
    base, high = C.BASE_TF_LABEL, C.HIGH_TF_LABEL
    m15_close = int(ctx["time"].iloc[-1]) + C.BASE_TF_SEC
    h1_txt, new_h1 = h1_delta_text(m15_close, h1_since_time, include_flow=include_flow)
    bar_txt, new_t = bars_delta_text(ctx, since_time, include_flow=include_flow)
    step = f"第{bar_no}根" if bar_no else "新一根"
    parts = [f"【续：{step}】经验卡和较早的 K 线都在上文，下面只列新增数据。"
             f"决策要求、动作规则和 JSON 格式与上文相同。"]
    if min_tp1_pts > 0:
        parts.append(f"【硬性要求】若下单，TP1 距入场至少 {fmt_price(min_tp1_pts)} 点"
                     f"（当前 ATR≈{fmt_price(atr)}，={C.MIN_TP1_ATR:g} 个 ATR）。不够会被打回重挑。")
    if h1_txt:
        parts.append(f"【新收盘的大周期 {high}】\n{h1_txt}")
    if state_repeat:
        parts.append("【当前持仓/挂单状态】同前（没有变化）")
    else:
        parts.append("【当前持仓/挂单状态】\n" + state_text)
    if extra_repeat:
        if extra:
            parts.append("【辅助数据】同前（与上一根相同）")
    elif extra:
        parts.append("【辅助数据（订单流/期权/挂单墙/成交量分布，参考，不是规则）】\n" + extra)
    elif extra_cleared:
        # 上一根有、这一根没了：必须明确说，否则模型会以为旧数据还成立
        parts.append("【辅助数据】本根没有提供（上一根那份已不适用，不要沿用）")
    if include_flow:
        if pivots_repeat:
            if pivots_text:
                parts.append("【当前周期近期波段与 CVD 对照】同前（与上一根相同）")
        else:
            pv_txt = pivots_text if pivots_text is not None else cvd_pivots_text(ctx, C.CONTEXT_BARS)
            if pv_txt:
                parts.append(f"【当前周期 {base} 近期波段与 CVD 对照（序号与上文 K 线一致，参考，不是规则）】\n" + pv_txt)
            elif pivots_cleared:
                parts.append("【当前周期近期波段与 CVD 对照】本根没有提供（上一根那份已不适用，不要沿用）")
    if snapshot_text:
        parts.append(snapshot_text)
    parts.append(f"【{base} 新增 K 线（最后一条为最新）】\n{bar_txt}")
    parts.append("只输出一个 JSON，不要任何别的文字。")
    return "\n\n".join(parts), new_t, new_h1


def build_decide_prompt(ctx: pd.DataFrame, state_text: str, cycle: str,
                        cards_text: str, min_tp1_pts: float = 0.0,
                        atr: float = 0.0, extra: str = "", *, include_flow: bool = True,
                        snapshot_text: str = "") -> tuple[str, str]:
    """每次把全部 seed 资料放进 system，让模型自己判周期。
    cycle 只用于选经验卡（卡仍按模型上一根报告的周期发）。"""
    base, high = C.BASE_TF_LABEL, C.HIGH_TF_LABEL
    system = decide_system()
    parts = []
    if min_tp1_pts > 0:
        # 程序已算好 TP1 最小点距，直接告诉 AI。
        parts.append(f"【硬性要求】若下单，TP1 距入场至少 {fmt_price(min_tp1_pts)} 点"
                     f"（当前 ATR≈{fmt_price(atr)}，={C.MIN_TP1_ATR:g} 个 ATR）。不够会被打回重挑。")
    if cards_text:
        parts.append((CARDS_BLOCK_HEADER + cards_text).rstrip("\n"))
    m15_close = int(ctx["time"].iloc[-1]) + C.BASE_TF_SEC
    h1 = h1_text(m15_close, include_flow=include_flow)
    if h1:
        parts.append(f"【大周期 {high}（已收盘，定大方向；0=最新已收盘的K线）】\n" + h1)
    parts.append("【当前持仓/挂单状态】\n" + state_text)
    if extra:      # 辅助数据放在最新 K 线之前，最新行情仍然在最底部（注意力最高的位置）
        parts.append("【辅助数据（订单流/期权/挂单墙/成交量分布，参考，不是规则）】\n" + extra)
    if include_flow:
        pv_txt = cvd_pivots_text(ctx, C.CONTEXT_BARS)
        if pv_txt:
            parts.append(f"【当前周期 {base} 近期波段与 CVD 对照（序号与下方 K 线一致，参考，不是规则）】\n" + pv_txt)
    if snapshot_text:
        parts.append(snapshot_text)
    parts.append(f"【当前周期 {base}（0=最新）】\n" + bars_to_text(ctx, C.CONTEXT_BARS, include_flow=include_flow))
    user = "\n\n".join(parts)
    return system, user


def state_to_text(state) -> str:
    if state.position is not None:
        p = state.position
        close_note = "；结构破坏可 close 平仓" if getattr(C, "AI_CLOSE_ENABLED", True) else ""
        text = (f"持仓: {p.side} 入场{fmt_price(p.entry)} 止损{fmt_price(p.sl)} "
                f"tp1={fmt_price(p.tp1)} tp2={fmt_price(p.tp2)} "
                f"{'(TP1已平半仓，剩半仓止损可向盈利方向移动，可延伸TP2' + close_note + ')' if p.half_closed else '(止损可向盈利方向移动、不能放宽；TP1 平半仓后会自动移到入场价；可延伸TP1或TP2' + close_note + ')'}")
        if getattr(p, "trimmed", False):
            text += f"；已按均线走平信号减仓（累计已平 {p.closed_fraction * 100:.0f}%，剩余止损保本）"
        if state.pending is not None and state.pending.side != p.side:
            o = state.pending
            text += (f"\n已挂反向平仓单: {o.kind} {o.side} 触发价{fmt_price(o.entry)}"
                     "（触及即平仓结束本局，不开新仓；可 cancel 撤销或重下反向单改价）")
        return text
    if state.pending is not None:
        o = state.pending
        return (f"挂单: {o.kind} {o.side} 入场{fmt_price(o.entry)} 止损{fmt_price(o.sl)} "
                f"tp1={fmt_price(o.tp1)} tp2={fmt_price(o.tp2)}")
    return "空仓，无挂单。"
