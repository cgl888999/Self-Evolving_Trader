# 优化改动记录

> 规则：每次改动都写清楚 **优化了什么 / 为什么优化 / 优化前后对比**。新改动追加在最上面。

---

## 2026-12-25 开启大周期趋势确认（保守方案第一步）

### 优化了什么
- `sim/config.py`：`ENTRY_HTF_FILTER_ENABLED = False → True`，`ENTRY_HTF_MIN_SCORE = 2 → 3`（做多/做空时大周期六条件本方也必须 ≥3/6，大周期数据不足时不拦）。
- 提示词自动生效：`decide_system()` 在开关为 True 时使用“大周期也必须本方满足至少 3/6；大周期趋势相反/不确认时不做逆势单”的文案（原来走的是“不强制大周期趋势分门槛”分支）。
- 新增 `tests/test_entry_filter.py::test_default_config_enables_higher_timeframe_confirmation`（断言默认开启 + 提示词包含 ≥3/6 硬规则）。

### 为什么
- 用户目标：最保守——低回撤、高胜率、高盈亏比，优先做这一条。
- 复盘 149 笔已结算实盘（当前规则保留 71 笔）单条件对比：大周期确认是唯一能同时显著改善胜率/PF/回撤的条目，且对“六条件本身预测力弱”的旧结论也兼容（只用来确认方向，不用来提高趋势分门槛）。

### 前后对比（149 笔已结算实盘，当前规则过滤，按开仓时间算回撤）
| 指标 | 关闭大周期确认（原） | 开启 ≥3/6（现） |
|---|---:|---:|
| 笔数 | 71 | 51 |
| 胜率 | 64.8% | **72.5%** |
| 总 R | +38.79R | +35.20R |
| 平均 R | +0.546R | **+0.690R** |
| 盈亏比 | 1.59 | 1.58 |
| 利润因子 PF | 3.05 | **4.51** |
| 最大回撤 | -3.99R | **-1.93R** |
| 最长连亏 | 4 笔 | **2 笔** |

代价是交易笔数约 -28%、总 R -3.6R；按 2.5% 单笔风险折算账户最大回撤约从 -10% 降到 -4.8%，改 1% 风险后约 -1.9%。全量 331 个测试通过。

---

## 2026-12-24 运行稳定性修复：检查点 WinError 5、撤单 10013、AI 连接中断 10053

### 优化了什么
- `web/live_checkpoint.py`：`write()` 加进程内写锁；临时文件改为每次独立文件名（pid+uuid，不再共用固定 `.tmp`）；`os.replace` 遇 `PermissionError`（WinError 5/32，目标或 tmp 被短暂占用）退避重试 6 次（0.02→0.3s），仍不行退回直接覆写目标；`finally` 清理残留 tmp。
- `web/trading_bridge.py`：`_adopt_broker_fill` 只在真正灌回成交（`ok=True`）时 `_save_active()`，不再每次空转刷盘；`_withdraw` 不变（其幂等判定已正确）。
- `web/mt5_trade.py`：
  - `cancel_order` 在 `order_send` 返回非成功 retcode 后回查 `_find_order`：挂单已不在（并发 race：下单瞬间刚好成交/被券商撤/过期返回 10013 Invalid request）按幂等成功返回 `order already absent`，不记错误日志；真正失败才记录。
  - `_record_error` 日志不再重复拼接 retcode（修复 `Invalid request（retcode=10013）（retcode=10013）`）。
- `sim/llm.py`：流式请求传输中断（`httpx.ReadError` WinError 10053 / incomplete chunked read / 读超时）重试次数 3→5，退避 1.5/3/6/8s + 抖动；耗尽后抛可读的 `LLMNetworkError`（附带原异常信息）而不是裸 httpx 异常。
- `web/live.py`：worker 捕获 `LLMNetworkError` 时只打一行 warning 并按既有退避（2~20s）放回队列重排，不再把 httpx/httpcore 内部堆栈 `traceback.print_exc()` 刷满控制台；其它异常仍打完整堆栈。

### 为什么
- 实盘日志出现 `OSError: [WinError 5] 拒绝访问: '.active_m56.json.gz.tmp' -> '.active_m56.json.gz'`（`trading_bridge._adopt_broker_fill → _save_active → live_checkpoint.write → os.replace`）：worker、交易桥接、HTTP 线程并发写同一检查点时共用固定 `.tmp` 且无锁，一个线程在 `os.replace`、另一个还开着同名 tmp，Windows 直接拒绝访问；杀软短暂占用也会触发。该异常让 `_adopt_broker_fill` 每次 sync 都失败并反复打 "交易桥接失败"。
- 日志 `MT5 cancel_order 失败：Invalid request（retcode=10013）（retcode=10013）`：撤单瞬间挂单刚成交/消失，券商回 10013；`cancel_order` 先查到单再撤，被券商端抢先后误报失败且 retcode 重复打印。
- 日志头部 `httpx.ReadError: [Errno 10053] 你的主机中的软件中止了一个已建立的连接`：流式请求连接被对端/本机网络掐断，原实现只重试 3 次后原样抛出，实盘 worker 打整段 httpx 堆栈并等待重排；增加重试次数与可读异常后按网络抖动处理。

