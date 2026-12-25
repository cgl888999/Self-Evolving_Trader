import unittest
from unittest.mock import patch

import pandas as pd

from sim import engine as E


def replay(actions, bars, costs=None):
    decisions = iter(actions)

    class Trader:
        def plan(self, _):
            return E.ZonePlan('震荡区间', 100, 90)

        def decide(self, _, state):
            return next(decisions, E.BarDecision('hold'))

    df = pd.DataFrame([(99, 100, 98, 99)] * 2 + bars,
                      columns=['open', 'high', 'low', 'close'])
    df['time'] = df.index * 900
    df['atr'] = 1.0
    runner = E.EpisodeRunner(Trader(), 'review', use_ticks=False, costs=costs)
    runner.begin(df, 0)
    for j in range(1, len(df)):
        if runner.feed(df, j):
            break
    runner.finish_data_end()
    return runner.ep


def place():
    return E.BarDecision('place_stop', 'buy', 100, 95, 105, 107,
                         market_context={'delta': 10}, flow_effect='confirm')


class ExecutionReviewTests(unittest.TestCase):
    def test_context_and_net_half_exit(self):
        ep = replay([place()], [(99, 106, 94, 94)], E.ExecutionCosts(2, 3, 4))
        self.assertEqual(ep.gross_R, 0)
        self.assertAlmostEqual(ep.cost_R, 200 * .0008 / 5)
        self.assertEqual(ep.net_R, -ep.cost_R)
        self.assertEqual(ep.result_R, ep.net_R)
        step = ep.steps[1]
        self.assertEqual(step['decision']['flow_effect'], 'confirm')
        self.assertEqual(step['decision']['market_context'], {'delta': 10})
        self.assertEqual(step['extra']['counterfactual']['delta_R'], ep.net_R)

    def test_stop_only_modify_is_applied_and_reviewed(self):
        # 修改发生在收盘 103（浮盈 0.6R），止损 95→97（锁 -0.6R，上移 0.4R，满足移动止损节奏）
        ep = replay([place(), E.BarDecision('modify', sl=97)],
                    [(99, 101, 98, 100), (100, 104, 99, 103), (101, 102, 95.5, 101)])
        self.assertEqual(ep.outcome, '止损')
        self.assertAlmostEqual(ep.net_R, -.6)          # 止损上移到 97，下一根低点 95.5 触发
        step = ep.steps[3]
        self.assertEqual(step['position']['sl'], 97)
        self.assertTrue(step['extra']['applied'])
        self.assertEqual(step['extra']['counterfactual']['changes'], {'sl': [95, 97]})

    def test_modify_without_future_intervention(self):
        ep = replay([place(), E.BarDecision('modify', tp2=110)],
                    [(99, 101, 98, 100), (100, 102, 99, 101), (101, 102, 95.5, 96)])
        self.assertAlmostEqual(ep.net_R, -.8)
        mod = ep.steps[3]['extra']['counterfactual']
        self.assertEqual(mod['bars'], 1)
        self.assertAlmostEqual(mod['hold_R'], -.8)  # 窗口末按收盘估值
        self.assertAlmostEqual(mod['delta_R'], 0)

    def test_modify_preserves_initial_risk_for_tp1(self):
        ep = replay([place(), E.BarDecision('modify', tp1=107)],
                    [(99, 101, 98, 100), (100, 102, 99, 101), (101, 106, 99, 105),
                     (105, 105, 95.5, 99)])
        self.assertAlmostEqual(ep.gross_R, -.2)
        # 不干预时：TP1 半仓落袋后剩半仓止损已移到入场价（保本），守住 0.5R
        self.assertAlmostEqual(ep.steps[1]['extra']['counterfactual']['action_R'], .5)
        self.assertAlmostEqual(ep.steps[3]['extra']['counterfactual']['delta_R'], -.7)
        self.assertEqual(ep.steps[3]['extra']['counterfactual']['changes'], {'tp1': [105, 107]})
        self.assertEqual(ep.steps[3]['extra']['reaction']['next_close_change'], 4)

    def test_outward_only_for_both_sides(self):
        for side, sign in [('buy', 1), ('sell', -1)]:
            sl = 100 - sign*5
            p = E.Position(side, 100, sl, 100+sign*5, 100+sign*7)
            st = E.EpisodeState(position=p, risk=5)
            def move(a, b):
                E._apply_decision(E.BarDecision('modify', tp1=a, tp2=b), st)
                self.assertEqual((p.sl, st.risk), (sl, 5))
            move(100+sign*9, 100+sign*11)
            expected = (100+sign*9, 100+sign*11)
            for targets in [(100+sign*8, 100+sign*10), (100+sign*12, 0),
                            (float('nan'), float('inf')), (-1, -2)]:
                move(*targets)
                self.assertEqual((p.tp1, p.tp2), expected)

    def test_stop_can_only_tighten_and_never_cross_price(self):
        for side, sign in [('buy', 1), ('sell', -1)]:
            p = E.Position(side, 100, 100 - sign * 5, 100 + sign * 5, 100 + sign * 7)
            st = E.EpisodeState(position=p, risk=5)
            # 放宽（往不利方向）被拒
            dec = E.BarDecision('modify', sl=100 - sign * 6)
            E._apply_decision(dec, st, ref_price=100 + sign * 2)
            self.assertEqual(p.sl, 100 - sign * 5)
            self.assertEqual(dec.sl, 0)
            self.assertIn('只能向盈利方向移动', dec.reason)
            # 越过现价被拒（买入止损放到现价上方 / 卖出止损放到现价下方）
            dec = E.BarDecision('modify', sl=100 + sign * 2.5)
            E._apply_decision(dec, st, ref_price=100 + sign * 2)
            self.assertEqual(p.sl, 100 - sign * 5)
            self.assertEqual(dec.sl, 0)
            self.assertIn('不能越过现价', dec.reason)
            # 向盈利方向收紧成功（买入上移 / 卖出下移）：需要浮盈≥0.5R、留0.5R缓冲、步长≥0.25R
            dec = E.BarDecision('modify', sl=100 - sign * 1)
            E._apply_decision(dec, st, ref_price=100 + sign * 4)   # 浮盈 0.8R，最多锁 0.3R
            self.assertEqual(p.sl, 100 - sign * 1)
            self.assertEqual(dec.sl, 100 - sign * 1)
            self.assertEqual(st.risk, 5)             # 初始风险分母不变

    def test_trailing_stop_only_moves_slowly_when_in_profit(self):
        p = E.Position('buy', 100.0, 95.0, 106.0, 110.0, initial_risk=5.0)
        st = E.EpisodeState(position=p, risk=5.0)
        # 浮盈 0.3R：允许移动但浮盈不足 0.5R → 拒绝
        dec = E.BarDecision('modify', sl=99.0)
        E._apply_decision(dec, st, ref_price=101.5)
        self.assertEqual(p.sl, 95.0)
        self.assertIn('浮盈', dec.reason)
        # 浮盈 1.0R（现价 105）：新止损最多锁 0.5R（102.5）；报 104.5 太贪 →
        # 不再整单作废，夹到上限 102.5 生效（旧止损 95 → 102.5，步长 1.5R 满足）
        dec = E.BarDecision('modify', sl=104.5)
        E._apply_decision(dec, st, ref_price=105.0)
        self.assertEqual(p.sl, 102.5)
        self.assertEqual(dec.sl, 102.5)
        self.assertIn('超过上限', dec.reason)
        self.assertIn('夹到上限', dec.reason)
        # 同样报 104.5：夹到上限后还是 102.5，与现有止损差 0R < 0.25R → 拒绝
        dec = E.BarDecision('modify', sl=104.5)
        E._apply_decision(dec, st, ref_price=105.0)
        self.assertEqual(p.sl, 102.5)
        self.assertEqual(dec.sl, 0)
        self.assertIn('每次移动至少', dec.reason)
        # 浮盈涨到 1.5R（现价 107.5）：每次至少上移 0.25R，103.0（+0.1R）被拒
        dec = E.BarDecision('modify', sl=103.0)
        E._apply_decision(dec, st, ref_price=107.5)
        self.assertEqual(p.sl, 102.5)
        self.assertIn('每次移动至少', dec.reason)
        # 上移到 104.0（+0.3R，锁 0.8R ≤ 1.0R 上限）→ 允许
        dec = E.BarDecision('modify', sl=104.0)
        E._apply_decision(dec, st, ref_price=107.5)
        self.assertEqual(p.sl, 104.0)

    def test_trailing_clamp_for_sell_side(self):
        p = E.Position('sell', 100.0, 105.0, 94.0, 90.0, initial_risk=5.0)
        st = E.EpisodeState(position=p, risk=5.0)
        # 卖单浮盈 1.0R（现价 95）：最多锁 0.5R（97.5）；报 95.5（锁 0.9R）→ 夹到 97.5
        dec = E.BarDecision('modify', sl=95.5)
        E._apply_decision(dec, st, ref_price=95.0)
        self.assertEqual(p.sl, 97.5)
        self.assertEqual(dec.sl, 97.5)
        self.assertIn('超过上限', dec.reason)
        self.assertIn('夹到上限', dec.reason)
        self.assertEqual(st.risk, 5.0)

    def test_clamped_trail_allows_small_improvement(self):
        """被夹到上限的移损不再要求 0.25R 步长：只要比现有止损多锁 ≥0.05R 就生效。"""
        p = E.Position('buy', 100.0, 95.0, 106.0, 110.0, initial_risk=5.0)
        st = E.EpisodeState(position=p, risk=5.0)
        # 先锁到 0.5R（102.5）
        dec = E.BarDecision('modify', sl=102.5)
        E._apply_decision(dec, st, ref_price=105.0)
        self.assertEqual(p.sl, 102.5)
        # 浮盈 1.12R（现价 105.6）：请求 105.5（锁 1.1R）超上限 0.62R → 夹到 103.10；
        # 比现有 0.5R 多 0.12R（<0.25R，但 ≥0.05R）→ 仍然生效
        dec = E.BarDecision('modify', sl=105.5)
        E._apply_decision(dec, st, ref_price=105.6)
        self.assertAlmostEqual(p.sl, 103.10, places=6)
        self.assertAlmostEqual(dec.sl, 103.10, places=6)
        self.assertIn('夹到上限', dec.reason)
        # 浮盈 1.16R（105.8）：夹到 103.30（+0.04R < 0.05R）→ 拒绝
        dec = E.BarDecision('modify', sl=104.8)
        E._apply_decision(dec, st, ref_price=105.8)
        self.assertAlmostEqual(p.sl, 103.10, places=6)
        self.assertEqual(dec.sl, 0)
        self.assertIn('每次移动至少', dec.reason)
        self.assertIn('夹到上限后至少 0.05R 即可', dec.reason)
        # 浮盈 1.20R（106.0）：夹到 103.50（+0.08R ≥ 0.05R）→ 生效
        dec = E.BarDecision('modify', sl=105.0)
        E._apply_decision(dec, st, ref_price=106.0)
        self.assertAlmostEqual(p.sl, 103.50, places=6)
        # 浮盈 1.22R（106.1）：夹到 103.60（+0.02R < 0.05R）→ 拒绝
        dec = E.BarDecision('modify', sl=105.1)
        E._apply_decision(dec, st, ref_price=106.1)
        self.assertAlmostEqual(p.sl, 103.50, places=6)
        self.assertIn('每次移动至少', dec.reason)

    def test_only_tp2_can_move_after_half_exit(self):
        ep = replay([place(), E.BarDecision('modify', sl=100, tp1=106, tp2=110)],
                    [(99, 101, 98, 100), (100, 106, 99, 105), (105, 108, 101, 107),
                     (107, 111, 101, 110)])
        step = ep.steps[3]
        self.assertTrue(step['position']['half_closed'])
        self.assertEqual(step['position']['tp1'], 105)
        # TP1 半仓后止损已移到入场价（保本），AI 想把止损改成别的价位无效
        self.assertEqual(step['position']['sl'], 100)
        self.assertEqual(step['extra']['counterfactual']['changes'], {'tp2': [107, 110]})
        self.assertEqual(ep.gross_R, 1.5)

    def test_delay_one_bar_misses_fill(self):
        ep = replay([place()], [(99, 101, 98, 99), (99, 99, 93, 94)])
        cf = ep.steps[1]['extra']['counterfactual']
        self.assertEqual(cf['delayed_R'], 0)
        self.assertEqual(cf['timing_delta_R'], -1)

    def test_cancel_does_not_use_decision_bar_or_later_actions(self):
        ep = replay([place(), E.BarDecision('cancel')],
                    [(99, 99, 98, 99), (99, 102, 92, 94)], E.ExecutionCosts(commission=1))
        self.assertIsNone(ep.net_R)
        cf = ep.steps[2]['extra']['counterfactual']
        self.assertAlmostEqual(cf['delta_R'], 1 + 195 * .0001 / 5)
        self.assertEqual(cf['action_R'], 0)

    def test_short_timeout_uses_config(self):
        short = E.BarDecision('place_limit', 'sell', 100, 105, 95, 93)
        with patch.object(E.C, 'MAX_BARS', 2), patch.object(E.C, 'SPREAD_BPS', 10):
            ep = replay([short], [(99, 101, 97, 98)])
        self.assertEqual(ep.outcome, '超时平仓')
        self.assertAlmostEqual(ep.net_R, .4 - 198 * .0005 / 5)

    def test_no_future_or_invalid_action(self):
        ep = replay([E.BarDecision('place_limit'), place()], [(99, 100, 98, 99)])
        self.assertFalse(ep.steps[1]['extra']['applied'])
        self.assertTrue(ep.steps[2]['extra']['applied'])
        for step in ep.steps[1:]:
            self.assertNotIn('counterfactual', step['extra'])

    def test_invalid_costs(self):
        for rate in [-1, float('nan'), float('inf')]:
            with self.assertRaises(ValueError):
                E.ExecutionCosts(slippage=rate)
