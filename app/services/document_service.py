"""文档管理服务：把"上传文件 -> 切分 -> 向量化 -> 入库 -> 可列举/删除"封装成业务服务。

为什么单独一层而不是写在 API handler 里：
    API 层只做 HTTP 关注点（鉴权、状态码、请求校验），业务逻辑放这里可独立测试、
    可被 CLI/脚本复用，是分层架构的具体落地。

多租户隔离怎么保证：
    1. 文件元数据按 (tenant_id, doc_id) 索引，列表/删除都带 tenant_id 过滤；
    2. 向量记录的 metadata 里写 tenant_id，检索时 Retriever 也按它过滤（已有机制）；
    3. 所有写操作先过 registry.check_ingest_allowed()（类型权限 + 配额）。
    三层缺一不可 —— 只靠前端传 id 不过滤就是越权漏洞。

持久化说明：
    文档元数据默认存内存（与 prototype 档一致，进程重启会丢）。
    提供 JSON 文件后端作为 local-prod 的轻量持久化；企业档应换 PG（协议已预留，
    见 app/tenancy/store_pg.py 的同款思路）。向量本身仍由配置的 VectorStore 负责。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional, Protocol, runtime_checkable

from app.config import settings
from app.factory import active_namespace, get_parser
from app.retrieval.cache import invalidate_retrieval_cache
from app.ingestion.splitter import RecursiveSplitter, section_to_chunks
from app.interfaces import VectorRecord
from app.tenancy.registry import TenantRegistry
from app.services.object_store import (
    ObjectStore, LocalObjectStore, build_object_store, safe_object_key,
)

SUPPORTED_SUFFIXES = {".pdf", ".docx", ".md", ".txt"}
MAX_FILE_BYTES = 20 * 1024 * 1024  # 20MB：原型项目的合理上限，生产应走对象存储+分片


@dataclass
class DocumentInfo:
    """一条文档元数据：前端列表与溯源都用它。"""
    doc_id: str
    tenant_id: str
    filename: str
    source_type: str
    size_bytes: int
    chunk_count: int = 0
    status: str = "ready"          # ready / failed
    error: str = ""
    created_at: float = field(default_factory=time.time)
    content_hash: str = ""
    namespace: str = ""


def _safe_filename(name: str) -> str:
    """清洗文件名：去掉路径分隔符与控制字符，防目录穿越。"""
    name = re.sub(r"[/\\\x00-\x1f]", "_", name).strip()
    return name[:200] or "unnamed"


@runtime_checkable
class DocumentStoreProtocol(Protocol):
    """文档元数据存取契约。local 档用 JSON/内存，企业档用 PostgreSQL。

    为什么进协议：和 VectorStore/ObjectStore 同理——DocumentService 只认这五个
    方法，换存储实现不改业务代码。created_at 是 float（Unix 秒），排序用它。
    """
    def add(self, info: DocumentInfo) -> None: ...
    def get(self, tenant_id: str, doc_id: str) -> Optional[DocumentInfo]: ...
    def list(self, tenant_id: str) -> list[DocumentInfo]: ...
    def delete(self, tenant_id: str, doc_id: str) -> Optional[DocumentInfo]: ...
    def find_by_hash(self, tenant_id: str, content_hash: str) -> Optional[DocumentInfo]: ...


class DocumentStore:
    """元数据存取协议的最小实现：内存 + 可选 JSON 落盘。

    用 threading.Lock 而非 asyncio.Lock：API 层是同步 def（FastAPI 丢线程池执行），
    多线程会并发写字典，不加锁在上传高峰会出现丢记录。这是真实的并发坑。
    """

    def __init__(self, persist_path: Optional[Path] = None):
        self._docs: dict[str, dict[str, DocumentInfo]] = {}  # tenant -> doc_id -> info
        self._lock = threading.RLock()
        self._persist_path = persist_path
        if persist_path and persist_path.exists():
            self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self._persist_path.read_text(encoding="utf-8"))
            for item in raw:
                info = DocumentInfo(**item)
                self._docs.setdefault(info.tenant_id, {})[info.doc_id] = info
        except (OSError, ValueError, TypeError) as exc:
            # 损坏的元数据文件不该让服务起不来：记录后以空库启动，不让坏数据传染。
            print(f"[DocumentStore] 忽略损坏的元数据文件: {exc}")

    def _flush(self) -> None:
        if not self._persist_path:
            return
        self._persist_path.parent.mkdir(parents=True, exist_ok=True)
        all_docs = [asdict(d) for tenant in self._docs.values() for d in tenant.values()]
        tmp = self._persist_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(all_docs, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._persist_path)  # 原子替换，避免写一半被读到

    def add(self, info: DocumentInfo) -> None:
        with self._lock:
            self._docs.setdefault(info.tenant_id, {})[info.doc_id] = info
            self._flush()

    def get(self, tenant_id: str, doc_id: str) -> Optional[DocumentInfo]:
        with self._lock:
            return self._docs.get(tenant_id, {}).get(doc_id)

    def list(self, tenant_id: str) -> list[DocumentInfo]:
        with self._lock:
            return sorted(self._docs.get(tenant_id, {}).values(),
                          key=lambda d: d.created_at, reverse=True)

    def delete(self, tenant_id: str, doc_id: str) -> Optional[DocumentInfo]:
        with self._lock:
            info = self._docs.get(tenant_id, {}).pop(doc_id, None)
            if info:
                self._flush()
            return info

    def find_by_hash(self, tenant_id: str, content_hash: str) -> Optional[DocumentInfo]:
        with self._lock:
            return next((d for d in self._docs.get(tenant_id, {}).values()
                         if d.content_hash == content_hash), None)


class DocumentService:
    """上传/列举/删除/重建索引的业务编排。依赖可注入，便于测试。"""

    def __init__(self, retriever, registry: TenantRegistry, store: DocumentStore,
                 *, upload_dir: Optional[Path] = None,
                 object_store: Optional[ObjectStore] = None):
        self.retriever = retriever
        self.registry = registry
        self.store = store
        self.upload_dir = upload_dir or (settings.DATA_DIR / "uploads")
        # 原文存储：local 档与历史一致直接映射到 upload_dir（显式注入优先）；
        # 其它档（minio）必须走 build_object_store 工厂，否则配了后端仍写本地盘。
        if object_store is not None:
            self.objects = object_store
        elif settings.OBJECT_STORE_BACKEND == "local":
            self.objects = LocalObjectStore(self.upload_dir)
        else:
            self.objects = build_object_store(self.upload_dir)

    def _require_allowed(self, tenant_id: str, filename: str, size: int) -> str:
        """前置校验：租户身份 -> 后缀白名单 -> 大小 -> 类型权限 -> 配额。"""
        suffix = Path(filename).suffix.lower()
        if suffix not in SUPPORTED_SUFFIXES:
            raise ValueError(f"不支持的文件类型 {suffix}，仅允许 {sorted(SUPPORTED_SUFFIXES)}")
        if size > MAX_FILE_BYTES:
            raise ValueError(f"文件超过 {MAX_FILE_BYTES // 1024 // 1024}MB 上限")
        source_type = "md" if suffix == ".md" else suffix.lstrip(".")
        # 配额里的"文档数"按元数据条目算；幂等重传同一 hash 不增加计数
        existing = len(self.store.list(tenant_id))
        self.registry.check_ingest_allowed(tenant_id, source_type, existing)
        return source_type

    @staticmethod
    def _chunk_id(doc_id: str, index: int, content_hash: str) -> str:
        """幂等 chunk_id：hash(doc_id + 序号 + 内容 hash)。

        原来用随机 UUID，重试/重传会生成全新 id，向量库里留下重复向量（检索命中
        同一段内容两三次）。改成确定性 hash 后同一份文档重跑建库 id 不变，upsert
        天然覆盖——这是异步任务失败重试正确性的根基。
        """
        raw = f"{doc_id}:{index}:{content_hash}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _embed_batched(self, embedder, texts: list[str]) -> list[list[float]]:
        """分批 embed：一次性全量 embed 大文档会打爆内存，batch 是吞吐与稳定的平衡。"""
        batch_size = max(1, settings.EMBED_BATCH_SIZE)
        out: list[list[float]] = []
        for i in range(0, len(texts), batch_size):
            out.extend(embedder.embed(texts[i:i + batch_size]))
        return out

    def _build_index(self, info: DocumentInfo, object_key: str, content_hash: str,
                     *, on_stage=None) -> None:
        """建库核心：解析 → 切分 → 批量 embed → 入库。同步/异步两条路共用。

        on_stage(stage, pct) 回调驱动异步任务状态机（chunking/embedding 两段）；
        同步上传不传，行为与历史一致。
        """
        import tempfile
        # 解析器要本地路径（PyMuPDF/Docling 都读文件），从对象存储取回字节
        # 写到临时文件。local 档多一次读盘但行为一致；minio 档这是必经步骤。
        with tempfile.NamedTemporaryFile(
            suffix=Path(info.filename).suffix, delete=True
        ) as tmp:
            tmp.write(self.objects.get(object_key))
            tmp.flush()
            sections = get_parser().parse(tmp.name)
        if on_stage:
            on_stage("chunking", 40)

        splitter = RecursiveSplitter()
        chunks = []
        with_parent = bool(getattr(settings, "SMALL_TO_BIG_ENABLED", False))
        for sec in sections:
            chunks.extend(section_to_chunks(sec, splitter, with_parent=with_parent))
        if not chunks:
            raise ValueError("文件解析后没有可索引的文本内容")

        if on_stage:
            on_stage("embedding", 70)
        embedder = self.retriever.embedder
        namespace = active_namespace()
        store = self.retriever.store
        store.create_namespace(namespace, embedder.dimension)
        vectors = self._embed_batched(embedder, [c.text for c in chunks])
        store.upsert(namespace, [
            VectorRecord(
                id=f"{info.tenant_id}:{info.doc_id}:{self._chunk_id(info.doc_id, idx, content_hash)}",
                vector=v,
                text=c.text,
                metadata={
                    "embedding_model": embedder.model_id,
                    "tenant_id": info.tenant_id,
                    "doc_id": info.doc_id,
                    "filename": info.filename,
                    "page": c.meta.page if c.meta.page is not None else -1,
                    "title_path": c.meta.title_path,
                    # small-to-big：命中子块后用父段原文喂 prompt。默认空串不占空间。
                    "parent_text": getattr(c.meta, "parent_text", "") or "",
                },
            )
            for idx, (c, v) in enumerate(zip(chunks, vectors))
        ])
        info.chunk_count = len(chunks)
        info.namespace = namespace

    def upload(self, tenant_id: str, filename: str, content: bytes) -> DocumentInfo:
        """接收字节 -> 落盘 -> 解析切分 -> 向量化 -> 入库 -> 记元数据（同步）。

        幂等：同一租户上传内容完全相同的文件，直接返回已有记录，不重复占配额。
        判重用的是内容 SHA256 而非文件名——改名重传本质还是同一份知识。
        异步场景走 ingest_async()，共用 _build_index 核心，只是不传进度回调。
        """
        filename = _safe_filename(filename)
        source_type = self._require_allowed(tenant_id, filename, len(content))
        content_hash = hashlib.sha256(content).hexdigest()
        duplicate = self.store.find_by_hash(tenant_id, content_hash)
        if duplicate:
            return duplicate

        # 原文落对象存储：key = tenant/doc_id/文件名，doc_id 做目录避免同名覆盖。
        doc_id = str(uuid.uuid4())
        object_key = safe_object_key(tenant_id, doc_id, filename)
        self.objects.put(object_key, content)

        info = DocumentInfo(
            doc_id=doc_id, tenant_id=tenant_id, filename=filename,
            source_type=source_type, size_bytes=len(content),
            content_hash=content_hash,
        )
        try:
            self._build_index(info, object_key, content_hash)
        except Exception as exc:  # noqa: BLE001 - 上传失败要留失败状态供前端展示
            info.status = "failed"
            info.error = str(exc)[:300]
        self.store.add(info)
        if info.status == "ready":
            invalidate_retrieval_cache(tenant_id)
        return info

    def ingest_async_build(self, tenant_id: str, filename: str, content: bytes,
                           *, on_stage=None) -> dict:
        """给异步任务管道调用的建库入口：返回 doc_id/chunk_count，支持进度回调。

        与 upload 的区别：不做内容判重（任务提交时已判）、不吞异常（失败要让任务
        状态机落 failed），这样异步路径的错误可观测。
        """
        filename = _safe_filename(filename)
        source_type = self._require_allowed(tenant_id, filename, len(content))
        content_hash = hashlib.sha256(content).hexdigest()
        doc_id = str(uuid.uuid4())
        object_key = safe_object_key(tenant_id, doc_id, filename)
        self.objects.put(object_key, content)
        info = DocumentInfo(
            doc_id=doc_id, tenant_id=tenant_id, filename=filename,
            source_type=source_type, size_bytes=len(content),
            content_hash=content_hash,
        )
        try:
            self._build_index(info, object_key, content_hash, on_stage=on_stage)
        except Exception:
            # 异步失败的任务只记 failed，不产生文档元数据；必须把刚上传的原文
            # 和可能已部分写入的向量清掉，否则对象库里会留下无人引用的孤儿对象，
            # 重试一次就多一份（真实联调中 embedding 失败后复现）。
            try:
                self.objects.delete(object_key)
            except Exception:
                pass
            try:
                self.retriever.store.delete_by_metadata(
                    active_namespace(),
                    {"tenant_id": tenant_id, "doc_id": doc_id},
                )
            except Exception:
                pass
            raise
        self.store.add(info)
        invalidate_retrieval_cache(tenant_id)
        return {"doc_id": doc_id, "chunk_count": info.chunk_count}

    def list_documents(self, tenant_id: str) -> list[DocumentInfo]:
        return self.store.list(tenant_id)

    def delete(self, tenant_id: str, doc_id: str) -> bool:
        """删除元数据 + 向量，两者用同一个 (tenant_id, doc_id) 精确匹配。

        向量删除走 VectorStore.delete_by_metadata 协议方法——不再摸具体实现的
        私有属性（旧写法只对内存库有效，Chroma/Milvus 档会留下孤儿向量，
        用户删了文档却仍被检索到）。namespace 取文档入库时记录的那个：
        灰度期蓝绿索引可能各有一份，只删当前 active 会漏掉另一份。
        """
        info = self.store.get(tenant_id, doc_id)
        if not info:
            return False
        store = self.retriever.store
        namespace = info.namespace or active_namespace()
        # 蓝绿两套索引都可能存过这份文档，逐个删干净（namespace 不存在时删除返回 0）
        for ns in {namespace, active_namespace()}:
            store.delete_by_metadata(ns, {"tenant_id": tenant_id, "doc_id": doc_id})
        self.store.delete(tenant_id, doc_id)
        # 元数据删除成功即推进知识代次：缓存里旧的召回结果不再被命中，
        # 否则 TTL 内仍会引用已删除文档的 doc_id / 切片（实测复现）。
        invalidate_retrieval_cache(tenant_id)
        # 原文同步删：key 用与上传时同一套规则重建（filename 已在元数据里）。
        # 兼容历史数据：老记录落的是 tenant/doc_id.ext 扁平路径，若对象存储里
        # 按新规则找不到，再尝试删老路径，避免升级后残留孤儿原文。
        self.objects.delete(safe_object_key(tenant_id, doc_id, info.filename))
        legacy = self.upload_dir / tenant_id / f"{doc_id}{Path(info.filename).suffix}"
        legacy.unlink(missing_ok=True)
        return True

    def stats(self, tenant_id: str) -> dict:
        """知识库概览：文档数、chunk 数、成功率、当前模型与命名空间。"""
        docs = self.store.list(tenant_id)
        embedder = self.retriever.embedder
        return {
            "document_count": len(docs),
            "chunk_count": sum(d.chunk_count for d in docs if d.status == "ready"),
            "failed_count": sum(1 for d in docs if d.status == "failed"),
            "embedding_model": embedder.model_id,
            "namespace": active_namespace(),
            "vectorstore": self.retriever.store.name,
        }


def build_document_store(persist_path: Optional[Path] = None) -> DocumentStoreProtocol:
    """按配置造文档元数据存储。默认 json 保持历史行为，pg 需装 psycopg2 + 起容器。

    persist_path 仅 json 档用（None 时用默认 data/uploads/documents.json）。
    pg 档首次连接会建表，失败时抛可操作错误而不是静默降级——元数据是业务数据，
    配了 pg 却连不上还假装成功，会导致上传的记录写不进去却返回成功。
    """
    backend = settings.DOCUMENT_STORE_BACKEND
    if backend == "json":
        path = persist_path or (settings.DATA_DIR / "uploads" / "documents.json")
        return DocumentStore(persist_path=path)
    if backend == "memory":
        return DocumentStore(persist_path=None)
    if backend == "pg":
        from app.services.document_store_pg import PGDocumentStore
        store = PGDocumentStore(settings.DOCUMENTS_PG_DSN)
        store.init_schema()
        return store
    raise ValueError(f"未知 DOCUMENT_STORE_BACKEND: {backend}")
