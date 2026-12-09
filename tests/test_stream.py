"""流式问答单元测试：不依赖真 LLM，用 mock 验证 SSE 链路与降级路径。

测试重点：
1. 无 generate_stream 的模型（MockLLM）能优雅降级，不崩
2. 有 generate_stream 的模型逐片段输出，且最后一段携带 sources
3. 空结果短路时也要正确结束流（不能直接 return 让前端挂住）
"""
import json

from app.api.main import app
from app.generation.generator import MockLLM
from app.interfaces import ScoredChunk
from app.rag_service import RAGService
from app.security.auth import issue_token
from fastapi.testclient import TestClient


class _FakeRetriever:
    """返回固定候选，避免测试依赖真实索引。"""

    def __init__(self, candidates=None):
        self.candidates = candidates or []

    def retrieve(self, query, *, top_k=5, tenant_id=None, score_threshold=None):
        return self.candidates


class _StreamingLLM:
    """模拟支持流式的 LLM：逐字 yield，用来验证流式分支。

    答案正文刻意包含证据里的原话（"七天无理由退款"），
    否则 verify_citations 会正确地把它当假引用过滤掉——那是在测校验器，
    不是在测流式链路。
    """

    model_id = "fake-stream-v1"

    def generate(self, prompt, *, max_tokens=1024):
        return "七天无理由退款，自签收起七日内可申请。[1]"

    def generate_stream(self, prompt, *, max_tokens=1024):
        for piece in ("七天无理由退款", "，自签收起七日内可申请", "。[1]"):
            yield piece


def _candidate():
    return ScoredChunk(
        id="c1", text="七天无理由退款，自签收起七日内商品完好可申请。",
        score=0.9, metadata={"filename": "退款政策.pdf"},
    )


def test_answer_stream_degrades_without_stream_support():
    """MockLLM 没有 generate_stream，应一次性生成后整段输出，不崩。"""
    service = RAGService(retriever=_FakeRetriever([_candidate()]),
                         reranker=False, llm=MockLLM())
    pieces = list(service.answer_stream("退款条件？"))

    assert len(pieces) >= 2, "至少要有正文段和 sources 段"
    assert any("退款" in str(p) for p in pieces[:-1]), "正文应包含答案内容"
    assert "__sources__" in pieces[-1], "最后一段必须携带 sources"


def test_answer_stream_emits_pieces_then_sources():
    """支持流式的模型：逐片段 yield，最后一段携带引用溯源。"""
    service = RAGService(retriever=_FakeRetriever([_candidate()]),
                         reranker=False, llm=_StreamingLLM())
    pieces = list(service.answer_stream("退款条件？"))

    assert pieces[0] == "七天无理由退款", "第一个片段应原样透传"
    assert pieces[1] == "，自签收起七日内可申请"
    assert "__sources__" in pieces[-1]
    # 答案正文与证据有实质重叠 + 引用 [1]，应解析出指向 c1 的引用
    sources = pieces[-1]["__sources__"]
    assert any(s.get("doc_id") == "c1" for s in sources), "引用应溯源到 c1"


def test_answer_stream_empty_result_still_closes():
    """无证据时短路也要 yield 结束标记，否则前端 SSE 会一直挂住。"""
    service = RAGService(retriever=_FakeRetriever([]),
                         reranker=False, llm=_StreamingLLM())
    pieces = list(service.answer_stream("不相关问题"))

    assert "没有相关信息" in pieces[0]
    assert pieces[-1]["__sources__"] == []


def test_http_stream_endpoint_sse_format():
    """HTTP 层：验证 SSE 事件格式与 [DONE] 结束标记。"""
    token = issue_token("default")
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        resp = client.post("/ask/stream", json={"question": "退款条件？"},
                           headers=headers)

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    body = resp.text
    assert body.strip().endswith("data: [DONE]"), "SSE 必须以 [DONE] 结束"

    # 除最后一行外，每行都是合法 JSON（包在 data: 前缀后）
    data_lines = [ln for ln in body.splitlines() if ln.startswith("data: ") and "[DONE]" not in ln]
    assert data_lines, "至少要有一个 data 事件"
    for line in data_lines:
        payload = json.loads(line[len("data: "):])
        assert "delta" in payload or payload.get("event") == "done"
