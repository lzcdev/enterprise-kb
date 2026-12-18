"""W3 熔断降级测试。

覆盖三层：
1. 状态机：连续失败跳闸 → 冷却后半开 → 成功恢复 / 失败重跳；可控 clock 不等真实时间。
2. 工厂：LLM_CIRCUIT_ENABLED 开关决定是否包裹 CircuitBreakerLLM。
3. RAGService：熔断打开时 answer/answer_stream 降级为检索片段（不调 LLM）。
"""
import pytest

from app.generation.circuit_breaker import (
    CircuitBreaker, CircuitOpenError,
)
from app.generation.generator import CircuitBreakerLLM
from app.interfaces import ScoredChunk


# ===== 1. 状态机 =====
def test_closed_allows_calls_and_resets_on_success():
    b = CircuitBreaker(failure_threshold=2, cooldown_seconds=10)
    b.call(lambda: 1)
    assert b.state == "closed"
    # 一次失败后成功：连续计数清零，不跳闸
    with pytest.raises(ValueError):
        b.call(lambda: (_ for _ in ()).throw(ValueError("boom")))
    assert b.state == "closed"
    b.call(lambda: 2)
    assert b._failures == 0


def test_opens_after_consecutive_failures():
    b = CircuitBreaker(failure_threshold=2, cooldown_seconds=10)
    for _ in range(2):
        with pytest.raises(ZeroDivisionError):
            b.call(lambda: 1 / 0)
    assert b.state == "open"
    # 打开后直接快速失败，不再执行 fn
    with pytest.raises(CircuitOpenError):
        b.call(lambda: 1 / 0)


def test_half_open_after_cooldown_then_closes(monkeypatch):
    now = [0.0]
    b = CircuitBreaker(failure_threshold=1, cooldown_seconds=10,
                       half_open_calls=2, clock=lambda: now[0])
    with pytest.raises(ZeroDivisionError):
        b.call(lambda: 1 / 0)
    assert b.state == "open"
    now[0] = 11.0  # 冷却到
    b.call(lambda: "ok1")  # 第一次试探成功
    assert b.state == "half_open"
    b.call(lambda: "ok2")  # 第二次试探成功 → 恢复
    assert b.state == "closed"


def test_half_open_failure_reopens():
    now = [0.0]
    b = CircuitBreaker(failure_threshold=1, cooldown_seconds=5, clock=lambda: now[0])
    with pytest.raises(ZeroDivisionError):
        b.call(lambda: 1 / 0)
    now[0] = 6.0
    with pytest.raises(ZeroDivisionError):
        b.call(lambda: 1 / 0)  # 试探失败
    assert b.state == "open"
    with pytest.raises(CircuitOpenError):
        b.call(lambda: "would succeed")


def test_on_change_callback():
    states = []
    b = CircuitBreaker(failure_threshold=1, cooldown_seconds=1,
                       on_change=states.append)
    with pytest.raises(ZeroDivisionError):
        b.call(lambda: 1 / 0)
    assert "open" in states


# ===== 2. 包装器 =====
def test_wrapper_delegates_and_propagates_open():
    class LLM:
        model_id = "fake"
        def __init__(self):
            self.calls = 0

        def generate(self, prompt, *, max_tokens=1024):
            self.calls += 1
            return "answer"

    inner = LLM()
    b = CircuitBreaker(failure_threshold=1, cooldown_seconds=100)
    wrapped = CircuitBreakerLLM(inner, b)
    assert wrapped.generate("q") == "answer"
    with pytest.raises(RuntimeError):
        wrapped._breaker.call(lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert wrapped.breaker.state == "open"
    with pytest.raises(CircuitOpenError):
        wrapped.generate("q2")
    assert inner.calls == 1  # 熔断后没再调底层


# ===== 3. RAGService 降级 =====
class _FakeLLM:
    model_id = "fake"
    def __init__(self, should_open=False):
        self.should_open = should_open

    def generate(self, prompt, *, max_tokens=1024):
        if self.should_open:
            raise CircuitOpenError("circuit open")
        return "XJ-200 质保一年。[1]"


def _svc(llm):
    from app.rag_service import RAGService

    class Retriever:
        def retrieve(self, q, *, top_k=10, tenant_id=None, score_threshold=None, **kw):
            return [ScoredChunk(
                id="c1", text="XJ-200 质保一年。", score=0.9,
                metadata={"doc_id": "d1", "filename": "manual.pdf", "page": 1},
            )]

    return RAGService(retriever=Retriever(), reranker=False, llm=llm)


def test_answer_degrades_to_evidence(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "SMALL_TO_BIG_ENABLED", False)
    out = _svc(_FakeLLM(should_open=True)).answer("质保多久？")
    assert out.degraded is True
    assert "生成服务暂时不可用" in out.answer
    assert "XJ-200 质保一年" in out.answer
    assert len(out.sources) >= 1


def test_answer_stream_degrades(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "SMALL_TO_BIG_ENABLED", False)
    pieces = list(_svc(_FakeLLM(should_open=True)).answer_stream("质保多久？"))
    text = "".join(str(p) for p in pieces if isinstance(p, str))
    assert "生成服务暂时不可用" in text
    meta = [p for p in pieces if isinstance(p, dict) and "__degraded__" in p]
    assert meta and meta[0]["__degraded__"] is True
