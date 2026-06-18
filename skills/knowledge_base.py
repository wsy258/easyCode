"""
Skill: knowledge_base（本地知识库检索）
————————————————————————————————————————
作用：在作者的本地私有向量库中检索资料（基于 chroma_db + 嵌入向量）。
适用：查询作者本人信息、内部文档、本地文件内容等非公开知识。

调用示例：
  <<<TOOL:search_knowledge_base({"query": "作者简历"})>>>
"""
import os, sys, json, logging
from typing import List, Dict, Any

# 允许引用主脚本的工具函数（search_kb / rerank_chunks / chunks_to_tool_result）
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

SKILL_NAME = "search_knowledge_base"
SKILL_DESC = "在作者的本地私有知识库中检索资料，适用于查询作者本人信息、内部文档、本地文件内容等非公开知识。"
SKILL_KEYWORDS = [
    "知识库", "检索", "搜索", "查找", "查询", "资料", "文档", "内部",
    "作者", "简历", "个人信息", "本地", "私有", "kb", "knowledge",
    "search", "retrieve", "lookup", "find",
]
SKILL_USAGE = (
    '参数 {"query": "检索关键词"}。例如要查作者简历，调用: '
    '<<<TOOL:search_knowledge_base({"query": "作者简历"})>>>'
)
TOOL_DEF = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": "用于检索的核心关键词，例如：作者简历、丁不三、字节跳动工作经历",
        }
    },
    "required": ["query"],
}

_logger = logging.getLogger("skill.kb")


def execute(args: Dict[str, Any], *, query: str = "", logger=None) -> str:
    log = logger or _logger
    q = str(args.get("query", "")).strip()
    if not q:
        return "(知识库工具调用缺少 query 参数，请使用中文关键词再试)"
    # 动态 import，避免循环依赖
    try:
        import agent_react as _main  # type: ignore
    except Exception as e:
        return f"(无法加载主模块: {e})"

    try:
        raw = _main.search_kb(q, k=5)
    except Exception as e:
        return f"(知识库检索异常: {e})"

    if not raw:
        return "(本地知识库中未找到相关资料；请尝试换个关键词，或使用其他工具)"

    # 使用 LLM 轻量重排（如果主脚本支持）
    try:
        ranked = _main.rerank_chunks(q, raw, metrics=None, top_n=3) if hasattr(_main, "rerank_chunks") else raw
    except Exception:
        ranked = raw[:3]

    result = _main.chunks_to_tool_result(ranked) if hasattr(_main, "chunks_to_tool_result") else "\n\n".join(
        [f"[{i+1}] {c.content}" for i, c in enumerate(ranked)]
    )
    return result or "(检索到的资料为空)"
