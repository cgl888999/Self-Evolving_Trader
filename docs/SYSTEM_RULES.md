# 系统运转规则总览

> 更新：2026-12-25（以当前 `sim/config.py` / `sim/rules.py` / `sim/entry_filter.py` / `sim/engine.py` / `sim/symbol_rules.py` 为准）。
> 运行中的进程需重启后才会加载最新配置。

## 0. 运行架构与周期

- **多市场并行**：当前 27 个市场（9 品种 × 15m/30m/1h：XAUUSD、BTCUSD、NAS100、ETHUSD、DOW、NIKKEI、DAX、USOIL、UKOIL；以 `.multi_settings.json` 为准），每个市场独立引擎、独立 AI 会话；共用同一 MT5 账户与风险设置。
- **主周期 → 大周期**自动配对（`TF_PAIR`）：1m→15m、5m→30m、**15m→1h、30m→2h、1h→4h**、4h→1d。大周期只使用**已收盘**的 K 线（防未来函数）。
- **每根 K 线给 AI 的数据**：
  - 主周期最近 `CONTEXT_BARS=100` 根 K 线 + 大周期最近 `H1_CONTEXT_BARS=80` 根；
  - 开局预热 `WARMUP_BARS=200` 根（先定区间和周期）；
  - 指标：ATR(14)、EMA20、净量/CVD（可选）、客观行情快照（见第 1 节）、品种止损/ATR 参考（见第 2.4 节）、当前持仓/挂单状态、按周期挑选的经验卡；
  - 可选的订单流/期权/挂单墙/成交量分布等辅助数据（只给数字，AI 自主参考）。
- **一局（Episode）流程**：`plan` 阶段 AI 根据预热行情给出区间 `upper/lower`、周期（五类之一）和理由 → 价格进入区间带后才算“engaged” → 之后每根收盘做一次 `decide`（hold / 下单 / 改单 / 撤单 / close）。
- **一局上限与换区间**：进入区间后最多走 `MAX_BARS=80` 根；无单无仓时收盘离区间 ≥ `REZONE_LEAVE_ATR=2.0 ATR` 可换区间，最多 `MAX_REZONE=3` 次；AI 可判“跳过” `SKIP_MIN=5`~`SKIP_MAX=50` 根，最多 `MAX_SKIP=5` 次。
- **执行**：模拟局按 K 线/盘中实时触价成交；实盘由 `web/trading_bridge.py` 把模拟局的挂单、持仓、止损/止盈、半仓平仓镜像到 MT5（券商是成交事实来源：券商侧成交/平仓会回灌模拟局；券商平仓使用真实 deal 成交价结算；重启核对时若券商侧持续无此持仓会作废该模拟仓）。
- **成本**：当前 `SPREAD_BPS = SLIPPAGE_BPS = COMMISSION_BPS = 0`（模拟 R 为毛收益）。
- **品种/周期选择**：当前 27 个市场全部 `trade_market=true, paused=false`；单笔风险 `risk_pct = 2.5%`（`web/.trade_cfg.json` 当前值），手数按 `账户余额 × risk_pct% / 止损距离` 计算并受最小/步长限制。当前**没有**同品种同方向并发上限（所以同一品种 15m/30m/1h 可以同时持有同向仓位）。

## 1. 趋势判断（客观行情快照，`sim/market_setup.py`）

对每个周期（当前周期 + 大周期各算一次）用最近已收盘 K 线计算**趋势六条件**：

1. **三均线排列**：MA5 > MA10 > MA20（多头）或 MA5 < MA10 < MA20（空头）
2. **布林中轨斜率**：布林(20,2) 中轨当前值 > 上一根（多头）/ < 上一根（空头）
3. **价格在中轨同侧**：最近 `PRICE_SIDE_BARS=3` 根收盘全部在中轨上方（多头）/ 下方（空头）
4. **近 5 根方向一致**：最近 `DIRECTION_BARS=5` 根里 ≥4 根上涨且净变化 >0（多头）；≥4 根下跌且净变化 <0（空头）
5. **布林带宽扩张**：当前带宽 `(上轨−下轨)/中轨×100` > 此前 `BANDWIDTH_LOOKBACK=20` 根带宽均值（多空共用同一条件）
6. **高低结构**：最近 3 根的 high > 前 3 根 high 且最近 3 根 low > 前 3 根 low（多头）；空心镜像（空头）

