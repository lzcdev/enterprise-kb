"""生成层：拼 prompt -> 调 LLM -> 解析引用 -> 产出带溯源的答案。

设计要点：
1. build_prompt 与 LLM 实现解耦：prompt 是纯函数，可单独测试、单独调优，
   换 LLM 不影响 prompt，换 prompt 不影响 LLM。
2. 引用溯源：prompt 要求 LLM 用 [1][2] 标注来源，生成后用正则解析出引用编号，
   映射到对应 chunk 的 metadata 生成 Source —— to B 产品"答案可追溯"的硬需求。
3. 空结果不调 LLM：由上层 RAGService 保证（见 rag_service.py），
   空上下文喂给 LLM 只会得到编造的答案。

MockLLM 说明：原型档零依赖实现，做"抽取式"回答（从证据里挑最相关的一句并标注引用），
不调用任何大模型。它只验证控制流，不展示真实生成质量。
"""
import re
from typing import Optional

from app.config import settings
from app.interfaces import LLM, ScoredChunk
from app.models import Source

# Prompt 模板：规则 / 证据 / 问题 三段式。
# 规则里明确"只据资料回答 + 标注引用 + 资料没有就说不知道"，是防幻觉第二道闸门。
PROMPT_TEMPLATE = """你是一个企业知识库问答助手。请严格根据下面的【参考资料】回答问题。

规则：
1. 只使用参考资料中的信息，不要使用你自己的知识，不要编造。
2. 如果参考资料不足以回答，直接说"知识库中没有相关信息"，不要猜测。
3. 在 answer 中使用 [编号] 标注引用的资料，例如：退款需7天[1]。
4. 用简洁的中文回答。

参考资料：
{context}

问题：{question}

请给出回答："""

# v2：在 v1 基础上强化"资料不足判定"——明确要求逐条核对证据、禁止拼接外推。
# 两版共存支持 A/B：PROMPT_VERSION 切换，不改调用方。
PROMPT_TEMPLATE_V2 = """你是企业知识库问答助手。严格依据【参考资料】回答，不得引入外部知识。

核验规则：
1. 逐条核对：答案中每个结论都必须能在某条资料里找到原文依据。
2. 资料不足时，明确回答"知识库中没有相关信息"，禁止推测、拼接或外推。
3. 用 [编号] 标注每条依据，例如：退款需7天[1]。
4. 回答简洁、用中文，不重复资料原文超过必要范围。

参考资料：
{context}

问题：{question}

请给出回答："""

_PROMPT_REGISTRY = {"v1": PROMPT_TEMPLATE, "v2": PROMPT_TEMPLATE_V2}


def get_prompt_template(version: str | None = None) -> str:
    """按 PROMPT_VERSION 取模板；未知版本回退 v1（可用性优先）。"""
    v = version or getattr(settings, "PROMPT_VERSION", "v1")
    return _PROMPT_REGISTRY.get(v, PROMPT_TEMPLATE)


def expand_to_parent(candidates: list[ScoredChunk]) -> list[ScoredChunk]:
    """W2 small-to-big：把命中的子块替换成其父段全文（metadata.parent_text）。

    为什么检索用子块、生成用父块：
        子块小、语义聚焦，检索命中率更高；但子块脱离上下文，LLM 常缺主语
        （"它质保一年"里的"它"是谁）。父段带完整语境，生成质量更好。
        这是 ParentDocumentRetriever 的核心思想，这里用 metadata 内联父文本
        做轻量实现——不额外查库，换实现不改调用方。

    只替换 text，保留 id/score/其余 metadata，引用编号与溯源不受影响。
    没有 parent_text 的 chunk（原型档/测试 mock）原样返回，行为不变。
    """
    out: list[ScoredChunk] = []
    for c in candidates:
        parent = c.metadata.get("parent_text") or ""
        if parent:
            out.append(ScoredChunk(id=c.id, text=parent, score=c.score, metadata=c.metadata))
        else:
            out.append(c)
    return out


def build_prompt(question: str, candidates: list[ScoredChunk],
                 *, template: str | None = None) -> str:
    """把候选 chunk 编号后拼进 prompt。编号从 1 开始，与 Source 溯源一一对应。

    template 可选（W2 prompt 版本化）：不传用默认版本，保持历史调用不变。
    """
    tpl = template or PROMPT_TEMPLATE
    lines = [
        f"[{i}] {c.text}" + (f"（来源：{c.metadata.get('filename', '')} "
                            f"第{c.metadata.get('page')}页）" if c.metadata.get("page") else "")
        for i, c in enumerate(candidates, 1)
    ]
    return tpl.format(context="\n".join(lines), question=question)


