"""Query Rewrite：把多轮对话里的指代型问句补成可独立检索的句子。

为什么需要？
    用户问"XJ-200 的质保政策是什么？"得到回答后再问"它质保多久？"，
    单独拿"它质保多久"去检索，向量/BM25 都没有"它"指代的对象，召回必然差。
    rewrite 的目标是把上一轮的实体词补进当前问题，变成
    "XJ-200 质保政策 质保多久"——一次独立、可检索的查询。

为什么默认用启发式而不是 LLM？
    真实企业里 LLM rewrite 效果更好，但要多一次模型调用（延迟/成本/故障点）。
    这里提供纯规则实现（零依赖、可测、可解释）作为默认档；Protocol 抽象好，
    生产可用 LLMRewriter 替换，RAGService 调用方零改动。

边界：
- 只在检测到指代词且有历史时改写，否则原样返回——避免"越改越差"。
- 改写只影响检索用的 query，不影响返回给用户的 Answer.question（用户看到原句）。
- 历史来自 SessionStore 的 (tenant_id, session_id) 复合键，租户隔离。
"""
import re
from typing import Protocol, runtime_checkable

# 指代词：命中才触发 rewrite。宁可漏改（原句检索）也不误改（引入噪音）。
_DEICTIC = (
    "它", "他", "她", "其", "此", "这", "那", "该",
    "前者", "后者", "上述", "上面", "前面", "刚才", "这个", "那个",
)
# 停用词：从上一轮提取实体关键词时剔除，避免把"的/是什么"塞进 query。
_STOPWORDS = {
    "的", "了", "吗", "呢", "啊", "吧", "是", "有", "在", "和", "与",
    "什么", "怎么", "如何", "多少", "哪", "哪些", "请", "问", "一下",
    "这个", "那个", "它", "其", "该", "请问",
}


@runtime_checkable
class QueryRewriter(Protocol):
    """改写器契约：question + 会话历史 -> 可独立检索的 question。"""
    def rewrite(self, question: str, history: list[dict]) -> str: ...


class HeuristicRewriter:
    """零依赖启发式：指代词命中时，把上一轮问题的实体词拼到当前问题前。"""

    def rewrite(self, question: str, history: list[dict]) -> str:
        if not history or not any(d in question for d in _DEICTIC):
            return question

        # 取最近一轮 user 消息作为指代来源（assistant 答案是生成结果，不含用户实体）
        prev = ""
        for msg in reversed(history):
            if msg.get("role") == "user":
                prev = str(msg.get("content", ""))
                break
        if not prev:
            return question

        keywords = self._keywords(prev)
        if not keywords:
            return question
        # 已经出现在当前问题里的词不再重复拼接
        fresh = [kw for kw in keywords if kw not in question]
        if not fresh:
            return question
        return " ".join(fresh) + " " + question

    @staticmethod
    def _keywords(text: str) -> list[str]:
        """提取实体关键词：英数/型号串整体保留，中文按 2-gram，去停用词。"""
        text = text.lower()
        tokens: list[str] = []
        for seg in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", text):
            if re.match(r"^[a-z0-9]+$", seg):
                if len(seg) >= 2:
                    tokens.append(seg)
            elif len(seg) == 1:
                if seg not in _STOPWORDS:
                    tokens.append(seg)
            else:
                for i in range(len(seg) - 1):
                    gram = seg[i:i + 2]
                    if gram not in _STOPWORDS:
                        tokens.append(gram)
        # 去重保序，最多取 6 个，防止上一轮长问题把 query 撑爆
        seen: set[str] = set()
        out: list[str] = []
        for t in tokens:
            if t not in seen:
                seen.add(t)
                out.append(t)
            if len(out) >= 6:
                break
        return out