- `bull_count` / `bear_count`：本方满足几项（0~6）；`trend` 字段**只有 6 项全满足**才记为 `bull` / `bear`，否则 `none`。
- 同周期还输出无量纲指标：`ema_dist_atr`（收盘距 EMA20 / ATR）、`ema_slope_atr`（EMA20 最近 5 根斜率 / ATR）、`pos20`（20 根高低区间位置 0~1）、`ret3_atr`（最近 3 根累计涨跌 / ATR）、`range10_width_atr`（近 10 根高低宽度 / ATR）、`last_close_pos`（最新决策 K 线收盘在当根振幅中的位置 0~1）、`last_body_atr`，以及前 5 根极值、最近 50 根高/低/收（供入场过滤用）。
- 提示词里显示：`当前周期趋势条件（当前判定：多头趋势/空头趋势/非趋势）：多头 x/6（未满足：…）；空头 y/6（…）`，大周期同样一行（标签为大周期周期名，如 1h/2h/4h）。
- **怎么用**：
  - 入场过滤：当前周期 `bull_count/bear_count ≥ 1`（0/6 直接拦）；大周期 `≥3/6`（见第 2.3 节）；
  - 六条件分数**不用于趋势强弱打分**（复盘显示高分不等于高胜率），主要作为“方向确认/一票否决”；
  - 也作为经验卡匹配特征（`setup.trend / bull_count / bear_count`）和卡片方向分散用。
- **AI 的周期分类（五类）**：极速上涨 / 极速下跌 / 上涨通道 / 下跌通道 / 震荡区间。AI 在 plan 阶段判定并影响选卡、策略偏好（趋势周期多用突破单；震荡区间不追突破，边界清晰才考虑限价单；等规则写在系统提示词里）。

## 2. 进场规则

### 2.1 AI 决策输出
- 每根收盘输出 JSON，动作之一：`hold` / `place_stop`（突破单）/ `place_limit`（限价单）/ `modify` / `cancel` / `close`。
- 下单必须同时给 `entry`、`sl`、`tp1`、`tp2`；方向必须一致（买：tp1>entry、sl<entry；卖：tp1<entry、sl>entry）；`tp2` 不得比 `tp1` 更近；TP1 可以等于 TP2。
- AI 被硬性告知所有会拦截的规则（见下），目标是让 AI 尽量一次报合规单；不满足硬规则会被程序拒绝/夹紧/要求重挑。

### 2.2 TP/SL 死规则（`sim/rules.py`）
- `rules.enforce`：**TP1 盈亏比 `rr1 = |tp1−entry| / |entry−sl|` 必须落在 `[RR_MIN=1.0, RR_MAX=1.5]`**；越界时程序自动调整 `sl`（entry 与 tp1 不变）把 rr1 夹到 1.0 或 1.5。
- **TP1 距入场至少 `MIN_TP1_ATR = 3.0` 个 ATR**：决策后程序校验，不够会打回让 AI 重挑，最多重试 `MAX_TP1_RETRY=2` 次，仍不够则保留 AI 的决策。
- 技术指标/客观快照里不含未来数据：只用当前根及之前的已收盘 K 线（盘中交易用 forming bar 行情）。

### 2.3 入场过滤（`sim/entry_filter.py`，程序硬性拦截，只拦空仓新开仓单，不拦持仓后的反向平仓单）

