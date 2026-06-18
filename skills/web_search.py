"""
Skill: web_search（联网搜索）
————————————————————————————————————————
作用：通过免费的公开搜索源获取最新网页内容，用于回答实时性强、本地不掌握的知识。
实现：使用 httpx 抓取公开搜索页面（DuckDuckGo Lite + Wikipedia 摘要）。

注意：本 skill 不依赖任何第三方付费 API。如果网络不通，会返回"无法联网"。

调用示例：
  <<<TOOL:web_search({"query": "最新的 Python 版本"})>>>
  <<<TOOL:web_search({"query": "字节跳动最新产品动态", "num": 5})>>>
"""
import json
import urllib.parse
import logging
from typing import Dict, Any, List

try:
    import httpx  # type: ignore
except Exception:
    httpx = None

SKILL_NAME = "web_search"
SKILL_DESC = "联网搜索，查询实时信息或公共知识（新闻、热点、资料、百科等）。"
SKILL_KEYWORDS = [
    "联网", "搜索", "网上", "网络", "互联网", "新闻", "热点", "最新",
    "实时", "web", "search", "google", "百度", "查询", "百科",
]
SKILL_USAGE = (
    '参数 {"query": "搜索关键词", "num": 5}（num 可选，默认 5）。例如: '
    '<<<TOOL:web_search({"query": "2025 人工智能大模型最新进展"})>>>'
)
TOOL_DEF = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": "搜索关键词（中英文均可）",
        },
        "num": {
            "type": "integer",
            "description": "返回结果数量（默认 5）",
            "default": 5,
        },
    },
    "required": ["query"],
}

_logger = logging.getLogger("skill.web_search")
_TIMEOUT = 8.0
_USER_AGENT = "Mozilla/5.0 (compatible; ReActAgent/1.0)"


def _ddg_search(query: str, num: int) -> List[Dict[str, str]]:
    """DuckDuckGo HTML 抓取（零依赖）。"""
    if httpx is None:
        raise RuntimeError("缺少 httpx 依赖，无法联网")
    url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(query)
    resp = httpx.get(url, headers={"User-Agent": _USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"}, timeout=_TIMEOUT)
    resp.raise_for_status()
    html = resp.text
    import re
    results: List[Dict[str, str]] = []
    title_pattern = re.compile(r'<a[^>]+class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
    snippet_pattern = re.compile(r'<a[^>]+class="result__snippet"[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
    titles = title_pattern.findall(html)
    snippets = snippet_pattern.findall(html)
    for i, (href, title_html) in enumerate(titles[:num]):
        title = re.sub(r"<[^>]+>", "", title_html).strip()
        snippet = ""
        if i < len(snippets):
            snippet = re.sub(r"<[^>]+>", "", snippets[i]).strip()
        m = re.search(r"uddg=([^&]+)", href)
        link = urllib.parse.unquote_plus(m.group(1)) if m else href
        results.append({"title": title, "link": link, "snippet": snippet})
    return results


def _wikipedia_summary(query: str) -> str:
    """尝试获取 Wikipedia 摘要作为补充。"""
    if httpx is None:
        return ""
    try:
        url = "https://zh.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(query)
        resp = httpx.get(url, headers={"User-Agent": _USER_AGENT}, timeout=_TIMEOUT)
        if resp.status_code == 200:
            data = resp.json()
            extract = data.get("extract", "")
            return extract[:500] if extract else ""
    except Exception:
        pass
    return ""


def execute(args: Dict[str, Any], *, query: str = "", logger=None) -> str:
    log = logger or _logger
    q = str(args.get("query", "")).strip() or (str(query) if query else "")
    if not q:
        return "(web_search 工具调用缺少 query 参数)"
    num = int(args.get("num", 5) or 5)
    num = max(1, min(num, 10))

    log.info("联网搜索: %s", q)

    # 1) DuckDuckGo
    results: List[Dict[str, str]] = []
    try:
        results = _ddg_search(q, num)
    except Exception as e:
        log.warning("DuckDuckGo 搜索失败: %s", e)

    # 2) Wikipedia 补充
    wiki = ""
    if not results:
        wiki = _wikipedia_summary(q)

    if not results and not wiki:
        return "(联网搜索失败：当前环境无法访问公开搜索源；请稍后再试，或改用其他工具)"

    lines = [f"搜索关键词: {q}"]
    if results:
        lines.append(f"共 {len(results)} 条结果（来自公开搜索引擎）：")
        lines.append("")
        for i, r in enumerate(results, 1):
            lines.append(f"[{i}] 标题: {r.get('title', '')}")
            lines.append(f"    链接: {r.get('link', '')}")
            if r.get("snippet"):
                lines.append(f"    摘要: {r['snippet']}")
            lines.append("")
    if wiki:
        lines.append("Wikipedia 相关摘要（仅供参考）:")
        lines.append(wiki)

    return "\n".join(lines)