### 前后对比
- 检查点写入：并发写同路径不再互相踩 tmp；单次 `os.replace` 被占用可自动重试/兜底，不再出现交易桥接反复失败。新增 3 个测试（`tests/test_live_checkpoint.py`：replace 重试、直接覆写兜底、8 线程并发写）。
- 撤单：race 场景返回 ok 且 `last_errors()` 为空；真实失败日志 retcode 只出现一次。新增 2 个测试（`tests/test_mt5_trade.py`）。
- AI 连接中断：最多 5 次尝试，失败后一行 `AI 接口连接中断（ReadError: ...）已重试 5 次` 警告进入队列退避；新增/更新 2 个测试（`tests/test_llm_stream_retry.py`）。
- 全量 330 个测试通过。

---

## 2026-12-24 移损超上限改为夹紧 + 券商平仓按真实成交价记账

### 优化了什么
- `sim/engine.py` 移动止损校验：`新止损锁利 > 当前浮盈 − TRAIL_BUFFER_R` 时不再整单作废，而是把新止损**夹到当前允许的最高锁利位**（`entry ± (浮盈−缓冲)×初始风险`）再执行；夹紧后仍不满足 `TRAIL_MIN_STEP_R` 才拒绝。`sim/prompt.py`、`sim/config.py` 的规则说明同步更新（AI 仍被建议直接按上限报价）。
- `web/mt5_trade.py` 新增 `position_close_deal(ticket)`：用 `history_deals_get` 按 `position_id` 取该仓位最后一次平仓成交价（同一时刻多条成交按手数加权；先平过半仓再平剩余时只取最新一组），查不到/接口不可用返回 `None`。
- `web/trading_bridge.py`：`_adopt_broker_close` 回灌模拟局时优先用券商真实平仓成交价记账（写入步骤 `exit` 并参与 R 计算），查不到才退回原「当前 K 线收盘价」；没有当前 K 线时也带着真实成交价调 `_finish`，不再丢 R。
- 测试：`tests/test_execution_review.py` 更新移损落点测试并新增卖单夹紧测试；`tests/test_trading_bridge.py` 新增真实成交价及回落测试（FakeTrade 加 `position_close_deal`）；`tests/test_mt5_trade.py` 新增 3 个 `position_close_deal` 测试（FakeMT5 加 `history_deals_get`）。

### 为什么
- 复盘 2026-12-24 实盘：XAUUSD 15m 连续 6 次 modify 被拒（如 `新止损锁利 0.54R 超过上限 0.52R`，只多报 0.02R），剩余半仓止损停在 3643（+0.35R），而该单浮盈最高到过 1.40R；ETHUSD 15m 也在 1141 根被拒一次。整单作废导致 AI 想收紧的止损完全不动，利润一路回吐。
- 券商平仓时桥接用 forming bar 的收盘价记账，不是真实成交价：12-24 USOIL 30m 记 -0.93R（按止损价 81.32 应为 -1.00R）、ETHUSD 30m 记 +0.566R（按 1559 应为约 +0.533R），影响复盘与经验卡反馈的准确性。

### 前后对比
- 历史 56 笔保留单规则重放（叠加“被拒 modify 夹到上限”）：9 笔受影响，总 R +30.94 → +30.77（-0.17R，基本中性）；今天 XAUUSD 按夹紧逻辑剩余半仓止损可从 3643 抬到约 3646.1（+0.35R → +0.52R），该笔 R +0.73 → 约 +0.82。
- 券商平仓记账：此后按 deal 真实成交价，上述两笔应记 -1.00R / 约 +0.533R；全量 324 个测试通过。

---

## 2026-12-24 回调限价单增加“企稳”要求（不接飞刀）

### 优化了什么
- `sim/market_setup.py` 快照新增 `last_close_pos`（最新决策 K 线收盘在当根高低区间中的位置 0~1）和 `last_body_atr`（当根实体/ATR）；
- `sim/config.py` 新增：
  - `ENTRY_LIMIT_REQUIRE_STABLE = True`
  - `ENTRY_LIMIT_STABLE_CLOSE_POS = 0.5`
- `sim/entry_filter.py`：`place_limit` 增加企稳过滤——
  - 做多：最新已收盘 K 线收盘位置必须 ≥ 0.5（收在振幅上半区，说明下影/阳线企稳）；
  - 做空：收盘位置必须 ≤ 0.5（收在下半区）；
  - 仍在收最低/最高的趋势 K 线里直接挂回调限价单会被拒绝，提示“等收出下影/阳线回到上半区再挂”；
