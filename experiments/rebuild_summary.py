"""从 results/<方案>/ep_*.json 重新计算 summary.json（后台超时中断/补跑后使用）。

用法：python experiments/rebuild_summary.py S4_loose_entry
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

EXP = Path(__file__).resolve().parent
if str(EXP) not in sys.path:
    sys.path.insert(0, str(EXP))
from schemes import SCHEMES  # noqa: E402
RESULTS = EXP / "results"


def summarize(outdir: Path, scheme: str):
    results = []
    for p in sorted(outdir.glob("ep_*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        meta = d.get("meta") or {}
        lab = d.get("labels") or {}
        results.append({
            "episode_id": d.get("episode_id") or p.stem,
            "outcome": d.get("outcome"), "R": d.get("result_R"),
            "cycle": d.get("cycle"), "calls": meta.get("calls"),
            "prompt": meta.get("prompt_tokens"), "completion": meta.get("completion_tokens"),
            "tb": lab.get("tb_label"),
        })
    rs = [r["R"] for r in results if r["R"] is not None]
    wins = [x for x in rs if x > 0]
    losses = [x for x in rs if x < 0]
    metrics = {
        "episodes": len(results), "resolved": len(rs),
        "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / len(rs), 4) if rs else None,
        "mean_R": round(sum(rs) / len(rs), 4) if rs else None,
        "total_R": round(sum(rs), 4) if rs else 0.0,
        "avg_win": round(sum(wins) / len(wins), 4) if wins else None,
        "avg_loss": round(sum(losses) / len(losses), 4) if losses else None,
        "payoff": round((sum(wins) / len(wins)) / abs(sum(losses) / len(losses)), 4)
                  if wins and losses else None,
        "profit_factor": round(sum(wins) / abs(sum(losses)), 4) if losses else None,
        "best": round(max(rs), 4) if rs else None,
        "worst": round(min(rs), 4) if rs else None,
        "avg_calls": round(sum(r["calls"] or 0 for r in results) / len(results), 1) if results else 0,
        "outcomes": dict(collections.Counter(r["outcome"] for r in results)),
    }
    spec = SCHEMES.get(scheme, {})
    summary = {
        "scheme": scheme,
        "desc": spec.get("desc", ""),
        "seed": 42, "n": len(results), "metrics": metrics,
        "rules": spec.get("args", {}),
        "episodes": results,
    }
    (outdir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    print(scheme, metrics)
    return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("scheme")
    args = ap.parse_args(argv)
    outdir = RESULTS / args.scheme
    if not outdir.is_dir():
        print(f"找不到目录 {outdir}")
        return 1
    summarize(outdir, args.scheme)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
