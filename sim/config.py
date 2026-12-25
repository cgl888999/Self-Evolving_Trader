"""全局配置。改默认规则就改这里。"""
import datetime as _dt
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 可写数据目录。默认就是仓库根目录（行为不变）；打包成 exe 后由启动器用
# CGL_DATA_DIR 指到 exe 同级的 data 目录，避免往只读的安装目录里写。
import os as _os
DATA_DIR = Path(_os.environ.get("CGL_DATA_DIR") or ROOT)

# 同时监控多个市场（多品种 × 多周期）。每路都会独立跑 AI 并发下单，注意模型费用与保证金。
MULTI_MARKET_ENABLED = True

# 数据路径
M15_PATH = Path(r"D:\MT5_K线数据\XAUUSD_M15.parquet")
H1_PATH = Path(r"D:\MT5_K线数据\XAUUSD_H1.parquet")
TICK_DIR = Path(r"D:\MT5_tick数据\tickmonths")
TICK_PRICE_SCALE = 100.0        # tick 里的 bid_p/ask_p 要除以这个数

# 产物路径
SEED_DIR = ROOT / "knowledge" / "seed"
CARDS_DIR = DATA_DIR / "knowledge" / "cards"
EPISODES_DIR = DATA_DIR / "episodes"
EPISODES_CSV = ROOT / "episodes.csv"

# 市场周期（五类）
CYCLES = ["极速上涨", "极速下跌", "上涨通道", "下跌通道", "震荡区间"]

# ---- 周期配置 ----
# 当前周期(主图,逐根决策) 与 大周期(定方向) 的秒数与标签。
#
# 多市场并行时，每个市场的 AI 线程用的周期不一样：A 市场 5m、B 市场 1h 会同时跑。
# 所以这四个值**必须是线程内独立**的，不能是进程全局，否则会把别的市场的周期串进来。
# 用模块级 __getattr__ 做代理，读取处照旧写 C.BASE_TF_LABEL，不用改。
import threading as _threading

_tf_local = _threading.local()
_TF_DEFAULTS = {"BASE_TF_SEC": 900, "HIGH_TF_SEC": 3600,
                "BASE_TF_LABEL": "M15", "HIGH_TF_LABEL": "H1",
                "PRICE_DIGITS": 2}


def __getattr__(name):
    if name in _TF_DEFAULTS:
        return getattr(_tf_local, name, _TF_DEFAULTS[name])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def set_price_digits(digits):
    """设置当前线程的报价小数位（MT5 symbol_info.digits）。

    和周期一样必须线程内独立：多市场并行时 EURUSD(digits=5) 与 XAUUSD(digits=2)
    各用各的精度。None/非法值回退默认 2。返回实际生效的位数。
    """
    try:
        d = int(digits)
    except (TypeError, ValueError):
        d = _TF_DEFAULTS["PRICE_DIGITS"]
    _tf_local.PRICE_DIGITS = max(0, min(8, d))
    return _tf_local.PRICE_DIGITS

# 当前周期 -> 自动配的大周期（币安 interval 名）
TF_PAIR = {
    "1m": "15m", "5m": "30m", "15m": "1h", "30m": "2h", "1h": "4h", "4h": "1d",
}
TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
              "2h": 7200, "4h": 14400, "1d": 86400}

def set_timeframe(base_interval: str):
    """切周期：只在**当前线程**生效（多市场并行时各线程各用各的周期）。"""
    high_interval = TF_PAIR.get(base_interval, "1h")
    _tf_local.BASE_TF_SEC = TF_SECONDS[base_interval]
    _tf_local.HIGH_TF_SEC = TF_SECONDS[high_interval]
    _tf_local.BASE_TF_LABEL = base_interval
    _tf_local.HIGH_TF_LABEL = high_interval
    return high_interval

# 预设品种（也可手动输入，程序会去币安核对）
PRESET_SYMBOLS = ["XAUUSDT", "XAGUSDT", "BTCUSDT", "ETHUSDT", "SOLUSDT"]

def _load_dates(path):
    """本地 JSON：train_end、sample_start、sample_end，均为 YYYY-MM-DD（UTC）。
    未设置时使用全部历史数据，不划出独立测试期。
    """
    if not path.exists():
        return 2**63 - 1, -(2**63), 2**63 - 1
    dates = json.loads(path.read_text(encoding='utf-8-sig'))
    def timestamp(key):
        day = _dt.date.fromisoformat(dates[key])
        return int(_dt.datetime.combine(day, _dt.time(), _dt.timezone.utc).timestamp())
    start, end = timestamp('sample_start'), timestamp('sample_end')
    if start >= end:
        raise ValueError('sample_start 必须早于 sample_end')
    return timestamp('train_end'), start, end


