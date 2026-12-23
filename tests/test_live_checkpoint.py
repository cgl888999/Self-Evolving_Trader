from unittest.mock import Mock

import pandas as pd
import pytest

from sim import config as C, cards
from sim.engine import BarDecision, ZonePlan
from web import live


@pytest.fixture
def market(tmp_path, monkeypatch):
    monkeypatch.setattr(C, 'ENTRY_FILTER_ENABLED', False)   # 合成行情不满足入场过滤
    monkeypatch.setattr(C, 'SMALL_TF_EXIT_ENABLED', False)  # 聚焦重启恢复，不让小周期时间止损改写持仓状态
    monkeypatch.setattr(live, 'LIVE_EP_DIR', tmp_path / 'episodes')
    monkeypatch.setattr(live, 'LIVE_CARDS_DIR', tmp_path / 'live_cards')
    monkeypatch.setattr(C, 'CARDS_DIR', tmp_path / 'cards')
    monkeypatch.setattr(live.D, 'h1_closed_before', lambda *args: pd.DataFrame())
    rows = []
    def append(high=99, low=97, close=98):
        rows.append(dict(time=len(rows)*900, open=98, high=high, low=low,
                         close=close, tick_volume=10))
    for _ in range(C.WARMUP_BARS+5):
        append()
    def klines(*args):
        return pd.DataFrame(rows[-600:]), None
    monkeypatch.setattr(live.SPOT, 'klines', klines)
    monkeypatch.setattr(live.AIDecider, 'plan', Mock(return_value=ZonePlan('震荡区间', 100, 90)))
    decide = Mock(return_value=BarDecision('place_stop', 'buy', 100, 95, 105, 110))
    monkeypatch.setattr(live.AIDecider, 'decide', decide)
    def boot():
        e = live.LiveEngine('BTCUSDT', source='binance_spot', settings_path=tmp_path / 'settings.json', heat_cache=None)
        e._heat_feeds.clear()
        e._bootstrap()
        return e
    e = boot()
    e._worker_step()
    e._decision_requested = True
    e._worker_step()
    decide.side_effect = AssertionError('offline AI call')
    return e, boot, append, rows


def test_restart_pending_position_partial_exit_and_finalize(market):
    e, boot, append, rows = market
    eid = e.runner.episode_id
    e = boot()
    assert e.state()['pending']['entry'] == 100 and not e.queue
    append(102, 98, 101)
    e = boot()
    e._worker_step()
    assert e.runner.state.position and e.runner.state.risk == 5
    append(106, 98, 105)
    e = boot()
    e._worker_step()
    e = boot()
    assert e.runner.episode_id == eid and e.runner.state.position.half_closed
    assert e.runner.state.position.realized_R == .5
    assert e.runner._reviews[0][1] is e.runner.ep.steps[1]
    append(111, 101, 110)
    e = boot()
    e._worker_step()
    assert e.runner.done and e.runner.ep.result_R == 1.5
    original = e._checkpoint_path.read_bytes()
    e = boot()
    e._finalize(e.runner)
    assert not e._checkpoint_path.exists()
    e._checkpoint_path.write_bytes(original)  # 写卡后断电，重做收尾
    e = boot()
    e._finalize(e.runner)
    assert len(e.history) == 1 and e.pending_labels == [eid]
    saved, = cards.load_cards('震荡区间')
    assert saved['credit_R'] == 1.5 and saved['meta']['episode'] == eid
    assert boot().runner is None


def test_long_backlog_restart_during_recovery(market):
    e, boot, append, rows = market
    append(102, 97, 101)
    for _ in range(12):
        append()
    e = boot()
    e._worker_step()
    assert e.runner.state.position and len(e.queue) == 12
    e = boot()
    assert len(e.queue) == 12
    while e.queue:
        e._worker_step()
    assert e.runner.step == 13 and e.runner.state.position
    assert not boot().queue


def test_gap_and_corruption_do_not_overwrite_original(market):
    e, boot, append, rows = market
    original = e._checkpoint_path.read_bytes()
    append()
    rows[-1]['time'] += 900
    with pytest.raises(RuntimeError, match='不连续'):
        boot()
    assert original == e._checkpoint_path.read_bytes()
    e._checkpoint_path.write_bytes(b'bad')
    with pytest.raises(RuntimeError, match='恢复原模拟局失败'):
        boot()
    assert e._checkpoint_path.read_bytes() == b'bad'


def test_incremental_conversation_roundtrip(market):
    """重启后增量对话要接上，而不是从全新请求开始。"""
    e, boot, append, rows = market
    e.ai._convo = [{"role": "user", "content": "CARD"},
                   {"role": "assistant", "content": '{"action":"hold"}'}]
    e.ai._convo_ready = True
    e.ai._convo_system = "system"
    e.ai._convo_cycle = "震荡区间"
    e.ai._convo_cards = "CARD"
    e.ai._convo_bars = 2
    e.ai._last_bar_time = int(e.m15["time"].iloc[-1])
    e.ai._last_h1_time = None
    e.ai._last_extra = ""
    e.ai._last_pivots = ""
    e.ai._last_state = "空仓，无挂单。"
    e._save_active()

    e2 = boot()
    assert e2.ai._convo == e.ai._convo
    assert e2.ai._convo_ready is True
    assert e2.ai._convo_cards == "CARD"
    assert e2.ai._convo_bars == 2
    assert e2.ai._cards_text == "CARD"      # 重启后直接复用卡片块，保住缓存前缀