def verify_citations(answer: str, candidates: list[ScoredChunk]) -> tuple[bool, list[int]]:
    """校验答案里的引用编号：是否合法 + 编号对应的证据是否与答案有实质重叠。

    为什么需要？
        LLM 可能编造一个不存在的 [9]（越界引用），或者标了 [1] 但答案内容
        和 [1] 的证据毫无关系（张冠李戴）。to B 场景答案要能点开原文核对，
        假引用会直接损害可信度。这是防幻觉的又一道闸门。

    实现思路（启发式，非语义）：
        1. 越界检查：编号必须在 1..len(candidates) 内。
        2. 重叠检查：去掉停用标点后，答案与被引 chunk 的字符交集比例。
           用字符级 2-gram 交集，比单词更适合中文（无需分词）。
        阈值 0.1 是宽松基线：只拦"完全没关系"的假引用，不误伤正常引用。
        生产应换成 NLI 模型或让 judge LLM 判断，成本更高但更准。

    返回：(是否全部通过, 通过校验的编号列表)
    """
    nums = sorted({int(n) for n in re.findall(r"\[(\d+)\]", answer)})
    if not nums:
        return True, []  # 没标引用不算错（有些答案不需要引用）

    # 答案正文（去掉引用标记和空白标点），转 2-gram 集合
    body = re.sub(r"\[\d+\]", "", answer)
    body_clean = re.sub(r"[\s，。！？、；：\"'（）()《》]", "", body)
    if len(body_clean) < 2:
        body_grams = {body_clean}
    else:
        body_grams = {body_clean[i:i + 2] for i in range(len(body_clean) - 1)}

    valid: list[int] = []
    for n in nums:
        if not (1 <= n <= len(candidates)):
            continue  # 越界引用：直接丢弃
        evidence = re.sub(r"[\s，。！？、；：\"'（）()《》]", "", candidates[n - 1].text)
        if len(evidence) < 2:
            ev_grams = {evidence}
        else:
            ev_grams = {evidence[i:i + 2] for i in range(len(evidence) - 1)}
        if not body_grams or not ev_grams:
            continue
        overlap = len(body_grams & ev_grams) / len(body_grams)
        if overlap >= 0.1:
            valid.append(n)

    return len(valid) == len(nums), valid


def parse_citations(answer: str, candidates: list[ScoredChunk],
                    *, verify: bool = False) -> list[Source]:
    """从答案里提取 [n]，映射回 chunk 生成 Source 列表（去重、按引用顺序）。

    只返回 LLM 真正引用到的 chunk —— 不是把全部候选都塞给前端，
    这样溯源列表和用户看到的证据一致。

    verify=True 时先用 verify_citations 过滤掉越界/无关引用，只保留可信的。
    默认 False 保持向后兼容（老测试不受影响），RAGService 里显式开 True。
    """
    if verify:
        _, nums = verify_citations(answer, candidates)
    else:
        nums = sorted({int(n) for n in re.findall(r"\[(\d+)\]", answer)})
    sources: list[Source] = []
    for n in nums:
        if 1 <= n <= len(candidates):
            c = candidates[n - 1]
            md = c.metadata
            sources.append(Source(
                doc_id=md.get("doc_id", c.id),
                filename=md.get("filename", ""),
                page=md.get("page"),
                title_path=md.get("title_path", ""),
                text=c.text,
                score=c.score,
                start_ms=md.get("start_ms"),
                end_ms=md.get("end_ms"),
            ))
    return sources