- `sim/prompt.py`：入场过滤第 5 条补充“回调单企稳”要求。
- 新增 `tests/test_limit_stabilization.py`（4 个测试）。

### 为什么
- 用户指出：“回调单的话，一般是企稳了之后，再考虑进去，而不是直接就回调进去了。”
- 复盘历史 26 笔 `place_limit`：满足“收盘回到顺势半边”的 13 笔合计 +2.48R（胜率 38%），不满足的 13 笔合计 -5.66R（胜率 8%），说明还在收最低/最高的 K 线里挂限价单确实容易接飞刀。

### 前后对比（历史 135 笔已结算 → 当前规则保留）
| 指标 | 改前（无企稳要求） | 改后（加企稳要求） |
|---|---:|---:|
| 笔数 | 63 | 57 |
| 胜率 | 65.1% | **68.4%** |
| 总 R | +33.17R | +32.32R |
| 平均 R | +0.526R | **+0.567R** |
| 盈亏比 | 1.83 | 1.75 |
| 最大回撤 | -4.23R | -5.06R |

被拦截 6 笔：`live_m10_0003` -1.00R、`live_m37_0002` +0.22R、`live_m37_0006` -0.53R、`live_m30_0005` -0.54R、`live_m54_0003` +2.88R、`live_m56_0003` -0.18R；净拦截 +0.85R（拦掉了 4 笔亏损、也拦掉 1 笔 +2.88R 大盈利）。胜率与平均 R 上升，总 R 略降；可把 `ENTRY_LIMIT_REQUIRE_STABLE` 设为 False 关闭。

---

## 2026-12-24 新增“均线走平/跌破均线”离场（TP1 平半仓后）

### 优化了什么
- `sim/config.py` 新增：
  - `EMA_FLAT_EXIT_ENABLED = True`
  - `EMA_FLAT_EXIT_SLOPE_ATR = 0.1`（EMA20 最近 5 根顺势斜率 ≤0.1 ATR 视为走平）
  - `EMA_FLAT_EXIT_LOOKBACK = 5`
  - `EMA_FLAT_EXIT_REQUIRE_HALF = True`（只在 TP1 平半仓后启用，剩半仓已保本）
  - `EMA_FLAT_EXIT_LOSE_EMA = True`（收盘跌回 EMA20 另一侧也触发）
- `sim/engine.py` 新增 `_ema_flat_exit(df, j)`：持仓且（默认已平半仓）时，若顺势 EMA20 斜率 ≤0.1ATR 或收盘在 EMA20 反向一侧，按收盘价平掉剩余仓位，结局记为 `均线走平离场` / `跌破均线离场`；在 `_process` 里排在小周期时间止损之前。
- `sim/prompt.py` 提示词增加“均线走平离场”说明。
- 新增 `tests/test_ema_flat_exit.py`（4 个测试）；Feishu 流程测试里关闭该开关保持原断言。

### 为什么
- 用户指出出场有问题：“均线按照一定程度走平的时候，其实应该差不多考虑出局了”。
- 复盘历史 53 笔：TP1 平半仓后，EMA20 走平或价格跌回 EMA20 的反向一侧时，剩余半仓继续拿基本不再创新高，最后常常回撤到保本价（0.5R 附近）甚至更差。

### 前后对比（历史 125 笔 / 当前规则 53 笔，规则重放）
| 指标 | 改前（第15根/0.5R 时间止损） | 改后（+均线走平离场） |
|---|---:|---:|
| 笔数 | 53 | 53 |
| 胜率 | 60.4% | 60.4% |
| 总 R | +20.32R | **+21.30R** |
| 平均 R | +0.383R | **+0.402R** |
| 盈亏比 | 1.55 | **1.59** |
| 最大回撤 | -2.54R | -2.54R |
| 被改变的单 | — | 6 笔，全部改善 |

改变的 6 笔都是 TP1 后剩余半仓：+0.63→+1.00、+0.85→+0.99、+0.90→+0.98、+0.31→+0.98、+0.73→+0.83、+1.40→+1.03，合计 +0.98R。

注意：测试中“未平半仓时不启用”的验证表明，若不要求已平半仓，走平离场会在整仓阶段砍掉未走出的单（53 笔总 R 会掉到 13.7R），所以默认 `REQUIRE_HALF=True`。

---

## 2026-12-24 生产级经验卡自动进化（归档/轮转/审计）