| 顺序 | 规则 | 当前值 | 说明 |
|---|---|---|---|
| 0 | `ENTRY_FILTER_ENABLED` | True | 总开关 |
| 1 | 趋势条件 | `ENTRY_TREND_MIN_SCORE = 1` | 当前周期六条件本方至少 1/6（即 0/6 拦截） |
| 2 | EMA20 斜率 | `ENTRY_MIN_EMA_SLOPE_ATR = 0.0` | 0 = 关闭 |
| 3 | 距 EMA20 | `ENTRY_MIN_EMA_DIST_ATR = 0.0` | 0 = 关闭 |
| 4 | **大周期确认** | `ENTRY_HTF_FILTER_ENABLED = True`，`ENTRY_HTF_MIN_SCORE = 3` | 大周期（主周期上一级）六条件本方 ≥3/6；大周期数据不足不拦 |
| 5 | 品种止损/ATR 范围 | `SYMBOL_ATR_RULES_ENABLED = True` | 最终止损 `|entry−sl|/ATR` 必须在该品种 `[stop_atr_min, stop_atr_max]` 内（见 2.4） |
| 6 | 追单限制 | `ENTRY_MAX_CHASE_ATR = 0.0` | 0 = 关闭（原来 2~3 ATR 上限已关） |
| 7 | 限价单过度延伸 | `ENTRY_LIMIT_MAX_EXT_ATR = 2.0` | `place_limit`：`|ema_dist_atr| ≥ 2.0` 禁止（不接飞刀） |
| 8 | 回调限价单企稳 | `ENTRY_LIMIT_REQUIRE_STABLE = True`，`ENTRY_LIMIT_STABLE_CLOSE_POS = 0.5` | `place_limit` 做多要求 `last_close_pos ≥ 0.5`（收盘在振幅上半区），做空 ≤0.5 |
| 9 | 震荡区间突破单 | `ENTRY_RANGE_MIN_WIDTH_ATR = 1.2`；`ENTRY_RANGE_STOP_MIN_DIST_ATR = 0.4` | 震荡区间：近 10 根宽度 <1.2ATR 禁挂 `place_stop`；入场价距收盘需 ≥0.4ATR（普通突破单为 0.2） |
| 10 | 前 N 根触位拒绝 | `ENTRY_PRIOR_TOUCH_FILTER_ENABLED = True`，`ENTRY_PRIOR_TOUCH_BARS = 10`，`±0.15ATR`，反向收回 `≥0.2ATR` | 入场价最近 10 根内被触及（high/low 距入场价 ±0.15ATR 内）且当根收盘反向收回 ≥0.2ATR → 阻力/支撑已验证，拒绝 |
| 11 | 突破前 5 根极值 | `ENTRY_BREAKOUT_FILTER_ENABLED = False`（阈值 0.25） | 关闭（AI 提示词里也不要求） |
| 12 | 贴脸假突破 | `ENTRY_STOP_MIN_DIST_ATR = 0.2` | `place_stop` 入场价必须比当前收盘顺势再远 ≥0.2ATR（震荡区间用 0.4） |

- `ENTRY_ALLOW_LIMIT = True`（限价单允许）；`ENTRY_BREAKOUT_FILTER_ENABLED=False` 等开关关掉时提示词会自动改写文案（HTF、close、chase、limit 等）。

### 2.4 品种止损/ATR 参考（`sim/symbol_rules.py`）

初始止损距离 `|entry−sl|/ATR` 允许范围（同时建议目标值给 AI）：

| 品种 | 目标 | 允许范围 |
|---|---:|---:|
| XAUUSD | 2.6 | 1.8~3.8 |
| XAGUSD | 2.2 | 1.6~3.2 |
| BTCUSD / ETHUSD / SOLUSD | 2.3 | 1.8~4.0 |
| NAS100 / DAX | 2.9 | 2.0~4.0 |
| DOW | 2.4 | 1.8~3.2 |
| NIKKEI | 2.1 | 1.8~2.8 |
| USOIL | 2.2 | 1.8~3.2 |
| UKOIL | 2.1 | 1.8~3.0 |
| USDX | 2.5 | 1.8~3.8 |
| 默认 | 2.5 | 1.8~4.0 |

## 3. 挂单、成交与撤单规则

