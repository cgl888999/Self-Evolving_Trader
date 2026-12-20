from collections import deque
from threading import RLock
from unittest.mock import Mock

import pandas as pd
import pytest

from sim.engine import BarDecision, EpisodeRunner, ZonePlan
from web.live import LiveEngine, _compact


def bar(t, high=47730., close=47710.):
    return dict(time=t, open=47710., high=high, low=47690., close=close, atr=50.)


@pytest.fixture
def live():
    e = LiveEngine.__new__(LiveEngine)
    e.lock, e.queue = RLock(), deque()
    e.source, e.symbol, e.interval, e.tf_sec = 'binance_spot', 'BTCUSDT', '15m', 900
    e.paused, e.switch_req, e._decision_requested = False, None, True
    e._last_action_time = e._order_window = None
    e.m15 = pd.DataFrame([bar(0)])
    e.forming, e.price = bar(900, high=47800.), 47710.
    e.ai = Mock(last_trace={'phase': 'manual'})
    e.ai.plan.return_value = ZonePlan('下跌通道', 48046.55, 47405.13)
    e.ai.decide.return_value = BarDecision('place_limit', side='sell', entry=47780.,
                                           sl=48180., tp1=47320., tp2=47000.)
    e.runner = EpisodeRunner(e.ai, 'test', use_ticks=False)
    e.runner.begin(e.m15, 0)
    e.feishu_webhook_url = ''
    return e


def test_manual_pending_then_fill(live):
    e = live
    e._worker_step()
    r = e.runner
    assert r.phase == 'engaged' and r.state.pending.entry == 47780 and not r.state.position
    assert r.step == 0 and _compact(r.ep.steps[-1], 'test')['manual']
    assert not e._view_pos_pend(r.state)[2]  # 挂单前的 47800 不能算成交
    e._decision_requested = True
    e._worker_step()
    assert e.ai.decide.call_count == 2      # 有挂单时点“立即分析”照样再调一次模型
    e._observe_after_order(bar(900, high=47800., close=47785.))
    assert e._view_pos_pend(r.state)[2]
    e.m15 = pd.DataFrame([bar(0), e.forming])
    e.queue.append(1)
    e._worker_step()
    assert r.state.position.side == 'sell' and r.state.pending is None
    assert r.ep.steps[-1]['decision']['action'] == 'filled'
    assert r.step == 1 and len(r._reviews) == 1


def test_no_retroactive_fill_and_no_double_decision(live):
    e = live
    e._worker_step()
    e.m15 = pd.DataFrame([bar(0), e.forming])
    e.queue.append(1)
    e.ai.decide.return_value = BarDecision('hold')
    e._decision_requested = True
    e._worker_step()
    e._worker_step()
    assert e.runner.state.pending and not e.runner.state.position
    assert e.ai.decide.call_count == 2


def test_rejected_order_then_manual_reanalysis_still_calls_ai(live):
    e = live
    e.ai.decide.return_value.sl = 0
    e._worker_step()
    assert not e.runner.state.pending and e.runner.phase == 'waiting'
    assert not e.runner.ep.steps[-1]['extra']['applied']
    e._decision_requested = True
    e._worker_step()
    assert e.ai.decide.call_count == 2      # 被拒的同一根上点“立即分析”仍然会重新分析


def test_paused_without_request_never_calls_ai(live):
    e = live
    e.paused = True
    e._decision_requested = False
    e._worker_step()
    e.ai.decide.assert_not_called()


def test_stale_manual_decision_not_committed(live):
    """分析期间有新 K 线收盘：这次手动决策不提交，但也不留下忙碌状态。"""
    e = live
    e.paused = False
    e._decision_requested = True

    def advance(*args, **kwargs):
        e.m15 = pd.DataFrame([bar(0), bar(900)])
        return e.ai.decide.return_value

    e.ai.decide.side_effect = advance
    e._worker_step()
    assert not e.runner.state.pending and not e.ai_busy
    assert "行情已变化" in (e.error or "")


# ---------------- 立即分析 / 全量分析 ----------------

def test_request_analysis_always_triggers_regardless_of_state(live):
    """暂停、跳过、持仓/挂单、这根已分析过：都照样立即触发分析，不再报错拦下。"""
    live.paused = True
    live.runner.skip_left = 3
    live.runner.state.position = free_position()
    live.runner.engaged = True
    live._last_action_time = int(live.m15["time"].iloc[-1])
    live._worker_wakeup = Mock()
    live.ai.reset_conversation = Mock()
    for full in (False, True):
        live._decision_requested = False
        r = live.request_analysis(full=full)
        assert r["ok"] is True, r
        assert live._decision_requested is True
        assert live._worker_wakeup.set.called
    assert live.ai.reset_conversation.call_count == 1    # 只有全量那次清空上下文


def test_request_analysis_rejects_only_without_market_data(live):
    live.m15 = None
    r = live.request_analysis()
    assert r["ok"] is False and "行情" in r["error"]
    r = live.request_analysis(full=True)
    assert r["ok"] is False and "行情" in r["error"]


def test_request_analysis_sets_flag_when_clean(live):
    live.paused = False
    live._last_action_time = None
    live.runner.skip_left = 0
    live._worker_wakeup = Mock()
    r = live.request_analysis()
    assert r["ok"] is True
    assert live._decision_requested is True
    assert live._worker_wakeup.set.called