### 优化了什么
- **低效卡自动归档**：`sim/card_feedback.py` 新增 `recent_stats(window)`、`retire_candidates()`：按每张卡最近 `CARD_RETIRE_WINDOW=12` 条反馈，统计使用次数和平均 ΔR；当使用次数 ≥ `CARD_RETIRE_MIN_USES=5` 且平均 ΔR ≤ `CARD_RETIRE_AVG_DELTA_R=-0.3` 时判为低效卡。
- `sim/cards.py` 新增 `evolve_cards(cycle)`：把低效卡从活动卡库移到 `compressed_out/<周期>.jsonl`（带 `_retired` 标记和原因），并写 `_evolve_log.jsonl` 审计；**只归档不物理删除**。`save_cards` 每次写新卡后自动跑压缩 → 自动归档。
- **反馈文件轮转**：`_feedback.jsonl` 超过 `CARD_FEEDBACK_MAX_BYTES=8MB` 时，旧记录归档到 `knowledge/cards/feedback_archive/feedback_<ts>.jsonl`，文件只保留最近 `CARD_FEEDBACK_KEEP_TAIL=2000` 条。
- **中性卡上限**：`NEUTRAL_CARD_KEEP=120`：ΔR=0/无归因的中性卡不参与发卡但会无限增长，超限时旧的中性卡归档到 `compressed_out`，保留最新 120 张。
- **总开关**：`CARD_EVOLVE_ENABLED=True`；关闭后不发反馈 bonus、不自动归档，卡片全部保留。
- **配置**：`CARD_FEEDBACK_FILE`、`CARD_EVOLVE_LOG` 改为相对文件名（相对 `CARDS_DIR`），换数据目录/测试时不会写错位置。
- **测试**：新增 `tests/test_card_evolve.py`（低效卡归档不删除、开关关闭不归档、反馈文件轮转）。

### 为什么
- 经验卡要能长期无人值守运行：旧的/效果差的卡不能越积越多，反馈文件不能无限增长；同时生产环境必须可审计、可回滚（只归档不删除）。
- 之前只有“按使用反馈加排序分”，没有自动淘汰/归档，卡库会持续膨胀，负面卡长期占据名额。

### 前后对比
| 项目 | 改前 | 改后 |
|---|---|---|
| 低效卡处理 | 永远留在卡库，只排序靠后 | 使用≥5次且平均ΔR≤-0.3 → 自动归档到 compressed_out，写审计日志 |
| 反馈文件 | 无限追加 | >8MB 自动轮转归档，保留最近 2000 条 |
| 中性卡 | 无限堆积 | 超 120 张时旧的归档 |
| 可回滚 | — | 归档文件含 `_retired` 原因和原卡，未物理删除 |
| 测试 | 307 | 310 passed |

---

## 2026-12-24 经验卡反馈展示（设置页 CARDS · 经验卡库）

### 优化了什么
- `sim/card_feedback.py` 新增 `card_rows()` / `details()`：汇总正/负贡献卡数量 + 按平均 ΔR 排序的被使用卡片明细（含周期、动作、用次、平均 ΔR、整局结果、进化加分）；
- `web/server.py` 新增 `GET /api/card-feedback?limit=30`；
- `web/static/app.js` 设置页“CARDS · 经验卡库”下方渲染反馈区：已跟踪卡数、正贡献/负贡献数量、被使用过的卡表格（点“刷新”同步刷新库存和反馈）；
- `web/static/style.css` 添加 `.card-feedback` 样式。

### 为什么
- 之前 `card_feedback.summary()` 只在代码里，页面上看不到哪些卡被用过、是正贡献还是负贡献，无法人工判断经验卡进化是否正常。

### 前后对比
| 项目 | 改前 | 改后 |
|---|---|---|
| 页面经验卡反馈 | 无 | 设置页显示汇总 + 前 20 张被用卡的 ΔR/用次/进化加分 |
| 接口 | 无 | `GET /api/card-feedback`（返回 200，无反馈时显示提示） |
| 测试 | 306 | 306 passed + TestClient 验证接口 200 |

---

## 2026-12-24 token 缓存 + 经验卡自动进化（使用反馈闭环）

### 优化了什么
1. **周期切换不再全量重置**（`sim/ai_decider.py`）：AI 改判周期时，不再清空对话重发，而是把新周期的经验卡片作为本根增量消息追加（"周期判断已更新为 …"），原有前缀缓存继续命中。
2. **经验卡使用反馈（自动进化）**：
   - `sim/cards.py::pick_cards` 记录本次发出去的卡 id（`last_picked_ids()`）；
   - `sim/ai_decider.py` 把 `last_cards_used` 暴露给引擎；
   - `sim/engine.py::_snap` 每步写入 `extra.cards_used`；
   - 新增 `sim/card_feedback.py`：一局结束把「卡 id + 该步动作 ΔR + 整局 R」写入 `knowledge/cards/_feedback.jsonl`；
   - `_card_rank` 读取 `card_feedback.card_bonus(card_id)`，被用过且正向贡献的卡排序靠前、负向的靠后（样本少时向 0 收缩）；
   - `web/live.py::_finalize` 和 `tools/backtest_ai.py` 局末自动调用 `record_episode`（写失败不影响主流程）。
