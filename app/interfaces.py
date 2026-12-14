"""抽象契约层：全系统唯一稳定的部分。

设计原则：
1. 用 typing.Protocol 做结构化子类型 —— 实现类不需要显式继承，只要有同名方法就满足接口，
   这样接入第三方库（Docling/Chroma）时不用改它们的源码去继承我们的类。
2. 每个可替换组件都暴露 model_id / name —— 这是"平滑迁移"的基石：
   数据里记录了它是被哪个模型生成的，才能做版本化、灰度、回滚。
3. VectorStore 引入 namespace 概念 —— 同一个库里可以并存多套索引，
   换 embedding 模型时建新 namespace 全量重建，验证通过后原子切流。

任何业务代码只 import 这里的接口，绝不 import 具体实现。
"""
from typing import Protocol, Any, Optional, runtime_checkable
from dataclasses import dataclass, field


@dataclass
class ParsedSection:
    """解析产物：一段带来源信息的文本，还没切 chunk。"""
    text: str
    source_type: str
    page: Optional[int] = None
    title_path: str = ""
    metadata: dict = field(default_factory=dict)


@dataclass
class VectorRecord:
    """存入向量库的一条记录。metadata 必须带 embedding_model 版本标记。"""
    id: str
    vector: list[float]
    text: str
    metadata: dict


@dataclass
class ScoredChunk:
    """检索/重排后的候选 chunk。"""
    id: str
    text: str
    score: float
    metadata: dict


@runtime_checkable
class Parser(Protocol):
    """文档解析：文件 -> 带结构信息的文本段。proto/docling/serve 三档实现。

    @runtime_checkable：让 isinstance(obj, Parser) 可用。
    注意 Python 的 Protocol 默认不能在运行时做 isinstance 检查（会抛 TypeError），
    加了这个装饰器才可以。局限：它只检查方法/属性名是否存在，不校验签名和类型。
    """
    name: str

    def parse(self, path: str) -> list[ParsedSection]: ...


@runtime_checkable
class Embedder(Protocol):
    """文本 -> 向量。换模型只需换实现，但要触发数据迁移。"""
    model_id: str
    dimension: int

    def embed(self, texts: list[str], *, is_query: bool = False) -> list[list[float]]: ...


@runtime_checkable
class VectorStore(Protocol):
    """向量存取。namespace 用于隔离不同 embedding 版本的索引。"""
    name: str

    def create_namespace(self, namespace: str, dimension: int) -> None: ...
    def upsert(self, namespace: str, records: list[VectorRecord]) -> None: ...
    def search(
        self,
        namespace: str,
        query_vector: list[float],
        top_k: int,
        filters: Optional[dict] = None,
    ) -> list[ScoredChunk]: ...
    def count(self, namespace: str) -> int: ...
    def all(self, namespace: str) -> list[ScoredChunk]:
        """取 namespace 内全部记录（不含向量的文本 + metadata），供 BM25 建索引。

        为什么进协议：混合检索的 BM25 路要建倒排索引，必须能拿到全库文档；
        若让 HybridRetriever 摸具体实现的私有属性，换存储档就失效（和
        delete_by_metadata 同样的坑）。这里不返回向量，避免大对象拷贝——
        BM25 只用 text 和 metadata（tenant_id 隔离）。
        """
        ...
    def delete_by_metadata(self, namespace: str, filters: dict) -> int:
        """删除 namespace 内所有 metadata 匹配 filters 的记录，返回删除条数。

        为什么必须进协议：按 doc_id/tenant_id 精确删除是文档管理的基本操作，
        若只靠具体实现的私有属性（如内存库的 _namespaces），换到 Chroma/Milvus
        就失效——删除文档后向量残留，检索还能命中已删内容，是数据一致性 bug。
        filters 语义与 search 一致：所有键值精确匹配（AND）。
        """
        ...
    def delete_namespace(self, namespace: str) -> None: ...
    def list_namespaces(self) -> list[str]: ...


@runtime_checkable
class Reranker(Protocol):
    """精排：(query, 候选) -> 排序后的候选。可关闭/换模型。"""
    model_id: str

    def rerank(self, query: str, candidates: list[ScoredChunk], top_n: int) -> list[ScoredChunk]: ...


@runtime_checkable
class LLM(Protocol):
    """生成：prompt -> 答案。最易替换的一层。"""
    model_id: str

    def generate(self, prompt: str, *, max_tokens: int = 1024) -> str: ...


# ==================== Agent 层契约 ====================
# 为什么单独一组契约？Agent 与 RAG 的本质区别是"谁决定下一步"：
# RAG 是写死的流水线（检索→重排→生成），Agent 是模型每轮自己选动作。
# 要支持这种"涌现流程"，必须有统一的「工具描述 / 调用请求 / 执行结果」格式，
# 否则模型输出和代码执行之间无法对接。这就是下面三个数据类的职责。


@dataclass
class ToolSpec:
    """工具说明书：告诉 LLM「有什么工具、什么时候用、参数怎么填」。

    这是 Function Calling 的核心——模型不认识你的 Python 函数，
    它只读这段自然语言描述 + JSON Schema。描述写得好不好，直接决定
    模型会不会在正确的时机选对工具。生产里这一步叫 prompt engineering。
    """
    name: str
    description: str
    parameters: dict  # JSON Schema：{"type":"object","properties":{...},"required":[...]}


@dataclass
class ToolCall:
    """模型发出的调用请求：工具名 + 参数。注意——它只是「请求」，还没执行。"""
    id: str
    name: str
    arguments: dict


@dataclass
class ToolResult:
    """工具执行结果，回灌给模型作为 Observation。error 非空表示执行失败。"""
    call_id: str
    name: str
    content: str
    error: str = ""


@runtime_checkable
class Tool(Protocol):
    """可被调用的工具。任何对象只要有 spec + invoke 就满足，不用继承本类。

    invoke 必须幂等且无副作用地返回字符串：LLM 看到的是纯文本 Observation，
    复杂对象要自己序列化成它读得懂的 JSON/文字。
    """
    spec: ToolSpec

    def invoke(self, arguments: dict, *, tenant_id: str = "default") -> str: ...


@dataclass
class AgentStep:
    """一步轨迹：记录 Thought/Action/Observation，用于调试、审计和前端展示。

    to B 场景里 Agent 的「可解释性」是硬需求——用户会问「你为什么这么答」，
    没有轨迹就只能答"模型说的"，出了问题无法追责。
    """
    kind: str          # thought / action / observation / final
    content: str
    tool_name: str = ""
    arguments: dict = field(default_factory=dict)
    elapsed_ms: float = 0.0


@dataclass
class AgentOutcome:
    """Agent 一次运行的完整产物：答案 + 轨迹 + 工具结果 + 是否触及护栏。"""
    answer: str
    steps: list[AgentStep] = field(default_factory=list)
    tool_results: list[ToolResult] = field(default_factory=list)
    iterations: int = 0
    hit_limit: bool = False     # 触发最大轮次护栏
    elapsed_ms: float = 0.0


@runtime_checkable
class SessionStore(Protocol):
    """多轮会话记忆。key 必须是 (tenant_id, session_id) 复合键——
    否则 A 租户用 session_id=abc 能看到 B 租户的同名会话，这是越权漏洞。"""
    def get(self, tenant_id: str, session_id: str) -> list[dict]: ...
    def append(self, tenant_id: str, session_id: str, role: str, content: str) -> None: ...
    def clear(self, tenant_id: str, session_id: str) -> None: ...
