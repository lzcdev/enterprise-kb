"""Milvus 向量库（企业档）：面向海量向量 + 分布式 + 租户物理分区。

和 Chroma 满足同一 VectorStore 协议，工厂按 VECTORSTORE_BACKEND 切换。
企业档相比本地档的收益：
- 分布式、水平扩展，支持亿级向量
- COSINE + AUTOINDEX 索引，按数据量/精度权衡
- partition_key_field="tenant_id" 做租户级物理分区，隔离更彻底（比后过滤快）

设计要点：
1. 延迟导入 pymilvus：prototype/CI 档零依赖，选了 milvus 才需要装，和 Chroma 同款模式。
2. client 可注入：测试传 FakeClient 即可验证参数构造与元数据还原，不需要真起 Milvus。
3. 字段用「固定列 + 动态字段」：id/vector/text/tenant_id 是固定列（tenant_id 必须是
   显式列才能当 partition key），metadata 其余字段靠 enable_dynamic_field 自动存入，
   新增 metadata 字段不用改 schema——schema-less 灵活性 + 关系型隔离可靠性兼得。
4. 过滤表达式转义 + 字段名白名单：tenant_id/doc_id 来自用户输入，直接拼进 Milvus
   表达式会被注入（如 "x' or tenant_id != '"），必须转义并限制字段名字符。

元数据还原：query/search 返回的 entity 是 dict，去掉系统列（id/vector/text）后
剩下的就是 metadata。这样 upsert 时展平存入、读取时收拢回来，与内存/Chroma
档的 ScoredChunk.metadata 语义完全一致。
"""
import re
from typing import Optional

from app.interfaces import VectorStore, VectorRecord, ScoredChunk

# 固定列：这些字段在 schema 里显式声明，其余 metadata 走动态字段。
_SYSTEM_FIELDS = {"id", "vector", "text"}
# 字段名白名单：Milvus 表达式里的 key 只允许字母/数字/下划线，挡住表达式注入。
_FIELD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# all() 分批 query 的页大小：单次拉全库会打爆内存，分批是生产基本盘。
_QUERY_PAGE_SIZE = 1000
# delete_by_metadata 一次查询的命中上限：超过要分批处理，避免漏删（生产告警点）。
_DELETE_BATCH_LIMIT = 16384


def _escape_expr_value(value) -> str:
    """转义表达式里的字符串字面量：反斜杠本身也要转义，否则 \\' 会提前闭合引号。"""
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def _build_filter(filters: Optional[dict]) -> str:
    """metadata 精确匹配 dict → Milvus 表达式（AND），空 dict 返回空串。

    key 非法直接报错（而不是静默拼进去）——字段名若允许任意字符，
    就是表达式注入入口。
    """
    if not filters:
        return ""
    parts = []
    for key, value in filters.items():
        if not _FIELD_NAME_RE.match(str(key)):
            raise ValueError(f"非法过滤字段名: {key!r}（只允许字母/数字/下划线）")
        parts.append(f"{key} == '{_escape_expr_value(value)}'")
    return " and ".join(parts)


def _make_schema_and_index(client, dimension: int):
    """构造 collection schema 与向量索引参数。

    抽成函数是为了可测：注入的 FakeClient 提供同名方法即可，测试无需安装 pymilvus。
    DataType 从 pymilvus 取——真接入时才需要，FakeClient 场景由 monkeypatch 提供。
    """
    from pymilvus import DataType

    schema = client.create_schema(auto_id=False, enable_dynamic_field=True)
    schema.add_field(field_name="id", datatype=DataType.VARCHAR,
                     is_primary=True, max_length=512)
    schema.add_field(field_name="vector", datatype=DataType.FLOAT_VECTOR,
                     dim=dimension)
    schema.add_field(field_name="text", datatype=DataType.VARCHAR,
                     max_length=65535)
    # partition_key 必须是显式列。Milvus 按它把租户分到不同物理分区，
    # 带 tenant_id 过滤的检索只扫对应分区——隔离与性能双收益。
    schema.add_field(field_name="tenant_id", datatype=DataType.VARCHAR,
                     max_length=256, is_partition_key=True)

    index_params = client.prepare_index_params()
    index_params.add_index(field_name="vector", index_type="AUTOINDEX",
                           metric_type="COSINE")
    return schema, index_params


