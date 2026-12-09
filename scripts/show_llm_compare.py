"""对比 MockLLM（抽取式）与真 LLM（DeepSeek）在同一个问题上的答案质量。

用法：
    # 无 key：只看 MockLLM 的答案，输出提示"真 LLM 需 key"
    .venv/bin/python scripts/show_llm_compare.py

    # 有 key：真实对比（先 export LLM_API_KEY=sk-xxx 或写 .env）
    .venv/bin/python scripts/show_llm_compare.py --with-api

设计要点：
- 用同一份检索证据、同一个 prompt 问两个模型，保证对比公平（只有生成端不同）。
- 输出引用是否正确解析、答案是否通顺——这是"真 LLM 值不值得上"的直观证据。
- 真 key 缺失时明确失败，不假装对比成功（延续项目一贯的诚实原则）。
"""
import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.eval.bootstrap import bootstrap_index_for_service
from app.generation.generator import MockLLM, build_prompt, get_llm, parse_citations
from app.rag_service import RAGService

QUESTIONS = [
    "七天无理由退款的条件是什么？",
    "买的东西不想要了能退吗？",
    "商品有质量问题多久内可以换货？",
]


def get_api_key() -> str:
    key = os.getenv("LLM_API_KEY", "")
    if not key:
        env_file = ROOT / ".env"
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("LLM_API_KEY="):
                    key = line.split("=", 1)[1].strip().strip('"\'')
                    break
    return key


def answer_with(service: RAGService, question: str) -> dict:
    """用 service 当前的 llm 回答，返回答案+引用数。"""
    out = service.answer(question, tenant_id="default")
    return {"answer": out.answer, "sources": len(out.sources),
            "elapsed_ms": round(out.elapsed_ms, 1)}


def main() -> int:
    cli = argparse.ArgumentParser(description="MockLLM vs 真 LLM 生成对比")
    cli.add_argument("--with-api", action="store_true", help="启用 DeepSeek 对比")
    args = cli.parse_args()

    service = RAGService(llm=MockLLM())
    n = bootstrap_index_for_service(service)
    print(f"[索引] {n} 个 chunk\n")

    mock_results = {q: answer_with(service, q) for q in QUESTIONS}

    api_results = None
    if args.with_api:
        key = get_api_key()
        if not key:
            print("错误：未配置 LLM_API_KEY，无法做真 LLM 对比。")
            print("请在 .env 写入 LLM_API_KEY=sk-xxx，或先不带 --with-api 只看 mock 结果。")
            return 2
        service.llm = get_llm("api", api_key=key)
        api_results = {q: answer_with(service, q) for q in QUESTIONS}

    for q in QUESTIONS:
        print("=" * 66)
        print(f"问题：{q}")
        m = mock_results[q]
        print(f"  [Mock抽取式] {m['answer'][:120]}  (引用 {m['sources']} 条, {m['elapsed_ms']}ms)")
        if api_results:
            a = api_results[q]
            print(f"  [DeepSeek]    {a['answer'][:120]}  (引用 {a['sources']} 条, {a['elapsed_ms']}ms)")

    print("=" * 66)
    if api_results is None:
        print("提示：真 LLM 对比需 --with-api + LLM_API_KEY。Mock 是抽取式，无语义理解。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
