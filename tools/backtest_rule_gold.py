"""纯规则（不带 AI）黄金 10 局回测。不读取/写入经验卡，不调用模型。

与 tools/backtest_ai.py 使用相同的 10 个开局点（seed=42+k）和同一个引擎/当前规则，
但决策由 sim.rule_decider.RuleDecider 机械产生。结果仅供规则验证，不等同 AI 表现。
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sim import config as C, data as D  # noqa: E402
from sim.engine import pick_start, run_episode  # noqa: E402
from sim.rule_decider import RuleDecider  # noqa: E402


def _summarize(results):
    import collections
    outs = collections.Counter(r["outcome"] for r in results)
    rs = [r["R"] for r in results if r["R"] is not None]
    wins = [x for x in rs if x > 0]
    losses = [x for x in rs if x < 0]
    metrics = {
        "episodes": len(results), "resolved": len(rs),
        "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / len(rs), 4) if rs else None,
        "total_R": round(sum(rs), 4) if rs else 0.0,
        "mean_R": round(sum(rs) / len(rs), 4) if rs else None,
        "avg_win": round(sum(wins) / len(wins), 4) if wins else None,
        "avg_loss": round(sum(losses) / len(losses), 4) if losses else None,
        "payoff": round((sum(wins) / len(wins)) / abs(sum(losses) / len(losses)), 4)
                  if wins and losses else None,
        "profit_factor": round(sum(wins) / abs(sum(losses)), 4) if losses else None,
        "best": round(max(rs), 4) if rs else None,
        "worst": round(min(rs), 4) if rs else None,
        "outcomes": dict(outs),
    }
    print("\n===== 纯规则 10 局汇总 =====")
    for k, v in metrics.items():
        print(f"  {k}: {v}")
    return metrics


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out-dir", default="experiments/results/current_rules_10_no_ai")
    args = ap.parse_args(argv)
    df = D.load_m15()
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    results = []
    t0 = time.time()
    for k in range(args.n):
        rng_k = random.Random(args.seed + k)
        i0 = pick_start(df, rng_k, train_only=True)
        row = df.iloc[i0]
        ep_id = f"rule_{k + 1:02d}"
        ts = time.time()
        decider = RuleDecider("XAUUSD")
        ep = run_episode(df, decider, ep_id, rng_k, train_only=True, start_index=i0)
        R = ep.result_R
        print(f"[{k + 1}/{args.n}] index={i0} t={int(row['time'])} close={float(row['close']):.2f} "
              f"outcome={ep.outcome} R={'—' if R is None else f'{R:+.2f}'} "
              f"steps={len(ep.steps)} 用时={time.time() - ts:.0f}s", flush=True)
        results.append({"id": ep_id, "start_index": i0, "start_time": int(row["time"]),
                        "outcome": ep.outcome, "R": R, "steps": len(ep.steps)})
    metrics = _summarize(results)
    raw = json.dumps({"scheme": "current_rules_10_no_ai", "seed": args.seed,
                      "elapsed_s": round(time.time() - t0), "metrics": metrics,
                      "episodes": results}, ensure_ascii=False, indent=2)
    (out / "summary.json").write_text(raw, encoding="utf-8")
    print(f"\n结果已保存: {out / 'summary.json'}（未写经验卡）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
