"""
通用文档入库脚本
=========================================================

支持的文件类型: .md / .txt / .pdf / .docx / .html

目录结构:
  docs/           ← 把你的资料放这里
  chroma_db/      ← 向量库目录（脚本会自动管理）

运行:
  python ingest.py

依赖（首次安装:
  pip install langchain-community langchain-chroma langchain-text-splitters
  pip install pypdf python-docx  # （可选，用于 PDF / DOCX
  # 若缺包会自动提示，脚本会提醒你安装对应包。
"""
import os
import sys
import logging
from typing import List, Optional
from datetime import datetime

from langchain_core.documents import Document

# 日志
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(name)s | %(message)s")
logger = logging.getLogger("ingest")

# ==================== 配置 ====================
HERE = os.path.dirname(os.path.abspath(__file__))
CHROMA_PATH = os.path.join(HERE, "chroma_db")
DOC_PATH = os.path.join(HERE, "docs")

SUPPORTED_EXTS = {".md", ".txt", ".pdf", ".docx", ".html", ".htm"}

# 切分参数（中文文档常用参数）
CHUNK_SIZE = 500
CHUNK_OVERLAP = 100

EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"


# =============== 文件加载器 ===============
def _load_plaintext(fpath: str) -> List[Document]:
    """md/txt 用 TextLoader"""
    from langchain_community.document_loaders import TextLoader
    loader = TextLoader(fpath, encoding="utf-8")
    return loader.load()


def _load_pdf(fpath: str) -> List[Document]:
    """PDF -> 按页抽取文本，每页一个文档块。"""
    try:
        from langchain_community.document_loaders import PyPDFLoader
    except Exception:
        raise RuntimeError(
            "缺少 PyPDF 依赖: pip install pypdf"
        )
    loader = PyPDFLoader(fpath)
    return loader.load()


def _load_docx(fpath: str) -> List[Document]:
    """docx -> 段落级切分，每个段落合并。"""
    try:
        from langchain_community.document_loaders import Docx2txtLoader
    except Exception:
        raise RuntimeError(
            "缺少 docx 依赖: pip install python-docx"
        )
    loader = Docx2txtLoader(fpath)
    return loader.load()


def _load_html(fpath: str) -> List[Document]:
    """HTML -> 纯文本化。"""
    from langchain_community.document_loaders import BSHTMLLoader
    loader = BSHTMLLoader(fpath, open_encoding="utf-8")
    try:
        return loader.load()
    except Exception:
        # 某些编码兜底为纯文本
        return _load_plaintext(fpath)


def load_file(fpath: str) -> List[Document]:
    """根据扩展名路由到对应加载器，异常捕获以保证单个文件失败不影响整体。"""
    ext = os.path.splitext(fpath)[1].lower()
    handlers = {
        ".md": _load_plaintext,
        ".txt": _load_plaintext,
        ".pdf": _load_pdf,
        ".docx": _load_docx,
        ".html": _load_html,
        ".htm": _load_html,
    }
    fn = handlers.get(ext)
    if fn is None:
        logger.warning("跳过不支持的文件类型: %s", fpath)
        return []
    try:
        docs = fn(fpath)
    except Exception as e:
        logger.warning("加载失败 %s: %s", fpath, e)
        return []
    # 清洗 & 元数据: source = os.path.abspath(fpath)
    fsize = os.path.getsize(fpath) / 1024
    for d in docs:
        meta = dict(d.metadata or {})
        meta["source"] = fpath
        meta["file_name"] = os.path.basename(fpath)
        meta["file_ext"] = ext
        meta["file_size_kb"] = round(fsize, 1)
        meta["ingested_at"] = datetime.utcnow().isoformat(timespec="seconds") + "Z"
        d.metadata = meta
    logger.info("📄 %s  (%d 页/段, %.1f KB", os.path.basename(fpath),
                len(docs),
                fsize)
    return docs


def collect_documents(root: str) -> List[Document]:
    """递归扫描 docs/ 下所有支持的文件并加载。"""
    docs_all: List[Document] = []
    if not os.path.isdir(root):
        logger.error("目录不存在: %s", root)
        sys.exit(1)
    file_count = 0
    for dirpath, _dirs, files in os.walk(root):
        for fname in sorted(files):
            if fname.startswith("."):
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext not in SUPPORTED_EXTS:
                continue
            fpath = os.path.join(dirpath, fname)
            docs = load_file(fpath)
            if docs:
                docs_all.extend(docs)
            file_count += 1
    logger.info("扫描完成: 共 %d 个文件, 原始页/段总数: %d", file_count, len(docs_all))
    return docs_all


def main() -> None:
    logger.info("扫描目录: %s", DOC_PATH)
    docs = collect_documents(DOC_PATH)
    if not docs:
        logger.error("没有可用文档，终止。请把 .md / .txt / .pdf / .docx 放到 docs/ 后重试。")
        sys.exit(1)

    # 切分
    from langchain_text_splitters import RecursiveCharacterTextSplitter
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=CHUNK_SIZE,
        chunk_overlap=CHUNK_OVERLAP,
        separators=["\n\n", "\n", "。", "！", "？", ".", " ", ""],
    )
    splits = splitter.split_documents(docs)
    logger.info("切分后共 %d 个分片", len(splits))

    # embedding + chroma
    try:
        from langchain_huggingface import HuggingFaceEmbeddings
        from langchain_chroma import Chroma
    except Exception as e:
        logger.error("缺少 langchain 依赖: %s", e)
        logger.error("请先安装: pip install langchain-community langchain-chroma langchain-huggingface")
        sys.exit(1)

    logger.info("加载 embedding 模型: %s", EMBEDDING_MODEL)
    embedding = HuggingFaceEmbeddings(model_name=EMBEDDING_MODEL)

    if os.path.isdir(CHROMA_PATH):
        logger.info("发现已有向量库: %s", CHROMA_PATH)
        db = Chroma(persist_directory=CHROMA_PATH, embedding_function=embedding)
        # 本次处理的文件清单

        source_list = sorted({d.metadata["source"] for d in splits if d.metadata and d.metadata.get("source")})
        logger.info("本次涉及 %d 个文件，先清除其旧分片...", len(source_list))
        for src in source_list:
            try:
                db.delete(where={"source": src})
            except Exception as e:
                    logger.warning("删除旧分片失败（可能是新文件，忽略）: %s -> %s", src, e)
        if splits:
            db.add_documents(splits)
        logger.info("✅ 处理完成，新增/更新分片: %d", len(splits))
    else:
        logger.info("首次建库: %s", CHROMA_PATH)
        if splits and len(splits) > 0:
            Chroma.from_documents(splits, embedding, persist_directory=CHROMA_PATH)
            logger.info("✅ 首次建库完成，入库分片: %d", len(splits))


if __name__ == "__main__":
    main()
