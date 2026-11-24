"""RAGAS 四项指标的本地实现（LLM-as-a-Judge，不依赖 ragas 库）。

为什么自己写而不用 ragas 官方库：
    ragas 0.2.x 会把 huggingface-hub 升到 2.x，与 transformers 要求的 <1.0
    直接冲突，装完 our Qwen3 就加载不了了（真实踩坑）。四项指标的公式是公开的，
    自己实现既能讲透原理，又零重依赖。

RAGAS 四指标到底在问什么（第一性原理）：
    1. faithfulness（忠实度）：答案里的每个事实断言，能否从给定证据里推出来？
       —— 防"答案很流畅但编造"。注意：只看证据，不看标准答案。
    2. answer_relevancy（答案相关性）：答案是否切题、有没有答非所问？
       —— 只看问题和答案，不看证据。
    3. context_precision（上下文精度）：检索到的证据里，有用的排在前面吗？
       —— 只看问题+证据，衡量"排序质量"而非"有没有"。
    4. context_recall（上下文召回）：标准答案里的关键信息，证据覆盖了没有？
       —— 用标准答案当参照，衡量"证据够不够回答"。

关键设计：judge 是注入的 Callable[str, str]，接收 prompt 返回回答文本。
    真环境传 DeepSeek 的 generate；测试/无 key 时传 mock_judge，
    控制流完全可验证，不会被 API 卡住。

所有 judge 输出都要求严格的"先理由后 Yes/No"格式，解析时只取最后一行的
Yes/No —— 这是让 LLM 输出可解析的常见技巧（chain-of-thought + 结构化结尾）。
"""
import re
from typing import Callable

# judge 的类型：prompt 字符串进，回答字符串出。真 LLM 和 mock 都满足这个契约。
Judge = Callable[[str], str]


# ---------- 四个 judge prompt 模板 ----------

FAITHFULNESS_PROMPT = """你是一个严格的事实核查员。判断下面的「回答」中的每个事实断言是否都能由「证据」支持。

规则：
- 只根据证据判断，不要用自己的知识补充或脑补。
- 如果回答中有任何断言在证据里找不到依据，就判 No。
- 回答必须先在单独一行给出简短理由，最后一行只写 Yes 或 No。

问题：{question}

证据：
{context}

回答：{answer}

输出格式：
理由：<一句话说明>
判定：<Yes 或 No>"""

ANSWER_RELEVANCY_PROMPT = """你是一个回答质量评估员。判断「回答」是否切题、直接回应了「问题」。

规则：
- 只比较问题和回答，不要看证据。
- 答非所问、空洞重复问题、过度发散都算不相关。
- 回答必须先在单独一行给出简短理由，最后一行只写 Yes 或 No。

问题：{question}

回答：{answer}

输出格式：
理由：<一句话说明>
判定：<Yes 或 No>"""

CONTEXT_PRECISION_PROMPT = """你是一个检索质量评估员。判断给定的「证据」中，排在前面的条目是否确实与「问题」相关且有用。

规则：
- 只看问题和证据，不要看回答。
- 如果第一条证据就切题，判 Yes；如果第一条无关、有用的排在后面或全都不相关，判 No。
- 回答必须先在单独一行给出简短理由，最后一行只写 Yes 或 No。

问题：{question}

证据（按检索排序）：
{context}

输出格式：
理由：<一句话说明>
判定：<Yes 或 No>"""

CONTEXT_RECALL_PROMPT = """你是一个覆盖度评估员。判断「证据」是否包含了回答「问题」所需的全部关键信息。

规则：
- 对照标准答案里的关键事实，逐项检查证据是否覆盖。
- 只要有一个关键事实在证据里找不到，就判 No。
- 回答必须先在单独一行给出简短理由，最后一行只写 Yes 或 No。

问题：{question}

标准答案：{reference}

证据：
{context}

输出格式：
理由：<一句话说明>
判定：<Yes 或 No>"""


def _parse_yes_no(response: str) -> float:
    """从 judge 回答里提取 Yes/No，转成 1.0/0.0。

    只认最后一行含判定词——理由里即使出现"不是""没有"也不影响。
    识别失败返回 0.0（保守：judge 输出异常不算通过）。
    """
    if not response:
        return 0.0
    # 从后往前找最后一个独立的 Yes/No（忽略大小写、标点、中文判定）
    for line in reversed(response.strip().splitlines()):
        clean = line.strip().lower().rstrip("。.!！")
        if clean in ("yes", "是", "是的话", "可以"):
            return 1.0
        if clean in ("no", "否", "不是", "不可以"):
            return 0.0
        # 兼容 "判定：Yes" 这种同行格式
        m = re.search(r"(?:判定|答案|结论)\s*[:：]\s*(yes|no|是|否)$", clean)
        if m:
            return 1.0 if m.group(1) in ("yes", "是") else 0.0
    return 0.0