- 挂单超时：空仓开仓挂单超过 `PENDING_CANCEL_BARS = 8` 根已收盘 K 线仍未触发 → 自动撤单；持仓期间的反向平仓触发单不按超时撤。
- 挂单频率：单局最多提交 `PENDING_MAX_PLACEMENTS = 8` 次空仓开仓挂单；撤单/超时后 `PENDING_CANCEL_COOLDOWN_BARS = 4` 根 K 线内不得再挂同方向新单（否则拒绝）。
- 方向反转：持仓期间若下反向挂单（多单时挂 sell stop/limit 或反之）→ 自动转成该持仓的**反向平仓触发单**（只平仓不反手开新仓），触及即平仓结束本局；可 cancel 撤销/重下。
- 成交：挂单触价成交（stop/limit），实盘支持盘中实时成交/平仓；成交当根如已触 SL/TP 也会当根结算；同根同时触 SL 与 TP 时用 tick 判先后（`USE_TICK_FOR_SAME_BAR=True`，无 tick 时保守按 SL 先）。
- 模拟成本目前为 0（spread/slippage/commission = 0）。

## 4. 持仓管理与出场规则（`sim/engine.py`）

每根收盘按下面顺序检查（先触价出场，再收盘规则，最后才是 AI 决策）：

### 4.1 触价出场（`_exit_hit`，盘中/收盘 K 线极值判定）
- **止损**：触原止损/移动后的止损 → 全平（outcome“止损”）。有反向平仓挂单时按更近的那一个触发（“反向平仓”）。
- **TP1**：未平过 TP1 时触及 TP1 → 按 TP1 价平掉**当前剩余仓位的 50%**（`_do_half_tp1`；没减过仓就是原仓位 50%），`realized_R += frac × rr1`；剩余止损移到入场价（**保本**；若之前已移到更有利位置则保留）；同一根 K 线内保本从下一根起生效（`pre_be_sl` 保护）。
- **TP2**：已 TP1 半仓后触及 TP2 → 平掉剩余全部（“止盈”）；未到 TP1 直接到 TP2 也会先平半仓再按 TP2 平剩余（同根）。
- 同根同时触 SL 和 TP1/TP2：用 tick 判先后，无 tick 保守先止损。

### 4.2 收盘规则（仍持仓时依次检查）
1. **均线走平减仓**（`_weak_signal_trim`，**取代以前“均线走平就全平”**，不管有没有到 TP1）：
   - EMA20 顺势斜率走平/转弱：`(ema_now − ema_5根前) / ATR ≤ 0.1`（空头取反）；
   - **且** 当根是 **明显拒绝K线** 或 **破结构K线**：
     - 拒绝K线：多单上影 `high−max(open,close) ≥ 0.5 ATR` 且收盘在当根振幅下半区（`close ≤ low + 0.5×range`）；空单下影 `min(open,close)−low ≥ 0.5 ATR` 且收盘在上半区；
     - 破结构K线：多单收盘 `<` 前 3 根最低价；空单收盘 `>` 前 3 根最高价；
   - **且** 当前收盘浮盈 `≥ 0.3R`（用初始风险算；浮亏不动）；
   - 动作：按收盘价**减仓当前剩余仓位的 50%**（`WEAK_TRIM_FRAC=0.5`），剩余止损立刻移到入场价保本；每局只减一次（`WEAK_TRIM_ONCE=True`）；记录 `auto_trim` 步骤；
   - 之后不强制全平：剩余仓位继续按 TP1/TP2/移动止损/AI 决策管理。
2. **跌破均线离场**（`_ema_lose_exit`）：**仅当已 TP1 平半仓或已减过仓**（有利润保护）后，收盘跌回 EMA20 另一侧（多 `close<EMA20`，空 `>EMA20`）→ 按收盘价全平剩余（“跌破均线离场”）。TP1 前且未减仓不会只因跌破均线被砍。
3. **小周期时间止损**（`_small_tf_time_exit`）：
   - 成交后**首次到达/越过第 `SMALL_TF_EXIT_BARS = 15` 根已收盘 K 线**时检查一次（`time_exit_checked` 标记，重启/跳过 K 线不会漏检；到达时若达标则标记已检查、以后不再复查）；
   - 若该根收盘浮盈（收盘价对入场价、按初始风险 R，不按已平比例折算）`< SMALL_TF_EXIT_MIN_R = 0.5R` → 按收盘价全平（“小周期时间止损”，亏损/横盘也离场）；
   - `≥0.5R` 则继续持有交给 TP/移动止损；`SMALL_TF_HARD_EXIT_BARS=0`（可选硬性持仓上限，当前关闭）。