class MilvusStore:
    name = "milvus"

    def __init__(self, uri: str = "http://localhost:19530", token: str = "",
                 *, client=None):
        self.uri = uri
        self.token = token
        self._client = client  # 可注入：测试传 FakeClient，不走 pymilvus 导入

    def _load(self):
        if self._client is None:
            try:
                from pymilvus import MilvusClient
            except ImportError as exc:
                raise RuntimeError(
                    "Milvus 需要 pymilvus：pip install pymilvus。"
                    "本地验证可改 VECTORSTORE_BACKEND=memory/chroma。"
                ) from exc
            self._client = MilvusClient(uri=self.uri, token=self.token)
        return self._client

    @staticmethod
    def _entity_to_chunk(entity: dict, score: float = 0.0) -> ScoredChunk:
        """Milvus entity → ScoredChunk：系统列归位，其余收拢成 metadata。"""
        metadata = {k: v for k, v in entity.items() if k not in _SYSTEM_FIELDS}
        return ScoredChunk(
            id=str(entity["id"]),
            text=entity.get("text", ""),
            score=score,
            metadata=metadata,
        )

    def create_namespace(self, namespace: str, dimension: int) -> None:
        client = self._load()
        # 已存在就跳过：蓝绿迁移会重复建同名 collection，幂等是基本盘。
        if namespace in client.list_collections():
            return
        schema, index_params = _make_schema_and_index(client, dimension)
        client.create_collection(collection_name=namespace, schema=schema,
                                 index_params=index_params)

    def upsert(self, namespace: str, records: list[VectorRecord]) -> None:
        if not records:
            return
        # metadata 展开进行：tenant_id 是 partition key，缺失会导致记录落到默认分区，
        # 检索按 tenant_id 过滤就漏掉——所以显式要求它存在。
        rows = []
        for r in records:
            if "tenant_id" not in r.metadata:
                raise ValueError("Milvus upsert 要求 metadata 带 tenant_id（partition key）")
            rows.append({"id": r.id, "vector": r.vector, "text": r.text, **r.metadata})
        client = self._load()
        client.upsert(collection_name=namespace, data=rows)

    def search(
        self,
        namespace: str,
        query_vector: list[float],
        top_k: int,
        filters: Optional[dict] = None,
    ) -> list[ScoredChunk]:
        client = self._load()
        kwargs = dict(
            collection_name=namespace,
            data=[query_vector],
            limit=top_k,
            output_fields=["id", "text"],  # 动态字段默认全回，无需逐个列出
        )
        expr = _build_filter(filters)
        if expr:
            kwargs["filter"] = expr
        raw = client.search(**kwargs)
        # MilvusClient.search 返回 [[{id, distance, entity}, ...]]（一层 query 组）
        hits = raw[0] if raw else []
        results = []
        for hit in hits:
            entity = dict(hit.get("entity") or {})
            entity.setdefault("id", hit.get("id", ""))
            # COSINE metric 的 distance 就是相似度，越接近 1 越相关。
            results.append(self._entity_to_chunk(entity, score=float(hit.get("distance", 0.0))))
        return results

    def count(self, namespace: str) -> int:
        client = self._load()
        stats = client.get_collection_stats(collection_name=namespace)
        return int(stats.get("row_count", 0))

    def all(self, namespace: str) -> list[ScoredChunk]:
        """分批拉全库（不含向量），供 BM25 建索引。offset+limit 翻页直到不足一页。"""
        client = self._load()
        out: list[ScoredChunk] = []
        offset = 0
        while True:
            batch = client.query(
                collection_name=namespace,
                filter="",
                output_fields=["id", "text"],
                limit=_QUERY_PAGE_SIZE,
                offset=offset,
            )
            if not batch:
                break
            out.extend(self._entity_to_chunk(dict(e)) for e in batch)
            if len(batch) < _QUERY_PAGE_SIZE:
                break
            offset += _QUERY_PAGE_SIZE
        return out

    def delete_by_metadata(self, namespace: str, filters: dict) -> int:
        """先按表达式查出命中主键，再按 id 删除，返回删除条数。

        空 filters 一律拒绝：Milvus 的 delete(filter="") 语义可能清空整个 collection，
        这类"删库级"操作必须显式（与 ChromaStore 同一条纪律）。
        """
        if not filters:
            raise ValueError("delete_by_metadata 拒绝空 filters（会清空整个 namespace）")
        expr = _build_filter(filters)
        client = self._load()
        rows = client.query(collection_name=namespace, filter=expr,
                            output_fields=["id"], limit=_DELETE_BATCH_LIMIT)
        ids = [str(r["id"]) for r in rows]
        if ids:
            client.delete(collection_name=namespace, ids=ids)
        if len(ids) >= _DELETE_BATCH_LIMIT:
            # 命中达到上限说明可能还有更多，生产应告警并分批重跑；这里至少不静默漏删。
            raise RuntimeError(
                f"delete_by_metadata 命中达到上限 {_DELETE_BATCH_LIMIT}，可能未删全，请分批重试"
            )
        return len(ids)

    def delete_namespace(self, namespace: str) -> None:
        self._load().drop_collection(collection_name=namespace)

    def list_namespaces(self) -> list[str]:
        return list(self._load().list_collections())
