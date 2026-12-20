"""多路管理和 ASGI 路由测试；不启动服务、不连接行情或模型。"""
import asyncio
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from sim import config as C
from web import live, markets


@pytest.fixture
def factory(tmp_path, monkeypatch):
    monkeypatch.setattr(live, 'LIVE_EP_DIR', tmp_path / 'episodes')
    monkeypatch.setattr(live, 'LIVE_CARDS_DIR', tmp_path / 'cards')
    monkeypatch.setattr(live.LiveEngine, 'start', Mock())
    monkeypatch.setattr(live.LiveEngine, 'stop', Mock())
    for attr, *_ in markets._RULES.values():
        monkeypatch.setattr(C, attr, getattr(C, attr))
    monkeypatch.setattr(live.SPOT, 'price', Mock(return_value=100))
    monkeypatch.setattr(live.F, 'price', Mock(return_value=100))
    single = tmp_path / '.live_settings.json'
    single.write_text(json.dumps(dict(source='binance_spot', symbol='BTCUSDT', interval='15m',
                                      atr_mult=.3, orderflow=False)), encoding='utf-8')
    path = tmp_path / '.multi_settings.json'
    return lambda: markets.MarketManager(path, single_settings_path=single)


def batch(symbols='BTCUSDT, ethusdt', intervals=('5m', '15m', '1h'), source='binance_spot'):
    return dict(source=source, symbols=symbols, intervals=list(intervals))


def test_migrate_checkpoint_and_restore_correct_market(factory):
    old = live.LIVE_EP_DIR / '.active.json.gz'
    old.parent.mkdir()
    live.checkpoint.write(old, {'version': 1, 'market': ['mt5', 'XAUUSD', '5m']})
    m = factory()
    assert not old.exists() and m.engines['m1']._checkpoint_path.exists()
    assert markets._target(m.engines['m1']) == ('mt5', 'XAUUSD', '5m')
    assert m.set_config({'interval': '1h'})['config']['interval'] == '1h'
    old.write_bytes(b'new single checkpoint')
    restarted = factory()
    assert restarted.read('get_config')['interval'] == '5m'
    assert old.read_bytes() == b'new single checkpoint'


def test_cartesian_limit_and_resume(factory):
    m = factory()
    assert m.active == 'm1' and not m.engines['m1'].orderflow_on and C.ATR_MULT == .3
    assert not m.remove('m1')['ok']
    m.start()
    result = m.add(batch('btcusdt， ethusdt  BTCUSDT'))
    assert result['ok'] and result['added'] == 5 and result['skipped'] == 4
    assert result['active'] == 'm2' and len(result['markets']) == 6
    assert live.LiveEngine.start.call_count == 6
    assert m.add(batch())['added'] == 0
    assert m.add(batch(source='binance'))['added'] == 6
    # 品种 × 周期组合数量不设上限
    assert len(m.engines) == 12
    m.toggle()
    restored = factory()
    assert restored.list_markets() == m.list_markets()
    assert restored.engines['m7'].paused and not restored.engines['m1'].paused
    assert restored.remove('m7')['active'] == 'm8'
    assert restored.remove('m12')['ok']
    assert live.LiveEngine.stop.call_count == 2
    assert factory().add(batch('XAUUSD', ['1h'], 'mt5'))['active'] == 'm13'


def test_no_market_count_cap(factory):
    # 品种 × 周期组合数量不设上限，也不再有可配置的名额
    assert not hasattr(markets, 'MAX_MARKETS')
    m = factory()
    symbols = ','.join(f'COIN{i}USDT' for i in range(40))
    result = m.add(batch(symbols, ['5m', '15m']))
    assert result['ok'] and result['added'] == 80
    assert len(m.engines) == 81
    assert 'max_markets' not in result
    assert factory().list_markets() == m.list_markets()


def test_remove_flushes_broker_trades_before_stop(factory):
    # 删市场前必须先收掉这一路在券商侧的挂单/持仓，否则会留下没人管的真实单据
    m = factory()
    assert m.add(batch('ETHUSDT', ['1h']))['ok']
    removed, calls = m.engines['m2'], []
    removed.bridge.flush = Mock(side_effect=lambda why: calls.append(('flush', why)))
    removed.stop = lambda: calls.append(('stop', None))
    assert m.remove('m2')['ok']
    assert calls == [('flush', '删除市场'), ('stop', None)]


