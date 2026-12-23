# 本轮改动归档（黄金 15m 策略优化）

本目录单独整理本轮对生产代码的改动（文件副本在 `files/`，相对基线 `a1e170a` 的补丁在 `code_changes.patch`）。
这些改动已同步在仓库主目录的 `sim/`、`web/`、`tests/` 等位置，供实战/回测共用；实验方案只通过
`experiments/schemes.py` 的运行时参数开关区分，不重复改代码。

## 功能改动清单

1. **客观行情快照与趋势六条件**（`sim/market_setup.py`、`sim/ai_decider.py`、`sim/prompt.py`）
   - 程序按已收盘 K 线算：三均线排列、布林中轨斜率、价格在中轨同侧、近5根方向一致、布林带宽扩张、高低结构；
     以及 EMA20 斜率/距离（ATR）、近3根涨跌、20根区间位置。
   - 每根决策动态附到 prompt 的【客观指标】。
2. **入场过滤（程序硬拦截 + 提示词）**（`sim/entry_filter.py`、`sim/engine.py`、`sim/config.py`）
   - 趋势六条件本方 ≥ `ENTRY_TREND_MIN_SCORE`(4/6)；
   - EMA20 顺势斜率 ≥ `ENTRY_MIN_EMA_SLOPE_ATR`(0.5 ATR)；
   - 收盘距 EMA20 ≥ `ENTRY_MIN_EMA_DIST_ATR`(0.5 ATR)；
   - 突破单 `place_stop` 入场价距收盘 ≥ `ENTRY_STOP_MIN_DIST_ATR`(0.5 ATR)（过滤贴脸假突破）。
3. **移动止损节奏**（`sim/engine.py`、`sim/config.py`、`sim/prompt.py`）
   - 浮盈 ≥ 0.5R 才允许移动；新止损最多锁「浮盈 − 0.5R」（留 0.5R 回撤缓冲）；
   - 每次至少上移 0.25R；只能向盈利方向、不能越过现价；TP1 后自动保本并保留更有利止损。
4. **主动平仓 `close`**（`sim/engine.py`、`sim/ai_decider.py`、`sim/prompt.py`、`web/static/app.js`）
   - AI 持仓时可按当前收盘价主动平仓，实盘由桥接在局结束收尾时市价平真实持仓。
5. **挂单超时自动撤单**（`sim/engine.py`、`sim/config.py`、`sim/prompt.py`）
   - 空仓开仓挂单超过 `PENDING_CANCEL_BARS`(8) 根 K 线未触发自动撤单；持仓期间的反向平仓单不撤。
6. **经验卡按行情结构匹配**（`sim/card_features.py`、`sim/cards.py`）
   - 经验卡抽取保存 setup 特征，发卡按趋势/EMA/区间位置相似度排序；旧卡从最近 20 根 K 线反推特征。
7. **MT5 持仓止损按品种 stops_level 调整**（`web/mt5_trade.py`、`web/trading_bridge.py`）
   - 新增 `fit_position_stops`：持仓买单按 bid、卖单按 ask 校验口径（与 modify_order 一致）；
   - `_snap_stop_to_legal` 处理价格越过止损等边界；持仓改单失败退避。
8. **真 AI 回测工具**（`tools/backtest_ai.py`、`experiments/`）
   - `tools/backtest_ai.py`：当前规则真 AI 回测命令行（支持参数覆盖、方案名、输出目录、summary.json）。
   - `experiments/`：多方案定义、运行脚本、结果归档与排名。
9. **前端**（`web/static/app.js`、`viz/serve.py`、`viz/README.md`）
   - 动作标签“改止损/止盈”、`close` 徽标、挂单超时撤单事件展示；回放服务默认端口改为 8778，可与实战 8777 同时运行。

## 相关提交（用户已提交的部分）

- `a2960aa` 修改入场提交，移动止损
- `d5f9d44` 盈利的时候，才是慢慢移动止损
- `79aaa03` 过滤“贴脸假突破”、清理未成交挂单超过8根删除
