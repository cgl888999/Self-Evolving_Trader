from copy import deepcopy
import pandas as pd
from sim import cards as K
from sim.card_features import features, similarity
from sim.environment_stats import environment_stats


CYCLE = '震荡区间'
CTX = {'symbol': 'BTCUSDT', 'flow': {'imbalance': .65, 'delta': 32},
       'profile': {'location': 'above_vah'}, 'events': ['breakout'],
       'options': {'expiries': [{'atm_iv': .4, 'rr25': -.08, 'hours_to_expiry': 12}]},
       'book': {'quality': 'live', 'obi': .3}}


def episode():
    return {'episode_id': 'a', 'cycle': CYCLE, 'real_time_start': 1000,
            'gross_R': 2, 'cost_R': .1, 'net_R': 1.9, 'result_R': 1.9,
            'steps': [
                {'bar_index': 0, 'decision': {'action': 'place_limit'}, 'extra': {'applied': False}},
                {'bar_index': 1, 'decision': {'action': 'place_stop', 'side': 'buy',
                  'flow_effect': '等待确认', 'market_context': deepcopy(CTX)},
                 'extra': {'counterfactual': {'delta_R': 1.5}}},
                {'bar_index': 2, 'decision': {'action': 'filled'}},
                {'bar_index': 3, 'decision': {'action': 'modify'},
                 'extra': {'counterfactual': {'delta_R': -.3}}}]}


def test_extract_and_render(monkeypatch):
    monkeypatch.setattr(K.D, 'h1_closed_before', lambda *args: pd.DataFrame())
    df = pd.DataFrame({'time': [1000, 1900, 2800, 3700], 'open': 3, 'high': 4, 'low': 2, 'close': 3})
    ep = episode()
    cards = K.extract_cards_from_episode(ep, df)
    ep['steps'][1]['decision']['market_context'].clear()
    entry, modify = cards
    assert entry['market_context'] == CTX and entry['flow_effect'] == '等待确认'
    assert entry['result']['net_R'] == 1.9 and entry['result']['cost_R'] == .1
    assert modify['counterfactual']['delta_R'] == -.3 and not modify['market_context']
    assert K._split_win_loss(cards) == ([entry], [modify], [])
    assert entry['credit_R'] == 1.5 and modify['credit_R'] == -.3
    for c in cards:                       # 实盘落卡时会带 symbol，这里补上以匹配会话隔离
        c['symbol'] = 'BTCUSDT'
    monkeypatch.setattr(K, 'load_cards', lambda _: cards)
    text = K.make_provider()(CYCLE, None, CTX)
    assert '等待确认' in text and 'above_vah' in text and '-0.3R' in text
    assert '动作恶化' in text and '动作改善' in text


def test_cancel_without_actual_fill_and_legacy_fallback(monkeypatch):
    monkeypatch.setattr(K.D, 'h1_closed_before', lambda *args: pd.DataFrame())
    df = pd.DataFrame({'time': [1000, 1900], 'open': 3, 'high': 4, 'low': 2, 'close': 3})
    ep = {'episode_id': 'cancel', 'cycle': CYCLE, 'result_R': None, 'steps': [
        {'bar_index': 0, 'decision': {'action': 'cancel'}, 'extra': {'applied': True,
         'counterfactual': {'action_R': 0, 'hold_R': -1, 'delta_R': 1, 'bars': 1},
         'reaction': {'through': 2800, 'next_high_change': 1, 'next_low_change': -1, 'next_close_change': 0}}}]}
    card, = K.extract_cards_from_episode(ep, df)
    assert card['result']['R'] is None and card['credit_R'] == 1
    assert card['meta']['end_time'] == 2800
    old = dict(card, fmt=2, result={'R': 5, 'outcome': '止盈'}, counterfactual=None)
    neutral = dict(old, fmt=4, counterfactual={'delta_R': 0})
    unknown = dict(old, fmt=4)
    monkeypatch.setattr(K, 'load_cards', lambda _: [old, neutral, unknown, card])
    assert K.pick_cards(CYCLE, 2800) == []
    assert K.pick_cards(CYCLE, 2801) == [card, old]
    text = K.pick_cards_text(CYCLE, 2801)
    assert '动作贡献未知' in text and '无成交收益' in text and '下一根' in text


