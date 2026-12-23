# Self-Evolving_Trader

**交流 QQ 群：1140687815**

---

## 群友反馈榜单

感谢群友的使用反馈与鼓励，以下为部分实测战绩与群友评价截图（聊天记录下方附对应高清原图，按时间从早到晚排列）：

<p align="center">
  <img src="qunyou/730BF11944C73931113107E72C811D37.png" alt="多日累计权益曲线 +224.74%" width="760" />
</p>
<p align="center"><sub>▲ 多日累计权益曲线总览（+2247.37 U / +224.74%，124 笔交易，胜率 65.3%）</sub></p>

---

<p align="center">
  <img src="qunyou/QQ20261216-163747.png" alt="群友反馈：实盘翻倍 +333.65%" width="480" />
</p>

<p align="center">
  <img src="qunyou/QQ20261216-163846.png" alt="群友反馈：MT5 多品种实测好评" width="480" />
</p>

<p align="center">
  <img src="qunyou/QQ20261216-163905.png" alt="群友反馈：黄金做空止盈与魔改A股封板" width="480" />
</p>

<p align="center">
  <img src="qunyou/QQ20261216-164009.png" alt="群友反馈：BTCUSDC 实盘盈利 +1900U 翻倍" width="480" />
</p>

---

<p align="center">
  <img src="qunyou/QQ20261216-164036.png" alt="群友反馈：双单浮盈 +1.19R / +1.29R" width="480" />
</p>
<p align="center">
  <img src="qunyou/9920D02641CCAEA9F4584404D9717B1B.jpg" alt="对应原图：浮盈 +1.19R（TP1 已平一半）" width="280" />
  <img src="qunyou/071A418A81420762B029472052276ED4.jpg" alt="对应原图：浮盈 +1.29R 空单持仓" width="280" />
</p>
<p align="center"><sub>▲ 上图聊天记录对应高清原图</sub></p>

---

<p align="center">
  <img src="qunyou/QQ20261216-164131.png" alt="群友反馈：ETH 挂单信号实测吃 20 点" width="480" />
</p>

---

<p align="center">
  <img src="qunyou/QQ20261216-164141.png" alt="群友反馈：自改事件合约 100% 胜率" width="480" />
</p>
<p align="center">
  <img src="qunyou/BCCAD1E36F88ED7C11080BEF148AF265.png" alt="对应原图：事件合约 +300U / 100% 胜率" width="720" />
</p>
<p align="center"><sub>▲ 上图聊天记录对应高清原图</sub></p>

---

<p align="center">
  <img src="qunyou/QQ20261216-164211.png" alt="群友反馈：浮盈 +1.70R 与主动延伸止盈" width="480" />
</p>
<p align="center">
  <img src="qunyou/0DF62321D1264DBEB857736F480DB239.jpg" alt="对应原图：精准挂空 K 线" width="203" />
  <img src="qunyou/647733E05767D9865D2D5A8D8AF220BC.jpg" alt="对应原图：模拟持仓浮盈 +1.70R" width="350" />
  <img src="qunyou/E0221BA64E28742EBE870CB45472ED9A.jpg" alt="对应原图：连续主动延伸止盈日志" width="180" />
</p>
<p align="center"><sub>▲ 上图聊天记录对应高清原图（精准入场 K 线 / +1.70R 持仓 / 延伸止盈时间线）</sub></p>

---

<p align="center">
  <img src="qunyou/QQ20261216-164331.png" alt="群友反馈：ETH 连续两笔实盘盈利与推送联动" width="480" />
</p>
<p align="center">
  <img src="qunyou/7785BAD27755D0BCEB1E43A40795377D.png" alt="对应原图：AI 实盘 15m 价格行为分析推送全文" width="380" />
</p>
<p align="center"><sub>▲ 上图聊天记录对应 AI 策略推送原图</sub></p>

---

<p align="center">
  <img src="qunyou/EC34459067BF817E3BE21D0D324AFD53.png" alt="群友私聊反馈：第一笔开门红" width="480" />
</p>

---

## 一局的流程（回测、实盘一致）

1. **开局 plan**：AI 看最近 200 根（`WARMUP_BARS`）+ 已收盘的大周期，给出：市场周期（五类之一）、上方阻力、下方支撑、可选 `skip`（铁丝网，跳过 5-50 根再重判，一局最多 5 次，超了作废）。
2. 程序用上下价 ± `ATR_MULT`（默认 0.75）× ATR 画出两条区间带。
3. 价格碰到区间带后，**每根新 K 线收盘** AI 选一个动作：hold / place_stop / place_limit / cancel / modify / close。每根收盘只调用一次（加重试）。
4. 一局最多走 `MAX_BARS`=80 根。价格离区间超过 2 ATR 且无单无仓 → 让 AI 换区间（最多 3 次）。
5. 结局：止盈 / 止损 / 超时平仓 / 未成交 / 多次换区间未成交 / 多次跳过无机会。记录 R 值。

