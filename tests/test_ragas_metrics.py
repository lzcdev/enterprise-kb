"""RAGAS 四指标的单元测试：验证 prompt 构造、Yes/No 解析、聚合与门禁。

不依赖 API key —— judge 用可注入的假函数，测的是"管线逻辑对不对"，
而不是"某个 LLM 回答得好不好"。这是把外部依赖隔离出测试的标准做法。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.eval.ragas_metrics import (
    _parse_yes_no, answer_relevancy, context_precision, context_recall,
    evaluate_case, faithfulness, make_keyword_judge,
)


def test_parse_yes_no_formats():
    """Yes/No 解析要抗干扰：理由里出现否定词也不影响，只认最后判定行。"""
    assert _parse_yes_no("理由：没有完全匹配\n判定：Yes") == 1.0
    assert _parse_yes_no("理由：证据支持答案\n判定：No") == 0.0
    assert _parse_yes_no("判定：yes") == 1.0
    assert _parse_yes_no("判定：否") == 0.0
    assert _parse_yes_no("判定：是") == 1.0
    assert _parse_yes_no("") == 0.0, "judge 空输出应保守判 0"
    assert _parse_yes_no("理由：可能是\n但没给判定") == 0.0, "无法解析应判 0"


def test_prompts_contain_required_fields():
    """四个 prompt 必须带入正确的输入字段——漏一个 judge 就无法判断。"""
    from app.eval.ragas_metrics import (
        ANSWER_RELEVANCY_PROMPT, CONTEXT_PRECISION_PROMPT,
        CONTEXT_RECALL_PROMPT, FAITHFULNESS_PROMPT,
    )
    f = FAITHFULNESS_PROMPT.format(question="q", context="ctx", answer="ans")
    assert "q" in f and "ctx" in f and "ans" in f
    a = ANSWER_RELEVANCY_PROMPT.format(question="q", answer="ans")
    # 关键点：相关性 prompt 不带 {context} 占位符（规则说明里提到"证据"二字没关系）
    assert "q" in a and "ans" in a and "{context}" not in a, "相关性不该带证据输入"
    c = CONTEXT_PRECISION_PROMPT.format(question="q", context="ctx")
    assert "q" in c and "ctx" in c
    r = CONTEXT_RECALL_PROMPT.format(question="q", reference="ref", context="ctx")
    assert "q" in r and "ref" in r and "ctx" in r


def test_each_metric_calls_judge():
    """四项指标都要真正调用 judge，且空输入时短路返回 0（不浪费 API 调用）。"""
    calls = []

    def counting_judge(prompt):
        calls.append(prompt)
        return "理由：测试\n判定：Yes"

    case = {"question": "退款条件？", "reference_answer": "七日内完好"}
    assert faithfulness("退款条件？", "七日内可退", ["证据一"], counting_judge) == 1.0
    assert answer_relevancy("退款条件？", "七日内可退", counting_judge) == 1.0
    assert context_precision("退款条件？", ["证据一"], counting_judge) == 1.0
    assert context_recall("退款条件？", "七日内完好", ["证据一"], counting_judge) == 1.0
    assert len(calls) == 4, "四项指标应各调用一次 judge"

    # 空输入短路
    before = len(calls)
    assert faithfulness("q", "", ["ctx"], counting_judge) == 0.0
    assert context_precision("q", [], counting_judge) == 0.0
    assert context_recall("q", "ref", [], counting_judge) == 0.0
    assert len(calls) == before, "空输入不该调用 judge"


def test_evaluate_case_aggregates_four_metrics():
    """evaluate_case 要一次性返回四项，缺一不可。"""
    case = {"question": "q", "reference_answer": "ref"}
    out = evaluate_case(case, "answer", ["ctx"], make_keyword_judge(force="yes"))
    assert set(out.keys()) == {
        "faithfulness", "answer_relevancy", "context_precision", "context_recall"}
    assert all(v == 1.0 for v in out.values())

    out_no = evaluate_case(case, "answer", ["ctx"], make_keyword_judge(force="no"))
    assert all(v == 0.0 for v in out_no.values())


def test_judge_exception_is_isolated():
    """judge 抛异常不能中断整批评测，应安全降级为 0 分。"""
    def broken_judge(prompt):
        raise RuntimeError("API 限流")

    assert faithfulness("q", "answer", ["ctx"], broken_judge) == 0.0
    assert answer_relevancy("q", "answer", broken_judge) == 0.0


def test_answer_with_evidence_returns_exact_prompt_evidence():
    """回归修复：judge 必须拿到真正送进 prompt 的那份证据，不能另取粗召回。

    旧版评测脚本自己 retrieve(top_k=5, threshold=0) 当 contexts，而生成实际
    用精排 top_n=3 + 默认阈值 —— judge 在评 LLM 没看过的材料，分数失真。
    """
    from app.eval.bootstrap import bootstrap_index_for_service
    from app.generation.generator import MockLLM, build_prompt
    from app.rag_service import RAGService

    service = RAGService(llm=MockLLM())
    bootstrap_index_for_service(service)
    question = "七天无理由退款的条件是什么？"
    out, evidence = service.answer_with_evidence(question)

    assert out.answer and evidence, "应有答案与证据"
    prompt = build_prompt(question, evidence)
    for chunk in evidence:
        assert chunk.text in prompt, "返回的证据必须逐条出现在生成 prompt 中"
    # answer() 与 answer_with_evidence() 的答案应完全一致（前者复用后者）
    assert service.answer(question).answer == out.answer


def test_baseline_paths_are_isolated_by_judge():
    """回归修复：mock 与真 judge 的基线必须分文件，否则首次真评测误报退化。"""
    from scripts.run_ragas_eval import baseline_path, report_paths

    mock_base = baseline_path("mock").name
    api_base = baseline_path("api").name
    assert mock_base != api_base
    assert "api" in api_base
    assert report_paths("mock")[0].name != report_paths("api")[0].name