TRAIN_END, SAMPLE_START, SAMPLE_END = _load_dates(Path(__file__).with_name('local_dates.json'))
TEST_START = TRAIN_END

# 一局参数
WARMUP_BARS = 200               # AI 开局先看多少根（给出上下价和周期）
MAX_BARS = 80                   # 碰到区间后，一局最多走多少根
ATR_PERIOD = 14
ATR_MULT = 0.75                 # 区间宽度 = 上/下价 ± ATR_MULT * ATR（默认各 0.75 ATR，总带宽 1.5 ATR）
MIN_TP1_ATR = 3.0               # TP1 距入场至少这么多个 ATR；不够则打回让 AI 重选（用户定：3 个 ATR）
MAX_TP1_RETRY = 2               # TP1 不够时最多重试几次；仍不够则保持 AI 的决策
ZONE_LEAVE_ATR = 1.0            # 价格离区间超过这么多 ATR 且无单无仓 -> 结束
CONTEXT_BARS = 100              # 每次决策给 AI 看的 M15 K 线根数（也是经验卡里存的根数）
H1_CONTEXT_BARS = 80            # 每次决策给 AI 看多少根"已收盘"的 H1（大周期，防未来函数）
MAX_CONCURRENT_AI = 0           # 同时执行 AI 分析的最大数量；0 = 不限制（多市场时其余排队等名额）
# 多个市场同一时刻收盘（整点：5m/15m/30m/1h 一起收）时，先把要分析的攒进队列的等待窗口。
# 行情轮询周期是 1.5 秒，窗口取 1.5 秒能把同一刻收盘的各市场都收进同一个队列；
# 排队按周期从小到大：5m 先分析，然后 15m、30m、1h……0 = 不等，谁先到谁先抢。
AI_QUEUE_BATCH_SEC = 1.5

# 换区间：价格走远时让 AI 重新给上下价
REZONE_LEAVE_ATR = 2.0          # 收盘离开当前区间这么多 ATR（且无单无仓）-> 换区间
MAX_REZONE = 3                  # 一局最多换几次区间，超过则结束（未成交）

# 跳过（AI 判铁丝网/没机会，主动快进 N 根再重判）
SKIP_MIN = 5                    # AI 给的跳过根数下限（夹住）
SKIP_MAX = 50                   # 上限
MAX_SKIP = 5                    # 一局最多跳几次，超过则作废

# 经验卡
CARDS_PER_SIDE = 30            # 发卡：盈利最多30 + 亏损最多30（不随机抽，发现有的）
CARD_WIN_R = 0.0                # R > 这个值 = 赢卡
CARD_LOSS_R = 0.0              # R < 这个值 = 亏卡（R==0 不发）
CARDS_CROSS_SYMBOL = True       # 经验卡是通用卡：所有会话共用同一卡池，选卡不看品种/周期；关掉才按品种+周期严格隔离
CARD_REFRESH_BARS = 120         # 卡片冻结多少根再重选；大于一局最大根数 = 整局冻结，新局再选（0=每根重选）
CARD_PROMPT_BARS = 12           # 发给模型的当前周期 K 线根数（默认截到最近 12 根，省 token）
CARD_PROMPT_H1_BARS = 8         # 发给模型的大周期 K 线根数（默认只发最近 8 根）
CARD_PROMPT_REASON = 350        # 理由截断字数（平均原 650 字，截到 350）
CARD_PROMPT_AFTER = 200         # “之后发生”截断字数
# 每局抽卡去重：入场合约最多保留几张（不同 setup 才算），modify/cancel 各最多几张
CARD_ENTRY_MAX_PER_EPISODE = 2
CARD_MODIFY_MAX_PER_EPISODE = 2
CARD_CANCEL_MAX_PER_EPISODE = 1
# 发卡时同一来源局最多发几张（0=不限），避免单局重复卡占满名额
CARD_MAX_PER_EPISODE_IN_PROMPT = 2
# 发卡动作类型配额（每侧赢/亏各自按比例分配，0=不启用均衡）：
# 入场卡(place_stop/place_limit) 至少占 55%，modify 约 30%，cancel 约 15%；
# 同一动作内再按行情趋势/方向(setup)尽量分散，避免全是同一种情况的卡。
CARD_MIX_ENTRY_RATIO = 0.55
CARD_MIX_MODIFY_RATIO = 0.30
CARD_MIX_CANCEL_RATIO = 0.15
# 入场卡内部：place_stop 与 place_limit 每种至少几张（有的话）
CARD_MIN_LIMIT_CARDS = 1
# 同一趋势方向(setup.trend)在一个动作配额内最多占的比例（0=不限）
CARD_MAX_TREND_SHARE = 0.6