周期由 M15 判，大周期（H1）只定方向。

## 市场周期（五类）

极速上涨、极速下跌、上涨通道、下跌通道、震荡区间。

## 规则（已定）

- **下单死规则**：买单 tp1>entry 且 sl<entry，卖单反之；必须给 entry/sl/tp1/tp2。
- **TP1 盈亏比锁 1.0-1.5**：只在越界时由程序移**止损**，不改 tp1。
- **半仓出场**：到 tp1 平一半；剩半仓**保持原止损扛到 tp2，不移保本**（回测 96 局最优出场法）。
- **止损止盈按 K 线结构放，AI 判断**，程序只兜底。提示词明确不要剥头皮。
- **TP1 最小点距** `MIN_TP1_ATR` 默认 3：程序先算好点数（3×当前 ATR）写进提示词，不够打回重挑，最多 2 次，仍不够保持 AI 决策。
- **区间宽度** ≥ `MIN_TP1_ATR`×ATR：不够打回重画最多 2 次，仍太窄 → 当铁丝网跳过（skip=5）。
- 同根 K 线同时碰止损止盈，用 tick 判谁先到（`USE_TICK_FOR_SAME_BAR`）。

## 经验卡

- 按周期分文件 `knowledge/cards/{五周期}.jsonl`；每张卡存 100 根 M15 + 80 根 H1（带 EMA20）。
- 发给 AI 时截尾：M15 60 根 + H1 50 根（`CARD_SHOW_M15/H1`）；决策时实时行情仍是 100/80。
- 每次决策发盈利卡最多 30 + 亏损卡最多 30（`CARDS_PER_SIDE`），排除与当前局前后各 3 天重叠的卡。
- 某周期某侧攒到 45 张（`COMPRESS_TRIGGER`）→ 压缩一次，AI 选 30 张留下，被压掉的归档到 `knowledge/cards/compressed_out/`（不删），日志 `_compress_log.jsonl`。
- 卡按周期分文件存。某周期某侧攒够阈值会触发压缩。具体张数等统计不随仓库公开。
- 实盘生成的经验卡写入卡库 `knowledge/cards/`，AI 发卡时一起发；实盘新卡带 `symbol` 字段。
- 三重障碍标签（`sim/labels.py`）：每局自动打 `tb_label / mfe_R / mae_R / mfe_bar / hold_to_time_R`，留作训练模型的客观标签。

## 提示词结构（顺序重要）

**最新行情放在最底部（AI 注意力最高处），不要动。**

- decide 的 user：硬性要求（TP1 最小点距）→ 经验卡 → 大周期 H1（只给已收盘，防未来函数）→ 持仓/挂单状态 → 辅助数据（开关开才有）→ **当前周期 K 线（最后）**。
- plan 的 user：硬性要求（区间最小点距）→ H1 → 辅助数据 → 当前周期 K 线。
- system = 人设/规则 + 全部 seed 资料（`knowledge/seed/` 8 份，只读手写）。
- 重试纠正文字追加在 user 末尾；同根 K 线的多次重试在面板里并成一段，用"── 第 N 次 ──"分隔。

## 目录

```
sim/            回测引擎（实盘共用）
  engine.py       EpisodeRunner（begin/feed）；skip / 换区间 / 出场
  rules.py        TP1 盈亏比锁定
  ai_decider.py   plan/decide 两阶段 + 重试打回 + 流式钩子 + extra_context
  prompt.py       提示词拼装（build_plan_prompt / build_decide_prompt）
  llm.py          模型调用、chat_stream、extract_json、base/model/key 覆盖
  cards.py        经验卡抽取 / 发卡 / AI 压缩 / 归档
  labels.py       三重障碍标签
  data.py         读 parquet、ATR/EMA20（无未来函数）、H1_PROVIDER 钩子
  config.py       全部默认参数（改规则先看这里）
  dummy_decider.py 假 AI 回测基准；backtest_exit.py 出场法回测；report.py / labels_report.py / cards_stat.py 汇总
web/            实战看盘
  server.py       FastAPI，只绑 127.0.0.1:8777
  live.py         LiveEngine：行情轮询线程 + AI 决策线程 + SSE 流式 + 配置读写 + 落盘（_finalize / _check_labels）
  binance_feed.py K 线 / 价格；orderflow.py 订单流 + 期权；heat.py 挂单热力图 + 成交量分布
  static/         index.html、app.js、style.css、bg.js、vendor/lightweight-charts 4.2.3
viz/            回测回放器（serve.py + replay.html）
knowledge/      seed/ cards/ cards_live/
episodes/       回测局 97 个；episodes_live/ 实盘局（目前 0 个，端到端路径尚未验证）
```

