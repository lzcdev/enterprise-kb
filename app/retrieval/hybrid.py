"""混合检索：BM25 关键词检索 + 向量检索，用 RRF 融合。

为什么生产 RAG 必须做混合检索？
    向量检索是"有损压缩"——把一段文本压成一个向量，词与词的精确对应关系丢了。
    用户搜"型号 XJ-200 的保修期"或"订单号 20241123"这类**精确串**时，
    向量检索常常召回一堆"语义相近但没这个编号"的文档。
    BM25 是关键词检索的经典算法，恰好擅长精确匹配。两者互补，生产标配。

BM25 原理（能自己推导）：
    score(D,Q) = Σ IDF(qi) · (f(qi,D)·(k1+1)) / (f(qi,D) + k1·(1-b+b·|D|/avgdl))
    - f(qi,D)：词 qi 在文档 D 里的词频，越高越相关，但收益递减（k1 控制饱和）
    - IDF(qi) = ln(1 + (N - df + 0.5)/(df + 0.5))：稀有词权重高，常见词权重低
    - 长度归一化：文档越长越容易命中词，用 b 和 |D|/avgdl 惩罚长文档
    直觉：一个词越稀有、在文档里出现越集中、文档越短，越能说明这篇文档相关。

中文分词问题：
    标准 BM25 要先把文本切成词。默认用**字符 bigram**（相邻两字）当"词"——
    "退款政策"→["退款","款政","政策"]，零依赖且精确串（型号/订单号）整体保留。
    配置 BM25_TOKENIZER=jieba 可切中文词（需装 jieba），延迟导入 + 失败回退
    char，未装包也不会让检索崩。精确串无论哪种模式都整体保留——这是 BM25
    救回向量检索的关键，不能被分词拆散。

RRF 融合（Reciprocal Rank Fusion）：
    两路检索的分数**量纲不同**（BM25 可正可负无上界，cosine 在 -1~1），
    绝对不能相加或直接比较。RRF 只看**排名**：
        score(d) = Σ 1 / (k + rank_i(d))，k 常取 60
    某文档在两路都排前面，得分就高；只在一路靠前的得分低。稳健且无需调权重。
"""
import math
import re
from collections import Counter
from typing import Optional

from app.config import settings
from app.interfaces import ScoredChunk

# jieba 是否可用：模块加载时探测一次，延迟导入避免 prototype 档强依赖。
# None 表示还没探测，True/False 缓存结果；未装时用 None→False 回退 char。
_JIEBA_AVAILABLE: bool | None = None


def _jieba_available() -> bool:
    global _JIEBA_AVAILABLE
    if _JIEBA_AVAILABLE is None:
        import importlib.util
        _JIEBA_AVAILABLE = importlib.util.find_spec("jieba") is not None
    return _JIEBA_AVAILABLE


def _tokenize_char(text_lower: str) -> list[str]:
    """字符 bigram：连续英文/数字整体保留，中文按相邻两字切。历史默认行为。"""
    tokens: list[str] = []
    for seg in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", text_lower):
        if re.match(r"^[a-z0-9]+$", seg):
            tokens.append(seg)
    han = re.findall(r"[\u4e00-\u9fff]+", text_lower)
    for run in han:
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


def _tokenize_jieba(text_lower: str) -> list[str]:
    """jieba 分词：连续英文/数字仍整体保留，中文串交给 jieba 切词。"""
    import jieba  # 延迟导入：只在配置选中且确认可用时才走这里
    tokens: list[str] = []
    # 先按"中文串 / 英数串"分段，英数整体保留（精确串不拆）
    for seg in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", text_lower):
        if re.match(r"^[a-z0-9]+$", seg):
            tokens.append(seg)
        else:
            tokens.extend(w for w in jieba.lcut(seg) if w.strip())
    return tokens


def tokenize(text: str) -> list[str]:
    """中文友好的 tokenize：精确串整体保留 + 中文分词（默认 char bigram）。

    "XJ-200退款" → ["xj", "200", "退", "退款", "款"] 之类。
    精确串（型号、订单号）无论哪种模式都整体 token，BM25 靠它救回向量检索。
    """
    text_lower = text.lower()
    mode = getattr(settings, "BM25_TOKENIZER", "char")
    if mode == "jieba" and _jieba_available():
        try:
            return _tokenize_jieba(text_lower)
        except Exception:  # noqa: BLE001 - 分词故障回退 char，检索不能崩
            return _tokenize_char(text_lower)
    return _tokenize_char(text_lower)