# 提示词增量模式：一局内把完整卡片和起始行情只发一次，之后每根只追加新数据。
# 前缀保持不变，DeepSeek 的前缀缓存可以覆盖卡片和全部历史；卡片内容不压缩、不摘要。
PROMPT_DELTA_MODE = True
# 提高前缀缓存命中：不再按固定 10 根强制全量重置，只按 token 预算重置。
# 实测 1 token ≈ 1.66 字符（3 局 26936 token 对应 44700 字符）。单个会话上限约 1M token，
# 这里把增量上下文预算限制到 80 万 token（再留 20 万给回复/重试余量）。
PROMPT_DELTA_RESET_BARS = 0      # 0 = 不按根数重置，交给 token 预算控制
PROMPT_DELTA_MAX_TOKENS = 800000  # 会话上下文 token 上限（估算值），超过才强制全量重置
PROMPT_DELTA_CHARS_PER_TOKEN = 1.66  # 字符→token 估算比例（基于实测）
PROMPT_DELTA_MAX_CHARS = 1400000  # 字符硬兜底（≈84 万 token，防止字符/token 比例异常）
PROMPT_DELTA_MAX_GAP_BARS = 10   # 断档超过这么多根：下一次全量分析、不带旧对话；不超过则增量补齐
PROMPT_SESSION_RESET = True      # 每个交易日开盘后第一次决策：新会话、全量发送、不带旧对话