## 数据（本机）

- K 线：`D:\MT5_K线数据\XAUUSD_M15.parquet`、`..._H1.parquet`（到 2026-09；`time` 秒级 Unix）
- tick：`D:\MT5_tick数据\tickmonths\XAUUSD_YYYYMM.parquet`（`ms` 毫秒级；`bid_p`/`ask_p` 为价格×100）

默认使用内置默认接口。API Key 可在设置页填写，或通过环境变量提供；切换 API URL 时请填写对应接口的 Key。**不要提交密钥。**

## 实战看盘

- 币安 USDⓈ-M 公开接口，无需 key。预设 XAUUSDT/XAGUSDT/BTCUSDT/ETHUSDT/SOLUSDT，也可手填（程序核对合约存在）。周期 5m/15m/30m/1h/4h，大周期自动配。
- 页面：顶栏品种+周期+价格+AI 状态+收盘倒计时；M15 主图 + H1 小图 + 右栏（决策/持仓/时间线/设置）。切换品种/周期只在设置页做。不显示战绩、今日 R、MT5 灯。
- 两个 AI 辅助开关（独立）：**订单流/期权辅助**（持仓量变化、主动买卖量、多空占比、期权墙、Max Pain、Put/Call、IV；期权接口用 `underlyingAsset=XAU`）；**热力图/成交量辅助**（挂单墙、现价±1ATR 挂单量比、成交量分布 POC/价值区）。原则：只给数字和中性描述、不下结论，取不到的部分自动跳过。
- 图上两层（可单独关）：挂单热力图（每 10 秒快照，青=买、红=卖）；成交量分布（近 72 小时 1 分钟 K 线估算，POC 金线）。
- 存盘（重启不丢，均在 .gitignore）：设置值 `web/.live_settings.json`；热力图分钟桶 `web/.heat_cache.jsonl`（保留 48 小时）；模型自定义 `web/.model_cfg.json`。

接口：`/api/state`（1s 轮询）、`/api/bars`、`/api/heat?since=`、`/api/trace`（最近一次发给 AI 的全文）、`/api/stream`（SSE）、`/api/config`（GET/POST）、`/api/toggle`、`/api/switch`、`/replay/`。

## 实盘下单（MT5）

模拟局仍是唯一的决策与记账来源，券商只是执行端：`web/trading_bridge.py` 把 `sim/engine.py` 的状态差量镜像成真实挂单/改单/部分平仓/平仓，再按 2 秒一次对账把券商侧的成交与止损回灌给模拟局。

- **品种列表**：MT5 模式下，页面设置页的品种下拉**直接读终端品种目录**（`symbols_get()`），常用品种排最前，切换账户后自动重读。终端没连上时才退回内置的几个。
- **开关**：设置页「全局实盘下单」（`web/.trade_cfg.json`，**默认开**）+ 每个市场独立的「本市场下单」。顶栏在开启时显示红色「实盘下单中」，本市场停单时降级为琥珀色。开关只拦新开仓，已有持仓永远继续被管理。
- **手数**：按风险百分比算（默认 1%）：`余额 × 风险% ÷ (止损距离 × 合约规模)`，向下取整到 `volume_step`；不足最小手时按最小手下单并在日志里标注真实风险。
- **注释带周期**：每张单的 comment 形如 `SET 15m XAUUSD`（MT5 上限 31 字符，超长先截品种不丢周期）。
- **隔离**：每个市场用 `magic = crc32(symbol|interval)` 独立记账，多品种/多周期互不干扰；净额账户下同品种反向信号直接跳过。
- **多账户**：`web/.mt5_accounts.json` 只存终端路径（不存密码）。切换前会先把所有市场的真实挂单/持仓收尾，再切会话；页面顶栏与设置页显示当前账户、服务器、余额、净值、可用。
- **安全兜底**：`stops_level` 校验、幂等（同 magic 最多 1 挂单 1 持仓）、券商成交后回灌、重启后不按当前价补仓、断线补抓历史 K 线期间不发单。

多市场默认开启（`sim/config.py` 的 `MULTI_MARKET_ENABLED`），品种 × 周期组合数量不设上限，能开多少由机器资源决定。

**各市场并行分析**：每个市场一套「行情线程 + AI 线程」，互不阻塞。周期标签（`C.BASE_TF_LABEL` 等）和 H1 行情钩子（`D.H1_PROVIDER`）都改成**线程内独立**（模块级 `__getattr__` 代理，调用方写法不用变），所以 A 市场在跑 5m 决策时，B 市场能同时跑 1h 决策，且各自的周期不会串台。代价是 N 个市场 = 最多 N 个并发模型请求，注意限流和费用。

### 立即分析

顶栏「立即分析」按钮（`POST /api/analyze`）：把最近这根**已收盘** K 线当成刚收盘，立刻走一次和收盘完全一样的决策流程——同样的提示词、同样的规则校验、同样的下单/挂单、同样的通知。

