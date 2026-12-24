"""用当前引擎 + 当前提示词/入场过滤规则跑真 AI 回测（XAUUSD，主周期取 config 默认 15m）。

和实盘共用同一个 EpisodeRunner、AIDecider、经验卡、趋势快照、入场过滤、移动止损、close 动作，
所以这里跑出来的结果就是当前规则的直接反映。

用法：
  python tools/backtest_ai.py --dry-run              # 只检查数据和开局点，不调用模型
  python tools/backtest_ai.py --n 5 --seed 42        # 跑 5 局并落盘到 episodes/
  python tools/backtest_ai.py --n 5 --no-filter      # A/B：关闭程序硬性入场过滤（旧行为）
  python tools/backtest_ai.py --n 3 --no-cards       # A/B：不发经验卡
  python tools/backtest_ai.py --n 1 --start-index 5000 --no-save

注意：真 AI 回测会调用模型接口并消耗 token（每局多根 K 线 ≈ 十几次到几十次调用），
先用 --dry-run / --n 3 小样本试跑。假 AI 基准见 python -m sim.dummy_decider（不走提示词）。
"""
from __future__ import annotations

import argparse
import collections
import json
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sim import config as C, data as D, labels as LAB, llm, store
from sim import cards as CARDS
from sim.ai_decider import AIDecider
from sim.engine import pick_start, run_episode