# 入场过滤（程序硬性拦截：不满足就不让挂新单；只拦空仓开新单，不拦持仓后的反向平仓单）。
# 依据实盘 80 笔带标签交易：顺势方向上 EMA20 斜率>=0.5ATR 的 TP1 命中率 38%、
# 斜率<=0 只有 16%；距 EMA20 <0.5ATR 只有 8%；趋势六条件本方>=4/6 比不足时更高。
# 黄金 15m 10 局多方案回测综合第一（S4_loose_entry）采用放宽阈值：趋势≥3/6、斜率/距离/突破距离≥0.3。
ENTRY_FILTER_ENABLED = True
# 趋势方向：在“突破前5根极值”已经确认趋势/突破后，降低趋势分与斜率门槛以增加入场概率；
# 复盘（当前完整方案，含时间止损/挂单规则）：19 笔 73.7% +13.97R →
# 26/31 笔约 73%/68%、+17.0/+17.4R；距 EMA20 保持 0.3 不动。
ENTRY_TREND_MIN_SCORE = 1          # 趋势六条件里本方至少满足几项（降低以增加交易笔数）
ENTRY_MIN_EMA_SLOPE_ATR = 0.0      # EMA20 斜率门槛（0=不拦截，由突破前5根极值承担强度确认）
ENTRY_MIN_EMA_DIST_ATR = 0.0       # 收盘距 EMA20 门槛（0=不拦截；复盘 0.3→0 订单 29→35、总R还小幅上升）
# 突破单入场价必须比当前收盘顺势再远至少这么多 ATR：贴着脸的“微突破”假突破概率高
# （实盘 80 笔统计：入场距收盘 >=0.7ATR 命中率 41%，<0.3ATR 只有 14~18%；S4: 0.3）。
ENTRY_STOP_MIN_DIST_ATR = 0.2      # 突破单入场距收盘最小 ATR（0.3→0.2，复盘订单 35→38）
# 是否允许空仓新挂限价单 place_limit。实盘 80 笔统计里限价单 TP1 命中率只有 16%（突破单 30%），
# S4 回测里唯一一笔限价单也亏 -0.73R；实验方案 S9_stop_only 会把它设为 False 只允许突破单。
ENTRY_ALLOW_LIMIT = True
# 是否允许 AI 用 close 主动平仓。实盘/回测汇总里主动平仓目前全部是亏损离场（会拉低胜率），
# 实验方案 S12_no_close 会设为 False 只靠止盈/止损/移动止损/反向平仓触发单出场。
AI_CLOSE_ENABLED = True
# 主动平仓（close）的防守限制：只允许在浮盈/浮亏不超过该 R 倍数、且最近 2 根是连续反向 K 线时使用。
# 依据：之前回测里 4 笔主动平仓全部亏损（ep3 -0.78R、ep4 -0.97R、ep9 -0.73R），只有 ep6 -0.10R 算及时防守；
# 深度浮亏交给止损/移动止损，明显浮盈交给移动止损/止盈。0 = 不限制幅度。
AI_CLOSE_MAX_ABS_R = 0.3
AI_CLOSE_REQUIRE_REVERSAL = True
# 大周期趋势确认（主周期的上一级周期：15m→H1、5m→30m、1h→4h、4h→1d 等，由 C.HIGH_TF_LABEL 动态决定，
# 不是写死 H1）：做多/做空时大周期六条件本方也必须至少满足 ENTRY_HTF_MIN_SCORE/6；
# 大周期数据不足（比如测试的小样本/历史还没攒够）时不拦截。
# 用户选择“保守：只开大周期确认”方案（2026-12-25）。复盘 149 笔已结算实盘（当前规则保留 71 笔）：
#   关闭：71 笔 64.8% 胜率、总R +38.79R、盈亏比 1.59、PF 3.05、最大回撤 -3.99R、最长连亏 4 笔；
#   开启 ≥3/6：51 笔 72.5% 胜率、总R +35.20R、盈亏比 1.58、PF 4.51、最大回撤 -1.93R、最长连亏 2 笔。
# 胜率/PF 更高、回撤减半，代价是笔数约 -28%、总R -3.6R。
ENTRY_HTF_FILTER_ENABLED = True
ENTRY_HTF_MIN_SCORE = 3           # 大周期六条件本方至少满足 3/6（仅开关为 True 时生效）
# 顺势突破必须真正突破前面的 K 线（复盘：最终 33 笔里，place_stop 入场价高于前 5 根高点的单子
# 胜率/盈亏比明显更高；11 笔 9 胜 +12.22R、盈亏比 4.41，其余 22 笔几乎不赚）。
# 规则：place_stop 做多入场价必须高于前 5 根最高价至少该 ATR 倍数；做空低于前 5 根最低价至少该倍数；
# 限价单不受此条限制。0 = 不要求突破前 5 根极值。
# 当前按用户要求去掉“突破前5根极值”的硬性限制（False=不拦截 place_stop；阈值保留供 A/B）
ENTRY_BREAKOUT_FILTER_ENABLED = False
ENTRY_BREAKOUT_MIN_PRIOR_ATR = 0.25  # 仅开关为 True 时生效
# 入场价位前 N 根 K 线“触位拒绝”过滤：
# 如果入场价在最近 ENTRY_PRIOR_TOUCH_BARS 根内曾被触及（high/low 距入场价 ±ENTRY_PRIOR_TOUCH_ATR 内），
# 且触及当根收盘反向收回至少 ENTRY_PRIOR_TOUCH_REJECT_ATR（做多：冲高触及后回落收低；
# 做空：探底触及后反弹收高），说明该位置阻力/支撑已被验证有效，程序拒绝在同一位置重复挂单。
# 复盘（当前放宽配置 52 笔）：去掉这类订单后 31 笔、胜率 74%、总R +21.84R、回撤 -2.74R
# （原 52 笔 57.7%、+14.80R、回撤 -6.37R）。
ENTRY_PRIOR_TOUCH_FILTER_ENABLED = True
ENTRY_PRIOR_TOUCH_BARS = 10       # 回看前面最近 10 根 K 线（原 30）
ENTRY_PRIOR_TOUCH_ATR = 0.15      # 入场价 ±0.15 ATR 内算触及（原 0.1）
ENTRY_PRIOR_TOUCH_REJECT_ATR = 0.2
# 追单限制：最近 3 根已沿交易方向走 >= ENTRY_MAX_CHASE_ATR 个 ATR 时禁止新开仓（突破/限价都拦），
# 避免在急跌/急拉末端接飞刀或追高（ep9 入场前 3 根已走 3.27 ATR）。
# 复盘：已有“突破前5根极值”确认趋势/突破后，把追单上限从 2.0 放宽到 3.0 可以多接回
# 强趋势确认单（DAX +2.14R）：18→19 笔、胜率 72.2%→73.7%、总R +11.83→+13.97R、
# 盈亏比 1.76→1.87、回撤不变；再放宽到 10 只多 2 笔但胜率/回撤变差。
ENTRY_MAX_CHASE_ATR = 0.0        # 0 = 关闭追单上限（用户要求：关闭追单限制以增加订单）
# 限价单过度延伸保护：|收盘距 EMA20| >= ENTRY_LIMIT_MAX_EXT_ATR 时禁止 place_limit（0=不限）。
ENTRY_LIMIT_MAX_EXT_ATR = 2.0
# 回调限价单企稳要求：place_limit 是“等回调到位再进”，必须等价格在决策K线上企稳才允许挂：
# 做多要求最新已收盘K线收在当根振幅上半区（last_close_pos >= 0.5），做空要求收在下半区（<=0.5）；
# 还在收最低/最高的趋势K线里直接挂限价单属于“接飞刀”。复盘：历史 26 笔限价单里满足企稳的
# 13 笔合计 +2.48R，不满足的 13 笔 -5.66R；当前规则保留的 11 笔里满足的 5 笔 +5.88R，
# 不满足的 6 笔 -0.38R。
ENTRY_LIMIT_REQUIRE_STABLE = True
ENTRY_LIMIT_STABLE_CLOSE_POS = 0.5
# 震荡区间里的突破单额外要求：入场价距收盘至少 ENTRY_RANGE_STOP_MIN_DIST_ATR 个 ATR；
# 最近 10 根高低区间宽度 < ENTRY_RANGE_MIN_WIDTH_ATR 个 ATR 的窄区间/铁丝网禁止挂突破单。
# 复盘回放：0.5 会误杀 S4 最好的一单 ep8（+1.96R，AI 判为震荡区间但 H1 6/6 强共振、回踩后启动，
# 入场距收盘 0.44 ATR），所以取 0.4 的温和收紧；普通突破单仍是 0.3。
ENTRY_RANGE_STOP_MIN_DIST_ATR = 0.4
ENTRY_RANGE_MIN_WIDTH_ATR = 1.2
# “大周期定趋势、小周期做交易”：小周期行情在成交后规定根数内必须见分晓，不能无限死拿。
# 规则：成交后第 SMALL_TF_EXIT_BARS 根已收盘 K 线时，按收盘价浮盈仍低于 SMALL_TF_EXIT_MIN_R
# （包括亏损、横盘）→ 程序自动按收盘价平仓（小周期时间止损）；已经走出来的单子继续靠
# 移动止损/止盈拿。依据 episodes_live 复盘：37 笔保留单中 N=10/0.25R 可把胜率 54%→62%、
# 总R +10.49→+13.11R、最大回撤 -4.69→-3.34R；硬性最多持仓 N 根会砍掉大趋势盈利单，
# 因此默认只做“到期不达标离场”，硬上限 SMALL_TF_HARD_EXIT_BARS 默认 0 关闭。
# 均线走平 + 确认信号 → 只减仓一部分（先保住一部分利润），再看行情决定继续持有还是全平。
# 触发（三条同时，不管有没有到 TP1）：
# 1) EMA20 顺势斜率走平/转弱：最近 EMA_FLAT_EXIT_LOOKBACK 根斜率 <= EMA_FLAT_EXIT_SLOPE_ATR 个 ATR；
# 2) 明显拒绝K线 或 破结构K线：多单上影 >= WEAK_TRIM_REJECTION_WICK_ATR 个 ATR 且收盘在当根振幅
#    下半区；或收盘跌破前 WEAK_TRIM_STRUCT_BARS 根最低价（空单镜像：下影+收上半区 / 升破前高）；
# 3) 当前收盘浮盈 >= WEAK_TRIM_MIN_R（只在有浮盈时保护利润，浮亏时不动）；
# 动作：按收盘价平掉当前剩余仓位的 WEAK_TRIM_FRAC（默认 50%），剩余止损收到入场价保本；
# 每局最多减仓一次（WEAK_TRIM_ONCE），之后剩余仓位继续按 TP1/TP2/移动止损/AI 决策管理；
# 若之后收盘跌回 EMA20 另一侧（已 TP1 平半仓或已减仓过），按“跌破均线离场”全平。
# 回放（HTF 过滤后 50 笔，wick0.5ATR/前3根结构/min0.3R/减剩余50%）：6 笔触发，胜率 72%→72%、
# 总R 33.14→32.62R、盈亏比 1.55→1.53、最大单亏 -1R 不变（基本中性，远好于“走平就直接全平”）。
EMA_FLAT_EXIT_ENABLED = True        # EMA 相关自动出场总开关（减仓 + 跌破均线全平）
EMA_FLAT_EXIT_SLOPE_ATR = 0.1       # 顺势 EMA20 最近5根斜率 <= 该 ATR 倍数视为走平
EMA_FLAT_EXIT_LOOKBACK = 5
WEAK_TRIM_ENABLED = True
WEAK_TRIM_ONCE = True               # 每局只减仓一次（之后看行情/AI/其他规则决定继续或全平）
WEAK_TRIM_MIN_R = 0.3               # 收盘浮盈至少这么多 R 才考虑减仓（保住的是利润）
WEAK_TRIM_FRAC = 0.5                # 减掉当前剩余仓位的比例
WEAK_TRIM_REJECTION_WICK_ATR = 0.5  # 明显拒绝K线：影线至少这么大（ATR 倍数）+ 收盘回到逆势半边
WEAK_TRIM_STRUCT_BARS = 3           # 破结构K线：收盘跌破前 N 根最低价（空头升破前 N 根最高价）
EMA_FLAT_EXIT_LOSE_EMA = True       # 已 TP1 平半仓/已减仓后，收盘跌回 EMA20 另一侧 → 全平剩余

