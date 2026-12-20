"""经验卡跨品种复用、发卡压缩、稳定 user 消息与缓存命中统计。"""
import pytest

from sim import cards as K, config as C, llm
from sim.ai_decider import AIDecider


def _market(sym, interval="5m", source="mt5"):
    return {"symbol": sym, "interval": interval, "source": source}


def _card(sym, r, bars_n=20, reason="理由" * 200, after="之后" * 120):
    bars = ";".join(f"{100+i},{101+i},{99+i},{100.5+i},{100.2+i},10,5,+5"
                    for i in range(bars_n))
    return {
        "cycle": "震荡区间", "fmt": 4,
        "meta": {"real_time_start": 1000, "end_time": 2000},
        "market_context": dict(_market(sym), price=100.0),
        "result": {"R": r, "outcome": "止盈" if r > 0 else "止损"},
        "counterfactual": {"delta_R": r},
        "decision": {"action": "place_stop", "side": "buy", "entry": 100.0,
                     "sl": 98.0, "tp1": 103.0, "tp2": 106.0},
        "bars": bars, "h1_bars": bars,
        "bars_struct": "", "h1_struct": "",
        "reason": reason, "after": after,
    }


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    old = C.CARDS_CROSS_SYMBOL, C.CARDS_PER_SIDE, C.CARD_PROMPT_BARS, C.CARD_REFRESH_BARS
    monkeypatch.setattr(K.D, "is_train", lambda *_: True)
    yield
    C.CARDS_CROSS_SYMBOL, C.CARDS_PER_SIDE, C.CARD_PROMPT_BARS, C.CARD_REFRESH_BARS = old


def test_cross_symbol_cards_used_when_same_symbol_missing(monkeypatch):
    gold = _card("XAUUSD", 2)
    silver = _card("XAGUSD", -2)
    monkeypatch.setattr(K, "load_cards", lambda _: [gold, silver])
    C.CARDS_CROSS_SYMBOL = True
    C.CARDS_PER_SIDE = 1
    picked = K.pick_cards("震荡区间", None, dict(_market("UKOIL"), price=91.2))
    assert picked == [gold, silver]          # 同品种没有卡时，其它品种的赢/亏卡补位
    text = K.pick_cards_text("震荡区间", None, dict(_market("UKOIL"), price=91.2))
    assert "来自不同品种/时期" in text

    # 关掉跨品种后恢复旧行为：只剩未标品种的通用卡
    C.CARDS_CROSS_SYMBOL = False
    assert K.pick_cards("震荡区间", None, dict(_market("UKOIL"), price=91.2)) == []


def test_cross_symbol_cards_not_ranked_by_symbol(monkeypatch):
    """显式开启跨品种时也不按同品种优先：同样条件下按正常排序。"""
    gold = _card("XAUUSD", 2)
    oil = _card("UKOIL", 1)
    monkeypatch.setattr(K, "load_cards", lambda _: [gold, oil])
    C.CARDS_CROSS_SYMBOL = True
    C.CARDS_PER_SIDE = 1
    picked = K.pick_cards("震荡区间", None, dict(_market("UKOIL"), price=91.2))
    assert picked == [gold]          # 不是同品种的 oil，而是正常排序靠前的 gold


def test_general_cards_shared_across_symbols_by_default(monkeypatch):
    """默认经验卡是通用卡：所有会话共用同一卡池，不按品种过滤。"""
    gold = _card("XAUUSD", 2)
    oil_loss = _card("UKOIL", -1)
    monkeypatch.setattr(K, "load_cards", lambda _: [gold, oil_loss])
    C.CARDS_CROSS_SYMBOL = True
    C.CARDS_PER_SIDE = 1
    # UKOIL 会话也能拿到 XAUUSD 的赢卡和 UKOIL 的亏卡（通用经验）
    picked = K.pick_cards("震荡区间", None, dict(_market("UKOIL"), price=91.2))
    assert picked == [gold, oil_loss]


def test_strict_mode_isolates_by_symbol(monkeypatch):
    """显式关掉通用卡时才按品种+周期隔离。"""
    gold = _card("XAUUSD", 2)
    oil_loss = _card("UKOIL", -1)
    monkeypatch.setattr(K, "load_cards", lambda _: [gold, oil_loss])
    C.CARDS_CROSS_SYMBOL = False
    C.CARDS_PER_SIDE = 1
    assert K.pick_cards("震荡区间", None, dict(_market("UKOIL"), price=91.2)) == [oil_loss]
    assert K.pick_cards("震荡区间", None, dict(_market("XAUUSD"), price=3650.0)) == [gold]


def test_card_text_is_compressed_for_prompt(monkeypatch):
    card = _card("UKOIL", 1, bars_n=20, reason="长" * 500, after="后" * 500)
    monkeypatch.setattr(K, "load_cards", lambda _: [card])
    C.CARDS_PER_SIDE = 1
    C.CARD_PROMPT_BARS = 8
    C.CARD_PROMPT_REASON = 20
    C.CARD_PROMPT_AFTER = 10
    text = K.pick_cards_text("震荡区间", None, dict(_market("UKOIL"), price=91.2))
    assert "最近20根" not in text
    assert "最近8根" in text
    assert "…" in text
    assert len([ln for ln in text.splitlines() if ln.strip()]) > 3


def test_llm_messages_keep_stable_user_before_dynamic_user():
    msgs = llm._messages("S", "U", "CARDS")
    assert [m["role"] for m in msgs] == ["system", "user", "user"]
    assert [m["content"] for m in msgs] == ["S", "CARDS", "U"]
    assert [m["role"] for m in llm._messages("S", "U")] == ["system", "user"]


def test_cache_usage_parsing_for_different_providers():
    assert llm.cache_tokens({"prompt_cache_hit_tokens": 900, "prompt_cache_miss_tokens": 100}) == (900, 100)
    assert llm.cache_tokens({"prompt_tokens": 1000,
                             "prompt_tokens_details": {"cached_tokens": 800}}) == (800, 200)
    assert llm.cache_tokens({"cache_read_input_tokens": 700, "prompt_tokens": 1000}) == (700, 300)
    assert llm.cache_tokens({}) == (0, 0)


def test_cards_frozen_within_same_cycle_segment(monkeypatch):
    calls = []

    def provider(cycle, around_time=None, market_context=None):
        calls.append(cycle)
        return f"cards-{len(calls)}"

    monkeypatch.setattr(C, "CARD_REFRESH_BARS", 3)
    ai = AIDecider(card_provider=provider)
    assert ai._cards_for("震荡区间") == "cards-1"
    assert ai._cards_for("震荡区间") == "cards-1"
    assert ai._cards_for("震荡区间") == "cards-1"
    assert calls == ["震荡区间"]
    # 累计到刷新根数后重选
    for _ in range(3):
        ai._cards_for("震荡区间")
    assert calls == ["震荡区间", "震荡区间"]
    # 周期变了立即重选
    assert ai._cards_for("上涨通道") == "cards-3"


def test_usage_accumulator_handles_legacy_checkpoint_keys():
    """旧检查点恢复的 usage 只有 prompt/completion/calls，累计缓存数不能 KeyError。"""
    ai = AIDecider()
    ai.usage = {"prompt": 10, "completion": 2, "calls": 1}
    ai._acc({"prompt_tokens": 5, "completion_tokens": 1,
             "prompt_cache_hit_tokens": 4, "prompt_cache_miss_tokens": 1})
    assert ai.usage == {"prompt": 15, "completion": 3, "calls": 2,
                        "cache_hit": 4, "cache_miss": 1}
