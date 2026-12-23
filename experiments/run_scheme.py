"""按方案名跑一组 10 局真 AI 回测，结果写到 experiments/results/<方案名>/。

用法：
  python experiments/run_scheme.py S2_tp1_1.5
  python experiments/run_scheme.py S2_tp1_1.5 --n 10 --seed 42
  python experiments/run_scheme.py --list

不会写经验卡库（不传 --write-cards）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
EXP = Path(__file__).resolve().parent
if str(EXP) not in sys.path:
    sys.path.insert(0, str(EXP))

from schemes import SCHEMES  # noqa: E402
from tools.backtest_ai import main as backtest_main  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="跑一个实验方案（黄金 15m 10 局）")
    ap.add_argument("scheme", nargs="?", help="方案名，见 --list")
    ap.add_argument("--list", action="store_true", help="列出所有方案")
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args(argv)
    if args.list or not args.scheme:
        for name, spec in SCHEMES.items():
            print(f"{name:20s} {spec['desc']}")
        return 0
    if args.scheme not in SCHEMES:
        print(f"未知方案：{args.scheme}；可用：{', '.join(SCHEMES)}")
        return 2
    spec = SCHEMES[args.scheme]
    outdir = EXP / "results" / args.scheme
    outdir.mkdir(parents=True, exist_ok=True)
    argv = ["--n", str(args.n), "--seed", str(args.seed),
            "--scheme", args.scheme, "--out-dir", str(outdir)]
    for flag, value in (spec.get("args") or {}).items():
        if value is None:
            argv.append(flag)
        else:
            argv.extend([flag, str(value)])
    return backtest_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