def test_validation_and_pending_reservations(factory, monkeypatch):
    m = factory()
    for body in (None, {}, batch(''), batch('A$'), batch('BTCUSDT', []), batch('BTCUSDT', ['3m']),
                 batch('BTCUSDT', ['1h'], 'invalid'), batch('BAD!', ['5m'], 'tradingview')):
        assert not m.add(body)['ok'], body
    assert list(m.engines) == ['m1']
    assert m.add(batch('ETHUSDT', ['15m']))['ok']
    assert not m.set_config({'symbol': 'BTCUSDT', 'heat_ai': False})['ok']
    assert m.engines['m2'].heat_ai_on
    assert m.set_config({'interval': '1h'})['ok']
    assert m.set_config({'symbol': 'BTCUSDT'})['config']['interval'] == '1h'
    assert m.list_markets()['markets'][1]['symbol'] == 'BTCUSDT'
    assert m.add(batch('ETHUSDT', ['15m']))['added'] == 0  # 原市场尚未释放
    assert m.add(batch('BTCUSDT', ['1h']))['added'] == 0  # 目标已预留
    assert m.select('m1')['ok']
    assert not m.set_config({'interval': '1h'})['ok']
    assert not m.toggle('m2')['ok']
    assert not m.set_config({'symbol': 'SOLUSDT'}, 'm2')['ok']
    assert m.engines['m1'].switch_req is None
    assert not m.select('missing')['ok'] and not m.remove('missing')['ok']
    before = m.list_markets()
    monkeypatch.setattr(m, '_save', Mock(side_effect=OSError('disk full')))
    assert not m.add(batch('ETHUSDT', ['1h']))['ok']
    assert not m.remove('m1')['ok'] and not m.select('m2')['ok'] and not m.toggle()['ok']
    assert not m.set_config({'interval': '5m', 'orderflow': True, 'atr_mult': .9})['ok']
    assert not m.engines['m1'].orderflow_on and not m.engines['m1'].switch_req and C.ATR_MULT == .3
    assert m.list_markets() == before


def test_shared_settings_do_not_leak_webhook(factory, monkeypatch):
    manager = factory()
    manager.add(batch('ETHUSDT', ['1h']))
    override = Mock()
    monkeypatch.setattr(live.LLM, 'set_overrides', override)
    url = 'https://open.feishu.cn/open-apis/bot/v2/hook/abc-123'
    result = manager.set_config(dict(feishu_webhook_url=url, model={'model': 'test'},
                                     orderflow=True, heat_ai=False, cards_per_side=3,
                                     min_tp1_atr=2.5, atr_mult=.7))
    override.assert_called_once()
    assert result['ok'] and result['config']['market_id'] == 'm2'
    for mgr in (manager, factory()):
        for e in mgr.engines.values():
            assert e.feishu_webhook_url == url and e.orderflow_on and not e.heat_ai_on
            assert e.settings_path is None
        assert C.ATR_MULT == .7 and C.CARDS_PER_SIDE == 3 and C.MIN_TP1_ATR == 2.5
        assert url not in json.dumps([result, mgr.read('get_config'), mgr.list_markets()])
    assert not manager.set_config({'atr_mult': .5, 'cards_per_side': None})['ok'] and C.ATR_MULT == .7
    assert not manager.set_config({'feishu_webhook_url': 'http://example.org'})['ok']


@pytest.mark.parametrize('enabled', [False, True])
def test_http_routes_without_lifespan(factory, monkeypatch, enabled):
    m = factory()
    monkeypatch.setattr(C, 'MULTI_MARKET_ENABLED', enabled)
    monkeypatch.setattr(markets, 'MarketManager', lambda: m)
    if not enabled:
        monkeypatch.setattr(live, 'LiveEngine', lambda *args, **kwargs: m.engines['m1'])
    spec = importlib.util.spec_from_file_location('market_test_server', Path(live.__file__).with_name('server.py'))
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)

    async def run():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            for endpoint in ('state', 'config'):
                data = (await client.get('/api/' + endpoint)).json()
                assert data['multi_market'] is enabled
                assert data.get('market_id') == ('m1' if enabled else None)
            if not enabled:
                assert (await client.get('/api/markets')).status_code == 404
                assert (await client.post('/api/markets', json=batch())).status_code == 404
                return
            assert (await client.post('/api/markets', json=batch())).json()['active'] == 'm2'
            for endpoint in ('bars', 'heat', 'trace', 'state', 'config'):
                assert (await client.get('/api/' + endpoint)).json()['market_id'] == 'm2'
            for endpoint in ('toggle', 'config', 'switch'):
                result = await client.post('/api/' + endpoint, json={}, headers={'X-Market-Id': 'm1'})
                assert not result.json()['ok']
            assert (await client.post('/api/markets/m1/select')).json()['active'] == 'm1'
            assert (await client.delete('/api/markets/m1')).json()['active'] == 'm2'
    asyncio.run(run())