class BM25Index:
    """纯 Python BM25 索引。build 一次，多次 query。

    生产直接用 Elasticsearch / Meilisearch，它们内置 BM25 且支持分布式。
    此处纯 Python 实现用于原型档零依赖验证混合检索的控制流。
    """

    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self.docs: list[ScoredChunk] = []
        self.doc_tf: list[Counter] = []
        self.doc_len: list[int] = []
        self.avgdl = 0.0
        self.df: Counter = Counter()
        self._built = False

    def build(self, docs: list[ScoredChunk]) -> None:
        """建索引：统计每篇词频、文档长度、每个词的文档频率 df。"""
        self.docs = docs
        self.doc_tf = []
        self.doc_len = []
        self.df = Counter()
        for doc in docs:
            tf = Counter(tokenize(doc.text))
            self.doc_tf.append(tf)
            self.doc_len.append(sum(tf.values()))
            for term in tf:
                self.df[term] += 1
        self.avgdl = sum(self.doc_len) / len(docs) if docs else 0.0
        self._built = True

    def _idf(self, term: str) -> float:
        """IDF：稀有词权重高。+0.5 平滑避免除零。"""
        n = len(self.docs)
        df = self.df.get(term, 0)
        return math.log(1 + (n - df + 0.5) / (df + 0.5))

    def search(self, query: str, top_k: int = 10) -> list[ScoredChunk]:
        """按 BM25 分数降序返回 Top-K。"""
        if not self._built or not self.docs:
            return []
        q_terms = tokenize(query)
        scores = []
        for i, doc in enumerate(self.docs):
            tf = self.doc_tf[i]
            dl = self.doc_len[i]
            score = 0.0
            for term in set(q_terms):          # 同一词在 query 里重复不重复计分
                f = tf.get(term, 0)
                if f == 0:
                    continue
                denom = f + self.k1 * (1 - self.b + self.b * dl / self.avgdl) if self.avgdl else f + self.k1
                score += self._idf(term) * (f * (self.k1 + 1)) / denom
            scores.append((score, doc))
        scores.sort(key=lambda x: x[0], reverse=True)
        top = [(s, d) for s, d in scores if s > 0][:top_k]
        # 用 BM25 分数覆盖 ScoredChunk.score（RRF 只看排名，分数仅展示用）
        return [ScoredChunk(id=d.id, text=d.text, score=s, metadata=d.metadata)
                for s, d in top]


def rrf_fuse(rankings: list[list[ScoredChunk]], *, k: int = 60,
             top_n: Optional[int] = None) -> list[ScoredChunk]:
    """RRF 融合多路排名。

    rankings: 多路检索结果，每路已按各自相关性降序。
    返回按 RRF 分数降序的融合列表，metadata 里带 rrf_score 和各路 rank 便于排障。
    """
    fused: dict[str, ScoredChunk] = {}   # id -> 合并后的 chunk
    scores: dict[str, float] = {}
    ranks: dict[str, list[int]] = {}
    for ranking in rankings:
        for rank, chunk in enumerate(ranking, 1):
            scores[chunk.id] = scores.get(chunk.id, 0.0) + 1.0 / (k + rank)
            ranks.setdefault(chunk.id, []).append(rank)
            if chunk.id not in fused:
                fused[chunk.id] = chunk
    ordered = sorted(fused, key=lambda cid: scores[cid], reverse=True)
    if top_n is not None:
        ordered = ordered[:top_n]
    result = []
    for cid in ordered:
        c = fused[cid]
        md = {**c.metadata, "rrf_score": round(scores[cid], 6), "rrf_ranks": ranks[cid]}
        result.append(ScoredChunk(id=c.id, text=c.text, score=scores[cid], metadata=md))
    return result


