"""续跑某个方案未完成的局（后台超时/单局异常中断后使用）。

按 seed=42 的原始 k 顺序补跑：已有 m 个 ep_*.json 时，从 k=m 开始，用同 seed+k 与同开局点
（pick_start(df, Random(seed+k))）把剩余局补齐；每局最多重试 3 次（上游 502 等瞬时错误）。
最后重建 summary.json。

用法：python experiments/resume_scheme.py S12_no_close
"""
from __future__ import annotations

import argparse
import random
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXP = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(EXP) not in sys.path:
    sys.path.insert(0, str(EXP))

from schemes import SCHEMES  # noqa: E402
from sim import data as D  # noqa: E402
from sim.engine import pick_start  # noqa: E402
from rebuild_summary import summarize  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("scheme")
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--retries", type=int, default=3)
    args = ap.parse_args(argv)
    if args.scheme not in SCHEMES:
        print("未知方案", args.scheme)
        return 2
    spec = SCHEMES[args.scheme]
    outdir = EXP / "results" / args.scheme
    outdir.mkdir(parents=True, exist_ok=True)
    existing = len(list(outdir.glob("ep_*.json")))
    print(f"{args.scheme}: 已有 {existing} 局，目标 {args.n} 局")
    if existing >= args.n:
        summarize(outdir, args.scheme)
        return 0
    df = D.load_m15()
    for k in range(existing, args.n):
        rng = random.Random(args.seed + k)
        i0 = pick_start(df, rng, train_only=True)
        cmd = [sys.executable, str(ROOT / "tools" / "backtest_ai.py"),
               "--n", "1", "--seed", str(args.seed + k), "--start-index", str(i0),
               "--scheme", args.scheme, "--out-dir", str(outdir)]
        for flag, value in (spec.get("args") or {}).items():
            if value is None:
                cmd.append(flag)
            else:
                cmd.extend([flag, str(value)])
        log = outdir / f"resume_k{k}.log"
        ok = False
        for attempt in range(1, args.retries + 1):
            print(f"[k={k} index={i0} seed={args.seed + k}] 第 {attempt} 次运行…", flush=True)
            with log.open("w", encoding="utf-8") as fh:
                proc = subprocess.run(cmd, cwd=str(ROOT), stdout=fh, stderr=subprocess.STDOUT)
            text = log.read_text(encoding="utf-8", errors="replace")
            # 单局成功会写出 ep_*.json（数量递增）；失败则重新跑同一 k
            if proc.returncode == 0 and len(list(outdir.glob("ep_*.json"))) > k:
                ok = True
                print(text.strip().splitlines()[-4] if text.strip() else "", flush=True)
                break
            print(f"  k={k} 失败（returncode={proc.returncode}）：{text.strip().splitlines()[-1] if text.strip() else ''}", flush=True)
        if not ok:
            print(f"k={k} 重试 {args.retries} 次仍失败，停止续跑")
            summarize(outdir, args.scheme)
            return 1
    summarize(outdir, args.scheme)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
