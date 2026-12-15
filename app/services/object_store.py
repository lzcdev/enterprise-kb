"""原文对象存储：协议 + 本地文件 / MinIO(S3) 两实现 + 工厂。

为什么把原文存储和向量库分开？
- 向量库存"可检索的向量 + 切分文本"，原文（原始 PDF/DOCX）属于冷数据，
  放对象存储（MinIO/S3）更便宜、可版本化、可断点续传；两者生命周期不同。
- 现在默认 local 实现就是原来的 data/uploads 落盘，行为与历史一致；
  企业档切 minio 后，上传的原文进对象存储，重启/多副本都不丢。

协议进 interfaces 风格的结构化子类型：只要有 put/get/delete 就满足，
第三方（阿里云 OSS / 腾讯 COS）接入只要新写一个实现，业务代码零改动。

MinIO 实现延迟导入 minio 包：prototype/CI 档零依赖，选了这个后端才需要装。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Protocol, runtime_checkable

from app.config import settings

# key 前缀清洗：tenant_id 与文件名都来自请求，拼 key 前要挡住路径穿越。
_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._/\-]")


def safe_object_key(tenant_id: str, doc_id: str, filename: str) -> str:
    """把 (租户, 文档, 文件名) 规范成对象 key：tenant/doc_id/清洗后文件名。

    doc_id 用 UUID，本身安全；文件名可能带路径分隔符/控制字符，统一替换掉。
    """
    name = _SAFE_KEY_RE.sub("_", filename)[:200] or "unnamed"
    return f"{tenant_id}/{doc_id}/{name}"


@runtime_checkable
class ObjectStore(Protocol):
    """原文存取契约。put/get/delete 都按 key 精确操作。"""
    name: str

    def put(self, key: str, content: bytes) -> None: ...
    def get(self, key: str) -> bytes: ...
    def delete(self, key: str) -> None: ...
    def exists(self, key: str) -> bool: ...


class LocalObjectStore:
    """本地文件实现：把 key 映射到 base_dir/key，行为等同原 data/uploads。"""

    name = "local"

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir)

    def _path(self, key: str) -> Path:
        target = (self.base_dir / key).resolve()
        # 防目录穿越：解析后的绝对路径必须仍在 base_dir 内。
        if self.base_dir.resolve() not in target.parents:
            raise ValueError(f"非法对象 key: {key!r}")
        return target

    def put(self, key: str, content: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()


class MinIOObjectStore:
    """MinIO/S3 实现：按 key 存桶，原文跨副本共享、重启不丢。

    延迟导入 minio：prototype/CI 档不需要装这个包。
    """

    name = "minio"

    def __init__(self, endpoint: str, access_key: str, secret_key: str,
                 bucket: str, secure: bool = False):
        try:
            from minio import Minio
        except ImportError as exc:
            raise RuntimeError(
                "OBJECT_STORE_BACKEND=minio 需要 minio 包：pip install minio"
            ) from exc
        self.bucket = bucket
        self._client = Minio(endpoint, access_key=access_key,
                             secret_key=secret_key, secure=secure)
        # 桶不存在就建：首次部署省一步手工操作；已存在时异常忽略（幂等）。
        if not self._client.bucket_exists(bucket):
            self._client.make_bucket(bucket)

    def put(self, key: str, content: bytes) -> None:
        import io
        self._client.put_object(self.bucket, key, io.BytesIO(content), len(content))

    def get(self, key: str) -> bytes:
        resp = self._client.get_object(self.bucket, key)
        try:
            return resp.read()
        finally:
            resp.close()
            resp.release_conn()

    def delete(self, key: str) -> None:
        self._client.remove_object(self.bucket, key)

    def exists(self, key: str) -> bool:
        try:
            self._client.stat_object(self.bucket, key)
            return True
        except Exception:  # noqa: BLE001 - minio 的 NoSuchKey 子类较多，存在性判断统一吞掉
            return False


_store: ObjectStore | None = None


def build_object_store(base_dir: Path | None = None) -> ObjectStore:
    """按配置造对象存储单例。base_dir 仅 local 档用，传 None 用默认 data/uploads。"""
    global _store
    if _store is not None:
        return _store
    backend = settings.OBJECT_STORE_BACKEND
    if backend == "local":
        _store = LocalObjectStore(base_dir or (settings.DATA_DIR / "uploads"))
    elif backend == "minio":
        _store = MinIOObjectStore(
            endpoint=settings.MINIO_ENDPOINT,
            access_key=settings.MINIO_ACCESS_KEY,
            secret_key=settings.MINIO_SECRET_KEY,
            bucket=settings.MINIO_BUCKET,
            secure=settings.MINIO_SECURE,
        )
    else:
        raise ValueError(f"未知 OBJECT_STORE_BACKEND: {backend}")
    return _store


def reset_object_store() -> None:
    """测试隔离：清空单例，让下一调用按新配置重建。"""
    global _store
    _store = None
