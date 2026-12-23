"""读取 experiments/results/*/summary.json，按胜率 / 赚钱(总R) / 盈亏比 等综合排名。

用法：
  python experiments/analyze_results.py              # 排名所有方案，写 results/ranking.md + ranking.json
  python experiments/analyze_results.py --exclude S0_old_rules
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import sys
EXP = Path(__file__).resolve().parent
if str(EXP) not in sys.path:
    sys.path.insert(0, str(EXP))
try:
    from schemes import SCHEMES
except Exception:  # noqa: BLE001
    SCHEMES = {}
RESULTS = EXP / "results"


def _rank_value(v, reverse=True):
    """把 None 排到最后。"""
    return (v is None, -(v if v is not None else 0) if reverse else (v if v is not None else 0))


def load_summaries(exclude=()):
    rows = []
    for p in sorted(RESULTS.glob("*/summary.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("scheme") in exclude:
            continue
        if not d.get("desc"):
            d["desc"] = (SCHEMES.get(d.get("scheme"), {}) or {}).get("desc") or d.get("title") or ""
        rows.append(d)
    return rows


def rank(rows):
    # 每项指标独立排名（1=最好），综合名次取平均名次（越小越好）；None 记最后。
    metrics = ("win_rate", "total_R", "mean_R", "payoff", "profit_factor")
    ranks = {r["scheme"]: {} for r in rows}
    for m in metrics:
        ordered = sorted(rows, key=lambda r: _rank_value(r["metrics"].get(m)), reverse=False)
        for i, r in enumerate(ordered, 1):
            ranks[r["scheme"]][m] = i
    for r in rows:
        rr = ranks[r["scheme"]]
        rr["avg_rank"] = round(sum(rr.values()) / len(metrics), 3)
    return ranks


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exclude", nargs="*", default=[])
    args = ap.parse_args(argv)
    rows = load_summaries(set(args.exclude))
    if not rows:
        print("没有找到 summary.json")
        return 1
    ranks = rank(rows)
    rows.sort(key=lambda r: (ranks[r["scheme"]]["avg_rank"],
                             -(r["metrics"].get("total_R") or 0)))
    lines = ["# 黄金 15m 10 局回测方案排名", "",
             "口径：XAUUSD 15m，seed=42 同 10 个开局点，每个方案 10 局；不写经验卡库。",
             "综合名次 = 胜率/总R/平均R/盈亏比/盈利因子 五项名次的平均值（越小越好）。", "",
             "| 综合 | 方案 | 说明 | 有结果 | 胜率 | 总R | 平均R | 盈亏比 | 盈利因子 | 最好/最差 | 单局均调用 | 分项名次(胜率/总R/平均R/盈亏比/盈利因子) |",
             "|---:|---|---|---:|---:|---:|---:|---:|---:|---|---:|---|"]
    for r in rows:
        m = r["metrics"]
        rr = ranks[r["scheme"]]
        wr = "—" if m.get("win_rate") is None else f"{m['win_rate']*100:.0f}%"
        tot = m.get("total_R")
        tot_s = "—" if tot is None else f"{tot:+.2f}"
        mean = m.get("mean_R")
        mean_s = "—" if mean is None else f"{mean:+.3f}"
        payoff = m.get("payoff")
        payoff_s = "—" if payoff is None else f"{payoff:.2f}"
        pf = m.get("profit_factor")
        pf_s = "—" if pf is None else f"{pf:.2f}"
        best, worst = m.get("best"), m.get("worst")
        bw = "—" if best is None else f"{best:+.2f}/{worst:+.2f}"
        wr_c = m.get("win_rate")
        lines.append(
            f"| {rr['avg_rank']:.1f} | {r['scheme']} | {r.get('desc') or r.get('title') or ''} | "
            f"{m.get('resolved')}/{m.get('episodes')} | {wr} | {tot_s} | {mean_s} | {payoff_s} | {pf_s} | "
            f"{bw} | {m.get('avg_calls', '—')} | "
            f"{rr['win_rate']}/{rr['total_R']}/{rr['mean_R']}/{rr['payoff']}/{rr['profit_factor']} |")
    md = "\n".join(lines)
    print(md)
    (RESULTS / "ranking.md").write_text(md + "\n", encoding="utf-8")
    out = {"metrics": ["win_rate", "total_R", "mean_R", "payoff", "profit_factor"],
           "rows": [{"scheme": r["scheme"], "desc": r.get("desc") or r.get("title"),
                     "metrics": r["metrics"], "ranks": ranks[r["scheme"]]} for r in rows]}
    (RESULTS / "ranking.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