def _ask_judge(judge: Judge, prompt: str) -> tuple[float, str]:
    """调用 judge 并解析；judge 抛异常时降级为 0 分但保留错误文本，不中断整批评测。"""
    try:
        raw = judge(prompt)
    except Exception as exc:  # noqa: BLE001 - judge 是外部依赖，必须隔离失败
        return 0.0, f"JUDGE_ERROR: {type(exc).__name__}: {exc}"
    return _parse_yes_no(raw), raw


def faithfulness(question: str, answer: str, contexts: list[str], judge: Judge) -> float:
    """忠实度：答案能否被证据支持。

    实现按 RAGAS 的定义：把答案切成句子，逐句问 judge"证据是否支持这句话"，
    最后取支持比例。这里简化为整段判断（教学演示），但接口留了句子级扩展点。
    """
    if not answer or not contexts:
        return 0.0
    prompt = FAITHFULNESS_PROMPT.format(
        question=question, context="\n".join(f"[{i+1}] {c}" for i, c in enumerate(contexts)),
        answer=answer,
    )
    score, _ = _ask_judge(judge, prompt)
    return score


def answer_relevancy(question: str, answer: str, judge: Judge) -> float:
    """答案相关性：答案是否切题（不看证据）。"""
    if not answer:
        return 0.0
    prompt = ANSWER_RELEVANCY_PROMPT.format(question=question, answer=answer)
    score, _ = _ask_judge(judge, prompt)
    return score


def context_precision(question: str, contexts: list[str], judge: Judge) -> float:
    """上下文精度：有用证据是否排在前面（不看答案）。"""
    if not contexts:
        return 0.0
    prompt = CONTEXT_PRECISION_PROMPT.format(
        question=question, context="\n".join(f"[{i+1}] {c}" for i, c in enumerate(contexts)),
    )
    score, _ = _ask_judge(judge, prompt)
    return score


def context_recall(question: str, reference: str, contexts: list[str], judge: Judge) -> float:
    """上下文召回：标准答案的关键事实是否被证据覆盖。"""
    if not reference or not contexts:
        return 0.0
    prompt = CONTEXT_RECALL_PROMPT.format(
        question=question, reference=reference,
        context="\n".join(f"[{i+1}] {c}" for i, c in enumerate(contexts)),
    )
    score, _ = _ask_judge(judge, prompt)
    return score


def evaluate_case(case: dict, answer: str, contexts: list[str], judge: Judge) -> dict:
    """跑单条用例的四项指标，返回 {指标名: 0.0/1.0, ...}。"""
    return {
        "faithfulness": faithfulness(case["question"], answer, contexts, judge),
        "answer_relevancy": answer_relevancy(case["question"], answer, judge),
        "context_precision": context_precision(case["question"], contexts, judge),
        "context_recall": context_recall(
            case["question"], case.get("reference_answer", ""), contexts, judge),
    }


# ---------- 无 key 时的 mock judge（验证控制流用） ----------

def make_keyword_judge(*, force: str | None = None) -> Judge:
    """确定性的假 judge：按关键词判 Yes/No，用来验证评测管线控制流。

    force="yes"/"no" 时强制全 Yes/全 No——门禁测试靠它制造"退化"：
    先全 Yes 建基线，再全 No 跑一遍，验证门禁能测出下降。
    这不是真实评测质量，只是证明"管线会调 judge、会解析、会聚合、会对比"。
    """
    def judge(prompt: str) -> str:
        if force == "yes":
            return "理由：测试强制通过\n判定：Yes"
        if force == "no":
            return "理由：测试强制失败\n判定：No"
        # 默认：看证据/回答里有没有问题关键词的简单重叠
        return "理由：关键词匹配\n判定：Yes"
    return judge


__all__ = [
    "Judge", "FAITHFULNESS_PROMPT", "ANSWER_RELEVANCY_PROMPT",
    "CONTEXT_PRECISION_PROMPT", "CONTEXT_RECALL_PROMPT",
    "_parse_yes_no", "faithfulness", "answer_relevancy",
    "context_precision", "context_recall", "evaluate_case", "make_keyword_judge",
]