def test_account_and_trade_routes(factory, monkeypatch):
    m = factory()
    monkeypatch.setattr(C, 'MULTI_MARKET_ENABLED', True)
    monkeypatch.setattr(markets, 'MarketManager', lambda: m)
    spec = importlib.util.spec_from_file_location('trade_test_server', Path(live.__file__).with_name('server.py'))
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)

    cfg = {'enabled': True, 'risk_pct': 1.0}
    events = []

    class FakeTrade:
        @staticmethod
        def accounts(refresh=False):
            return [{'key': 'kvb', 'login': 50019988, 'server': 'KVBPlusMU-Real', 'connected': True}]

        @staticmethod
        def active_account():
            return {'key': 'kvb', 'login': 50019988, 'server': 'KVBPlusMU-Real', 'currency': 'USC',
                    'balance': 744.25, 'equity': 744.25, 'margin_free': 740.58, 'connected': True}

        @staticmethod
        def trade_config():
            return dict(cfg)

        @staticmethod
        def set_trade_config(**kw):
            cfg.update(kw)
            return dict(cfg)

        @staticmethod
        def switch_account(key):
            events.append(('switch', key))
            return {'ok': True, 'account': {'key': key, 'login': 50165397,
                                            'server': 'KVBPlusMUServer', 'connected': True}}
    server.mt5_trade = FakeTrade
    # 切换账户前必须先收尾所有真实单据；这里记录调用顺序并返回收尾了 2 个引擎
    server.flush_all_trades = lambda why: (events.append(('flush', why)), 2)[1]

    async def run():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            data = (await client.get('/api/accounts')).json()
            assert data['ok'] and data['active']['login'] == 50019988 and len(data['accounts']) == 1
            state = (await client.get('/api/state')).json()
            assert state['account']['connected'] and state['account']['balance'] == 744.25
            assert state['trading'] == {'enabled': True, 'risk_pct': 1.0, 'market_on': True}
            result = (await client.post('/api/trade', json={'enabled': False, 'risk_pct': 25},
                                        headers={'X-Market-Id': m.active})).json()
            assert result['ok'] and result['enabled'] is False and result['risk_pct'] == 10.0
            assert cfg == {'enabled': False, 'risk_pct': 10.0}          # 风险夹在 0.1–10
            result = (await client.post('/api/trade', json={'market_on': False},
                                        headers={'X-Market-Id': m.active})).json()
            assert result['ok'] and result['market_on'] is False
            assert not m.engines[m.active].trade_market_on
            saved = json.loads(m.path.read_text(encoding='utf-8'))['markets']
            assert [row['trade_market'] for row in saved if row['id'] == m.active] == [False]
            assert not (await client.post('/api/trade', json={'risk_pct': 'abc'})).json()['ok']
            result = (await client.post('/api/accounts/select', json={'key': 'kvb2'})).json()
            assert result['ok'] and result['account']['key'] == 'kvb2' and result['flushed'] == 2
            assert events == [('flush', '切换账户'), ('switch', 'kvb2')]   # 先收尾再切换
            server.mt5_trade = None                                     # 模块没就绪时降级不崩
            missing = (await client.get('/api/accounts')).json()
            assert missing['ok'] is False and missing['error'] == '交易模块未就绪'
            assert (await client.get('/api/trade')).json()['enabled'] is False
    asyncio.run(run())


def test_max_concurrent_ai_setting_roundtrip(factory):
    m = factory()
    assert C.MAX_CONCURRENT_AI == 0          # 默认 0 = 不限制
    res = m.set_config({'max_concurrent_ai': 3})
    assert res['ok'] and res['config']['max_concurrent_ai'] == 3
    assert C.MAX_CONCURRENT_AI == 3
    restored = factory()
    assert restored.read('get_config')['max_concurrent_ai'] == 3
    assert C.MAX_CONCURRENT_AI == 3
    # 负数按 0（不限制）处理
    res = m.set_config({'max_concurrent_ai': -5})
    assert res['ok'] and res['config']['max_concurrent_ai'] == 0
    assert C.MAX_CONCURRENT_AI == 0
