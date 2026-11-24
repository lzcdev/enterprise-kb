"""RAG 服务编排层：把检索 -> 重排 -> 生成串成一条端到端流水线。

为什么要单独一层？
- API 层只调一个 answer()，不关心内部有几个模型、什么顺序 —— 换实现不影响接口。
- 每个环节（Retriever/Reranker/Generator）都可独立替换、独立测试。
- 端到端耗时统计、空结果短路这些"横切逻辑"集中在这里，不散落到各处。

这就是简历里能写的"RAG 全链路编排 + 组件可拔插"。
"""
import time
from typing import Optional

from app.config import settings
from app.factory import get_llm, get_reranker, get_retriever
from app.generation.generator import build_prompt, parse_citations, verify_citations
from app.interfaces import LLM, Reranker, ScoredChunk
from app.models import Answer
from app.observability.tracing import log_event
from app.retrieval.retriever import Retriever
from app.tenancy.registry import TenantRegistry, get_registry


# 哨兵：区分"没传这个参数"（用工厂造）和"显式传 False"（关闭该层）。
# 若直接用 None 做默认值，就无法表达"关闭 rerank"——因为 None 同时也是工厂可能返回的值。
_UNSET = object()


class RAGService:
    """端到端 RAG 服务。依赖可注入，便于测试。

    enforce_tenant: 是否强制校验租户身份。API 层传 True（外部不可信输入），
    内部脚本/测试默认 False（信任调用方，避免每个单测都要先注册租户）。
    真正的信任边界在 API 层——这是纵深防御的分工，不是"忘了校验"。
    """

    def __init__(self, retriever=_UNSET, reranker=_UNSET, llm=_UNSET,
                 registry: Optional[TenantRegistry] = None,
                 enforce_tenant: bool = False):
        self.retriever = get_retriever() if retriever is _UNSET else retriever
        self.reranker = get_reranker() if reranker is _UNSET else (None if reranker is False else reranker)
        self.llm = get_llm() if llm is _UNSET else (None if llm is False else llm)
        self.registry = registry or get_registry()
        self.enforce_tenant = enforce_tenant

    def _prepare(self, question: str, tenant_id: str, top_k, top_n, score_threshold):
        """前置链路：身份校验 -> 配置 -> 召回 -> 精排 -> 拼 prompt。

        抽出来的原因：/ask 和 /ask/stream 必须共用完全相同的检索逻辑，
        否则两条路径会漂移（比如一条改了阈值另一条忘了），这类 bug 极难发现。
        返回 (Answer 或 None, prompt 或 None, candidates, t0)；
        第一个非 None 表示短路（无证据），后两个为 None/空。
        """
        t0 = time.perf_counter()

        # ⓪ 身份闸门：API 层的外部请求必须过这一关（未注册/禁用直接抛异常）
        if self.enforce_tenant:
            self.registry.require_active(tenant_id)

        # 解析租户配置：未注册时软降级到全局默认（供内部调用/测试）
        cfg = self.registry.resolve_config_safe(tenant_id)
        k = top_k if top_k is not None else cfg.top_k
        n = top_n if top_n is not None else cfg.top_n
        threshold = score_threshold if score_threshold is not None else cfg.score_threshold

        # ① 粗召回（已含阈值过滤）
        t1 = time.perf_counter()
        candidates = self.retriever.retrieve(
            question, top_k=k, tenant_id=tenant_id,
            score_threshold=threshold,
        )
        log_event("retrieve", tenant_id=tenant_id,
                  elapsed_ms=(time.perf_counter() - t1) * 1000,
                  candidates=len(candidates))

        # ② 精排（可关闭：reranker 为 None 时直接用粗召回顺序）
        t2 = time.perf_counter()
        if self.reranker is not None:
            candidates = self.reranker.rerank(question, candidates, top_n=n)
        else:
            candidates = candidates[:n]
        log_event("rerank", tenant_id=tenant_id,
                  elapsed_ms=(time.perf_counter() - t2) * 1000,
                  candidates=len(candidates))

        # 闸门：没有证据就不调 LLM，直接返回 —— 空上下文会逼 LLM 编造
        if not candidates:
            log_event("empty_short_circuit", tenant_id=tenant_id,
                      elapsed_ms=(time.perf_counter() - t0) * 1000)
            return (Answer(
                answer="知识库中没有相关信息，无法回答该问题。",
                sources=[], question=question,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
            ), None, [], t0)

        return (None, build_prompt(question, candidates), candidates, t0)

    def answer_with_evidence(self, question: str, *, tenant_id: str = "default",
                             top_k: Optional[int] = None, top_n: Optional[int] = None,
                             score_threshold: Optional[float] = None
                             ) -> tuple[Answer, list[ScoredChunk]]:
        """回答并返回本次【真正送入 LLM 的证据】，供评测使用。

        为什么要单独暴露证据：
            RAGAS 的 faithfulness/context_precision 必须基于"生成时实际看到的
            证据"来判。若评测另取粗召回 top5，而生成实际用精排 top3，judge 在
            评一份 LLM 根本没看过的材料 —— 分数再漂亮也是自欺欺人。
            这个方法是 answer() 的超集：answer() 复用它，行为完全不变。
        """
        short, prompt, candidates, t0 = self._prepare(
            question, tenant_id, top_k, top_n, score_threshold)
        if short is not None:
            return short, []

        # ③ 拼 prompt + ④ 生成
        t3 = time.perf_counter()
        raw = self.llm.generate(prompt)
        log_event("generate", tenant_id=tenant_id,
                  elapsed_ms=(time.perf_counter() - t3) * 1000,
                  model=self.llm.model_id)

        # ⑤ 引用校验 -> 解析 -> Source 溯源。
        # verify_citations 把"答案声称引用了但证据里没有"的假引用剔除，
        # 防止 LLM 幻觉出 [9] 这种不存在的编号（MockLLM 注入测试会验证）。
        sources = parse_citations(raw, candidates, verify=True)
        log_event("answer_done", tenant_id=tenant_id,
                  elapsed_ms=(time.perf_counter() - t0) * 1000,
                  sources=len(sources))
        return (Answer(
            answer=raw, sources=sources, question=question,
            elapsed_ms=(time.perf_counter() - t0) * 1000,
        ), candidates)

    def answer(self, question: str, *, tenant_id: str = "default",
               top_k: Optional[int] = None, top_n: Optional[int] = None,
               score_threshold: Optional[float] = None) -> Answer:
        """回答一个问题，返回答案 + 引用来源 + 耗时。

        流程：身份校验 -> 解析租户配置 -> 粗召回(top_k) -> 精排取 top_n
              -> 拼prompt -> LLM生成 -> 解析引用。
        参数优先级：方法显式传参 > 租户配置覆盖 > 全局默认。
        关键短路：候选为空直接返回"未找到"，不调用 LLM（防幻觉）。
        """
        out, _ = self.answer_with_evidence(
            question, tenant_id=tenant_id, top_k=top_k, top_n=top_n,
            score_threshold=score_threshold)
        return out

    def answer_stream(self, question: str, *, tenant_id: str = "default",
                      top_k: Optional[int] = None, top_n: Optional[int] = None,
                      score_threshold: Optional[float] = None):
        """流式回答：yield 文本片段，最后 yield 一个特殊标记携带 sources。

        为什么不用"边生成边解析引用"？因为 [n] 引用可能在句子中间才出现，
        边流边校验会把还没完整的引用误判为幻觉。正确做法是流完累积全文，
        再统一做引用校验——所以 sources 在最后一个 chunk 给出。

        LLM 不支持流式时优雅降级：一次性 generate 后整段 yield，
        这样 MockLLM 和所有现有实现不用改就能跑 /ask/stream。
        """
        short, prompt, candidates, t0 = self._prepare(
            question, tenant_id, top_k, top_n, score_threshold)
        if short is not None:
            yield short.answer
            yield {"__sources__": [], "__elapsed_ms__": short.elapsed_ms}
            return

        t3 = time.perf_counter()
        stream_fn = getattr(self.llm, "generate_stream", None)
        if stream_fn is None:
            # 降级路径：模型没有流式能力，一次性生成后整段输出
            raw = self.llm.generate(prompt)
            yield raw
        else:
            pieces = []
            for piece in stream_fn(prompt):
                pieces.append(piece)
                yield piece
            raw = "".join(pieces)

        log_event("generate_stream", tenant_id=tenant_id,
                  elapsed_ms=(time.perf_counter() - t3) * 1000,
                  model=self.llm.model_id)

        # 流完后再统一校验引用（理由见 docstring）
        sources = parse_citations(raw, candidates, verify=True)
        log_event("answer_stream_done", tenant_id=tenant_id,
                  elapsed_ms=(time.perf_counter() - t0) * 1000,
                  sources=len(sources))
        yield {"__sources__": [s.model_dump() for s in sources],
               "__elapsed_ms__": (time.perf_counter() - t0) * 1000}