class HybridRetriever:
    """把向量检索和 BM25 组合起来，对外仍是 retrieve() 一个入口。

    设计要点：BM25 索引按 namespace 懒建并缓存，文档数变化时自动重建。
    生产里 BM25 索引由 ES 维护，这里内存版在进程内建，验证同一套控制流。

    为什么按 namespace 分索引：蓝绿灰度期同一租户的查询可能落到不同索引，
    两套索引的文档集合不同，共用一份 BM25 会串味。缓存键必须是 namespace。

    为什么用 count 做失效信号：文档上传/删除都会改 namespace 的文档数，
    比每次请求全量重建便宜得多。局限是"同数量替换内容"不会触发重建——
    本地规模可接受，生产由 ES 维护索引则无此问题。
    """

    def __init__(self, retriever, *, bm25_k1: float = 1.5, bm25_b: float = 0.75,
                 rrf_k: int = 60, vector_k: int = 20, bm25_k: int = 20,
                 auto_build: bool = True):
        self.retriever = retriever
        self.rrf_k = rrf_k
        self.vector_k = vector_k
        self.bm25_k = bm25_k
        self.auto_build = auto_build
        self.bm25 = BM25Index(k1=bm25_k1, b=bm25_b)  # 手动 build_bm25 用（demo/测试）
        self._bm25_k1 = bm25_k1
        self._bm25_b = bm25_b
        # namespace -> (建索引时的文档数, BM25Index)
        self._indexes: dict[str, tuple[int, BM25Index]] = {}

    # 透明转发底层 retriever 的属性：DocumentService 等调用方按 Retriever 契约
    # 读 .embedder / .store / .namespace；生产档默认 RETRIEVAL_MODE=hybrid，
    # 少了这些转发会让建库/删向量直接 AttributeError。
    @property
    def embedder(self):
        return self.retriever.embedder

    @property
    def store(self):
        return self.retriever.store

    @property
    def namespace(self) -> str:
        return self.retriever.namespace

    def build_bm25(self, documents: list[ScoredChunk]) -> None:
        """手动建 BM25 索引（离线脚本/demo 用）。retrieve 优先用自动索引。"""
        self.bm25.build(documents)

    def _bm25_for(self, namespace: str) -> Optional[BM25Index]:
        """取该 namespace 的 BM25 索引；文档数变了就重建。

        没有 store（注入的 mock retriever）或未启用自动建索引时，回退到
        build_bm25() 手动建的索引——保持旧调用方完全兼容。
        """
        store = getattr(self.retriever, "store", None)
        if not self.auto_build or store is None or not hasattr(store, "all"):
            return self.bm25 if self.bm25._built else None
        try:
            count = store.count(namespace)
            cached = self._indexes.get(namespace)
            if cached is not None and cached[0] == count:
                return cached[1]
            idx = BM25Index(k1=self._bm25_k1, b=self._bm25_b)
            idx.build(store.all(namespace))
            self._indexes[namespace] = (count, idx)
            return idx
        except Exception:  # noqa: BLE001 - BM25 不可用时纯向量路仍要能回答
            return self.bm25 if self.bm25._built else None

    def retrieve(self, query: str, *, top_k: int = 10,
                 tenant_id: Optional[str] = None,
                 score_threshold: Optional[float] = None,
                 namespace: Optional[str] = None,
                 vector_k: Optional[int] = None,
                 bm25_k: Optional[int] = None) -> list[ScoredChunk]:
        """两路召回 → RRF 融合 → 取 top_k。

        namespace 透传给向量底库（灰度分流必需），同时决定 BM25 用哪套索引。
        阈值只在向量路做（cosine 有明确阈值）；BM25 路分数无量纲，靠 RRF
        排名自然抑制弱相关结果。
        """
        vk = self.vector_k if vector_k is None else vector_k
        bk = self.bm25_k if bm25_k is None else bm25_k

        # 显式传入 namespace 才透传：注入的轻量 mock（签名无该参数）不受影响
        kwargs = dict(top_k=vk, tenant_id=tenant_id, score_threshold=score_threshold)
        if namespace is not None:
            kwargs["namespace"] = namespace
        vec = self.retriever.retrieve(query, **kwargs)

        idx = self._bm25_for(namespace or getattr(self.retriever, "namespace", ""))
        bm25 = idx.search(query, top_k=bk) if idx is not None else []
        # BM25 路按 tenant 过滤：索引是全 namespace 的，不能跨租户泄漏
        if tenant_id:
            bm25 = [c for c in bm25 if c.metadata.get("tenant_id") == tenant_id]
        return rrf_fuse([vec, bm25], k=self.rrf_k, top_n=top_k)
