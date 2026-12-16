"""W2 small-to-big + prompt 版本化测试。"""
import pytest

from app.config import Settings
from app.generation.generator import (
    PROMPT_TEMPLATE, PROMPT_TEMPLATE_V2, build_prompt, expand_to_parent,
    get_prompt_template,
)
from app.interfaces import ScoredChunk, ParsedSection
from app.ingestion.splitter import section_to_chunks
from app.rag_service import RAGService


def _chunk(parent_text=""):
    return ScoredChunk(
        id="c1", text="它质保一年。",
        score=0.9,
        metadata={"doc_id": "d1", "filename": "手册.md", "parent_text": parent_text},
    )


def test_expand_to_parent_replaces_text():
    """有 parent_text 时用父段替换，id/score/metadata 不变。"""
    c = _chunk("XJ-200 的质保政策：整机质保一年，配件半年。")
    out = expand_to_parent([c])
    assert out[0].text == "XJ-200 的质保政策：整机质保一年，配件半年。"
    assert out[0].id == c.id and out[0].score == c.score


def test_expand_to_parent_noop_without_parent():
    """无 parent_text 时原样返回——原型档/测试 mock 行为不变。"""
    c = ScoredChunk(id="x", text="原文", score=0.5, metadata={})
    out = expand_to_parent([c])
    assert out[0].text == "原文"


def test_splitter_writes_parent_text_when_enabled():
    """with_parent=True 时每个 chunk 带父段全文；默认不写。"""
    sec = ParsedSection(
        text="退款政策：七天无理由。例外：定制商品不支持。",
        source_type="md", title_path="手册 > 退款",
        metadata={"filename": "手册.md"},
    )
    with_parent = section_to_chunks(sec, with_parent=True)
    without = section_to_chunks(sec, with_parent=False)
    assert all(c.meta.parent_text == sec.text for c in with_parent)
    assert all(c.meta.parent_text == "" for c in without)


def test_prompt_version_registry():
    """v1/v2 模板可选，未知版本回退 v1。"""
    assert get_prompt_template("v1") == PROMPT_TEMPLATE
    assert get_prompt_template("v2") == PROMPT_TEMPLATE_V2
    assert get_prompt_template("bogus") == PROMPT_TEMPLATE


def test_prompt_v2_has_stricter_rules(monkeypatch):
    """v2 模板含更严格的资料不足判定规则。"""
    from app.config import settings as cfg
    monkeypatch.setattr(cfg, "PROMPT_VERSION", "v2")
    prompt = build_prompt("退款？", [_chunk()], template=get_prompt_template())
    assert "逐条核对" in prompt
    assert "禁止推测" in prompt


class _QuerySpy:
    def __init__(self, chunk):
        self.chunk = chunk
        self.store = None
        self.embedder = None
        self.seen = None

    def retrieve(self, query, *, top_k=10, tenant_id=None, score_threshold=None, **kwargs):
        return [self.chunk]


class FakeLLM:
    model_id = "fake"

    def generate(self, prompt, *, max_tokens=1024):
        self.seen_prompt = prompt
        return "质保一年[1]"


def test_service_small_to_big_enabled_changes_evidence(monkeypatch):
    """开启后：LLM prompt 与返回证据都含父段全文（保证评测与生成一致）。"""
    from app.config import settings as cfg
    monkeypatch.setattr(cfg, "SMALL_TO_BIG_ENABLED", True)
    spy = _QuerySpy(_chunk("XJ-200 质保一年，配件半年——完整父段。"))
    llm = FakeLLM()
    svc = RAGService(retriever=spy, reranker=False, llm=llm)
    ans, evidence = svc.answer_with_evidence("质保多久？", tenant_id="default")
    assert "XJ-200 质保一年，配件半年" in llm.seen_prompt
    assert "XJ-200 质保一年，配件半年" in evidence[0].text


def test_service_small_to_big_disabled_keeps_child(monkeypatch):
    """默认关闭：prompt 和证据都用子块原文。"""
    from app.config import settings as cfg
    monkeypatch.setattr(cfg, "SMALL_TO_BIG_ENABLED", False)
    spy = _QuerySpy(_chunk("父段内容不应出现"))
    llm = FakeLLM()
    svc = RAGService(retriever=spy, reranker=False, llm=llm)
    ans, evidence = svc.answer_with_evidence("质保多久？", tenant_id="default")
    assert "父段内容不应出现" not in llm.seen_prompt
    assert evidence[0].text == "它质保一年。"