3. **测试**：新增 `test_cycle_change_appends_new_cards_without_full_reset`、`tests/test_card_feedback.py`。

### 为什么
- 2026-06/09 两局实测（卡片 + AI）：a 局 94.7% 命中、b 局 82.4%，b 局 3 次全量重置都是 AI 改判周期造成（63916/63924 各 34k miss）；
- 经验卡此前只按“相似度 + 动作配额”选，没有使用后的效果反馈，发了多少次、哪些卡真的有用无法闭环。

### 前后对比
| 项目 | 改前 | 改后 |
|---|---|---|
| AI 改判周期 | 清空对话全量重发（一次 miss ≈32~34k token） | 增量追加新周期卡片块，前缀缓存保留 |
| 发卡排序 | 动作配额→相似度→\|ΔR\| | 再加“历史使用效果 bonus” |
| 经验卡进化 | 只增卡/压缩，无使用反馈 | `_feedback.jsonl` 记录每步卡效果，排序自动偏向有效卡 |
| 缓存（2026 两局实测） | a 94.7% / b 82.4% | 下轮实测预期 b 局改判周期不再重置 |
| 测试 | 303 | 306 passed |

---

## 2026-12-24 经验卡发卡：按动作类型配额均衡 + 趋势方向分散

### 优化了什么
- `sim/config.py` 新增：
  - `CARD_MIX_ENTRY_RATIO = 0.55`、`CARD_MIX_MODIFY_RATIO = 0.30`、`CARD_MIX_CANCEL_RATIO = 0.15`（每侧赢/亏内按动作类型分名额）
  - `CARD_MIN_LIMIT_CARDS = 1`（入场配额内尽量保留至少 1 张 place_limit）
  - `CARD_MAX_TREND_SHARE = 0.6`（同一趋势方向 cards 在一个动作配额内占比上限）
- `sim/cards.py` 新增 `_choose_mix()`：在每侧(赢/亏)里先按 entry/modify/cancel 配额取卡，同一动作内再按相似度、|ΔR|、趋势分散度排序；`pick_cards` 改为调用它，`prefer_action` 只调整输出顺序不改变配额。
- 输出顺序：当前状态对应的动作类型靠前，同动作里带明确趋势方向/新格式卡靠前。

### 为什么
- 2026-06/09 两局实测发卡 14 张里 modify 8 张、11 张里 modify 5 张，入场卡只占 4~5 张；AI 空仓找入场时参考的入场卡太少，各情况不均衡。
- 旧卡池里 modify/cancel 数量多且 |ΔR| 大，单纯按相似度+贡献排序会被它们占满。

### 前后对比（真实卡库、15m 多空环境）
| 周期 | 改前动作分布 | 改后动作分布 |
|---|---|---|
| 上涨通道 | place_stop 46 / modify 5 / cancel 3 / limit 1 | place_stop 38 / modify 8 / cancel 8 / limit 1 |
| 震荡区间 | limit 29 / stop 6 / modify 3 / cancel 22 | limit 28 / stop 6 / modify 5 / cancel 21（受池内 modify 仅6张限制） |
| 极速下跌 | stop 26 / modify 15 / cancel 8 / limit 11 | stop 26 / modify 17 / cancel 9 / limit 8 |

（发卡总数 55~60 张/侧共两段，文本 12~13.5 万字符；测试 303 passed）

---

## 2026-12-24 提示词增量：按 token 预算控制（上限 80 万 token）

### 优化了什么
- `sim/config.py`：
  - `PROMPT_DELTA_RESET_BARS = 0`（不再按固定根数强制全量重置）
  - 新增 `PROMPT_DELTA_MAX_TOKENS = 800000`（单个会话上下文估算上限）
  - 新增 `PROMPT_DELTA_CHARS_PER_TOKEN = 1.66`（实测字符/token 比例）
  - `PROMPT_DELTA_MAX_CHARS = 1400000`（字符硬兜底，≈84 万 token）
- `sim/ai_decider.py`：增量重置判断新增 `est_tokens = (len(system) + convo_chars) / chars_per_token > PROMPT_DELTA_MAX_TOKENS`，超预算才全量重置。

### 为什么
- 单会话模型上限约 1M token；之前 `PROMPT_DELTA_RESET_BARS=10` 每 10 根强制全量重发一次，3 局 46 次调用中有 9 次全量重置（cache_hit=0，每次 miss 约 2.7~3.3 万 token），缓存命中率只有 69.3%。
- 实测 1 token ≈ 1.66 字符（26936 token ↔ 44700 字符），一天正常交易远到不了 80 万 token；用 token 预算代替根数限制，既保留上下文完整性，又减少不必要的重置，同时留 20 万 token 余量给回复/重试。

