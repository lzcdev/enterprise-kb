"""RAG 服务编排层：把检索 -> 重排 -> 生成串成一条端到端流水线。

为什么要单独一层？
- API 层只调一个 answer()，不关心内部有几个模型、什么顺序 —— 换实现不影响接口。
- 每个环节（Retriever/Reranker/Generator）都可独立替换、独立测试。
- 端到端耗时统计、空结果短路这些"横切逻辑"集中在这里，不散落到各处。

这里实现 RAG 全链路编排 + 组件可拔插。
"""
import time
from typing import Optional

from app.config import settings
from app.factory import get_llm, get_reranker, get_retriever
from app.generation.circuit_breaker import CircuitOpenError
from app.generation.generator import (
    build_prompt, expand_to_parent, get_prompt_template,
    parse_citations, verify_citations,
)
from app.interfaces import LLM, Reranker, ScoredChunk
from app.models import Answer
from app.observability.tracing import log_event
from app.release.controller import ReleaseController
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
                 enforce_tenant: bool = False,
                 enable_canary: Optional[bool] = None,
                 session_store=_UNSET, rewriter=_UNSET):
        retriever_from_factory = retriever is _UNSET
        self.retriever = get_retriever() if retriever_from_factory else retriever
        self.reranker = get_reranker() if reranker is _UNSET else (None if reranker is False else reranker)
        self.llm = get_llm() if llm is _UNSET else (None if llm is False else llm)
        self.registry = registry or get_registry()
        self.enforce_tenant = enforce_tenant
        # W2 query rewrite：默认关闭（QUERY_REWRITE_ENABLED=False），零影响。
        # 开启时从 SessionStore 取会话历史做指代消解，只改检索 query 不改用户看到的问题。
        # 延迟构造避免 prototype 档在没有会话需求时也建存储。
        self._session_store = session_store
        self._rewriter = rewriter
        # W2 检索缓存：延迟构造，默认关闭时不建立，零开销。
        self._cache = None
        self._cache_key_fn = None
        # 灰度分流只对"工厂默认构造的线上 retriever"生效：它连的是可切换的
        # 蓝绿索引。测试/评测/脚本注入的私有 retriever 用的是固定单套索引，
        # 若也读全局 release 状态做分流，会把查询打到不存在的 namespace 上
        # （甚至触发加载不存在的模型）。None 时按来源自动推断，可显式覆盖。
        self.enable_canary = (retriever_from_factory
                              if enable_canary is None else enable_canary)

    def _canary_namespace(self, tenant_id: str) -> Optional[str]:
        """请求级灰度分流：按租户确定性地选中蓝/绿索引。

        为什么必须在每请求做、而不是构造时定死：
        Retriever 在 __init__ 时把 namespace 固定成 active_namespace()，而
        active_namespace() 只在 fully cut over（active=green）时才变。也就是说
        set_canary(10) 之后线上仍然是 0% 走绿——灰度形同虚设。分流必须下沉到
        请求级，用 tenant_id 做稳定哈希，才能做到"10% 租户走新索引"。

        三处容错（可用性优先，绝不因配置中心故障让问答不可用）：
        - enable_canary=False：直接不分流（测试/评测/脚本的私有 retriever）；
        - 发布状态未初始化：返回 None，沿用 retriever 构造时的 namespace；
        - 任何异常（状态文件损坏等）：同样静默回退。
        返回 None 表示"不分流"，由调用方决定是否传 namespace 参数。
        """
        if not self.enable_canary:
            return None
        try:
            controller = ReleaseController()
            if controller.status() is None:
                return None
            return controller.select_namespace(tenant_id)
        except Exception:  # noqa: BLE001 - 分流故障不能阻断问答主链路
            return None

    def _do_retrieve(self, question: str, tenant_id: str, k: int, threshold: float,
                     namespace: str | None):
        """真正的召回动作（含灰度分流），从 _retrieve 抽出便于缓存层包裹。"""
        if namespace is None:
            return self.retriever.retrieve(
                question, top_k=k, tenant_id=tenant_id, score_threshold=threshold)
        try:
            return self.retriever.retrieve(
                question, top_k=k, tenant_id=tenant_id,
                score_threshold=threshold, namespace=namespace)
        except TypeError as exc:
            # 注入的轻量 mock（签名无 namespace）不支持请求级分流，回退到默认索引。
            # 只吞"意外的关键字参数"这一种，避免掩盖 retriever 内部真实的 TypeError。
            if "namespace" not in str(exc):
                raise
            return self.retriever.retrieve(
                question, top_k=k, tenant_id=tenant_id, score_threshold=threshold)

    def _retrieve(self, question: str, tenant_id: str, k: int, threshold: float):
        """带灰度分流 + 可选结果缓存的召回。

        缓存默认关闭（RETRIEVAL_CACHE_ENABLED=False），关闭时行为与历史完全一致。
        开启时 key 含 tenant_id + namespace + 查询参数：切流换 namespace 自动失效，
        跨租户不会串味；缓存故障（序列化/Redis 不可用）静默回退到实时检索。
        """
        namespace = self._canary_namespace(tenant_id)

        if not getattr(settings, "RETRIEVAL_CACHE_ENABLED", False):
            return self._do_retrieve(question, tenant_id, k, threshold, namespace)

        try:
            if self._cache is None:  # type: ignore[attr-defined]
                from app.retrieval.cache import build_retrieval_cache, cache_key
                self._cache = build_retrieval_cache()  # type: ignore[attr-defined]
                self._cache_key_fn = cache_key
            from app.retrieval.cache import retrieval_cache_generation
            generation = retrieval_cache_generation(tenant_id)
            key = self._cache_key_fn(tenant_id, namespace or "", question,  # type: ignore[attr-defined]
                                     top_k=k, threshold=threshold,
                                     generation=generation)
            hit = self._cache.get(key)  # type: ignore[attr-defined]
            if hit is not None:
                log_event("retrieve_cache_hit", tenant_id=tenant_id, namespace=namespace or "")
                return hit
        except Exception:  # noqa: BLE001 - 缓存故障回退实时检索，不能阻断问答
            key = None

        result = self._do_retrieve(question, tenant_id, k, threshold, namespace)
        if key is not None:
            try:
                self._cache.set(key, result)  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
        return result

    def _rewrite_question(self, question: str, tenant_id: str, session_id: str | None) -> str:
        """W2 query rewrite：用会话历史把指代问句补成独立检索句。

        默认关闭（settings.QUERY_REWRITE_ENABLED=False）直接返回原句。
        开启但无 session_id / 无历史 / 无 rewriter 时同样原样返回——
        改写只服务"有上下文的多轮问答"，绝不因开启开关就改动单轮行为。

        session_id 通过参数显式传入，不进公开方法签名：answer()/answer_stream()
        的调用方（含全部现有测试）无需改动，需要多轮改写时由 API 层透传。
        """
        if not settings.QUERY_REWRITE_ENABLED or not session_id:
            return question
        try:
            store = self._session_store
            if store is _UNSET:
                from app.agent.memory import build_session_store
                store = build_session_store()
                self._session_store = store
            rewriter = self._rewriter
            if rewriter is _UNSET:
                from app.retrieval.rewrite import HeuristicRewriter
                rewriter = HeuristicRewriter()
                self._rewriter = rewriter
            history = store.get(tenant_id, session_id)
            rewritten = rewriter.rewrite(question, history)
            if rewritten and rewritten != question:
                log_event("query_rewrite", tenant_id=tenant_id,
                          original=question, rewritten=rewritten)
            return rewritten or question
        except Exception:  # noqa: BLE001 - 改写是增强项，故障不能阻断问答
            return question

    def _prepare(self, question: str, tenant_id: str, top_k, top_n, score_threshold,
                 *, session_id: str | None = None):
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

        # ① 粗召回（已含阈值过滤 + 请求级灰度分流）
        # search_question 经 rewrite 增强；返回给用户的 Answer.question 仍是原句。
        t1 = time.perf_counter()
        search_question = self._rewrite_question(question, tenant_id, session_id)
        candidates = self._retrieve(search_question, tenant_id, k, threshold)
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

        # W2 small-to-big：命中子块后换成父段全文再喂 prompt。
        # 替换后的 candidates 同时作为 answer_with_evidence 的证据返回，
        # 保证 RAGAS 评测的上下文与 LLM 实际所见一致（否则分数虚高）。
        # 默认关闭 / 无 parent_text 时 expand_to_parent 原样返回，零影响。
        if getattr(settings, "SMALL_TO_BIG_ENABLED", False):
            candidates = expand_to_parent(candidates)

        # 闸门：没有证据就不调 LLM，直接返回 —— 空上下文会逼 LLM 编造
        if not candidates:
            log_event("empty_short_circuit", tenant_id=tenant_id,
                      elapsed_ms=(time.perf_counter() - t0) * 1000)
            return (Answer(
                answer="知识库中没有相关信息，无法回答该问题。",
                sources=[], question=question,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
            ), None, [], t0)

        # prompt 用改写后的 query + 版本化模板：LLM 拿到的是补全指代、可独立理解的问题。
        return (None, build_prompt(search_question, candidates,
                                   template=get_prompt_template()), candidates, t0)

    @staticmethod
    def _degraded_answer(candidates: list[ScoredChunk], elapsed_ms: float) -> Answer:
        """W3 熔断降级的答案：直接把检索片段拼出来，不调 LLM。

        为什么返回片段而非报错：上游 LLM 挂了，但检索链路是健康的——
        对用户来说"看到相关原文"远好于"服务不可用"。每段带 [n] 引用，
        走同一套 parse_citations 溯源，前端展示与正常答案一致。
        明确标注"生成服务暂不可用"，不伪装成 LLM 生成的答案（诚实原则）。
        """
        lines = [f"[{i}] {c.text}" for i, c in enumerate(candidates, 1)]
        answer = ("生成服务暂时不可用，以下为检索到的相关资料：\n"
                  + "\n".join(lines))
        sources = parse_citations(answer, candidates, verify=False)
        return Answer(answer=answer, sources=sources, question="",
                      elapsed_ms=elapsed_ms, degraded=True)

    def answer_with_evidence(self, question: str, *, tenant_id: str = "default",
                             top_k: Optional[int] = None, top_n: Optional[int] = None,
                             score_threshold: Optional[float] = None,
                             session_id: Optional[str] = None
                             ) -> tuple[Answer, list[ScoredChunk]]:
        """回答并返回本次【真正送入 LLM 的证据】，供评测使用。

        为什么要单独暴露证据：
            RAGAS 的 faithfulness/context_precision 必须基于"生成时实际看到的
            证据"来判。若评测另取粗召回 top5，而生成实际用精排 top3，judge 在
            评一份 LLM 根本没看过的材料 —— 分数再漂亮也是自欺欺人。
            这个方法是 answer() 的超集：answer() 复用它，行为完全不变。
        """
        short, prompt, candidates, t0 = self._prepare(
            question, tenant_id, top_k, top_n, score_threshold,
            session_id=session_id)
        if short is not None:
            return short, []

        # ③ 拼 prompt + ④ 生成
        t3 = time.perf_counter()
        try:
            raw = self.llm.generate(prompt)
        except CircuitOpenError as exc:
            # W3 熔断打开：上游 LLM 已判定不可用，不重试、不等超时，直接降级。
            log_event("llm_circuit_degraded", tenant_id=tenant_id, reason=str(exc),
                      elapsed_ms=(time.perf_counter() - t3) * 1000)
            out = self._degraded_answer(candidates,
                                        (time.perf_counter() - t0) * 1000)
            out.question = question
            return out, candidates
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
               score_threshold: Optional[float] = None,
               session_id: Optional[str] = None) -> Answer:
        """回答一个问题，返回答案 + 引用来源 + 耗时。

        流程：身份校验 -> 解析租户配置 -> 粗召回(top_k) -> 精排取 top_n
              -> 拼prompt -> LLM生成 -> 解析引用。
        参数优先级：方法显式传参 > 租户配置覆盖 > 全局默认。
        关键短路：候选为空直接返回"未找到"，不调用 LLM（防幻觉）。
        """
        out, _ = self.answer_with_evidence(
            question, tenant_id=tenant_id, top_k=top_k, top_n=top_n,
            score_threshold=score_threshold, session_id=session_id)
        return out

    def answer_stream(self, question: str, *, tenant_id: str = "default",
                      top_k: Optional[int] = None, top_n: Optional[int] = None,
                      score_threshold: Optional[float] = None,
                      session_id: Optional[str] = None):
        """流式回答：yield 文本片段，最后 yield 一个特殊标记携带 sources。

        为什么不用"边生成边解析引用"？因为 [n] 引用可能在句子中间才出现，
        边流边校验会把还没完整的引用误判为幻觉。正确做法是流完累积全文，
        再统一做引用校验——所以 sources 在最后一个 chunk 给出。

        LLM 不支持流式时优雅降级：一次性 generate 后整段 yield，
        这样 MockLLM 和所有现有实现不用改就能跑 /ask/stream。
        """
        short, prompt, candidates, t0 = self._prepare(
            question, tenant_id, top_k, top_n, score_threshold,
            session_id=session_id)
        if short is not None:
            yield short.answer
            yield {"__sources__": [], "__elapsed_ms__": short.elapsed_ms}
            return

        t3 = time.perf_counter()
        stream_fn = getattr(self.llm, "generate_stream", None)
        emitted = False  # 是否已向客户端吐过字（决定是否整段降级）
        try:
            if stream_fn is None:
                # 降级路径：模型没有流式能力，一次性生成后整段输出
                raw = self.llm.generate(prompt)
                yield raw
                emitted = True
            else:
                pieces = []
                for piece in stream_fn(prompt):
                    pieces.append(piece)
                    yield piece
                    emitted = True
                raw = "".join(pieces)
        except CircuitOpenError as exc:
            # W3 熔断：流建立/迭代时跳闸。若尚未输出任何片段可整段降级；
            # 已输出部分片段时追加降级说明（不能撤回已推的字，保持流语义诚实）。
            log_event("llm_circuit_degraded_stream", tenant_id=tenant_id,
                      reason=str(exc))
            degraded = self._degraded_answer(
                candidates, (time.perf_counter() - t0) * 1000)
            degraded.question = question
            yield (degraded.answer if not emitted else "\n\n" + degraded.answer)
            yield {"__sources__": [s.model_dump() for s in degraded.sources],
                   "__elapsed_ms__": degraded.elapsed_ms,
                   "__degraded__": True}
            return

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