不绕过任何既有规则，触发不了时会明确告诉你原因：AI 暂停中、本局正在跳过、已有挂单或持仓（决策按收盘继续）、这根已经决策过。AI 思考期间按钮会禁用，避免重复触发。

### 实盘战绩统计

设置页顶部的「STATS · 实盘战绩」卡片：笔数、胜率、盈亏比、盈利因子、净盈亏、平均盈亏、最好/最差，以及按周期的分组。接口 `GET /api/trade-stats?days=90`。

- **只算本程序开的单**：按 `magic` 区间（770100–870099）过滤，手工单和其它 EA 的 magic 不会混进来。
- 一笔仓位会拆成多条 deal（开仓/平仓/部分平），按 `position_id` 归并后再把 `profit + commission + swap + fee` 加总，才是这一笔的真实盈亏。
- **查历史必须用服务器时间**：券商服务器时区和本机不同时，直接用本机 `now` 当 `history_deals_get` 的上界会把最近几小时的成交排除掉（时间戳比 now 还"晚"）。实现里两头各放宽 14 小时规避。

### 重启后接管

- 停机前有活动局：checkpoint 恢复后，桥接按 magic 认领券商侧的挂单/持仓，继续按本策略管理（止损、TP1 半仓、TP2、平仓）。
- checkpoint 丢了但券商还挂着本策略的仓位：启动后自动认领为「遗留持仓」，带着券商侧的止损止盈继续跑；模拟局开会后按新局决策，**不会被误平**。
- 认领前会校验票号是否属于本策略的 magic 区间——切换账户后旧 ticket 可能撞上别人的单号，不属于就绝不动。

### Windows 打包

```powershell
packaging\build.bat                    # 或在项目根目录：
python -m PyInstaller packaging/SelfEvolvingTrader.spec --noconfirm
```

产物是**单个 exe**：`dist\SelfEvolvingTrader.exe`，可以直接拷给别人，双击即启动并自动打开浏览器。

- 可写数据（设置、账户、经验卡、实盘局）放在 **exe 同级的 `data\`**；如果 exe 放在不可写的位置（如 `Program Files`），自动退回 `%LOCALAPPDATA%\SelfEvolvingTrader\data`。
- 单文件模式每次启动要把资源解压到临时目录，**首次启动约 10–20 秒**（之后由系统缓存加速），这是单文件换来的代价。
- 端口用环境变量 `CGL_PORT` 改，`CGL_OPEN_BROWSER=0` 可以不自动开浏览器。

真机验证脚本（会真的下单，只手动跑）：
```powershell
python tests\mt5_live_smoke.py            # 只读：账户信息 + order_check 干跑
python tests\mt5_live_smoke.py --pending  # 挂一张远价限价单再撤掉（不会成交）
python tests\mt5_bridge_live_smoke.py     # 桥接全流程，0.01 手真实开平仓
python tests\live_engine_bridge_live_smoke.py  # 引擎决策 → 桥接 → 券商 整链路（挂远价单，不成交）
```

## 运行

```powershell
cd D:\cl\Self-Evolving_Trader

# 实战看盘（长期运行建议自己在终端起）
python -m web.server          # http://127.0.0.1:8777/

# 改了 .py 必须重启；只改 static 前端不用重启，但把 index.html 里 ?v= 加 1

# 回测
python -m sim.dummy_decider                 # 假 AI 回测基准
python tools\backtest_ai.py --dry-run       # 当前规则真 AI 回测（先 dry-run，不调用模型）
python tools\backtest_ai.py --n 3 --seed 42 # 真 AI 回测 3 局（会消耗 token）
python viz\serve.py                         # 回放器：默认 8778，可与实战 8777 同时开
```

**回测基准**：改引擎/规则后 `python -m sim.dummy_decider`（假 AI，不走提示词）应仍输出固定的一组统计；数字没变说明引擎行为没变。基准数值记录在本地，不随仓库公开。

## 已知问题

- 出场法：三重障碍体检发现早期不少局平太早（浮盈没拿住）→ 改成"tp1 平一半、剩半仓扛原止损到 tp2"。该出场法以回测数据验证选优。
- 辅助数据（订单流/期权/挂单墙/成交量分布）是否有帮助**未评估**（勾上就用，不对比）。
- 币安限制：挂单深度每次最多 1000 档（黄金约覆盖现价上下 16 点，BTC 约 ±100 点）；不给历史挂单（热力图只能从服务启动起攒）；不提供清算热力图；成交量分布是 K 线估算，非逐笔。
- 具体回测胜率、盈亏比、每局记录等数据不随仓库公开，仅存本地。

## 先不做

- GRPO 先不做（等有显卡）。学习只靠经验库。