### 前后对比
| 项目 | 改前 | 改后 |
|---|---|---|
| 重置触发 | 每 10 根固定全量重置 | 仅超 80 万 token（估算）或周期/卡片/系统变化时重置 |
| 3 局实测全量重置/调用 | 9 / 46 | 待下轮实测（预期明显减少） |
| 单会话上限 | 无明确上限，10 根一重置 | 软上限 80 万 token，硬兜底 140 万字符 |
| 测试 | — | 新增 `test_delta_resets_when_token_budget_exceeded`，302 passed |

---

## 2026-12-24 经验卡选择：不再按持仓状态切换卡片文本

### 优化了什么
- `sim/ai_decider.py`：
  - `_cards_for(cycle)` 恢复为只按周期/刷新间隔冻结卡片，不再传 `prefer_action` 切换卡片文本；
  - 新增 `_cards_hint(state)`：空仓/持仓时在每根动态 `state_text` 追加一行“优先参考 entry / modify 类经验卡”的提示。

### 为什么
- 之前新增 `prefer_action`（空仓发入场卡、持仓发管理卡）会在开仓/平仓状态切换时改变 `cards_text`，触发 `_convo_cards != cards_text` 全量重置，增加缓存 miss。
- 动态提示放在每根变化的文本里，不影响稳定前缀缓存，同时保留“按状态引导参考对应动作卡”的功能。

### 前后对比
| 项目 | 改前 | 改后 |
|---|---|---|
| 空仓↔持仓切换 | 卡片文本变化 → 全量重置一次 | 卡片不变，仅动态提示变化，前缀缓存保留 |
| 动作类型引导 | 选卡时切换 | 每根 state_text 里提示优先参考 entry/modify 卡 |

---

## 2026-12-24 经验卡全面优化（P0~P3）

### 优化了什么
1. **抽卡保存完整特征**：`setup` 增加 `bull_count/bear_count/range10_width_atr`，以及大周期 `htf_trend/htf_bull_count/htf_bear_count/htf_label`；
2. **同局抽卡限流**：入场卡每局最多 2 张（setup 不同）、modify 最多 2 张、cancel 最多 1 张；按 |ΔR| 优先；
3. **modify 卡**记录 `decision.change` 并在文本显示本次调整目标；
4. **发卡排序**：动作类型优先（entry/modify）+ 有归因新卡优先 + 相似度 + |ΔR| 联合排序；同一来源局最多发 2 张；
5. **相似度特征扩展**：`card_features` 增加多空计数、区间宽度、HTF 计数/趋势及对应 `_SCALES`；
6. **Prompt 精简**：`CARD_PROMPT_BARS=12`、`CARD_PROMPT_H1_BARS=8`、`CARD_PROMPT_REASON=350`、`CARD_PROMPT_AFTER=200`；
7. **压缩兜底改多样性**：`_fallback_keep` 按动作多样性 + setup 覆盖 + |ΔR| 保留（入场卡约 60%，同 setup 最多 2 张）；AI 压缩提示要求入场卡至少六成。

### 为什么
- 卡库 600 张卡中只有 234 张有 `setup`（314 张入场卡只有 79 张有），旧卡无法按趋势/大周期/区间宽度做相似度匹配；
- 单局重复卡过多（如 `live_m45_0001` 27 张），modify/cancel 占比高（183/103），挤占了入场卡名额；
- 卡片平均 reason 650 字、bars 870 字，60 张卡约 12 万字符，prompt 过大；
- 压缩失败时按 |R| 兜底容易留下大量同局 modify 卡。

### 前后对比
| 项目 | 改前 | 改后 |
|---|---|---|
| 卡库 setup 覆盖 | 234/600（入场卡 79/314） | 新卡接近 100%（含多空计数/HTF/区间宽度） |
| 同局最多卡数 | 单局最多 27 张 | 入场≤2 + modify≤2 + cancel≤1 = 最多 5 张 |
| 单张卡文本 | K线 20 根 + H1 20 根 + reason 650 字 | K线 12 根 + H1 8 根 + reason 350 字 |
| 发卡排序 | 相似度后强制“有归因优先”打断 | 动作类型→归因→相似度→|ΔR| 联合排序 |
| 同来源局发卡 | 最多 30 张同局卡 | 每局最多 2 张 |
| 经验卡对历史复盘的影响 | — | 不改变规则重放结果（53 笔 / 64.2% / +32.00R） |
| 测试 | — | 新增 2 个测试，302 passed |

---

## 2026-12-24 小周期时间止损：第 10 根/0.25R → 第 15 根/0.5R

### 优化了什么
- `SMALL_TF_EXIT_BARS = 15`、`SMALL_TF_EXIT_MIN_R = 0.5`。

### 为什么
- 原参数（第 10 根、<0.25R 离场）已经能救回滞涨单，但扫描参数时发现第 15 根/0.5R 在同样 53 笔订单下总 R 更高、回撤更小。