def test_ranking_legacy_and_time_guards(monkeypatch):
    monkeypatch.setattr(K.C, 'CARDS_PER_SIDE', 1)
    now = 1_700_000_000
    def card(r, ctx, end=now-500000):
        return {'meta': {'real_time_start': end-2000, 'end_time': end}, 'result': {'R': r}, 'market_context': ctx}
    old = card(15, {})
    del old['market_context']
    near, loss = card(1, CTX), card(-1, CTX)
    pool = [old, card(2, {'flow': {'imbalance': -.9}}), card(3, dict(CTX, symbol='ETHUSDT')),
            card(4, CTX, now+500000), card(5, CTX, now-1), near, loss]
    monkeypatch.setattr(K, 'load_cards', lambda _: pool)
    # 时间窗排除已关闭：刚结束的卡也参与排序；结束时间在未来的卡仍然不发。
    # 默认通用卡，不按品种优先；ETH 的卡按正常相似度参与排序。
    picked = K.pick_cards(CYCLE, now, CTX)
    assert picked == [card(3, dict(CTX, symbol='ETHUSDT')), loss]
    assert card(4, CTX, now+500000) not in picked
    assert K.pick_cards(CYCLE, now) == [old, loss]
    assert similarity(features(CTX), features(CTX)) == 1
    assert not features({'book': {'quality': 'stale', 'obi': 1}, 'flow': {'available': False, 'delta': 1}})


def test_raw_episode_stats_deduplicate_and_use_filled_entry():
    a, b = episode(), episode()
    b.update(episode_id='b', result_R=-1, net_R=-1)
    b['steps'][:0] = [{'decision': {'action': 'place_limit'}}, {'decision': {'action': 'cancel'}}]
    stats = environment_stats([a, b, a, dict(a, episode_id='c', steps=[])])
    assert all(row['count'] == 2 and row['win_rate'] == .5 and row['mean_R'] == .45 for row in stats)
    assert ('profile.location', 'above_vah') in {(r['dimension'], r['value']) for r in stats}
    assert ('options.rr25', 'negative') in {(r['dimension'], r['value']) for r in stats}


def test_cards_warn_when_price_scale_differs(monkeypatch):
    """显式开启跨品种时，价位尺度差得远必须给 AI 明确提醒（默认会话是隔离的）。"""
    monkeypatch.setattr(K.C, 'CARDS_CROSS_SYMBOL', True)
    gold_card = {'cycle': CYCLE, 'meta': {'real_time_start': 0, 'end_time': 0},
                 'result': {'outcome': '止盈', 'R': 1.0, 'credit_R': 1.0},
                 'decision': {'action': 'place_stop', 'side': 'sell', 'entry': 4040.0,
                              'sl': 4060.0, 'tp1': 4000.0, 'tp2': 3980.0},
                 'reason': '跌破后反弹到前高做空',
                 'bars': '4055.56,4057.76,4052.85,4054.19,4068.10,8757'}
    monkeypatch.setattr(K, 'load_cards', lambda _: [gold_card])
    monkeypatch.setattr(K.D, 'is_train', lambda *_: True)

    silver = K.pick_cards_text(CYCLE, None, {'symbol': 'XAGUSD', 'price': 42.5})
    assert '来自不同品种/时期' in silver and '案例价位约 4054.19' in silver
    assert '42.50' not in silver          # 现价不写进卡片块，保证前缀可缓存
    gold = K.pick_cards_text(CYCLE, None, {'symbol': 'XAUUSD', 'price': 4100.0})
    assert '案例价位约 4054.19' in gold   # 通用卡对所有品种都给同一段提示