SMALL_TF_EXIT_ENABLED = True
SMALL_TF_EXIT_BARS = 15          # 成交后到达/越过第 N 根已收盘 K 线时检查一次（原 10 → 15）
SMALL_TF_EXIT_MIN_R = 0.5        # 到期时收盘浮盈 < 0.5R 就离场；>= 0.5R 留给移动止损/止盈（原 0.25）
SMALL_TF_HARD_EXIT_BARS = 0      # 可选硬性持仓上限（根数，0=不限制）

# 挂单频率限制（防止 AI 反复挂撤、白烧调用）：
# 挂单被主动撤单或超时后 PENDING_CANCEL_COOLDOWN_BARS 根内不得再挂同方向开仓单；
# 单局最多提交 PENDING_MAX_PLACEMENTS 次空仓开仓挂单（0=不限）。
PENDING_CANCEL_COOLDOWN_BARS = 4
PENDING_MAX_PLACEMENTS = 8          # 复盘：3 会误伤多笔 4 次以上调整后成交的盈利单；8 + 冷却4 平衡降频与收益
# 按品种适配的止损/ATR 规则（见 sim/symbol_rules.py）：开关 + 表在模块里维护。
# 引擎对最终止损 |entry - sl| / ATR 校验是否落在该品种允许范围内，提示词也会给出该品种参考范围。
SYMBOL_ATR_RULES_ENABLED = True

