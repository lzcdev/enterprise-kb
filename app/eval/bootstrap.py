"""给评测用的 RAGService 灌入索引数据。

为什么单独写而不是复用 api/main.py 的 bootstrap_demo_index：
    那个函数给的是 API 模块的全局 _service。memory 档的 store 是**进程内实例**，
    评测脚本里 new 出来的 RAGService 持有的是另一个空 store —— 直接复用会导致
    "评测查不到任何候选、四项指标全 0"的假象（真实踩坑）。
    所以评测必须给自己持有的那个 service 灌数据，不能借别人的。
"""
from pathlib import Path

from app.factory import active_namespace
from app.ingestion.loader_pymupdf import PyMuPDFParser
from app.ingestion.splitter import RecursiveSplitter, section_to_chunks
from app.interfaces import VectorRecord

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"
SUPPORTED_SUFFIXES = (".md", ".txt", ".docx", ".pdf")


def bootstrap_index_for_service(service, data_dir: str | Path = DEFAULT_DATA_DIR,
                                *, chunk_size: int = 150, overlap: int = 20) -> int:
    """把 data/ 下全部文档切分、向量化后灌进 service 自己的 store，返回 chunk 数。

    为什么必须扫全目录：golden 集的题目来自多份文档（产品规格/员工手册/客服FAQ/
    退款政策……）。旧版只灌 data/测试产品手册.md，50 题里 40+ 题检索不到证据，
    mock judge 恒 Yes 掩盖了这个问题，换真 judge 立刻暴露出 0.33 的假低分。
    评测索引必须覆盖标注集的全部来源，否则测的是"没喂数据"而非"模型能力"。
    传入单文件路径仍向后兼容。
    """
    embedder = service.retriever.embedder
    store = service.retriever.store
    namespace = active_namespace()

    data_dir = Path(data_dir)
    paths = ([data_dir] if data_dir.is_file() else
             sorted(p for p in data_dir.glob("*")
                    if p.suffix.lower() in SUPPORTED_SUFFIXES))
    parser = PyMuPDFParser()
    splitter = RecursiveSplitter(chunk_size=chunk_size, overlap=overlap)
    chunks = []
    for path in paths:
        for sec in parser.parse(str(path)):
            chunks.extend(section_to_chunks(sec, splitter))
    if not chunks:
        return 0

    vectors = embedder.embed([c.text for c in chunks])
    store.create_namespace(namespace, embedder.dimension)
    store.upsert(namespace, [
        VectorRecord(
            id=c.chunk_id, vector=v, text=c.text,
            metadata={
                "embedding_model": embedder.model_id, "tenant_id": "default",
                "doc_id": c.meta.doc_id, "filename": c.meta.filename,
                "page": c.meta.page, "title_path": c.meta.title_path,
            },
        )
        for c, v in zip(chunks, vectors)
    ])
    return len(chunks)
