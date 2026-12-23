# 黄金 15m 回测实验（方案对比与排名）

> **已生效**：按综合排名第一的 `S4_loose_entry` 修改了 `sim/config.py` 默认入场过滤阈值：
> 趋势六条件 ≥3/6、EMA20 斜率 ≥0.3 ATR、距 EMA20 ≥0.3 ATR、突破单距收盘 ≥0.3 ATR（其余规则不变）。

目标：黄金 XAUUSD 15m，每个方案跑 10 局（seed=42，同一组 10 个开局点），
**不把回测产生的新经验卡写回卡库**，比较各方案的胜率、赚钱能力（总 R / 平均 R）、盈亏比，
给出综合排名，并把实验相关的改动/结果单独整理在本目录下。

## 目录

- `schemes.py`：所有实验方案定义（只通过运行参数开关区分，不改动生产代码）
- `run_scheme.py`：按方案名跑 10 局，结果写到 `results/<方案名>/`
  ```
  python experiments/run_scheme.py --list
  python experiments/run_scheme.py S2_tp1_1.5
  ```
- `analyze_results.py`：读取所有 `results/*/summary.json` 生成排名
  ```
  python experiments/analyze_results.py
  ```
- `results/<方案名>/`：该方案的回测产物
  - `ep_XXXX.json`：每局完整记录（含步骤、理由、标签）
  - `episodes.csv`、`summary.json`、`run.log`
- `results/ranking.md` / `ranking.json`：最终综合排名
- `changes/`：本轮改动归档（改动文件清单、代码补丁、改动后的源文件副本）

## 方案说明

所有方案共用：真 AI（`deepseek-v4.1-flash-1214`）、黄金 M15/H1 数据、`seed=42` 同 10 个开局点、
回测脚本 `tools/backtest_ai.py`。经验卡只读取现有卡池，**不写回**（没有传 `--write-cards`）。

见 `schemes.py`；当前已有/计划的方案：
- **S0_old_rules**（参考）：第二轮之前的第一版规则（入场过滤 + close + 可移动止损，无移动止损节奏/贴脸过滤/挂单超时）
- **S1_current**：当前综合规则（趋势/EMA/贴脸突破入场过滤 + 移动止损节奏 + 8 根挂单超时 + close）
- **S2_tp1_1.5**：在 S1 基础上 `MIN_TP1_ATR=1.5`（尝试更早触发 TP1 半仓）
- **S3_tp1_2.0**：在 S1 基础上 `MIN_TP1_ATR=2.0`
- **S4_loose_entry**：在 S1 基础上放宽入场过滤（趋势≥3/6、EMA斜率≥0.3、距EMA≥0.3、突破距离≥0.3）
- **S5_no_cards**：在 S1 基础上不发经验卡
- **S6_no_filter**：在 S1 基础上关闭程序硬性入场过滤
- **S7_wide_trail**：在 S1 基础上把移动止损缓冲放宽到 0.75R / 浮盈门槛 0.75R
- **S8_tp1_1.5_loose**：S2 + S4 组合

## 最终结果（全部 10 局/方案，seed=42 同开局点，不写卡）

完整排名见 `results/ranking.md` / `results/ranking.json`（会随新方案更新）。当前 6 个方案：

| 综合名次 | 方案 | 有结果/10 | 胜率 | 总R（赚钱） | 平均R | 盈亏比 | 盈利因子 | 最好/最差 |
|---:|---|---:|---:|---:|---:|---:|---:|---|
| 1.6 | **S4_loose_entry**（放宽入场过滤） | 6 | 33% | **+0.05** | +0.008 | **2.04** | **1.02** | +1.96/-0.97 |
| 2.6 | S12_no_close（禁用 close） | 2 | 50% | -0.51 | -0.253 | 0.49 | 0.49 | +0.49/-1.00 |
| 3.4 | S1_current（当前综合规则） | 5 | 40% | -1.63 | -0.327 | 0.54 | 0.36 | +0.82/-1.00 |
| 4.0 | S0_old_rules（旧规则参考） | 6 | 50% | -1.66 | -0.277 | 0.24 | 0.24 | +0.32/-1.00 |
| 4.6 | S2_tp1_1.5（TP1 1.5ATR） | 5 | 20% | -2.23 | -0.446 | 1.04 | 0.26 | +0.78/-1.00 |
| 4.8 | S9_stop_only（禁止限价单） | 6 | 33% | -2.71 | -0.452 | 0.59 | 0.30 | +0.64/-1.00 |

- 当前仍是 **S4_loose_entry** 综合第一（已应用到 `sim/config.py` 默认值）；S9、S12 均未超过 S4。
- S12 因首轮上游 502 中断后由 `resume_scheme.py` 续跑完成（8 局未成交、2 局有结果），样本太小。
- 池化 5 个方案 28 笔成交：9 笔 `close` 主动平仓全部亏损离场；但禁用 close 的 S12 触发 AI 行为漂移（大量观望未成交），不能直接下结论。

## 未运行/备选方案

`S3_tp1_2.0`、`S5_no_cards`、`S6_no_filter`、`S7_wide_trail`、`S8_tp1_1.5_loose` 已在 `schemes.py` 中定义好，可直接用
`python experiments/run_scheme.py <方案名>` 补跑后重新 `python experiments/analyze_results.py` 更新排名。
