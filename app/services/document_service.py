"""文档管理服务：把"上传文件 -> 切分 -> 向量化 -> 入库 -> 可列举/删除"封装成业务服务。

为什么单独一层而不是写在 API handler 里：
    API 层只做 HTTP 关注点（鉴权、状态码、请求校验），业务逻辑放这里可独立测试、
    可被 CLI/脚本复用。这也是简历里"分层架构"的具体落地，不是空话。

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
from typing import Optional

from app.config import settings
from app.factory import active_namespace
from app.ingestion.loader_pymupdf import PyMuPDFParser
from app.ingestion.splitter import RecursiveSplitter, section_to_chunks
from app.interfaces import VectorRecord
from app.tenancy.registry import TenantRegistry

SUPPORTED_SUFFIXES = {".pdf", ".docx", ".md", ".txt"}
MAX_FILE_BYTES = 20 * 1024 * 1024  # 20MB：教学项目的合理上限，生产应走对象存储+分片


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
                 *, upload_dir: Optional[Path] = None):
        self.retriever = retriever
        self.registry = registry
        self.store = store
        self.upload_dir = upload_dir or (settings.DATA_DIR / "uploads")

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

    def upload(self, tenant_id: str, filename: str, content: bytes) -> DocumentInfo:
        """接收字节 -> 落盘 -> 解析切分 -> 向量化 -> 入库 -> 记元数据。

        幂等：同一租户上传内容完全相同的文件，直接返回已有记录，不重复占配额。
        判重用的是内容 SHA256 而非文件名——改名重传本质还是同一份知识。
        """
        filename = _safe_filename(filename)
        source_type = self._require_allowed(tenant_id, filename, len(content))
        content_hash = hashlib.sha256(content).hexdigest()
        duplicate = self.store.find_by_hash(tenant_id, content_hash)
        if duplicate:
            return duplicate

        # 落盘：doc_id 做文件名，避免同名文件互相覆盖；原文件名存在元数据里
        doc_id = str(uuid.uuid4())
        tenant_dir = self.upload_dir / tenant_id
        tenant_dir.mkdir(parents=True, exist_ok=True)
        path = tenant_dir / f"{doc_id}{Path(filename).suffix}"
        path.write_bytes(content)

        info = DocumentInfo(
            doc_id=doc_id, tenant_id=tenant_id, filename=filename,
            source_type=source_type, size_bytes=len(content),
            content_hash=content_hash,
        )
        try:
            sections = PyMuPDFParser().parse(str(path))
            splitter = RecursiveSplitter()
            chunks = []
            for sec in sections:
                chunks.extend(section_to_chunks(sec, splitter))
            if not chunks:
                raise ValueError("文件解析后没有可索引的文本内容")

            embedder = self.retriever.embedder
            namespace = active_namespace()
            store = self.retriever.store
            store.create_namespace(namespace, embedder.dimension)
            vectors = embedder.embed([c.text for c in chunks])
            store.upsert(namespace, [
                VectorRecord(
                    id=f"{tenant_id}:{doc_id}:{c.chunk_id}",
                    vector=v,
                    text=c.text,
                    metadata={
                        "embedding_model": embedder.model_id,
                        "tenant_id": tenant_id,
                        "doc_id": doc_id,
                        "filename": filename,
                        "page": c.meta.page if c.meta.page is not None else -1,
                        "title_path": c.meta.title_path,
                    },
                )
                for c, v in zip(chunks, vectors)
            ])
            info.chunk_count = len(chunks)
            info.namespace = namespace
        except Exception as exc:  # noqa: BLE001 - 上传失败要留失败状态供前端展示
            info.status = "failed"
            info.error = str(exc)[:300]
        self.store.add(info)
        return info

    def list_documents(self, tenant_id: str) -> list[DocumentInfo]:
        return self.store.list(tenant_id)

    def delete(self, tenant_id: str, doc_id: str) -> bool:
        """删除元数据 + 向量。向量库协议没有"按 metadata 删除"，只能整索引重建，
        这里用了一个务实做法：从 store 内部按 id 前缀剔除（内存/Chroma 都支持，
        Milvus 生产应改 delete(expr)）。删完元数据才算成功。
        """
        info = self.store.get(tenant_id, doc_id)
        if not info:
            return False
        store = self.retriever.store
        removed = 0
        if hasattr(store, "_namespaces"):
            # 内存实现：直接按 id 前缀删，O(n) 但教学规模够用
            for bucket in store._namespaces.values():
                for rid in [k for k in bucket if k.startswith(f"{tenant_id}:{doc_id}:")]:
                    del bucket[rid]
                    removed += 1
        elif hasattr(store, "delete_by_metadata"):
            removed = store.delete_by_metadata(
                info.namespace, {"tenant_id": tenant_id, "doc_id": doc_id})
        self.store.delete(tenant_id, doc_id)
        path = self.upload_dir / tenant_id / f"{doc_id}{Path(info.filename).suffix}"
        path.unlink(missing_ok=True)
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