def test_request_full_analysis_resets_context_and_triggers_now(live):
    live.paused = False
    live._last_action_time = int(live.m15["time"].iloc[-1])
    live._decision_requested = False
    live._worker_wakeup = Mock()
    live.ai.reset_conversation = Mock()
    r = live.request_analysis(full=True)
    assert r["ok"] is True and "全量" in r["message"]
    live.ai.reset_conversation.assert_called_once()
    assert live._decision_requested is True
    assert live._worker_wakeup.set.called


def free_position():
    from sim.engine import Position
    return Position("buy", 100.0, 90.0, 110.0, 120.0)


def test_manual_analysis_runs_while_paused_and_clears_skip(live):
    """暂停里点立即分析：照样调模型、解除跳过，跑完这一次后仍然保持暂停。"""
    e = live
    e.paused = True
    e.runner.skip_left = 2
    e.runner.active = False
    e._decision_requested = False
    e._worker_wakeup = Mock()
    e.request_analysis()
    e._worker_step()
    assert e.ai.decide.call_count == 1
    assert e.runner.skip_left == 0 and e.runner.active is True
    assert e.runner.state.pending is not None        # AI 给的 place_limit 已生效
    assert e._decision_requested is False
    assert e.paused is True                          # 没把暂停开关改掉
    e._worker_step()                                 # 继续暂停，不再调模型
    assert e.ai.decide.call_count == 1


def test_manual_analysis_with_position_commits_decision(live):
    """有持仓/挂单时点立即分析：照常调模型并提交决策（同根可再决策一次）。"""
    e = live
    e.paused = False
    e.runner.state.position = free_position()
    e.runner.engaged = True
    e.forming = dict(time=900, open=100., high=101., low=99., close=100.5, atr=50.)
    e.price = 100.5
    e._order_window = None
    e._worker_wakeup = Mock()
    e._decision_requested = True
    e.ai.decide.return_value = BarDecision("hold", reason="继续持有")
    e._worker_step()
    assert e.ai.decide.call_count == 1
    assert e.runner.state.position is not None
    # 同一根再点一次：照样调模型、再记一条决策步（手动不判重）
    e.request_analysis()
    e._worker_step()
    assert e.ai.decide.call_count == 2
    assert len([s for s in e.runner.ep.steps
                if "decision" in s and s["bar_index"] == 0]) == 2
    assert e.runner.state.position is not None


def test_failed_manual_analysis_keeps_request_for_retry(live):
    """手动分析失败：请求不丢，退避后会重试这一次；重试成功才清掉请求。"""
    e = live
    e.paused = False
    e._decision_requested = True
    e.ai.decide.side_effect = RuntimeError("incomplete chunked read")
    with pytest.raises(RuntimeError):
        e._worker_step()
    assert e._decision_requested is True
    assert not e.ai_busy
    e.ai.decide.side_effect = None
    e.ai.decide.return_value = BarDecision("hold")
    e._worker_step()
    assert e._decision_requested is False
    assert e.ai.decide.call_count == 2


def test_manual_request_satisfied_by_bar_close_decision(live):
    """立即分析刚点完这根就收盘：正常收盘决策就算这次分析，不对同一根重复调模型。"""
    e = live
    e.paused = False
    e.ai.decide.return_value = BarDecision("hold")
    e._decision_requested = True
    e._worker_wakeup = Mock()
    e._worker_step()                                 # 第一次立即分析（bar 0）
    assert e.ai.decide.call_count == 1
    e.ai.decide.reset_mock()
    e.runner.state.pending = None
    e._order_window = None
    e.runner.engaged = True
    e.m15 = pd.DataFrame([bar(0), e.forming])
    e.queue.append(1)
    e._decision_requested = True                     # 又点了一次
    e._worker_step()                                 # 新收盘这根走正常流程，已经调了模型
    assert e.ai.decide.call_count == 1
    assert e._decision_requested is False
    e._worker_step()                                 # 不该对同一根再分析一遍
    assert e.ai.decide.call_count == 1


# ---------------- 失败重试：放回队列池 ----------------

def test_note_ai_failure_backoff_and_message(live):
    """失败退避 2 → 4 → 8 → 16 → 20 秒封顶，错误提示写清第几次、多久后重试。"""
    e = live
    e._ai_fail_count = 0
    delays = [e._note_ai_failure(RuntimeError("incomplete chunked read")) for _ in range(6)]
    assert delays == [2.0, 4.0, 8.0, 16.0, 20.0, 20.0]
    assert e._ai_fail_count == 6
    assert "第 6 次" in e.error and "放回队列" in e.error and "20 秒后重试" in e.error


def test_worker_loop_requeues_failed_analysis_then_clears_after_success(live):
    """分析抛异常：任务留在队列里，退避后重试；成功后计数清零、错误提示清掉。"""
    import threading
    e = live
    e._context_lock = threading.RLock()
    e._market_lock = threading.RLock()
    e._stop_event = threading.Event()
    e._worker_wakeup = threading.Event()
    e._activate_context = lambda: None
    e._ai_fail_count = 0
    e.error = ""
    waits = []
    e._stop_event.wait = lambda timeout=None: waits.append(timeout)
    calls = []

    def step():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("incomplete chunked read")
        e._stop_event.is_set = lambda: True
        return 0.5

    e._worker_step = step
    e._worker_loop()
    assert waits == [2.0]                     # 失败后退避 2 秒
    assert len(calls) == 2                    # 之后重试了一次（任务没丢）
    assert e._ai_fail_count == 0 and e.error == ""