# 移动止损的节奏（盈利后慢慢上移，不要过早/过频把赢单砍成小赚）：
# - 浮盈不足 TRAIL_START_PROFIT_R 不动止损；
# - 新止损最多锁住「当前浮盈 - TRAIL_BUFFER_R」，始终给现价留一段回撤缓冲；
#   报得比上限还紧时不整单作废，程序自动夹到上限（max_lock）再执行；
# - 每次至少上移 TRAIL_MIN_STEP_R 才改（夹紧后仍不够步长才拒绝这次 modify）。
TRAIL_START_PROFIT_R = 0.5
TRAIL_BUFFER_R = 0.5
TRAIL_MIN_STEP_R = 0.25
# 被“超过上限”夹紧后的最小有效提升：AI 报得比上限还紧时程序夹到 max_lock，
# 只要比现有止损多锁 ≥ 该值就生效（不再要求 0.25R 步长，否则 m40_0007 只差 0.13R、
# m26_0014 只差 0.06R 会被整单拒掉，止损失去一次上移机会、利润回吐）。
TRAIL_CLAMP_MIN_STEP_R = 0.05

# 空仓开仓挂单超过这么多根已收盘 K 线还没触发 → 程序自动撤单（0 = 不自动撤）。
# 只清理空仓的开仓挂单；持仓期间的反向平仓触发单不按这条撤。
PENDING_CANCEL_BARS = 8

