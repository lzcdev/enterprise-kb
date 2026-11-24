"""RAGAS 四指标评测 + 回归门禁（judge 可注入，无 key 也能跑控制流）。

用法：
    # 无 key：用假 judge 验证管线（CI 可跑，证明流程通，不代表真实质量）
    .venv/bin/python scripts/run_ragas_eval.py --judge mock

    # 有 key：用 DeepSeek 当 judge 跑真实质量评测
    #   先 export LLM_API_KEY=sk-xxx（或写进 .env）
    .venv/bin/python scripts/run_ragas_eval.py --judge api

    # 建基线 / 对比门禁
    .venv/bin/python scripts/run_ragas_eval.py --judge api --save-baseline
    .venv/bin/python scripts/run_ragas_eval.py --judge api        # 对比基线，退化则 exit 1

    # 门禁负面测试：强制全 No 制造退化，验证门禁真的会拦
    .venv/bin/python scripts/run_ragas_eval.py --judge mock --force no

设计要点：
- judge 是注入的，评测管线本身零外部依赖 —— 这是"可测试性"的关键。
- 门禁比对四项指标，任一退化超过容忍度（默认 0.05）就 exit 1。
- 不自动刷基线：想更新基线必须显式 --save-baseline，否则门禁形同虚设。
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.eval.bootstrap import bootstrap_index_for_service
from app.eval.ragas_metrics import evaluate_case, make_keyword_judge
from app.generation.generator import get_llm
from app.rag_service import RAGService

GOLDEN = ROOT / "data" / "eval" / "golden.json"
EVAL_DIR = ROOT / "data" / "eval"
METRICS = ("faithfulness", "answer_relevancy", "context_precision", "context_recall")
TOLERANCE = 0.05  # 退化容忍度：小样本 judge 有波动，留 5% 缓冲


def baseline_path(judge_kind: str) -> Path:
    """基线按 judge 隔离：mock judge 全 Yes≈1.0，真 judge 通常 0.7~0.95。

    两者口径不同，若共用一份基线，第一次真评测必然"大幅退化"误报。
    这是把【评测口径】显式编码进文件路径，比在 payload 里加字段更难用错。
    """
    suffix = "" if judge_kind == "mock" else f"_{judge_kind}"
    return EVAL_DIR / f"ragas_baseline{suffix}.json"


def report_paths(judge_kind: str) -> tuple[Path, Path]:
    suffix = "" if judge_kind == "mock" else f"_{judge_kind}"
    return (EVAL_DIR / f"ragas_report{suffix}.json",
            EVAL_DIR / f"ragas_report{suffix}.md")


def get_api_key() -> str:
    key = os.getenv("LLM_API_KEY", "")
    if key:
        return key
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("LLM_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"\'')
    return ""


def load_golden() -> dict:
    with open(GOLDEN, encoding="utf-8") as fh:
        return json.load(fh)


def build_judge(kind: str, force: str | None):
    """按参数构造 judge。真 key 缺失时明确失败，绝不假装评测成功。"""
    if kind == "mock":
        return make_keyword_judge(force=force)

    api_key = get_api_key()
    if not api_key:
        raise RuntimeError(
            "未配置 LLM_API_KEY。请在 .env 写入 LLM_API_KEY=sk-xxx，"
            "或先用 --judge mock 验证控制流（注意 mock 不代表真实质量）。"
        )

    llm = get_llm("api", api_key=api_key)

    def judge(prompt: str) -> str:
        return llm.generate(prompt, max_tokens=256)

    return judge


def run_eval(cases: list[dict], judge, service: RAGService, limit: int | None) -> dict:
    """逐题：检索 -> 生成 -> 四指标 judge -> 聚合。

    关键：contexts 必须取 answer_with_evidence 返回的那份——即真正送进 prompt
    的精排 top_n。旧版另取粗召回 top5，judge 在评 LLM 没看过的证据，是假评测。
    """
    results = []
    t0 = time.perf_counter()
    for case in cases[:limit] if limit else cases:
        out, candidates = service.answer_with_evidence(
            case["question"], tenant_id="default")
        contexts = [c.text for c in candidates]

        # 答案：默认用 service 当前 LLM 真生成（--answer-llm 决定是 mock 还是 api）。
        # case 标注了 use_reference_for_eval 时用标准答案，隔离生成质量、单独评检索。
        answer = case.get("reference_answer", "") if case.get("use_reference_for_eval") \
            else out.answer

        metrics = evaluate_case(case, answer, contexts, judge)
        results.append({
            "id": case["id"], "question": case["question"],
            "answer": answer[:200], "contexts": len(contexts),
            **metrics,
        })

    aggregate = {
        m: round(sum(r[m] for r in results) / len(results), 4) if results else 0.0
        for m in METRICS
    }
    return {
        "metrics": aggregate, "cases": results, "case_count": len(results),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def compare_baseline(report: dict, judge_kind: str) -> tuple[bool, dict]:
    """对比【同 judge 口径】基线，返回 (是否通过, 各指标变化)。"""
    path = baseline_path(judge_kind)
    if not path.exists():
        return False, {"error": f"基线不存在，请先 --save-baseline（{path.name}）"}
    with open(path, encoding="utf-8") as fh:
        baseline = json.load(fh)["metrics"]

    deltas = {m: round(report["metrics"][m] - baseline.get(m, 0.0), 4) for m in METRICS}
    regressions = {m: d for m, d in deltas.items() if d < -TOLERANCE}
    return (not regressions), {"deltas": deltas, "regressions": regressions}


def write_reports(report: dict, judge_kind: str):
    """产出 JSON + Markdown 报告，版本化进仓库作为质量证据。"""
    payload = {**report, "judge": judge_kind,
               "answer_llm": report.get("answer_llm", "unknown"),
               "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    report_json, report_md = report_paths(judge_kind)
    report_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# RAGAS 四指标评测报告", "",
        f"- Judge: `{judge_kind}` ｜ 答案生成: `{payload['answer_llm']}` ｜ "
        f"用例数: {report['case_count']} ｜ 耗时: {report['elapsed_ms']}ms",
        "", "| 指标 | 得分 |", "|---|---|",
    ]
    for m in METRICS:
        lines.append(f"| {m} | {report['metrics'][m]:.4f} |")
    lines += ["", "> 小样本 LLM-judge 评测，存在 judge 波动；用于回归对比，非绝对质量结论。", ""]
    report_md.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    cli = argparse.ArgumentParser(description="RAGAS 四指标评测与门禁")
    cli.add_argument("--judge", choices=["mock", "api"], default="mock")
    cli.add_argument("--answer-llm", choices=["mock", "api"], default="mock",
                     help="答案生成用哪个模型：mock 抽取式（快、测检索）/ api 真 LLM（端到端质量）")
    cli.add_argument("--force", choices=["yes", "no"], help="强制 judge 输出（仅 mock，用于门禁测试）")
    cli.add_argument("--save-baseline", action="store_true")
    cli.add_argument("--limit", type=int, help="只跑前 N 题（调试用）")
    cli.add_argument("--score-threshold", type=float, default=None,
                     help="召回阈值。prototype 档哈希向量相似度普遍 0.1~0.3，"
                          "默认生产阈值 0.3 会把正确证据全滤掉；真模型档可不传。")
    args = cli.parse_args()

    if args.force and args.judge != "mock":
        print("错误：--force 只能配合 --judge mock 使用")
        return 2

    try:
        judge = build_judge(args.judge, args.force)
    except RuntimeError as exc:
        print(f"错误：{exc}")
        return 2

    golden = load_golden()
    service = RAGService()
    answer_llm_tag = "mock-extractive"
    if args.answer_llm == "api":
        key = get_api_key()
        if not key:
            print("错误：--answer-llm api 需要 LLM_API_KEY（.env 或环境变量）")
            return 2
        service.llm = get_llm("api", api_key=key)
        answer_llm_tag = service.llm.model_id
    # 必须给评测脚本自己的 service 灌数据：memory store 是进程内实例，
    # 不能借 API 模块的 _service（那是另一个空 store）。
    n = bootstrap_index_for_service(service)
    print(f"[索引] 已灌入 {n} 个 chunk 到评测专用 service ｜ 答案生成: {answer_llm_tag}")
    if args.score_threshold is not None:
        # 评测进程独占：改注册表类的全局默认即可影响 resolve_config 的每一层。
        # 不改 settings（配置是全局单例但本进程只跑评测），也不碰任何租户覆盖。
        from app.tenancy.registry import TenantRegistry
        TenantRegistry.GLOBAL_DEFAULTS["score_threshold"] = args.score_threshold
        print(f"[阈值] 评测召回阈值覆盖为 {args.score_threshold}（仅本进程）")
    report = run_eval(golden["cases"], judge, service, args.limit)
    report["answer_llm"] = answer_llm_tag

    print("=" * 60)
    print(f"RAGAS 四指标评测（judge={args.judge}{' force=' + args.force if args.force else ''}）")
    for m in METRICS:
        print(f"  {m:<22} {report['metrics'][m]:.4f}")
    print("=" * 60)

    write_reports(report, args.judge)

    if args.save_baseline:
        path = baseline_path(args.judge)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[基线] 已保存: {path.relative_to(ROOT)}")
        return 0

    passed, detail = compare_baseline(report, args.judge)
    if "error" in detail:
        print(f"[门禁] 跳过：{detail['error']}")
        return 0
    print(f"[门禁] 各指标变化: {detail['deltas']}")
    if passed:
        print("[门禁] ✓ 通过")
        return 0
    print(f"[门禁] ✗ 退化超容忍度 {TOLERANCE}: {detail['regressions']}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