### 前后对比（125 笔历史订单规则重放）
| 指标 | 第10根/0.25R | 第15根/0.5R |
|---|---:|---:|
| 笔数 | 53 | 53 |
| 胜率 | 64.2% | 64.2% |
| 总 R | +30.98R | **+32.00R** |
| 盈亏比 | 2.00 | 1.94 |
| 盈利因子 | 3.57 | 3.46 |
| 最大回撤 | -4.23R | **-2.72R** |

---

## 2026-12-24 关闭追单上限

### 优化了什么
- `ENTRY_MAX_CHASE_ATR = 0.0`（0 表示不限制）。

### 为什么
- 用户要求增加订单数、尝试关闭追单限制。

### 前后对比（125 笔历史订单规则重放）
| 指标 | 追单上限 3.0 | 追单上限关闭 |
|---|---:|---:|
| 笔数 | 48 | 53 |
| 胜率 | 66.7% | 64.2% |
| 总 R | +30.83R | +30.98R |
| 盈亏比 | 1.97 | 2.00 |
| 最大回撤 | -3.89R | -4.23R |

---

## 2026-12-24 关闭大周期确认 + 放宽距 EMA/突破距离（48 笔方案）

### 优化了什么
- `ENTRY_HTF_FILTER_ENABLED = False`
- `ENTRY_MIN_EMA_DIST_ATR = 0.0`
- `ENTRY_STOP_MIN_DIST_ATR = 0.2`

### 为什么
- 用户明确选择“关闭大周期确认”的方案以增加交易单数；之前对比中这是把 29 笔提升到 48 笔且总 R 上升的组合。

### 前后对比（125 笔历史订单规则重放）
| 指标 | 前10根±0.15ATR（29笔） | 放宽后（48笔） |
|---|---:|---:|
| 笔数 | 29 | 48 |
| 胜率 | 79.3% | 66.7% |
| 总 R | +22.46R | +30.83R |
| 盈亏比 | 1.38 | 1.97 |
| 最大回撤 | -2.60R | -3.89R |

---

## 2026-12-24 前 N 根触位拒绝（30 根 ±0.10ATR → 10 根 ±0.15ATR）

### 优化了什么
- 新增过滤：入场价在最近 N 根 K 线内被触及（±0.15 ATR）且触及当根收盘反向收回 ≥0.2 ATR → 拒绝（阻力/支撑已验证）。
- 初版为前 30 根 ±0.10ATR；用户选择改为前 10 根 ±0.15ATR。

### 为什么
- 复盘发现入场价若之前冲高回落/探底回升过，该位置再挂突破单容易失败；按“前 30 根/±0.10ATR”复盘 52 笔→31 笔、胜率 57.7%→74.2%、总 R +14.80R→+21.84R、回撤 -6.37R→-2.74R。
- 之后用户选择前 10 根 ±0.15ATR：29 笔、79.3%、+22.46R、回撤 -2.60R。

### 前后对比（125 笔历史订单规则重放）
| 指标 | 无触位过滤 | 前30根±0.10 | 前10根±0.15（当前） |
|---|---:|---:|---:|
| 笔数 | 52 | 31 | 29 |
| 胜率 | 57.7% | 74.2% | 79.3% |
| 总 R | +14.80R | +21.84R | +22.46R |
| 盈亏比 | 1.40 | 1.64 | 1.38 |
| 最大回撤 | -6.37R | -2.74R | -2.60R |

---

## 2026-12-24 放宽入场阈值增加订单

### 优化了什么
- `ENTRY_TREND_MIN_SCORE = 1`
- `ENTRY_MIN_EMA_SLOPE_ATR = 0.0`
- `ENTRY_HTF_MIN_SCORE = 2`（后随大周期确认一起关闭）
- `ENTRY_BREAKOUT_MIN_PRIOR_ATR = 0.25`（后随突破过滤一起关闭）
- `ENTRY_MAX_CHASE_ATR = 3.0`（后关闭）

### 为什么
- 用户要求增加交易笔数：放宽趋势/斜率/大周期/突破距离等入场门槛。

### 前后对比（125 笔历史订单规则重放）
| 指标 | 严格版（19笔） | 放宽版（31笔） |
|---|---:|---:|
| 笔数 | 19 | 31 |
| 胜率 | 73.7% | 67.7% |
| 总 R | +13.97R | +17.41R |
| 盈亏比 | 1.87 | 1.66 |
| 最大回撤 | -2.29R | -3.96R |

---

## 2026-12-24 突破前 5 根极值过滤（先开启后关闭）

### 优化了什么
- 新增 `ENTRY_BREAKOUT_FILTER_ENABLED` / `ENTRY_BREAKOUT_MIN_PRIOR_ATR`：place_stop 入场价需超过前 5 根高/低点至少 0.25 ATR。之后按用户要求关闭（`False`）。

