"""W2 query rewrite 测试：指代消解、默认关闭、租户隔离、失败回退。"""
import pytest

from app.config import Settings
from app.retrieval.rewrite import HeuristicRewriter
from app.interfaces import ScoredChunk
from app.rag_service import RAGService


class FakeLLM:
    model_id = "fake"

    def generate(self, prompt, *, max_tokens=1024):
        return "XJ-200 质保一年。[1]"


def test_heuristic_rewrites_deictic_question():
    """指代问句 '它质保多久' 应补上上一轮的实体关键词。"""
    rw = HeuristicRewriter()
    history = [
        {"role": "user", "content": "XJ-200 型号的质保政策是什么"},
        {"role": "assistant", "content": "XJ-200 质保一年。"},
    ]
    out = rw.rewrite("它质保多久？", history)
    assert "xj" in out and "200" in out      # 型号串整体保留
    assert "它质保多久" in out               # 原问题仍在


def test_heuristic_no_rewrite_without_deictic():
    """无指代词时原样返回——避免引入上一轮噪音。"""
    rw = HeuristicRewriter()
    history = [{"role": "user", "content": "退款政策"}]
    assert rw.rewrite("退货怎么申请", history) == "退货怎么申请"


def test_heuristic_no_rewrite_without_history():
    """单轮无历史时不改写。"""
    rw = HeuristicRewriter()
    assert rw.rewrite("它质保多久", []) == "它质保多久"


def test_heuristic_dedup_keywords():
    """上一轮已出现在当前问题的词不重复拼接。"""
    rw = HeuristicRewriter()
    history = [{"role": "user", "content": "质保政策是什么"}]
    out = rw.rewrite("质保政策它覆盖多久", history)
    assert out.count("质保") <= 2  # 不无限堆叠


class _QuerySpy:
    """记录实际收到的检索 query，用于验证改写是否透传到检索层。"""

    def __init__(self):
        self.queries: list[str] = []
        self.store = None
        self.embedder = None

    def retrieve(self, query, *, top_k=10, tenant_id=None, score_threshold=None, **kwargs):
        self.queries.append(query)
        return [ScoredChunk(id="c1", text="XJ-200 质保一年。",
                            score=0.9, metadata={"doc_id": "d1"})]


def test_service_rewrite_disabled_by_default(monkeypatch):
    """默认关闭：即使有 session_id 和历史，检索 query 也不被改写。"""
    from app.config import settings as cfg
    monkeypatch.setattr(cfg, "QUERY_REWRITE_ENABLED", False)
    spy = _QuerySpy()
    store = _MemoryStore([
        {"role": "user", "content": "XJ-200 质保政策"},
    ])
    svc = RAGService(retriever=spy, reranker=False, llm=FakeLLM(),
                     session_store=store, rewriter=HeuristicRewriter())
    svc.answer("它质保多久", tenant_id="default", session_id="s1")
    assert spy.queries == ["它质保多久"]


def test_service_rewrite_enabled_changes_query(monkeypatch):
    """开启后：检索 query 被补成独立句，但 Answer.question 仍是用户原句。"""
    from app.config import settings as cfg
    monkeypatch.setattr(cfg, "QUERY_REWRITE_ENABLED", True)
    spy = _QuerySpy()
    store = _MemoryStore([
        {"role": "user", "content": "XJ-200 质保政策是什么"},
    ])
    svc = RAGService(retriever=spy, reranker=False, llm=FakeLLM(),
                     session_store=store, rewriter=HeuristicRewriter())
    ans = svc.answer("它质保多久？", tenant_id="default", session_id="s1")
    assert spy.queries and spy.queries[0] != "它质保多久？"
    assert "xj" in spy.queries[0].lower()
    assert ans.question == "它质保多久？"  # 用户看到的是原句


def test_service_rewrite_no_session_noop(monkeypatch):
    """开启但无 session_id：单轮问答不受影响。"""
    from app.config import settings as cfg
    monkeypatch.setattr(cfg, "QUERY_REWRITE_ENABLED", True)
    spy = _QuerySpy()
    store = _MemoryStore([{"role": "user", "content": "XJ-200"}])
    svc = RAGService(retriever=spy, reranker=False, llm=FakeLLM(),
                     session_store=store, rewriter=HeuristicRewriter())
    svc.answer("它质保多久？", tenant_id="default")
    assert spy.queries == ["它质保多久？"]


class _MemoryStore:
    """轻量会话存储：按 (tenant, session) 隔离，测试用。"""

    def __init__(self, initial=None):
        self._data = {}
        if initial:
            self._data[("default", "s1")] = list(initial)

    def get(self, tenant_id, session_id):
        return list(self._data.get((tenant_id, session_id), []))

    def append(self, tenant_id, session_id, role, content):
        self._data.setdefault((tenant_id, session_id), []).append(
            {"role": role, "content": content})

    def clear(self, tenant_id, session_id):
        self._data.pop((tenant_id, session_id), None)


def test_rewrite_failure_falls_back_to_original(monkeypatch):
    """rewriter 抛异常时回退原句，问答不中断。"""
    from app.config import settings as cfg
    monkeypatch.setattr(cfg, "QUERY_REWRITE_ENABLED", True)

    class BrokenRewriter:
        def rewrite(self, question, history):
            raise RuntimeError("rewrite boom")

    spy = _QuerySpy()
    svc = RAGService(retriever=spy, reranker=False, llm=FakeLLM(),
                     session_store=_MemoryStore([{"role": "user", "content": "XJ-200"}]),
                     rewriter=BrokenRewriter())
    ans = svc.answer("它质保多久？", tenant_id="default", session_id="s1")
    assert spy.queries == ["它质保多久？"]
    assert ans.question == "它质保多久？"