def test_card_action_preference_and_episode_cap(monkeypatch):
    monkeypatch.setattr(K.D, 'is_train', lambda *_: True)
    monkeypatch.setattr(K.C, 'CARDS_PER_SIDE', 5)
    monkeypatch.setattr(K.C, 'CARD_MAX_PER_EPISODE_IN_PROMPT', 2)
    def mk(cid, ep, action, R, credit):
        return {'card_id': cid, 'cycle': CYCLE, 'fmt': 4,
                'meta': {'episode': ep, 'real_time_start': 0, 'end_time': 0},
                'result': {'R': R}, 'counterfactual': {'delta_R': credit},
                'decision': {'action': action, 'side': 'buy', 'entry': 1, 'sl': 0.5, 'tp1': 2, 'tp2': 3},
                'setup': {'trend': 'bull', 'ema_dist_atr': 1.0},
                'market_context': {}, 'reason': 'r', 'after': '', 'bars': '', 'h1_bars': ''}
    cards = [mk('m1', 'e1', 'modify', 1, 1), mk('m2', 'e1', 'modify', 1, 1),
             mk('m3', 'e1', 'modify', 1, 1), mk('s1', 'e2', 'place_stop', 1, 1),
             mk('s2', 'e2', 'place_stop', 1, 1), mk('s3', 'e2', 'place_stop', 1, 1)]
    monkeypatch.setattr(K, 'load_cards', lambda _: cards)
    picked = K.pick_cards(CYCLE, None, {}, prefer_action='entry')
    acts = [c['decision']['action'] for c in picked]
    assert picked and acts[0] == 'place_stop'
    # 动作类型均衡：入场卡配额(≥55%)多于 modify/cancel，同时不会完全没有 modify
    assert acts.count('place_stop') >= acts.count('modify')
    assert acts.count('place_stop') >= 1 and acts.count('modify') >= 1
    picked_m = K.pick_cards(CYCLE, None, {}, prefer_action='modify')
    acts_m = [c['decision']['action'] for c in picked_m]
    assert acts_m[0] == 'modify'
    # prefer_action 只改同配额内顺序，不改变动作配额
    assert sorted(acts) == sorted(acts_m)
    # 单局来源局最多 2 张
    assert sum(1 for c in picked if c['meta']['episode'] == 'e2') <= 2
    assert sum(1 for c in picked if c['meta']['episode'] == 'e1') <= 2


def test_extract_limits_same_episode_cards(monkeypatch):
    monkeypatch.setattr(K.D, 'h1_closed_before', lambda *args: pd.DataFrame())
    n = 60
    df = pd.DataFrame({'time': [1000 + i * 900 for i in range(n)],
                       'open': [3 + i * 0.01 for i in range(n)],
                       'high': [4 + i * 0.01 for i in range(n)],
                       'low': [2 + i * 0.01 for i in range(n)],
                       'close': [3 + i * 0.01 for i in range(n)], 'atr': [1] * n})
    ep = {'episode_id': 'lim', 'cycle': CYCLE, 'real_time_start': 1, 'result_R': 1.0,
          'steps': [
              {'bar_index': 50, 'decision': {'action': 'place_stop', 'side': 'buy', 'entry': 3, 'sl': 2, 'tp1': 4, 'tp2': 5},
               'extra': {'counterfactual': {'delta_R': 1.0}}},
              {'bar_index': 51, 'decision': {'action': 'place_stop', 'side': 'buy', 'entry': 3.2, 'sl': 2.2, 'tp1': 4.2, 'tp2': 5.2},
               'extra': {'counterfactual': {'delta_R': 0.8}}},
              {'bar_index': 52, 'decision': {'action': 'place_stop', 'side': 'buy', 'entry': 3.5, 'sl': 2.5, 'tp1': 4.5, 'tp2': 5.5},
               'extra': {'counterfactual': {'delta_R': 0.5}}},
              {'bar_index': 53, 'decision': {'action': 'modify', 'sl': 3.1},
               'extra': {'counterfactual': {'delta_R': 0.2}}},
              {'bar_index': 54, 'decision': {'action': 'modify', 'sl': 3.3},
               'extra': {'counterfactual': {'delta_R': 0.4}}},
          ]}
    cards = K.extract_cards_from_episode(ep, df)
    ent = [c for c in cards if c['decision']['action'] == 'place_stop']
    assert len(ent) <= 2
    assert all('bull_count' in c['setup'] or 'trend' in c['setup'] for c in cards)