### 为什么
- 复盘发现最终交易中，place_stop 入场价突破前 5 根极值的单子胜率/盈亏比明显更高；但开启后订单从 33 降到 18 笔，用户希望增加单数，因此关闭。

### 前后对比（历史重放）
| 指标 | 开启 0.25 | 关闭 |
|---|---:|---:|
| 笔数 | 26~31 | 48~53（配合其他放宽） |

---

## 2026-12-24 小周期时间止损（新增）

### 优化了什么
- 新增 `SMALL_TF_EXIT_ENABLED / SMALL_TF_EXIT_BARS / SMALL_TF_EXIT_MIN_R / SMALL_TF_HARD_EXIT_BARS`；引擎 `_small_tf_time_exit`：成交后第 N 根收盘浮盈 < MIN_R 则按收盘价离场。
- 初版为第 10 根 / 0.25R，后改为第 15 根 / 0.5R。

### 为什么
- “大周期定趋势、小周期做交易，小周期行情在小周期范围内结束”；避免滞涨单拖到止损。
- 纯硬性持仓上限会砍掉大趋势盈利单，所以只做“到期未达标离场”。

### 前后对比（125 笔历史订单规则重放）
| 指标 | 无时间止损 | 第10根/0.25R | 第15根/0.5R |
|---|---:|---:|---:|
| 笔数 | 53 | 53 | 53 |
| 胜率 | 58.5% | 64.2% | 64.2% |
| 总 R | +30.80R | +30.98R | +32.00R |
| 盈亏比 | 2.07 | 2.00 | 1.94 |
| 最大回撤 | -3.15R | -4.23R | -2.72R |

---

## 2026-12-24 挂单频率限制（max3 → max8）与冷却

### 优化了什么
- `PENDING_MAX_PLACEMENTS = 8`（从 3 放宽），`PENDING_CANCEL_COOLDOWN_BARS = 4`。

### 为什么
- max3 会误伤第 4 次以上调整后才成交的盈利单；max8 + 冷却 4 在降频和收益间更平衡。

### 前后对比（37 笔保留单）
| 指标 | max3+冷却4 | max8+冷却4 |
|---|---:|---:|
| 笔数 | 31 | 33 |
| 胜率 | 51.6% | 54.5% |
| 总 R | +6.06R | +8.78R |

---

## 2026-12-24 按品种适配止损/ATR

### 优化了什么
- 新增 `sim/symbol_rules.py`（12 个品种的 `stop_atr_target/min/max` + 别名归一），`entry_filter` 校验收敛后的最终止损 `|entry-sl|/ATR` 是否在品种范围内；提示词给出该品种参考。

### 为什么
- MT5 不同品种波动、跳空、stops_level 不同，统一用一套止损/ATR 不适用（如 XAUUSD 与 NIKKEI、NAS100 差异大）。

### 前后对比
- 旧 125 笔历史单重放结果不变（历史单止损基本都在范围内），属于对后续新单的约束；测试新增 `test_symbol_rules.py`。

---

## 2026-12-24 close 主动平仓限制

### 优化了什么
- `AI_CLOSE_MAX_ABS_R = 0.3`、`AI_CLOSE_REQUIRE_REVERSAL = True`：只允许浮盈/浮亏 ≤0.3R 且最近 2 根连续反向 K 线时 close。

### 为什么
- 复盘里主动平仓全部亏损；但同时 S12_no_close 完全禁止后 AI 行为漂移、成交变少，所以改为受限 close 而不是全禁。

### 前后对比
- 历史 6 次 close 中 4 次会被拦截（浮亏过深 2 次、浮盈过大 2 次），2 次允许。

---

## 2026-12-24 入场过滤新增：大周期确认 / 追单 / 限价延伸 / 震荡区间

### 优化了什么
- 大周期（动态取主周期上一级 `HIGH_TF_LABEL`，不写死 H1）趋势分 ≥3 → 后放宽至 ≥2 → 后关闭；
- `ENTRY_MAX_CHASE_ATR=2.0`（后 3.0，再关闭）；
- `ENTRY_LIMIT_MAX_EXT_ATR=2.0`（限价单离 EMA 过远禁挂）；
- `ENTRY_RANGE_STOP_MIN_DIST_ATR=0.4`、`ENTRY_RANGE_MIN_WIDTH_ATR=1.2`（震荡区间突破更严、窄区间禁突破）。

### 为什么
- 复盘 ep3/ep4（H1 不确认的震荡假突破）和 ep9（急跌 3.27ATR 后挂反向限价）的亏损；大周期同理适用于任意主周期（5m→30m、1h→4h 等）。

### 前后对比（S4 6 笔重放）
- 拦截 ep3（-0.78R）、ep4（-0.97R）、ep9（-0.73R），剩 ep1/ep6/ep8：3 笔 2 胜 1 小亏，约 +2.53R（样本内）。
