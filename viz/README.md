# 回放器 viz/replay.html

逐步回看一局：双周期 K 线(M15+H1)+EMA20、支撑阻力位、每步决策、发给 AI 的全文。

## 两种打开方式

**1. 直接双击（无需服务器）**
双击 `replay.html`，点"选择文件"按钮，选一个 `../episodes/ep_XXXX.json`。

**2. 本地服务器（支持自动加载 + 浏览器预览）**
```
python viz\serve.py                 # 默认 8778，不和实战 8777 冲突
python viz\serve.py --port 8790     # 自定义端口
```
把要看的局复制进 viz：`copy ..\episodes\ep_0008.json viz\`
打开 `http://127.0.0.1:8778/replay.html?ep=ep_0008.json`（或直接 `http://127.0.0.1:8778/replay.html` 从下拉框选局）

## 界面

- 上图 H1 大周期，下图 M15；金线=EMA20。
- 红虚线=阻力(upper)、绿虚线=支撑(lower)，带 ±ATR 色带。
- 持仓/挂单时画入场、止损、tp1/tp2 标记线。
- 右侧面板：当前步的决策、理由，可展开"发给AI的经验卡 / user全文 / system / AI原始输出"。
- 底部：上一步 / 播放 / 下一步 / 进度条。

## 数据来源

每局 `episodes/ep_XXXX.json` 的 `meta.chart`(K线) 和每个决策步 `extra.trace`(发给AI的全文) 由 `sim/runner.py` 跑局时写入。