4. **AI 决策**（`hold / place_* / modify / cancel / close`）：
   - **modify（移动止损）**：只能向盈利方向收紧、不能放宽、不能越过现价；要求浮盈 `≥ TRAIL_START_PROFIT_R = 0.5R`；新止损最多锁 `当前浮盈 − TRAIL_BUFFER_R(0.5R)`（必须给现价留 0.5R 回撤缓冲）；若 AI 报得比上限还紧 → 自动夹到上限，夹紧后只要比原止损多锁 `≥ TRAIL_CLAMP_MIN_STEP_R = 0.05R` 即生效；未被夹紧的请求要求每次上移 `≥ TRAIL_MIN_STEP_R = 0.25R`；不满足则拒绝。
   - **止盈修改**：只能向盈利方向延伸（TP1 未平半仓前可改 TP1/TP2，且 TP1 不能超过 TP2；TP1 平半仓后只能延伸 TP2）；不能拉近。
   - **close（主动平仓）**：`AI_CLOSE_ENABLED=True`；要求 `|浮盈/浮亏| ≤ AI_CLOSE_MAX_ABS_R = 0.3R` 且最近 2 根连续反向 K 线（多：连续收阴 `close<open`；空：连续收阳）；否则拒绝。允许则按当前收盘价平仓，**本局结束**，不反手。
   - 反向挂单自动转反向平仓触发单（见第 3 节）。

### 4.3 结算口径（R）
- 每笔风险 `risk = |entry − 初始sl|`，R = 盈亏 / risk。
- 只持有未平过任何部分：`R = 方向×(exit−entry)/risk`。
- 平过一部分（TP1 半仓 / 均线走平减仓）：`R = realized_R（各次已平部分按当时价格累计） + 剩余比例 × 方向×(exit−entry)/risk`。
- 结算价：止损/TP1/TP2 用触发价；时间止损/均线走平减仓/跌破均线/AI close 用收盘价；超时平仓用最后一根收盘价；实盘“券商平仓”用 MT5 真实平仓成交价。
- 一局结束条件：止盈/止损/反向平仓/主动平仓/时间止损/均线走平减仓后全平/超时平仓（`MAX_BARS=80`）/未成交超时/多次换区间未触发/多次跳过无机会。

## 5. 风险与仓位（当前运行设置）
- `risk_pct = 2.5%`（按账户余额每笔风险，当前账户设置；手数按止损距离计算，最小 0.01 手）。
- 9 品种 × 15m/30m/1h = 27 市场同时运行，**同一品种多周期可叠加同向仓位**（当前无并发/同品种上限；这是之前分析中提示过的主要风险点）。
- 账户：当前 KVBPlusMU-Real #50019988，余额 1802.08 USC、净值约 1713 USC（动态变化以页面/账户为准）。

## 6. 经验卡与提示词演进（简要）
- 每局结束按盈亏生成/入库经验卡（赢卡 R>0、亏卡 R<0；每侧最多 30 张，跨品种通用）；按周期挑卡发给 AI，带动作配额（入场卡 ≥55%、modify 30%、cancel 15%）与趋势方向分散（同趋势 ≤60%）。
- 经验卡反馈闭环：记录每张卡被使用后的相对 ΔR；低效卡（近 12 次被用 ≥5 次且均 ΔR ≤ -0.3）自动归档到 compressed_out（不删除），每侧超 `COMPRESS_TRIGGER=45` 由 AI 压缩到 `COMPRESS_KEEP=30`。
- 提示词增量模式：一局内完整卡片/起始行情只发一次，后续只追加新 K 线/新 H1/状态变化；每日开盘第一次决策新会话全量发送；上下文 token 上限 80 万（超限才全量重置）；每根给 AI 的当前周期 K 线默认完整 100 根（卡片窗口截取规则见 `CARD_PROMPT_BARS` 等）。
- 提示词规定了：交易纪律/逐棒检查单、CVD 用法、EMA20 用法、五类周期文档、客观快照格式、【开仓前必须通过的入场过滤】逐条、持仓管理（移损/时间止损/均线走平减仓/close 限制）等。

---

*注：以上数值为当前代码配置；改动 `sim/config.py` 后需重启 `web.server` 才生效。*