def _summarize(results: list[dict]) -> dict:
    outcomes = collections.Counter(r["outcome"] for r in results)
    resolved = [r for r in results if r["R"] is not None]
    rs = [r["R"] for r in resolved]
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
        "avg_calls": round(sum(r["calls"] for r in results) / len(results), 1) if results else 0,
        "outcomes": dict(outcomes),
    }
    print("\n===== 汇总 =====")
    print(f"总 {len(results)} 局，有结果 {len(rs)} 局；结局分布：")
    for name, n in outcomes.most_common():
        print(f"  {name}: {n}")
    if rs:
        gw, gl = sum(wins), sum(losses)
        print(f"胜率(按R>0): {len(wins)}/{len(rs)} = {len(wins)/len(rs):.1%}"
              f"  平均R: {sum(rs)/len(rs):+.3f}  总R: {sum(rs):+.2f}")
        if wins and losses:
            print(f"平均盈利: {gw/len(wins):+.3f}R  平均亏损: {gl/len(losses):+.3f}R"
                  f"  盈亏比: {(gw/len(wins))/abs(gl/len(losses)):.2f}"
                  f"  盈利因子: {gw/abs(gl):.2f}")
        print(f"最好: {max(rs):+.2f}R  最差: {min(rs):+.2f}R")
    tp = sum(1 for r in results if r.get("tb") == "tp")
    sl = sum(1 for r in results if r.get("tb") == "sl")
    tm = sum(1 for r in results if r.get("tb") == "time")
    if tp + sl + tm:
        print(f"三重障碍标签：TP1先到 {tp} / 止损先到 {sl} / 时间到期 {tm}")
    print(f"总调用 {sum(r['calls'] for r in results)} 次，"
          f"prompt tokens {sum(r['prompt'] for r in results):,}，"
          f"completion tokens {sum(r['completion'] for r in results):,}")
    return metrics


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="当前规则下的真 AI 回测（XAUUSD M15/H1）")
    ap.add_argument("--n", type=int, default=1, help="跑多少局（默认 1）")
    ap.add_argument("--seed", type=int, default=42, help="随机种子（默认 42）")
    ap.add_argument("--start-index", type=int, default=None, help="指定开局 K 线下标（仅单局 --n 1 使用）")
    ap.add_argument("--scheme", default="custom", help="方案名称（写入 meta/summary，便于排名）")
    ap.add_argument("--out-dir", default=None, help="结果输出目录（默认 episodes/；实验方案放到 experiments/results/<方案>/）")
    ap.add_argument("--no-cards", action="store_true", help="不发经验卡")
    ap.add_argument("--no-filter", action="store_true", help="关闭程序硬性入场过滤（A/B 旧行为）")
    ap.add_argument("--no-htf", action="store_true", help="关闭大周期趋势确认（A/B）")
    ap.add_argument("--no-symbol-atr", action="store_true", help="关闭按品种的止损/ATR 规则（A/B）")
    ap.add_argument("--no-small-tf-exit", action="store_true", help="关闭小周期时间止损（A/B）")
    ap.add_argument("--no-breakout-filter", action="store_true", help="关闭突破前5根极值过滤（A/B）")
    ap.add_argument("--no-close-guard", action="store_true", help="关闭 close 防守限制（A/B）")
    ap.add_argument("--no-limit", action="store_true", help="禁止新的限价单 place_limit（只允许突破单）")
    ap.add_argument("--no-close", action="store_true", help="禁用 AI 主动平仓 close（只靠止盈/止损/移动止损/反向单出场）")
    ap.add_argument("--no-save", action="store_true", help="不写 episodes/ 和 CSV")
    ap.add_argument("--write-cards", action="store_true", help="把回测产生的新经验卡写回卡库（默认不写）")
    ap.add_argument("--min-tp1-atr", type=float, default=None, help="覆盖 C.MIN_TP1_ATR（A/B 参数用）")
    ap.add_argument("--cards-per-side", type=int, default=None, help="覆盖 C.CARDS_PER_SIDE")
    ap.add_argument("--trend-min-score", type=int, default=None, help="覆盖 C.ENTRY_TREND_MIN_SCORE")
    ap.add_argument("--ema-slope-min", type=float, default=None, help="覆盖 C.ENTRY_MIN_EMA_SLOPE_ATR")
    ap.add_argument("--ema-dist-min", type=float, default=None, help="覆盖 C.ENTRY_MIN_EMA_DIST_ATR")
    ap.add_argument("--stop-min-dist", type=float, default=None, help="覆盖 C.ENTRY_STOP_MIN_DIST_ATR")
    ap.add_argument("--htf-min-score", type=int, default=None, help="覆盖 C.ENTRY_HTF_MIN_SCORE")
    ap.add_argument("--max-chase", type=float, default=None, help="覆盖 C.ENTRY_MAX_CHASE_ATR")
    ap.add_argument("--limit-max-ext", type=float, default=None, help="覆盖 C.ENTRY_LIMIT_MAX_EXT_ATR")
    ap.add_argument("--range-stop-min-dist", type=float, default=None,
                    help="覆盖 C.ENTRY_RANGE_STOP_MIN_DIST_ATR")
    ap.add_argument("--trail-start", type=float, default=None, help="覆盖 C.TRAIL_START_PROFIT_R")
    ap.add_argument("--trail-buffer", type=float, default=None, help="覆盖 C.TRAIL_BUFFER_R")
    ap.add_argument("--trail-step", type=float, default=None, help="覆盖 C.TRAIL_MIN_STEP_R")
    ap.add_argument("--pending-cancel-bars", type=int, default=None, help="覆盖 C.PENDING_CANCEL_BARS")
    ap.add_argument("--breakout-min-prior-atr", type=float, default=None, help="覆盖 C.ENTRY_BREAKOUT_MIN_PRIOR_ATR")
    ap.add_argument("--small-tf-exit-bars", type=int, default=None, help="覆盖 C.SMALL_TF_EXIT_BARS")
    ap.add_argument("--small-tf-exit-min-r", type=float, default=None, help="覆盖 C.SMALL_TF_EXIT_MIN_R")
    ap.add_argument("--small-tf-hard-exit-bars", type=int, default=None, help="覆盖 C.SMALL_TF_HARD_EXIT_BARS")
    ap.add_argument("--dry-run", action="store_true", help="只检查数据/开局点，不调用模型")
    args = ap.parse_args(argv)

    if args.no_filter:
        C.ENTRY_FILTER_ENABLED = False
    if args.no_htf:
        C.ENTRY_HTF_FILTER_ENABLED = False
    if args.no_symbol_atr:
        C.SYMBOL_ATR_RULES_ENABLED = False
    if args.no_small_tf_exit:
        C.SMALL_TF_EXIT_ENABLED = False
    if args.no_breakout_filter:
        C.ENTRY_BREAKOUT_FILTER_ENABLED = False
    if args.no_close_guard:
        C.AI_CLOSE_MAX_ABS_R = 0.0
        C.AI_CLOSE_REQUIRE_REVERSAL = False
    if args.no_limit:
        C.ENTRY_ALLOW_LIMIT = False
    if args.no_close:
        C.AI_CLOSE_ENABLED = False
    for name, attr in (("min_tp1_atr", "MIN_TP1_ATR"), ("cards_per_side", "CARDS_PER_SIDE"),
                       ("trend_min_score", "ENTRY_TREND_MIN_SCORE"),
                       ("ema_slope_min", "ENTRY_MIN_EMA_SLOPE_ATR"),
                       ("ema_dist_min", "ENTRY_MIN_EMA_DIST_ATR"),
                       ("stop_min_dist", "ENTRY_STOP_MIN_DIST_ATR"),
                       ("breakout_min_prior_atr", "ENTRY_BREAKOUT_MIN_PRIOR_ATR"),
                       ("htf_min_score", "ENTRY_HTF_MIN_SCORE"),
                       ("max_chase", "ENTRY_MAX_CHASE_ATR"),
                       ("limit_max_ext", "ENTRY_LIMIT_MAX_EXT_ATR"),
                       ("range_stop_min_dist", "ENTRY_RANGE_STOP_MIN_DIST_ATR"),
                       ("trail_start", "TRAIL_START_PROFIT_R"),
                       ("trail_buffer", "TRAIL_BUFFER_R"),
                       ("trail_step", "TRAIL_MIN_STEP_R"),
                       ("pending_cancel_bars", "PENDING_CANCEL_BARS"),
                       ("small_tf_exit_bars", "SMALL_TF_EXIT_BARS"),
                       ("small_tf_exit_min_r", "SMALL_TF_EXIT_MIN_R"),
                       ("small_tf_hard_exit_bars", "SMALL_TF_HARD_EXIT_BARS")):
        value = getattr(args, name)
        if value is not None:
            setattr(C, attr, value)
    if args.out_dir:
        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        C.EPISODES_DIR = out
        C.EPISODES_CSV = out / "episodes.csv"

    df = D.load_m15()
    print(f"数据: {len(df)} 根 {C.BASE_TF_LABEL} K 线，"
          f"{int(df['time'].iloc[0])} ~ {int(df['time'].iloc[-1])}（{C.M15_PATH}）")
    print(f"方案: {args.scheme}  输出: {args.out_dir or C.EPISODES_DIR}")
    print(f"规则: 入场过滤={'关' if not C.ENTRY_FILTER_ENABLED else '开'}"
          f"（趋势≥{C.ENTRY_TREND_MIN_SCORE}/6, EMA斜率≥{C.ENTRY_MIN_EMA_SLOPE_ATR}ATR,"
          f" 距EMA≥{C.ENTRY_MIN_EMA_DIST_ATR}ATR, 突破距收盘≥{C.ENTRY_STOP_MIN_DIST_ATR}ATR)"
          f"  大周期确认={'关' if not C.ENTRY_HTF_FILTER_ENABLED else f'≥{C.ENTRY_HTF_MIN_SCORE}/6({C.HIGH_TF_LABEL})'}"
          f"  品种止损ATR={'开' if getattr(C, 'SYMBOL_ATR_RULES_ENABLED', True) else '关'}"
          f"  突破前5根极值={'关' if not getattr(C, 'ENTRY_BREAKOUT_FILTER_ENABLED', True) else f'≥{C.ENTRY_BREAKOUT_MIN_PRIOR_ATR:g}ATR'}"
          f"  追单上限={C.ENTRY_MAX_CHASE_ATR:g}ATR  震荡突破≥{C.ENTRY_RANGE_STOP_MIN_DIST_ATR:g}ATR"
          f"  限价单={'允许' if getattr(C, 'ENTRY_ALLOW_LIMIT', True) else '禁用'}"
          f"  close={'允许' if getattr(C, 'AI_CLOSE_ENABLED', True) else '禁用'}"
          f"(|R|≤{C.AI_CLOSE_MAX_ABS_R:g}, 需反向K={C.AI_CLOSE_REQUIRE_REVERSAL})"
          f"  移动止损(浮盈≥{C.TRAIL_START_PROFIT_R:g}R/缓冲{C.TRAIL_BUFFER_R:g}R/步长{C.TRAIL_MIN_STEP_R:g}R)"
          f"  挂单超时={C.PENDING_CANCEL_BARS}根/冷却{C.PENDING_CANCEL_COOLDOWN_BARS}根/上限{C.PENDING_MAX_PLACEMENTS}次"
          f"  小周期时间止损={'开' if getattr(C, 'SMALL_TF_EXIT_ENABLED', True) else '关'}"
          f"(第{C.SMALL_TF_EXIT_BARS:g}根<{C.SMALL_TF_EXIT_MIN_R:g}R, 硬上限={C.SMALL_TF_HARD_EXIT_BARS:g})"
          f"  MIN_TP1_ATR={C.MIN_TP1_ATR:g}  卡={'不发' if args.no_cards else f'每侧{C.CARDS_PER_SIDE}张'}"
          f"  模型={llm._model()}@{llm._base()}")
    if args.start_index is not None and args.n != 1:
        ap.error("--start-index 只能配合 --n 1 使用")

    rng = random.Random(args.seed)
    if args.dry_run:
        for k in range(max(1, args.n)):
            i0 = args.start_index if args.start_index is not None else pick_start(df, rng, train_only=True)
            t = int(df["time"].iloc[i0])
            print(f"  第{k+1}局开局 index={i0} time={t} close={float(df['close'].iloc[i0]):.2f}")
        print("dry-run 完成，未调用模型。")
        return 0

    store.ensure_dirs()
    results = []
    t0 = time.time()
    for k in range(args.n):
        rng_k = random.Random(args.seed + k)
        i0 = args.start_index if args.start_index is not None else pick_start(df, rng_k, train_only=True)
        # 每局独立 AI（独立上下文/对话/用量统计）；经验卡按开局时间排重
        around_time = int(df["time"].iloc[i0])
        provider = None if args.no_cards else CARDS.make_provider()
        ai = AIDecider(card_provider=provider, around_time=around_time)
        ai.symbol = "XAUUSD"
        ai.interval = C.BASE_TF_LABEL
        episode_id = store.next_episode_id()
        print(f"\n[{k+1}/{args.n}] {episode_id} 开局 index={i0} "
              f"close={float(df['close'].iloc[i0]):.2f}，开始…", flush=True)
        ts = time.time()
        ep = run_episode(df, ai, episode_id, rng_k, train_only=True, start_index=i0)
        meta = {
            "model": llm._model(), "base": llm._base(),
            "prompt_tokens": ai.usage["prompt"], "completion_tokens": ai.usage["completion"],
            "calls": ai.usage["calls"], "cache_hit": ai.usage.get("cache_hit", 0),
            "cache_miss": ai.usage.get("cache_miss", 0),
            "train_only": True, "seed": args.seed + k, "scheme": args.scheme,
            "entry_filter": bool(C.ENTRY_FILTER_ENABLED),
            "entry_trend_min": C.ENTRY_TREND_MIN_SCORE,
            "entry_ema_slope_min": C.ENTRY_MIN_EMA_SLOPE_ATR,
            "entry_ema_dist_min": C.ENTRY_MIN_EMA_DIST_ATR,
            "entry_stop_min_dist": C.ENTRY_STOP_MIN_DIST_ATR,
            "entry_breakout_min_prior_atr": C.ENTRY_BREAKOUT_MIN_PRIOR_ATR,
            "entry_htf_filter": bool(getattr(C, "ENTRY_HTF_FILTER_ENABLED", True)),
            "entry_htf_min": C.ENTRY_HTF_MIN_SCORE,
            "symbol_atr_rules": bool(getattr(C, "SYMBOL_ATR_RULES_ENABLED", True)),
            "entry_max_chase_atr": C.ENTRY_MAX_CHASE_ATR,
            "entry_limit_max_ext_atr": C.ENTRY_LIMIT_MAX_EXT_ATR,
            "entry_range_stop_min_dist": C.ENTRY_RANGE_STOP_MIN_DIST_ATR,
            "entry_range_min_width_atr": C.ENTRY_RANGE_MIN_WIDTH_ATR,
            "entry_allow_limit": bool(getattr(C, "ENTRY_ALLOW_LIMIT", True)),
            "ai_close_enabled": bool(getattr(C, "AI_CLOSE_ENABLED", True)),
            "ai_close_max_abs_r": C.AI_CLOSE_MAX_ABS_R,
            "ai_close_require_reversal": bool(C.AI_CLOSE_REQUIRE_REVERSAL),
            "pending_max_placements": C.PENDING_MAX_PLACEMENTS,
            "pending_cancel_cooldown_bars": C.PENDING_CANCEL_COOLDOWN_BARS,
            "small_tf_exit_enabled": bool(getattr(C, "SMALL_TF_EXIT_ENABLED", True)),
            "small_tf_exit_bars": C.SMALL_TF_EXIT_BARS,
            "small_tf_exit_min_r": C.SMALL_TF_EXIT_MIN_R,
            "small_tf_hard_exit_bars": C.SMALL_TF_HARD_EXIT_BARS,
            "trail_start": C.TRAIL_START_PROFIT_R, "trail_buffer": C.TRAIL_BUFFER_R,
            "trail_step": C.TRAIL_MIN_STEP_R, "pending_cancel_bars": C.PENDING_CANCEL_BARS,
            "min_tp1_atr": C.MIN_TP1_ATR, "cards": not args.no_cards,
            "cards_per_side": C.CARDS_PER_SIDE,
        }
        tb = None
        if not args.no_save:
            path = store.save_episode(ep, meta)
            ep_dict = store.load_episode(episode_id)
            if ep.result_R is not None:
                lab = LAB.compute_labels(ep_dict, df)
                if lab:
                    ep_dict["labels"] = lab
                    tb = lab.get("tb_label")
                    path.write_text(json.dumps(ep_dict, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                from sim import card_feedback
                card_feedback.record_episode(ep_dict)
            except Exception:
                pass
            if args.write_cards:
                cs = CARDS.extract_cards_from_episode(ep_dict, df)
                for c in cs:
                    c["symbol"], c["source"], c["interval"] = "XAUUSD", "backtest", C.BASE_TF_LABEL
                CARDS.save_cards(cs)
        res = {"episode_id": episode_id, "outcome": ep.outcome, "R": ep.result_R,
               "cycle": ep.cycle, "calls": ai.usage["calls"],
               "prompt": ai.usage["prompt"], "completion": ai.usage["completion"], "tb": tb}
        results.append(res)
        r_txt = "—" if ep.result_R is None else f"{ep.result_R:+.2f}R"
        print(f"  {episode_id}: {ep.outcome} {r_txt}  周期={ep.cycle}  "
              f"调用={ai.usage['calls']}  用时={time.time()-ts:.0f}s", flush=True)

    elapsed = time.time() - t0
    print(f"\n总用时 {elapsed:.0f}s")
    metrics = _summarize(results)
    if not args.no_save:
        out = Path(args.out_dir) if args.out_dir else C.EPISODES_DIR
        out.mkdir(parents=True, exist_ok=True)
        summary = {
            "scheme": args.scheme, "seed": args.seed, "n": args.n,
            "elapsed_s": round(elapsed), "metrics": metrics,
            "rules": {
                "entry_filter": bool(C.ENTRY_FILTER_ENABLED),
                "entry_trend_min": C.ENTRY_TREND_MIN_SCORE,
                "entry_ema_slope_min": C.ENTRY_MIN_EMA_SLOPE_ATR,
                "entry_ema_dist_min": C.ENTRY_MIN_EMA_DIST_ATR,
                "entry_stop_min_dist": C.ENTRY_STOP_MIN_DIST_ATR,
                "entry_breakout_min_prior_atr": C.ENTRY_BREAKOUT_MIN_PRIOR_ATR,
            "entry_breakout_min_prior_atr": C.ENTRY_BREAKOUT_MIN_PRIOR_ATR,
                "entry_htf_filter": bool(getattr(C, "ENTRY_HTF_FILTER_ENABLED", True)),
                "entry_htf_min": C.ENTRY_HTF_MIN_SCORE,
                "symbol_atr_rules": bool(getattr(C, "SYMBOL_ATR_RULES_ENABLED", True)),
            "symbol_atr_rules": bool(getattr(C, "SYMBOL_ATR_RULES_ENABLED", True)),
                "entry_max_chase_atr": C.ENTRY_MAX_CHASE_ATR,
                "entry_limit_max_ext_atr": C.ENTRY_LIMIT_MAX_EXT_ATR,
                "entry_range_stop_min_dist": C.ENTRY_RANGE_STOP_MIN_DIST_ATR,
                "entry_range_min_width_atr": C.ENTRY_RANGE_MIN_WIDTH_ATR,
                "entry_allow_limit": bool(getattr(C, "ENTRY_ALLOW_LIMIT", True)),
                "ai_close_enabled": bool(getattr(C, "AI_CLOSE_ENABLED", True)),
                "ai_close_max_abs_r": C.AI_CLOSE_MAX_ABS_R,
                "ai_close_require_reversal": bool(C.AI_CLOSE_REQUIRE_REVERSAL),
                "pending_max_placements": C.PENDING_MAX_PLACEMENTS,
                "pending_cancel_cooldown_bars": C.PENDING_CANCEL_COOLDOWN_BARS,
                "small_tf_exit_enabled": bool(getattr(C, "SMALL_TF_EXIT_ENABLED", True)),
                "small_tf_exit_bars": C.SMALL_TF_EXIT_BARS,
                "small_tf_exit_min_r": C.SMALL_TF_EXIT_MIN_R,
                "small_tf_hard_exit_bars": C.SMALL_TF_HARD_EXIT_BARS,
            "small_tf_exit_enabled": bool(getattr(C, "SMALL_TF_EXIT_ENABLED", True)),
            "small_tf_exit_bars": C.SMALL_TF_EXIT_BARS,
            "small_tf_exit_min_r": C.SMALL_TF_EXIT_MIN_R,
            "small_tf_hard_exit_bars": C.SMALL_TF_HARD_EXIT_BARS,
                "trail_start": C.TRAIL_START_PROFIT_R, "trail_buffer": C.TRAIL_BUFFER_R,
                "trail_step": C.TRAIL_MIN_STEP_R, "pending_cancel_bars": C.PENDING_CANCEL_BARS,
                "min_tp1_atr": C.MIN_TP1_ATR, "cards": not args.no_cards,
                "cards_per_side": C.CARDS_PER_SIDE,
            },
            "episodes": results,
        }
        (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