class OpenAILikeLLM:
    """真 LLM：OpenAI 兼容接口（DeepSeek/通义/OpenAI）。懒加载，优雅降级。"""

    def __init__(self, api_key: str = "", base_url: str = "https://api.deepseek.com/v1",
                 model: str = "deepseek-chat"):
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.model_id = f"api-{model}"
        self._client = None

    def _load(self):
        if self._client is None:
            try:
                from openai import OpenAI
            except ImportError as exc:
                raise RuntimeError("生成需要 openai SDK：pip install openai") from exc
            if not self.api_key:
                raise RuntimeError("未配置 LLM_API_KEY，无法调用大模型。"
                                   "原型档可改 LLM_BACKEND=mock 零依赖跑通链路。")
            # timeout/max_retries 用 SDK 原生参数：能在网络层真正中断请求，
            # 比外层线程超时更彻底（线程超时只能让调用方先返回，后台仍挂着）。
            self._client = OpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=settings.LLM_TIMEOUT_SECONDS,
                max_retries=settings.LLM_MAX_RETRIES,
            )
        return self._client

    def generate(self, prompt: str, *, max_tokens: int = 1024) -> str:
        resp = self._load().chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=max_tokens,
            temperature=0.1,  # 知识库问答要稳定，别发挥
        )
        return resp.choices[0].message.content or ""

    def generate_stream(self, prompt: str, *, max_tokens: int = 1024):
        """流式生成：逐 token yield 文本片段。

        为什么流式对 RAG 重要：真 LLM 生成 200 字要几秒，用户盯着空白等很痛苦；
        流式让首字延迟降到几百毫秒，体验差异巨大。DeepSeek/OpenAI 兼容接口
        用 SSE（Server-Sent Events），SDK 的 stream=True 已经帮我们解析好了。

        签名不带 -> Iterator[str] 注解是为了不让轻量 CI 环境强依赖 typing 扩展。
        """
        stream = self._load().chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=max_tokens,
            temperature=0.1,
            stream=True,
        )
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if delta:
                yield delta


class MockLLM:
    """零依赖抽取式回答：从证据里挑与问题字面重叠最多的一句，标注引用。

    只用于原型档验证"prompt->生成->引用解析"控制流，无语义理解、非真实生成质量。
    """

    model_id = "mock-extractive-v1"

    def generate(self, prompt: str, *, max_tokens: int = 1024) -> str:
        # 从 prompt 里解析问题与编号证据（不重新实现语义，只做字符串处理）
        q_match = re.search(r"问题：(.*?)\n", prompt, re.S)
        question = q_match.group(1).strip() if q_match else ""
        evidences = re.findall(r"^\[(\d+)\]\s+(.*?)(?=\n\[\d+\]|\n\n请给出回答|\Z)",
                               prompt, re.M | re.S)
        if not evidences:
            return "知识库中没有相关信息"

        def overlap(text: str) -> int:
            return sum(1 for ch in set(question) if ch in text and ch.strip())

        best_num, best_text = max(evidences, key=lambda e: overlap(e[1]))
        # 抽取式：截取证据首句作为答案，并标注引用编号
        first_sentence = re.split(r"[。！？\n]", best_text.strip())[0]
        return f"{first_sentence}。[{best_num}]"


class CircuitBreakerLLM:
    """W3 熔断装饰器：包住任意 LLM，连续失败时快速失败以保护 worker 池。

    为什么用装饰器而非改 OpenAILikeLLM 内部：
        - MockLLM/测试注入的假 LLM 不用改就能被保护；
        - 熔断是横切关注点，与被包装的生成实现解耦（Protocol 风格）；
        - 不开启时工厂直接返回原实例，零开销。

    熔断打开时抛 CircuitOpenError，由 RAGService 捕获降级为检索片段。
    """

    def __init__(self, inner: LLM, breaker):
        self._inner = inner
        self._breaker = breaker
        self.model_id = getattr(inner, "model_id", "circuit-wrapped")

    @property
    def breaker(self):
        """暴露熔断状态，供监控/测试读取（不进 LLM 协议）。"""
        return self._breaker

    def generate(self, prompt: str, *, max_tokens: int = 1024) -> str:
        return self._breaker.call(lambda: self._inner.generate(
            prompt, max_tokens=max_tokens))

    def generate_stream(self, prompt: str, *, max_tokens: int = 1024):
        """流式：先试探性调用一次底层流构造函数，之后逐 token yield。

        熔断保护的是"能否开始这次生成"——流一旦建立，后续 token 由底层 SDK 控制。
        流中途失败仍由 RAGService 的 try/except 兜底（降级发生在最终答案层）。
        """
        def _open_stream():
            # 直接消费成列表会在熔断保护内完成整个流——对长回答不划算。
            # 这里只验证"能拿到迭代器"，实际迭代在熔断保护外进行。
            return self._inner.generate_stream(prompt, max_tokens=max_tokens)

        stream = self._breaker.call(_open_stream)
        yield from stream


def get_llm(backend: str = "mock", *, api_key: str = "",
            base_url: str = "https://api.deepseek.com/v1",
            model: str = "deepseek-chat") -> Optional[LLM]:
    """按 backend 选生成实现。"""
    if backend == "api":
        return OpenAILikeLLM(api_key=api_key, base_url=base_url, model=model)
    if backend == "mock":
        return MockLLM()
    if backend == "off":
        return None
    raise ValueError(f"未知的 LLM_BACKEND: {backend}")