# 每个“品种 + 周期”的交易日从服务器时间几点开始（秒，相对 00:00；不写=0）。
# 键可以是 "SYMBOL" 或 "SYMBOL:5m"；先查 "SYMBOL:5m"，没有再用 "SYMBOL"。
# 例：某指数在服务器时间 15:30 开盘 -> "NAS100": 15*3600+30*60。
# MT5 的 K 线时间就是券商服务器时间；币安/TradingView 是 UTC。
SESSION_DAY_OFFSETS = {}
SESSION_DAY_OFFSET = 0


def session_key(bar_time: int, symbol: str = "", interval: str = "") -> int:
    """把 K 线时间映射到“交易日”（按品种+周期）。跨交易日时调用方会重置会话。"""
    sym = str(symbol or "").upper()
    iv = str(interval or "")
    offset = SESSION_DAY_OFFSETS.get(
        f"{sym}:{iv}", SESSION_DAY_OFFSETS.get(sym, SESSION_DAY_OFFSET))
    return (int(bar_time) - int(offset)) // 86400

COMPRESS_TRIGGER = 45          # 某周期盈利卡或亏损卡攒到这个数 -> 压缩一次
COMPRESS_KEEP = 30            # 压缩后每侧留几张（让 AI 选）
# 中性卡(ΔR=0/无归因)不参与发卡但会无限增长：超过上限时旧的归档到 compressed_out，只留最新的 N 张
NEUTRAL_CARD_KEEP = 120
OVERLAP_EXCLUDE_DAYS = 0        # 0 = 关闭时间窗口排除；>0 时排除与当前局前后各 N 天重叠的卡
COMPRESSED_OUT_DIR = CARDS_DIR / "compressed_out"   # 被压缩掉的卡归档到这里（不删）
COMPRESS_LOG = CARDS_DIR / "_compress_log.jsonl"     # 每次压缩记录：留谁删谁+AI理由
# 生产级经验卡自动进化（只归档、不删除；所有动作写日志便于审计）：
CARD_FEEDBACK_FILE = "_feedback.jsonl"      # 每步使用效果反馈（位于 CARDS_DIR 下）
CARD_EVOLVE_ENABLED = True                # 发卡/压缩时自动启用使用反馈加分与低效卡归档
CARD_RETIRE_MIN_USES = 5                  # 被使用至少这么多次才考虑归档（样本不足不下结论）
CARD_RETIRE_AVG_DELTA_R = -0.3            # 平均 ΔR 低于此值 -> 判定负贡献
CARD_RETIRE_WINDOW = 12                   # 只看每张卡最近 N 条反馈记录
CARD_FEEDBACK_MAX_BYTES = 8_000_000       # _feedback.jsonl 超过 8MB 自动轮转归档到 feedback_archive/
CARD_FEEDBACK_KEEP_TAIL = 2000            # 轮转后保留最近多少条
CARD_EVOLVE_LOG = "_evolve_log.jsonl"      # 自动归档记录（位于 CARDS_DIR 下）
# 经验卡里的 K 线（大小周期都一样）：共看 CARD_HIST_BARS 根，
# 最近 CARD_RAW_BARS 根存原始数据(开高低收ema20量)，更早的那几十根只存程序算出的"关键结构"。
# 决策看的实时行情不受影响,仍是 CONTEXT_BARS/H1_CONTEXT_BARS。
CARD_HIST_BARS = 100
CARD_RAW_BARS = 20
CARD_PIVOT_ATR = 1.5            # 摆动高低点：和上一个摆动点至少差这么多个 ATR 才算
CARD_PIVOT_MAX = 6              # 最多列几个摆动点（取最近的）
CARD_VOL_SPIKE = 2.0            # 放量：成交量 >= 均量的这么多倍
CARD_VOL_MAX = 3                # 最多列几根放量的
CARD_AFTER_MAX = 10             # "之后发生了什么"最多列几步

# 参考价成交后的成本估算，单位 bp = 0.01%；默认零兼容旧记录，按交易品种校准。
SPREAD_BPS = 0.0       # 全点差，每边扣一半
SLIPPAGE_BPS = 0.0     # 每边平均执行损耗（所有成交统一估计）
COMMISSION_BPS = 0.0   # 单边成交额费率
# 同一根 K 线里同时碰到止损和止盈时，用 tick 判断谁先到
USE_TICK_FOR_SAME_BAR = True
