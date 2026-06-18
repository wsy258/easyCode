import os
import re
import json
import time
import uuid
import ast

def generate_session_id() -> str:
    """生成短 session_id（sess_ + 16 位 hex）。"""
    return "sess_" + uuid.uuid4().hex[:16]

import base64
import importlib
import inspect
import logging
from typing import List, Dict, Optional, Tuple, Any
from dataclasses import dataclass, asdict
from fastapi import FastAPI, Request, Form, Response, Cookie
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
import asyncio
from pydantic import BaseModel

import openai

# ==================== 日志 & 配置 ====================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s | %(message)s",
)
logger = logging.getLogger("agent")

ARK_API_KEY = os.environ.get("ARK_API_KEY", "").strip()
MODEL_EP_ID = os.environ.get("MODEL_EP_ID", "").strip()
BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
MEMORY_FILE = "memory_web.json"

# 火山方舟 function-call 专用端点
ARK_FUNCTION_CALL_URL = "https://ark.cn-beijing.volces.com/api/v3/responses"

# 推理/思考模式（ReAct agent 自身的模型级推理）
# 空字符串 = 关闭；low / medium / high = 开启并指定推理强度
ARK_REASONING = os.environ.get("ARK_REASONING", "").strip().lower()
# 输出 token 上限，reasoning 模式下建议调大（默认 16K）
ARK_MAX_OUTPUT_TOKENS = int(os.environ.get("ARK_MAX_OUTPUT_TOKENS", "16384"))

# 成本估算（人民币 / 1K tokens，按火山引擎 doubao 常见档位给一个粗略默认，方便感知量级）
COST_PER_1K_INPUT = float(os.environ.get("COST_INPUT", "0.002"))
COST_PER_1K_OUTPUT = float(os.environ.get("COST_OUTPUT", "0.008"))

# Token 上限与触发阈值
MAX_CONTEXT_TOKENS = int(os.environ.get("MAX_CONTEXT_TOKENS", "8000"))
SUMMARY_TRIGGER_TOKENS = int(os.environ.get("SUMMARY_TRIGGER_TOKENS", "3000"))  # 更早触发摘要，保持上下文整洁
MAX_HISTORY_TURNS = 10

# ==================== AGENTS.md 项目上下文 ====================
_AGENTS_MD_CACHE: Optional[str] = None
_AGENTS_MD_PATH: Optional[str] = None


def load_agents_md() -> Optional[str]:
    """搜索并加载 AGENTS.md（或 CLAUDE.md）作为项目上下文。

    搜索顺序：当前目录 → 父目录 → 祖父目录 → 曾祖父目录。
    结果会被缓存，避免每次请求重复读取。
    """
    global _AGENTS_MD_CACHE, _AGENTS_MD_PATH
    if _AGENTS_MD_CACHE is not None:
        return _AGENTS_MD_CACHE if _AGENTS_MD_CACHE else None

    cwd = os.getcwd()
    search_dirs = [cwd]
    parent = os.path.dirname(cwd)
    for _ in range(3):
        if parent and parent != search_dirs[-1]:
            search_dirs.append(parent)
            parent = os.path.dirname(parent)

    for search_dir in search_dirs:
        for fname in ("AGENTS.md", "CLAUDE.md"):
            path = os.path.join(search_dir, fname)
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        content = f.read()
                    # 限制大小，避免超长文件撑爆 context
                    if len(content) > 8000:
                        content = content[:8000] + "\n\n... (AGENTS.md 内容过长，已截断)"
                    _AGENTS_MD_CACHE = content
                    _AGENTS_MD_PATH = path
                    logger.info("已加载项目上下文: %s (%d 字符)", path, len(content))
                    return content
                except Exception as e:
                    logger.warning("读取 %s 失败: %s", path, e)

    _AGENTS_MD_CACHE = ""  # 标记为已搜索但未找到
    _AGENTS_MD_PATH = None
    return None

app = FastAPI()

# openai 客户端惰性加载（未配置 API key 时不创建，避免启动报错）
client = None
if ARK_API_KEY:
    try:
        client = openai.OpenAI(api_key=ARK_API_KEY, base_url=BASE_URL)
    except Exception:
        client = None

# 火山方舟专用 HTTP 会话（用于 /api/v3/responses）
import httpx
_http_client = httpx.AsyncClient(timeout=600)

# ==================== Token 估算工具 ====================
_ENCODER = None


def _get_encoder():
    """惰性加载 tiktoken；如果不可用则返回 None，走回退估算。"""
    global _ENCODER
    if _ENCODER is False:
        return None
    if _ENCODER is not None:
        return _ENCODER
    try:
        import tiktoken  # type: ignore
        _ENCODER = tiktoken.encoding_for_model("gpt-4o-mini")
        return _ENCODER
    except Exception:
        logger.warning("tiktoken 不可用，将使用字符数估算 token")
        _ENCODER = False
        return None


def count_tokens(text: str) -> int:
    """估算一段文本的 token 数。"""
    if not text:
        return 0
    enc = _get_encoder()
    if enc is not None:
        try:
            return len(enc.encode(text))
        except Exception:
            pass
    # 回退：中文约 1.8 字/token，英文约 4 字符/token
    chinese = len(re.findall(r"[\u4e00-\u9fff]", text))
    other = max(0, len(text) - chinese)
    return int(chinese / 1.8 + other / 4) + 2


def messages_tokens(messages: List[Dict]) -> int:
    """估算一组 messages 的 token 总量（含 role 标签）。"""
    total = 0
    for m in messages:
        total += count_tokens(m.get("content", "") or "")
        total += count_tokens(m.get("role", ""))
    return total + len(messages) * 2


# ==================== 成本 / 调用追踪 ====================
@dataclass
class LLMMetrics:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    calls: int = 0
    cost_yuan: float = 0.0

    def add(self, usage: Optional[Any], is_summary: bool = False):
        if usage is None:
            return
        try:
            p = getattr(usage, "prompt_tokens", 0) or 0
            c = getattr(usage, "completion_tokens", 0) or 0
            t = getattr(usage, "total_tokens", 0) or 0
            self.prompt_tokens += p
            self.completion_tokens += c
            self.total_tokens += t
            self.calls += 1
            self.cost_yuan += (p / 1000.0) * COST_PER_1K_INPUT + (c / 1000.0) * COST_PER_1K_OUTPUT
        except Exception:
            pass

    def dict(self) -> Dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "calls": self.calls,
            "cost_yuan": round(self.cost_yuan, 4),
        }


# ==================== Skill 系统 ====================
# Skill 插件规范（每个 skill 是 skills/ 目录下的一个 .py 文件）：
#   SKILL_NAME  = "工具名"                   # 与调用标签中的 name 一致，例如 search_knowledge_base
#   SKILL_DESC  = "工具的一句话描述"           # 用于系统 prompt 告诉模型
#   SKILL_USAGE = "详细使用说明（含示例）"      # 用于系统 prompt
#   TOOL_DEF    = {                            # 工具的 JSON Schema 描述（可选，便于未来支持原生 function-call）
#       "type": "object",
#       "properties": {"query": {"type": "string", "description": "..."}},
#       "required": ["query"],
#   }
#   def execute(args: Dict[str, Any], *, query: str = "", logger=None) -> str:
#       # 返回给模型的工具结果字符串
#       return "..."
#
# 启动时会自动扫描 skills/ 目录，加载所有 skill。

SKILLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills")


@dataclass
class SkillInfo:
    name: str
    desc: str
    usage: str
    tool_def: Dict[str, Any]
    module_path: str     # 改为懒加载：保存文件路径而非已加载的模块
    keywords: List[str]  # 新增：预加载的匹配关键词
    _module: Any = None  # 实际模块（懒加载）

    @property
    def module(self) -> Any:
        """首次访问时才实际 import 模块。"""
        if self._module is None:
            try:
                spec = importlib.util.spec_from_file_location(
                    f"skill_{self.name}", self.module_path
                )
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)  # type: ignore
                self._module = mod
                logger.debug("⚡ 懒加载 skill: %s", self.name)
            except Exception as e:
                logger.error("懒加载 skill 失败 [%s]: %s", self.name, e)
                # 创建一个占位模块，提供友好的错误 execute
                class _FailModule:
                    @staticmethod
                    def execute(args, **kwargs):
                        return f"(工具 {self.name} 加载失败: {e})"
                self._module = _FailModule()
        return self._module


_REGISTERED_SKILLS: Dict[str, SkillInfo] = {}


def _read_skill_meta(path: str) -> Optional[Dict[str, Any]]:
    """用 AST 解析 skill 文件，只读取顶层常量（轻量，不执行代码）。
    支持: SKILL_NAME (str), SKILL_DESC (str), SKILL_USAGE (str),
    SKILL_KEYWORDS (list[str] | str), TOOL_DEF (dict)
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            source = f.read()
        tree = ast.parse(source)
    except Exception as e:
        logger.warning("解析 skill 失败 [%s]: %s", os.path.basename(path), e)
        return None

    meta: Dict[str, Any] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            key = target.id
            if key not in ("SKILL_NAME", "SKILL_DESC", "SKILL_USAGE",
                            "SKILL_KEYWORDS", "TOOL_DEF"):
                continue
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                # 不是字面量常量，跳过
                continue
            meta[key] = value

    name = meta.get("SKILL_NAME")
    if not name or not isinstance(name, str):
        return None

    # 从 name/desc 中抽取关键词（辅助路由）
    kws_raw = meta.get("SKILL_KEYWORDS") or []
    if isinstance(kws_raw, str):
        kws_raw = [k.strip() for k in kws_raw.split(",") if k.strip()]
    elif not isinstance(kws_raw, list):
        kws_raw = []
    # 从名称/描述中自动提取关键词（小写、取非停用词）
    auto_kws = []
    for text in [name, meta.get("SKILL_DESC", ""), meta.get("SKILL_USAGE", "")]:
        if text and isinstance(text, str):
            auto_kws.append(text.lower())
    meta["_keywords"] = [str(k).lower() for k in kws_raw if k] + auto_kws
    meta["_path"] = path
    return meta


def load_skills() -> Dict[str, "SkillInfo"]:
    """扫描 skills/ 目录，轻量读取元数据；真正 import 延迟到首次调用时执行。"""
    global _REGISTERED_SKILLS
    if _REGISTERED_SKILLS:
        return _REGISTERED_SKILLS

    if not os.path.isdir(SKILLS_DIR):
        logger.warning("skills/ 目录不存在，仅使用内置知识库工具")
        _REGISTERED_SKILLS = {}
        return _REGISTERED_SKILLS

    registered: Dict[str, SkillInfo] = {}
    for fname in sorted(os.listdir(SKILLS_DIR)):
        if not fname.endswith(".py") or fname.startswith("_"):
            continue
        path = os.path.join(SKILLS_DIR, fname)
        meta = _read_skill_meta(path)
        if not meta:
            continue
        info = SkillInfo(
            name=str(meta["SKILL_NAME"]),
            desc=str(meta.get("SKILL_DESC", "")),
            usage=str(meta.get("SKILL_USAGE", "")),
            tool_def=dict(meta.get("TOOL_DEF", {}) or {}),
            module_path=meta["_path"],
            keywords=list(meta.get("_keywords", [])),
            _module=None,
        )
        registered[info.name] = info
        logger.info("📋 注册 skill (未加载): %s — %s", info.name, info.desc)

    _REGISTERED_SKILLS = registered
    logger.info("共注册 %d 个 skill (懒加载)", len(registered))
    return registered


def get_skill(name: str) -> Optional[SkillInfo]:
    return _REGISTERED_SKILLS.get(name)


# =============== 工具路由（智能筛选，减少 token 开销） ===============

_STOPWORDS = {
    "的", "是", "在", "我", "你", "他", "她", "它", "和", "与", "及",
    "吗", "呢", "啊", "吧", "了", "的话", "什么", "怎么", "如何", "为什么",
    "哪里", "哪个", "多少", "介绍", "关于", "对", "给", "有", "一个", "现在",
    "the", "a", "an", "is", "are", "was", "were", "be", "to", "of",
    "in", "on", "at", "for", "and", "or", "what", "how", "why",
}


def _extract_query_keywords(text: str) -> List[str]:
    """从用户问题中抽取关键词（中文字符串作为子串参与匹配，不做严格分词）。"""
    if not text:
        return []
    # 核心策略：不做中文分词，直接取关键短语做子串匹配
    # 返回 query.lower()，实际匹配时用 'x in query 的方式
    tokens = re.findall(r"[\u4e00-\u9fa5]{2,}|[A-Za-z][A-Za-z0-9_.-]+|\d+", text)
    return [t.lower() for t in tokens if t and t.lower() not in _STOPWORDS]


def route_tools(query: str, images: Optional[List[str]] = None,
                metrics: Optional[LLMMetrics] = None,
                top_n: int = 3) -> List["SkillInfo"]:
    """
    根据用户问题，智能筛选最可能相关的 1-top_n 个工具。
    
    策略（简化版：
      1) 关键词快速匹配（极快，不调用 LLM）
         * 图片输入 → 强制包含 vision 工具
      2) 关键词匹配失败 → 返回通用 fallback（search_knowledge_base / read_file）
    """
    skills = list(_REGISTERED_SKILLS.values())
    if not skills:
        return []
    
    # 强制工具（图片）
    forced = []
    if images:
        vision_skills = [s for s in skills if "vision" in s.name.lower() or "image" in s.name.lower()]
        forced.extend(vision_skills[:1])
    
    # 简单快速路由：子串匹配关键词（不依赖中文分词）
    q_lower = query.lower()
    scored = []
    for s in skills:
        score = 0
        matched = []
        # 声明的关键词（SKILL_KEYWORDS）——作者声明的强信号）
        for kw in s.keywords:
            if len(kw) < 2:
                continue
            if kw in q_lower:
                score += 5
                matched.append(kw)
        # 工具名出现在查询中（如 "帮我 read_file xxx"）
        if s.name.lower() in q_lower:
            score += 8
            matched.append(s.name)
        # description 中的关键词
        if s.desc:
            desc_lower = s.desc.lower()
            for token in _extract_query_keywords(query):
                if len(token) >= 2 and token in desc_lower:
                    score += 2
                    matched.append(token)
        scored.append((score, s, matched))

    # —— 规则 0: CodeGraph 语义分析优先（如果已配置 MCP Server）
    #    代码分析、架构分析、调用关系分析等任务优先用 codegraph_explore
    #    触发条件：出现代码文件扩展名 / 路径 / 代码关键词 + 分析/查看意图
    _code_exts = ('.py', '.ts', '.tsx', '.js', '.jsx', '.vue',
                  '.go', '.java', '.kt', '.rs', '.php', '.sh',
                  '.c', '.h', '.cpp', '.hpp', '.cs', '.rb', '.swift')
    _cg_analysis_words = (
        '分析', '架构', '结构', '调用关系', '调用', '实现', '原理', '怎么工作',
        '如何工作', '工作原理', '实现原理', '代码分析', '代码结构', '看看这个',
        '查看', '代码', '看看', '了解', '理解', '研究', '探索', '关系',
        '依赖', '引用', 'definition', 'symbol', 'caller', 'callee',
        'explore', 'analyze', 'analysis', 'architecture', 'codebase',
        'workflow', 'implement', 'how does it work', 'structure',
        '项目结构', '代码库', '代码组织', '做什么', '有什么', '有哪些',
        '里面', '里面有', '是什么', '功能',
    )
    _cg_has_code_indicator = any(ext in q_lower for ext in _code_exts) or \
                             any(w in query for w in ('代码', '文件', '函数',
                                                      '方法', '类', '模块')) or \
                             bool(re.search(r'(/[\w.\-]+){2,}', q_lower)) or \
                             bool(re.search(r'\b\w+\.(py|ts|tsx|js|jsx|go|java|rs)\b', q_lower))
    _cg_has_analysis = any(w in q_lower for w in _cg_analysis_words)

    _cg_boost_applies = _cg_has_code_indicator or _cg_has_analysis
    # 如果出现"修改/写入"等编辑意图，则不提升 CodeGraph（让 file_editor 规则优先）
    _cg_boost_blocked = any(w in query for w in ('修改', '编辑', '写入', '改代码',
                                                    '更新', '替换', '删除', '保存',
                                                    '添加', '新增'))

    if _cg_boost_applies and not _cg_boost_blocked:
        for i, (score, s, matched) in enumerate(scored):
            sname = s.name.lower()
            if 'codegraph_explore' in sname or 'codegraph.explore' in sname or \
               s.name == 'codegraph.codegraph_explore':
                scored[i] = (score + 40, s, matched + ['【CodeGraph-探索工具】'])
            elif 'codegraph' in sname and (s.name == 'codegraph.codegraph_node' or
                     'node' in sname or 'caller' in sname):
                scored[i] = (score + 20, s, matched + ['【CodeGraph-辅助工具】'])
            elif 'codegraph' in sname:
                scored[i] = (score + 15, s, matched + ['【CodeGraph-工具】'])
            # 传统代码工具（code_ast/code_search）在 CodeGraph 激活时
            # 仍然作为备选保留，但降低其相对权重，让语义分析工具优先
            elif sname == 'code_ast' or sname == 'code_search':
                scored[i] = (score - 5, s, matched)

    # —— 路径感知规则：检测查询中是否包含代码文件路径
    #    如果找到代码文件路径 + 分析意图，强制提升 code_ast/code_search
    code_file_exts = ('.py', '.ts', '.tsx', '.js', '.jsx', '.vue',
                      '.go', '.java', '.kt', '.rs', '.php', '.sh',
                      '.c', '.h', '.cpp', '.hpp', '.cs')
    analysis_words = ('看看', '查看', '分析', '接口', 'api', '函数', '方法',
                      '类', '结构', '定义', '调用', '引用', '导入', '路由',
                      '有哪些', '哪些', '在哪里', '在哪', '里有什么', '里面有',
                      '做什么', '什么作用', '什么功能', '用途', '功能',
                      '是做什么的', '干什么', '有什么', '里面的')
    has_code_path = any(ext in q_lower for ext in code_file_exts)
    has_analysis_word = any(w in q_lower for w in analysis_words)
    has_path_pattern = bool(
        re.search(r'[\\/].+?\.(py|ts|tsx|js|jsx|vue|go|java|kt|rs|php)',
                  q_lower) or re.search(r'\b\w+\.(py|ts|tsx|js|jsx)\b', q_lower)
    )

    if (has_code_path or has_path_pattern) and has_analysis_word:
        for i, (score, s, matched) in enumerate(scored):
            if s.name == 'code_ast':
                scored[i] = (score + 15, s, matched + ['【path-boost】'])
            elif s.name == 'code_search':
                scored[i] = (score + 15, s, matched + ['【path-boost】'])

    # —— 规则 1.5: 路径 + 搜索/查找/找出意图 → 优先 code_search（比 code_ast 更优先）
    #    这类查询: "在目录 /xxx 中查找" "在 /xxx 搜索" "项目里找出" 等
    find_words = ('查找', '搜索', '搜', '找', '找出', '查一下', '查什么', '看一下有',
                   '有什么', '有没有', '用的是什么', '是什么', '用什么', '哪里用',
                   '哪个版本', '版本是', '用的是', '在哪调用', '用的是',
                   'tts', '语音', '知识库', '语音输出', '接口', 'api', 'function')
    has_find_word = any(w in q_lower for w in find_words)
    looks_like_path = has_code_path or has_path_pattern or bool(
        re.search(r'/users/|/home/|/opt/|/var/|/tmp/|/apps/|/project/', q_lower)
    ) or bool(re.search(r'[a-z]:\\', q_lower))

    if looks_like_path and has_find_word:
        for i, (score, s, matched) in enumerate(scored):
            if s.name == 'code_search':
                scored[i] = (score + 25, s, matched + ['【path+find】'])
            elif s.name == 'code_ast':
                scored[i] = (score + 8, s, matched + ['【path+find】'])
            elif s.name == 'read_file':
                scored[i] = (score + 5, s, matched + ['【path+find】'])

    # —— 规则 2: 全项目/大范围搜索 → 优先 code_search（递归遍历目录
    #    关键词: 整个项目/代码仓库/所有文件/整个目录/搜索一下/搜一下/找出
    whole_project_words = ('整个项目', '整个代码', '代码仓库', '所有文件', '所有的文件',
                            '整个目录', '全部文件', '项目里', '整个代码库',
                            '整个代码', '整个工程', '整个repo', '整个仓库')
    search_words = ('搜索', '搜一下', '查找一下', '找出', '搜遍', '哪里有',
                     '有哪些文件', '有多少个文件', '多少个', '所有', '全局', '全项目')
    project_search = any(w in query for w in whole_project_words) or \
                     (any(w in query for w in search_words) and any(ext in q_lower for ext in code_file_exts))

    if project_search:
        for i, (score, s, matched) in enumerate(scored):
            if s.name == 'code_search':
                scored[i] = (score + 20, s, matched + ['【project-wide】'])
            elif s.name == 'code_ast':
                scored[i] = (score + 5, s, matched + ['【project-wide】'])

    # —— 规则 3: 目录路径（非具体文件）+ "有哪些文件" → 选 read_file 的 list 操作
    #    但如果还带"分析/看看接口"等分析意图，则 code_ast 也选入
    #    如果路径以 / 结尾或看起来是目录（没有文件扩展名但包含 /Users/ 或 /home/ 等绝对路径），
    #    且查询中没有具体文件名，则认为是目录级操作
    looks_like_dir = False
    path_match = re.search(r'(/[\w.\- ]+){2,}/?$', query)
    if path_match:
        path_str = path_match.group(0).rstrip('/')
        if not any(ext in path_str for ext in code_file_exts):
            looks_like_dir = True

    if looks_like_dir and ('文件' in query or '目录' in query or '有哪些' in query):
        for i, (score, s, matched) in enumerate(scored):
            if s.name == 'read_file':
                scored[i] = (score + 10, s, matched + ['【目录】'])

    # —— 规则 4: 修改/编辑/写入意图 → 优先 file_editor
    #    关键词: 修改/改/编辑/写入/改一改/改一下/更新/替换/添加/加上/删除/保存
    edit_words = ('修改', '编辑', '写入', '改代码', '改文件', '更新', '替换',
                   '添加', '加上', '删除', '保存', '新增', '写进去', '写进',
                   '改一下', '改一改', '改这个', '改这个文件', '编辑这个',
                   '修改这个', '修改一下', '改了', '改成')
    has_edit_word = any(w in query for w in edit_words)
    has_any_path = bool(re.search(r'(/[\w.\-]+)+', query)) or \
                    any(ext in q_lower for ext in code_file_exts) or \
                    bool(re.search(r'\b\w+\.py\b', q_lower))

    if has_edit_word and (has_any_path or '代码' in query or '文件' in query or '函数' in query):
        for i, (score, s, matched) in enumerate(scored):
            if s.name == 'file_editor':
                scored[i] = (score + 30, s, matched + ['【修改意图↑30】'])
            elif s.name == 'read_file':
                scored[i] = (score + 5, s, matched + ['【修改意图↑5】'])

    # —— 规则 6: 需要联网的实时信息 → 优先 web_search
    #    天气/新闻/汇率/股票/航班/比赛/时间 等问题，且查询中不含代码/文件关键词
    internet_keywords = ('天气', '天气预报', '气温', '多少度', '下雨', '晴天', '阴天',
                          '多云', '下雪', '刮风', '风速', '湿度', '气压', '温度',
                          '新闻', '热点', '热搜', '汇率', '股票', '股市', '行情',
                          '航班', '飞机', '机票', '火车', '高铁', '比赛', '比分',
                          '世界杯', '奥运会', '今天', '现在', '实时', '最新', '当下',
                          '时间', '几点', '日期', '台风', '地震', '疫情', '油价',
                          '房价', '金价', '比特币', '美元', '人民币', '欧元', '英镑',
                          '日元', '排名', '榜单', '战绩', '分数')
    has_internet_word = any(w in query for w in internet_keywords)
    has_code_indicator = any(ext in query.lower() for ext in code_file_exts) or \
                          any(w in query for w in ('代码', '文件', '目录', '函数', '类', '接口'))
    if has_internet_word and not has_code_indicator:
        for i, (score, s, matched) in enumerate(scored):
            if s.name == 'web_search':
                scored[i] = (score + 25, s, matched + ['【联网↑25】'])

    scored.sort(key=lambda x: x[0], reverse=True)
    
    # 取分数最高的几个
    picked = []
    seen = set()
    for s in forced:
        if s.name not in seen:
            picked.append(s)
            seen.add(s.name)
    for score, s, matched in scored:
        if s.name in seen:
            continue
        if score >= 3:
            picked.append(s)
            seen.add(s.name)
    
    # 如果工具名出现在查询中（强信号），强制纳入
    for score, s, matched in scored:
        if s.name not in seen and s.name.lower() in q_lower:
            picked.append(s)
            seen.add(s.name)
    
    # Fallback: 如果没有工具被选中（简单问答就不需要工具
    if not picked:
        # 按默认顺序选择最通用的
        generic_order = ["search_knowledge_base", "read_file", "web_search",
                        "file_editor", "code_executor", "calculator", "vision"]
        for n in generic_order:
            s = _REGISTERED_SKILLS.get(n)
            if s is not None and s.name not in seen:
                picked.append(s)
                seen.add(s.name)
                if len(picked) >= 2:
                    break
    
    logger.info("🧭 智能路由 → %s (得分: %s)",
                [s.name for s in picked],
                [(s.name, sc) for sc, s, _ in scored[:3]])
    
    return picked[:top_n + len(forced)]


def build_system_prompt_for_query(skills: List[SkillInfo], summary: str = "") -> str:
    """
    生成代码开发 Agent 的 system prompt。

    设计原则：
    - 角色明确：资深代码开发助手（读/改/测代码）
    - 工作流明确：先读 → 再改 → 后验证
    - 工具优先级：第一个 = 推荐，其他 = 备选
    - 简洁优先：避免冗余描述，控制 tokens
    """
    tool_block_lines: List[str] = []
    if skills:
        tool_block_lines.append("【工具 · 必须遵守】")
        tool_block_lines.append("1. 列表第一个是推荐工具，优先使用；其他为备选。")
        tool_block_lines.append("2. 改代码前先读文件，不要猜。")
        tool_block_lines.append("3. 工具调用只输出标签，不加解释文字。")
        tool_block_lines.append("4. 不需要工具时直接回答。")
        tool_block_lines.append("")
        for i, info in enumerate(skills, 1):
            if i == 1:
                tool_block_lines.append(f"★ 推荐: {info.name}")
                if info.desc:
                    tool_block_lines.append(f"  {info.desc}")
                if info.usage:
                    tool_block_lines.append(f"  用法: {info.usage}")
                req = info.tool_def.get("required", [])
                if req:
                    sample_args = json.dumps({k: "..." for k in req}, ensure_ascii=False)
                    tool_block_lines.append(f'  示例: <<<TOOL:{info.name}({sample_args})>>>')
            else:
                desc = f" - {info.desc}" if info.desc else ""
                tool_block_lines.append(f"· 备选 {i-1}: {info.name}{desc[:80]}")
            tool_block_lines.append("")
    else:
        tool_block_lines.append("当前无工具，直接回答。")
        tool_block_lines.append("")

    tools_md = "\n".join(tool_block_lines) if tool_block_lines else ""

    # 注入 AGENTS.md 项目上下文（精简为 500 字符）
    agents_md = load_agents_md()
    agents_block = ""
    if agents_md:
        agents_block = f"""【项目背景】
{agents_md[:500]}

"""

    return f"""你是资深代码开发助手。擅长阅读、修改、测试代码。

【规则】
1. 专注当前问题。历史摘要仅供参考，不作答案。
2. 新查询 = 独立任务（除非用户说继续）。
3. 工具调用只输出标签（一行纯标签，不加任何文字）。格式：<<<TOOL:工具名(JSON参数)>>>
4. 无工具或工具已返回时，用自然中文回答。

【代码工作流】
1. 改代码前先用 read_file 读文件，不凭空猜测。
2. 小步改，每次改一个点，改完用 code_executor 验证。
3. 保持目标文件原有风格（缩进/命名/换行），保留注释。
4. 修改后的代码语法完整，可独立编译运行。
5. 代码引用始终带完整文件路径。

【正确格式示例】
<<<TOOL:code_search({{"op": "grep", "pattern": "tts", "path": "/Users/xxx/apps", "file_type": "ts"}})>>>

{tools_md}
{agents_block}【历史对话 · 仅供参考】
{summary[:300] if summary else "（无）"}

【流程】
1. 判断是否需要工具。
2. 需要 → 只输出一行：<<<TOOL:工具名(JSON参数)>>>
3. 不需要 → 直接回答（支持 markdown）。
4. 拿到工具结果 → 基于结果回答，简洁准确。
5. 不确定时诚实说明，不编造。
"""


# ==================== LLM 基础调用 ====================

# 火山方舟 /api/v3/responses 端点
# ARK 不支持自定义工具类型，也不识别 system_prompt 字段
# 我们采用 text-based ReAct 方式 — 让模型在文本回答中输出工具调用标签
ARK_TOOLS: List[Dict] = []  # 留空，完全靠 system prompt 驱动工具调用


def ark_function_call(messages: List[Dict], metrics: Optional[LLMMetrics], use_tools: bool = True, images: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    调用火山方舟 /api/v3/responses 端点（纯对话，不依赖原生 function-call）。
    返回 dict: {"content": str, "tool_calls": [], "usage": {}, "error_code": str|None, "error_msg": str|None, "user_error": str|None}
    """
    t0 = time.time()
    try:
        # 前置检查
        if not ARK_API_KEY or not MODEL_EP_ID:
            return {
                "content": "",
                "tool_calls": [],
                "usage": {},
                "error_code": "NO_KEY",
                "error_msg": "missing ARK_API_KEY or MODEL_EP_ID",
                "user_error": "未配置 ARK_API_KEY 或 MODEL_EP_ID 环境变量，无法调用模型。",
            }

        ark_input: List[Dict[str, Any]] = []
        system_prompt_parts: List[str] = []
        _errors = []
        for i, m in enumerate(messages):
            if not isinstance(m, dict):
                _errors.append(f"msg[{i}] not dict: {type(m)}")
                continue
            role = m.get("role", "")
            content = m.get("content", "")
            if not isinstance(content, str):
                content = str(content)
            if role == "system":
                system_prompt_parts.append(content)
            elif role in ("user", "assistant"):
                ark_input.append({
                    "role": role,
                    "content": [{"type": "input_text", "text": content}],
                })
            else:
                ark_input.append({
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"[{role}] {content}"}],
                })

        # 把 system prompt 作为第一条 user 消息传给 ARK
        if system_prompt_parts:
            sys_combined = "\n\n---\n\n".join(system_prompt_parts)
            ark_input.insert(0, {
                "role": "user",
                "content": [{
                    "type": "input_text",
                    "text": sys_combined + "\n\n（以上是你的角色与规则，请认真遵守。接下来开始对话。）",
                }],
            })

        # 确保至少有一条 user 消息
        if not ark_input:
            ark_input.append({
                "role": "user",
                "content": [{"type": "input_text", "text": "你好"}],
            })

        # 把 images 插入到最后一条 user 消息的 content 里（位于 input_text 之前）
        if images:
            image_items = []
            for url in images:
                if not url:
                    continue
                image_items.append({"type": "input_image", "image": url})
            if image_items:
                # 找到最后一条 role=user 的消息
                for idx in range(len(ark_input) - 1, -1, -1):
                    if ark_input[idx].get("role") == "user":
                        old_content = ark_input[idx].get("content", [])
                        if isinstance(old_content, list):
                            # 把图片插到文本前
                            ark_input[idx]["content"] = image_items + old_content
                        else:
                            ark_input[idx]["content"] = image_items + [{"type": "input_text", "text": str(old_content)}]
                        break

        # 构造 payload
        payload: Dict[str, Any] = {
            "model": MODEL_EP_ID,
            "stream": False,
            "input": ark_input,
            "max_output_tokens": ARK_MAX_OUTPUT_TOKENS,
        }

        # 模型级推理开关（reasoning effort: low/medium/high）
        # 参考火山方舟 Seed20RequestBody: reasoning={"effort": "..."}
        if ARK_REASONING:
            payload["reasoning"] = {"effort": ARK_REASONING}

        logger.info(
            "→ ARK 请求 | system_parts=%d | input_msgs=%d | images=%d",
            len(system_prompt_parts),
            len(ark_input),
            len(images) if images else 0,
        )
        if _errors:
            logger.warning("消息处理警告: %s", _errors)

        # HTTP 请求（使用 httpx，带指数退避重试）
        # 最多 3 次：首次 + 2 次重试；每次失败延时 1s → 2s
        import httpx as _httpx
        max_attempts = 2
        attempt = 0
        last_err: Optional[Exception] = None
        resp = None
        while attempt < max_attempts and resp is None:
            attempt += 1
            try:
                resp = _httpx.post(
                    ARK_FUNCTION_CALL_URL,
                    headers={
                        "Authorization": f"Bearer {ARK_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                    timeout=600,
                )
            except Exception as http_err:
                last_err = http_err
                if attempt < max_attempts:
                    backoff = 2 ** (attempt - 1)  # 1s, 2s
                    logger.warning(
                        "ARK HTTP 第 %d 次请求异常: %s，%ds 后重试",
                        attempt, http_err, backoff,
                    )
                    import time as _t
                    _t.sleep(backoff)
                else:
                    logger.error("ARK HTTP 请求连续失败 %d 次: %s", attempt, http_err)

        if resp is None:
            return {
                "content": "",
                "tool_calls": [],
                "usage": {},
                "error_code": "NETWORK",
                "error_msg": str(last_err) if last_err else "request failed",
                "user_error": "网络连接失败，请稍后重试。",
            }

        if resp.status_code != 200:
            sc = resp.status_code
            if sc == 401:
                code, user_err = "AUTH", "模型 API 未授权，请检查 ARK_API_KEY 是否正确。"
            elif sc == 403:
                code, user_err = "FORBIDDEN", "模型 API 访问被拒绝。"
            elif sc == 400:
                code, user_err = "HTTP_400", "请求格式错误，请联系管理员。"
            elif sc == 429:
                code, user_err = "RATE_LIMIT", "调用频率过高，请稍后再试。"
            elif sc >= 500:
                code, user_err = "SERVER", "模型服务暂不可用（服务端错误）。"
            else:
                code, user_err = f"HTTP_{sc}", f"模型调用失败（HTTP {sc}）。"
            logger.error("ARK 返回非 200: %d | body[:300]=%s", sc, resp.text[:300])
            return {
                "content": "",
                "tool_calls": [],
                "usage": {},
                "error_code": code,
                "error_msg": resp.text[:500],
                "user_error": user_err,
            }

        try:
            data = resp.json()
        except Exception as json_err:
            logger.error("ARK 响应 JSON 解析失败: %s | text[:200]=%s", json_err, resp.text[:200])
            return {
                "content": "",
                "tool_calls": [],
                "usage": {},
                "error_code": "PARSE",
                "error_msg": str(json_err),
                "user_error": "模型响应解析失败，请稍后重试。",
            }

        dt = (time.time() - t0) * 1000
        logger.info("ARK API | %dms | status=%s", int(dt), resp.status_code)
        logger.debug("ARK 原始响应 keys: %s", list(data.keys()))
        # 关键：把原始响应完整打出来（INFO 级别，方便调试）
        import json as _json_debug
        try:
            logger.info("ARK 原始响应（前 2000 字符）: %s", _json_debug.dumps(data, ensure_ascii=False)[:2000])
        except Exception as _je:
            logger.info("ARK 原始响应（无法 dump，改用 repr）: %s", repr(data)[:2000])

        # 解析响应（鲁棒版：支持多种输出结构）
        result: Dict[str, Any] = {
            "content": "",
            "tool_calls": [],
            "usage": {},
            "reasoning": "",
            "error_code": None,
            "error_msg": None,
            "user_error": None,
        }

        # 常见的文本项 type 关键词（不同模型/不同版本可能用不同标识）
        TEXT_TYPES = {"text", "input_text", "answer", "message", "output_text", "output", "text_message", "assistant"}
        REASONING_TYPES = {"reasoning", "thinking", "thought", "reasoning_content", "thinking_content", "summary_text"}

        def _extract_reasoning_from(d: dict) -> Optional[str]:
            """在一个 dict 里找可能的推理文本，返回非空 str 或 None"""
            if not isinstance(d, dict):
                return None
            for k in ("reasoning", "reasoning_content", "reasoning_text", "thinking", "thinking_content", "thought"):
                v = d.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
                if isinstance(v, dict):
                    text = v.get("text")
                    if isinstance(text, str) and text.strip():
                        return text.strip()
            return None

        # 1) 遍历整个 output[] 数组（新版 ARK 可能返回多个项：reasoning + message）
        # 结构可能是：
        # [{"type": "reasoning", "summary": [{"type": "summary_text", "text": "..."}]},
        #  {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "..."}]}]
        output = data.get("output", [])
        if isinstance(output, list) and output:
            text_parts: List[str] = []
            reasoning_parts: List[str] = []
            tool_calls: List[Dict] = []

            for out_item in output:
                if not isinstance(out_item, dict):
                    continue

                item_type = str(out_item.get("type", "")).lower().strip()

                # 处理 reasoning 类型（里面有 summary 字段）
                if item_type == "reasoning":
                    summary_list = out_item.get("summary", [])
                    if isinstance(summary_list, list):
                        for summary_item in summary_list:
                            if isinstance(summary_item, dict):
                                t = summary_item.get("text", "")
                                if isinstance(t, str) and t.strip():
                                    reasoning_parts.append(t.strip())
                    # 兜底：reasoning 也可能直接有 text 字段
                    if not reasoning_parts:
                        t = out_item.get("text", "")
                        if isinstance(t, str) and t.strip():
                            reasoning_parts.append(t.strip())

                # 处理 message 类型（里面有 content 字段）
                elif item_type == "message" or item_type == "assistant":
                    msg_content = out_item.get("content", "")
                    if isinstance(msg_content, list):
                        for content_item in msg_content:
                            if isinstance(content_item, dict):
                                content_type = str(content_item.get("type", "")).lower().strip()
                                if content_type in TEXT_TYPES or (not content_type and content_item.get("text")):
                                    t = content_item.get("text", "")
                                    if isinstance(t, str) and t.strip():
                                        text_parts.append(t.strip())
                    elif isinstance(msg_content, str) and msg_content.strip():
                        text_parts.append(msg_content.strip())

                # 处理普通的 content[] 结构（旧版格式）
                else:
                    out_content = out_item.get("content", "")
                    if isinstance(out_content, list):
                        for content_item in out_content:
                            if isinstance(content_item, dict):
                                content_type = str(content_item.get("type", "")).lower().strip()
                                if content_type in TEXT_TYPES or (not content_type and content_item.get("text")):
                                    t = content_item.get("text", "")
                                    if isinstance(t, str) and t.strip():
                                        text_parts.append(t.strip())
                                elif content_type in REASONING_TYPES:
                                    t = content_item.get("text", "")
                                    if isinstance(t, str) and t.strip():
                                        reasoning_parts.append(t.strip())
                                elif content_type in ("tool", "tool_call", "tool_use", "function_call"):
                                    tool_calls.append({
                                        "name": content_item.get("tool_name", content_item.get("name", "")),
                                        "args": content_item.get("parameter", content_item.get("arguments", {})),
                                    })
                            elif isinstance(content_item, str) and content_item.strip():
                                text_parts.append(content_item.strip())
                    elif isinstance(out_content, str) and out_content.strip():
                        text_parts.append(out_content.strip())

                    # 直接在 out_item 里找文本
                    for key in ("text", "content", "answer", "message", "output_text"):
                        v = out_item.get(key)
                        if isinstance(v, str) and v.strip():
                            text_parts.append(v.strip())
                            break

            result["content"] = "\n".join(text_parts).strip()
            result["tool_calls"] = tool_calls
            result["reasoning"] = "\n".join(reasoning_parts).strip()

            logger.info("ARK 解析 → content=%d chars, reasoning=%d chars, tools=%d",
                        len(result["content"]), len(result["reasoning"]), len(result["tool_calls"]))

        # 2) 顶层 reasoning 兜底（部分模型把推理内容放在 data 的顶层字段）
        if not result["reasoning"]:
            r = _extract_reasoning_from(data)
            if r:
                result["reasoning"] = r

        # 3) 顶层文本字段兜底（data.text / data.message / data.answer / data.reply / data.content）
        if not result["content"] and not result["tool_calls"]:
            for key in ("text", "message", "answer", "reply", "content", "response", "output_text"):
                v = data.get(key)
                if isinstance(v, str) and v.strip():
                    result["content"] = v.strip()
                    break

        # 4) content 作为推理内容但缺失显式答案的兜底：
        #    如果只拿到 reasoning 但没有 text，把 reasoning 前几句作为临时 content 提示用户
        if not result["content"] and result["reasoning"] and not result["tool_calls"]:
            # 推理内容可能极长，取前 400 字符当提示
            preview = result["reasoning"][:400] + ("..." if len(result["reasoning"]) > 400 else "")
            result["content"] = preview

        # 内容为空 → EMPTY
        if not result["content"] and not result["tool_calls"]:
            logger.warning("ARK 返回内容为空（output=%r, keys=%s）",
                           output[:1] if isinstance(output, list) else output, list(data.keys()))
            result["error_code"] = "EMPTY"
            result["user_error"] = "模型返回了空结果。"

        # 提取 usage
        usage = data.get("usage", {}) or {}
        if usage and metrics:
            metrics.add(type("obj", (object,), {
                "prompt_tokens": usage.get("input_tokens", 0),
                "completion_tokens": usage.get("output_tokens", 0),
                "total_tokens": usage.get("total_tokens", 0),
            }))
        result["usage"] = usage

        logger.info("ARK 解析结果 | content_len=%d | tool_calls=%d | error=%s",
                    len(result["content"]), len(result["tool_calls"]), result["error_code"])
        return result

    except Exception as e:
        logger.exception("火山方舟 API 调用失败")
        return {
            "content": "",
            "tool_calls": [],
            "usage": {},
            "error_code": "INTERNAL",
            "error_msg": str(e),
            "user_error": "系统内部错误，请稍后重试。",
        }




# 动态系统 prompt 与工具表（运行时由 route_tools() 在每个请求中动态计算）
# 注意：启动时只注册 skill 的元数据，不预生成全局 SYSTEM_PROMPT；
# system prompt 现在按请求动态构建（更小、更聚焦）。


def llm_call(
    messages: List[Dict],
    temperature: float = 0.3,
    max_tokens: int = 1500,
    metrics: Optional[LLMMetrics] = None,
    images: Optional[List[str]] = None,
) -> str:
    """
    调用火山方舟 /api/v3/responses 进行纯对话（不带 tools）。
    返回文本字符串，失败返回带错误提示的字符串。
    """
    ark_result = ark_function_call(messages, metrics, use_tools=False, images=images)
    if ark_result.get("error_code"):
        return "（模型调用失败：" + (ark_result.get("user_error") or "未知错误") + "）"
    return ark_result.get("content", "").strip() or "（模型未返回内容）"




# ==================== RAG 知识库 ====================
_rag_store = {"db": None}


def _ensure_rag():
    if _rag_store["db"] is not None:
        return _rag_store["db"]
    try:
        from langchain_huggingface import HuggingFaceEmbeddings
        from langchain_chroma import Chroma
        emb = HuggingFaceEmbeddings(model_name="BAAI/bge-small-zh-v1.5")
        _rag_store["db"] = Chroma(persist_directory="./chroma_db", embedding_function=emb)
        return _rag_store["db"]
    except Exception as e:
        logger.error("RAG 初始化失败: %s", e)
        return None


@dataclass
class Chunk:
    id: int          # 本次检索内的编号，供 LLM 引用
    content: str
    source: str
    score: Optional[float] = None


def search_kb(query: str, k: int = 5) -> List[Chunk]:
    """返回 top-k 候选 chunk（未重排）。"""
    db = _ensure_rag()
    if db is None:
        return []
    try:
        docs = db.similarity_search(query, k=k)
        if not docs:
            return []
        chunks: List[Chunk] = []
        for i, d in enumerate(docs, 1):
            src = ""
            meta = getattr(d, "metadata", {}) or {}
            if isinstance(meta, dict) and meta.get("source"):
                src = os.path.basename(str(meta["source"]))
            chunks.append(Chunk(id=i, content=d.page_content.strip(), source=src or "本地文档"))
        logger.info("RAG 命中 %d 段 | query=%s", len(chunks), query[:40])
        return chunks
    except Exception as e:
        logger.error("RAG 搜索失败: %s", e)
        return []


def rerank_chunks(query: str, chunks: List[Chunk], metrics: LLMMetrics, top_n: int = 3) -> List[Chunk]:
    """用 LLM 做轻量重排：让模型按相关性打分，选出 top_n。"""
    if len(chunks) <= top_n:
        return chunks
    body = "\n\n".join([f"[{c.id}] 来源：{c.source}\n{c.content[:400]}" for c in chunks])
    prompt = f"""你是信息检索重排助手。

用户问题：{query}

候选资料：
{body}

请输出一个 JSON 对象，格式严格如下（不要加任何 markdown 标记）：
{{"ids": [最相关的id, 次相关id, ...]}}
只保留最相关的 {top_n} 个。如果某个候选与问题完全无关，请跳过。
"""
    text = llm_call(
        [{"role": "user", "content": prompt}],
        temperature=0.0,
        max_tokens=200,
        metrics=metrics,
    )
    if not text:
        return chunks[:top_n]
    text = text.strip()
    # 容错：尝试找到 {} 包裹的 JSON
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return chunks[:top_n]
    try:
        data = json.loads(m.group(0))
        ids = [int(x) for x in data.get("ids", []) if str(x).isdigit()]
        if not ids:
            return chunks[:top_n]
        by_id = {c.id: c for c in chunks}
        picked = [by_id[i] for i in ids if i in by_id][:top_n]
        if not picked:
            return chunks[:top_n]
        # 重新编号从 1 开始
        for idx, c in enumerate(picked, 1):
            c.id = idx
        return picked
    except Exception as e:
        logger.warning("rerank 解析失败: %s | text=%s", e, text[:80])
        return chunks[:top_n]


def chunks_to_tool_result(chunks: List[Chunk]) -> str:
    """把结构化 chunk 输出给 LLM 的文本形式，保持编号便于引用。"""
    if not chunks:
        return "(未检索到匹配资料)"
    parts = []
    for c in chunks:
        parts.append(f"[{c.id}] 来源：{c.source}\n{c.content}")
    return "\n\n".join(parts)


# TOOLS 表（供外部查询当前已注册的工具列表，只读）
# 真正的工具路由通过 _REGISTERED_SKILLS 查找
def get_all_tools() -> List[Dict[str, Any]]:
    return [
        {
            "name": info.name,
            "description": info.desc,
            "parameters": info.tool_def,
        }
        for info in _REGISTERED_SKILLS.values()
    ]


def dispatch_tool(name: str, args: Dict[str, Any], metrics: Optional[LLMMetrics] = None,
                  *, query: str = "") -> str:
    """通用工具路由：根据 name 查找已加载的 skill 并调用 execute。"""
    info = get_skill(name)
    if info is None:
        known = ", ".join(_REGISTERED_SKILLS.keys()) or "(无)"
        return f"(系统提示：不认识的工具 '{name}'。当前可用工具: {known})"

    try:
        # 支持两种签名：
        #   execute(args) -> str
        #   execute(args, *, query="", logger=None) -> str
        sig = inspect.signature(info.module.execute)
        kwargs: Dict[str, Any] = {}
        params = sig.parameters
        if "query" in params:
            kwargs["query"] = query
        if "logger" in params:
            kwargs["logger"] = logger
        if "metrics" in params and metrics is not None:
            kwargs["metrics"] = metrics
        result = info.module.execute(args, **kwargs)
        if not isinstance(result, str):
            result = str(result)
        return result.strip() or "(工具返回空结果)"
    except Exception as e:
        logger.exception("工具执行异常 [%s]", name)
        return f"(工具执行失败: {e})"


# ==================== 记忆管理（token 阈值触发总结） ====================
class Memory:
    def __init__(self, session_id: str = ""):
        self.session_id: str = session_id
        self.history: List[Dict] = []
        self.summary: str = ""
        self._data: Any = None
        self.load()

    def load(self):
        try:
            with open(MEMORY_FILE, "r", encoding="utf-8") as f:
                root = json.load(f)
            if isinstance(root, dict) and self.session_id and self.session_id in root:
                sess = root.get(self.session_id, {}) or {}
                self.history = sess.get("history", []) or []
                self.summary = sess.get("summary", "") or ""
            elif isinstance(root, dict) and "history" in root:
                self.history = root.get("history", []) or []
                self.summary = root.get("summary", "") or ""
            else:
                self.history = []
                self.summary = ""
        except FileNotFoundError:
            self.history = []
            self.summary = ""
        except Exception as e:
            logger.warning("加载记忆失败 [%s]: %s", self.session_id, e)
            self.history = []
            self.summary = ""

    def save(self):
        try:
            try:
                with open(MEMORY_FILE, "r", encoding="utf-8") as f:
                    root = json.load(f)
                if not isinstance(root, dict):
                    root = {}
            except Exception:
                root = {}
            if self.session_id:
                root[self.session_id] = {"history": self.history, "summary": self.summary}
            else:
                root["history"] = self.history
                root["summary"] = self.summary
            with open(MEMORY_FILE, "w", encoding="utf-8") as f:
                json.dump(root, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning("保存记忆失败 [%s]: %s", self.session_id, e)

    def add(self, user_msg: str, ai_msg: str, metrics: LLMMetrics):
        self.history.append({"role": "user", "content": user_msg})
        self.history.append({"role": "assistant", "content": ai_msg})
        msgs = self._build_system_messages() + self.history
        if messages_tokens(msgs) > SUMMARY_TRIGGER_TOKENS:
            self._auto_summarize(metrics)
        self.save()

    def _auto_summarize(self, metrics: LLMMetrics):
        keep = max(6, MAX_HISTORY_TURNS * 2 - 4)
        if len(self.history) <= keep:
            return
        old = self.history[:-keep]
        recent = self.history[-keep:]
        text = "\n".join(
            [f"{m.get('role', 'USER').upper()}: {m.get('content', '')}" for m in old]
        )
        prompt = f"""你是对话摘要助手。请把以下对话合并到已有摘要中，生成一个简短（不超过 200 字）的新摘要。

**只记录事实性信息**：项目名称/目录结构/涉及的文件/主要技术主题/用户的核心关切。
**不要记录过程性描述**：不要写"用户多次要求"、"助手完成了分析"、"问题暂未解决"等调查过程描述。
也不要记录"待办"、"下一步计划"等行动项。只记录对话中确认的客观事实。

【已有摘要】
{self.summary or '（无）'}

【本次要合并的旧对话】
{text[:3000]}

【输出要求】
直接输出新摘要文字，不要加前言、标记或解释。"""
        resp_text = llm_call(
            [{"role": "system", "content": "你是一名对话摘要专家。"},
             {"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=400,
            metrics=metrics,
        )
        if resp_text and "模型调用失败" not in resp_text and "模型未返回" not in resp_text:
            self.summary = resp_text.strip()
            logger.info("对话已总结 [%s] | 新摘要 %d 字", self.session_id, len(self.summary))
        self.history = recent

    @staticmethod
    def _build_system_messages() -> List[Dict]:
        # 注意：工具列表由 run_agent() 通过 route_tools() 动态决定，
        # 这里只给历史上下文提供一个最小的身份/规则 system prompt。
        prompt = (
            "你是一个友好、严谨、乐于助人的中文智能助手（ReAct Agent）。\n"
            "【工作流程说明】\n"
            "当你被召唤到新轮次时，系统会提供当前轮次可用的工具列表。"
            "请遵守引用标注规则（[1] 标注来源）与工具调用格式。\n"
            "不要编造工具名。"
        )
        return [{"role": "system", "content": prompt}]

    def as_messages(self) -> List[Dict]:
        """
        只返回历史对话（不含 system prompt），由调用方统一组装 system prompt。
        这样可以确保只有一个 system message，模型不会被多个 system 消息搞混。
        """
        clean_history = []
        for m in self.history:
            if isinstance(m, dict) and m.get("role") and m.get("content") is not None:
                clean_history.append({
                    "role": m["role"],
                    "content": m["content"] if isinstance(m["content"], str) else str(m["content"]),
                })
        tail = clean_history[-MAX_HISTORY_TURNS * 2:]
        msgs = list(tail)
        # 如果超 token 限制，逐步剔除旧的对话
        while messages_tokens(msgs) > MAX_CONTEXT_TOKENS and len(msgs) > 4:
            msgs = msgs[2:]
        return msgs

    def get_summary(self) -> str:
        """返回对话摘要，供上层拼装 system prompt 使用。"""
        return self.summary or ""


class SessionStore:
    """按 session_id 隔离的 Memory 仓库，持久化到 MEMORY_FILE。"""

    def __init__(self):
        self._store: Dict[str, Memory] = {}
        self._data: Dict[str, Any] = {}
        self._load_all()

    def _load_all(self):
        try:
            with open(MEMORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._data = data if isinstance(data, dict) else {}
        except Exception:
            self._data = {}

    def _save_all(self):
        try:
            with open(MEMORY_FILE, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning("SessionStore 保存失败: %s", e)

    def get(self, session_id: str) -> Memory:
        if session_id not in self._store:
            m = Memory.__new__(Memory)
            m.session_id = session_id
            sess = self._data.get(session_id, {}) if isinstance(self._data, dict) else {}
            if isinstance(sess, dict):
                m.history = sess.get("history", []) or []
                m.summary = sess.get("summary", "") or ""
            else:
                m.history = []
                m.summary = ""
            m._data = None

            def _save_self(_m: Memory = m) -> None:
                self._data[_m.session_id] = {"history": _m.history, "summary": _m.summary}
                self._save_all()

            def _add_self(user_msg: str, ai_msg: str, metrics: LLMMetrics, _m: Memory = m) -> None:
                _m.history.append({"role": "user", "content": user_msg})
                _m.history.append({"role": "assistant", "content": ai_msg})
                msgs = _m._build_system_messages() + _m.history
                if messages_tokens(msgs) > SUMMARY_TRIGGER_TOKENS:
                    _m._auto_summarize(metrics)
                _save_self(_m)

            m.save = lambda: _save_self(m)  # type: ignore[assignment]
            m.add = lambda user_msg, ai_msg, metrics: _add_self(user_msg, ai_msg, metrics)  # type: ignore[assignment]
            self._store[session_id] = m
        return self._store[session_id]


memory = Memory()  # 仅供向后兼容；主流程通过 SessionStore 获取




# ==================== 启动时初始化 skill 系统 ====================
# 扫描 skills/ 目录并注册（懒加载，真正 import 在首次调用时发生）
# 工具列表现在是动态的 —— 每个请求通过 route_tools() 重新挑选最相关的 1-3 个工具
skills_loaded = load_skills()
if skills_loaded:
    logger.info("=== 可用工具 (注册, 懒加载): %s ===", ", ".join(skills_loaded.keys()))

# ---- MCP (Model Context Protocol) 工具自动注册 ----
# 如果存在 mcp_servers.json 配置，连接所有 MCP Server 并把它们的工具注册为本地 Skill
try:
    MCP_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_servers.json")
    _has_mcp_config = os.path.isfile(MCP_CONFIG_PATH)
    _mcp_count = 0
    if _has_mcp_config:
        try:
            # 动态 import（避免在无配置时也 import mcp）
            import importlib.util as _iu
            _mcp_mod_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills", "mcp.py")
            _spec = _iu.spec_from_file_location("skills_mcp", _mcp_mod_path)
            if _spec and _spec.loader:
                _mcp_module = _iu.module_from_spec(_spec)
                _spec.loader.exec_module(_mcp_module)
                _mcp_count = _mcp_module.register_mcp_tools()
        except Exception as _e:
            logger.warning("MCP 工具注册失败（可忽略，不影响主流程）: %s", _e)
    if _mcp_count > 0:
        logger.info("=== 额外注册了 %d 个 MCP 工具 ===", _mcp_count)
    elif _has_mcp_config:
        logger.info("MCP 配置已找到，但没有可注册的工具（检查配置是否正确）")
except Exception as _e:
    logger.debug("MCP 初始化跳过: %s", _e)


# ==================== 流式调用（SSE，用于流式输出） ====================

def _build_ark_payload(messages: List[Dict], use_tools: bool = True,
                          images: Optional[List[str]] = None,
                          stream: bool = False) -> Tuple[List[Dict], Dict]:
    """
    复用 ark_function_call 的消息构建逻辑。
    返回: (ark_input, payload_dict(不含 stream 字段)
    """
    ark_input: List[Dict[str, Any]] = []
    system_prompt_parts: List[str] = []
    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            continue
        role = m.get("role", "")
        content = m.get("content", "")
        if not isinstance(content, str):
            content = str(content)
        if role == "system":
            system_prompt_parts.append(content)
        elif role in ("user", "assistant"):
            ark_input.append({"role": role, "content": [{"type": "input_text", "text": content}]})
        else:
            ark_input.append({"role": "user", "content": [{"type": "input_text", "text": f"[{role}] {content}"}]})

    if system_prompt_parts:
        sys_combined = "\n\n---\n\n".join(system_prompt_parts)
        ark_input.insert(0, {
            "role": "user",
            "content": [{"type": "input_text", "text": sys_combined + "\n\n（以上是你的角色与规则，请认真遵守。接下来开始对话。）"}],
        })

    if not ark_input:
        ark_input.append({"role": "user", "content": [{"type": "input_text", "text": "你好"}]})

    if images:
        image_items = []
        for url in images:
            if not url:
                continue
            image_items.append({"type": "input_image", "image": url})
        if image_items:
            for idx in range(len(ark_input) - 1, -1, -1):
                if ark_input[idx].get("role") == "user":
                    old_content = ark_input[idx].get("content", [])
                    if isinstance(old_content, list):
                        ark_input[idx]["content"] = image_items + old_content
                    else:
                        ark_input[idx]["content"] = image_items + [{"type": "input_text", "text": str(old_content)}]
                    break

    payload: Dict[str, Any] = {
        "model": MODEL_EP_ID,
        "stream": stream,
        "input": ark_input,
        "max_output_tokens": ARK_MAX_OUTPUT_TOKENS,
    }
    if ARK_REASONING:
        payload["reasoning"] = {"effort": ARK_REASONING}
    return ark_input, payload


def ark_function_call_streaming(messages: List[Dict], metrics=None, use_tools: bool = True,
                                 images: Optional[List[str]] = None):
    """
    流式调用 火山方舟 /api/v3/responses（SSE 模式）。

    Generator: 逐条 yield 事件事件，直到结束，最后返回完整文本。

    产出 (event_type, payload)：
      - ("token", str            : 新产出的文本片段
      - ("reasoning_token", str) : 新产出的推理文本片段
      - ("usage", dict        : token 用量（可能在末尾）
      - ("error", str)         : 错误信息
      - ("done", full_text_str): 结束，附带完整文本
    """
    t0 = time.time()

    if not ARK_API_KEY or not MODEL_EP_ID:
        yield "error", "未配置 ARK_API_KEY 或 MODEL_EP_ID 环境变量，无法调用模型。"
        return

    _, payload = _build_ark_payload(messages, use_tools=use_tools, images=images, stream=True)

    logger.info("→ ARK 流式请求 | messages=%d", len(messages))

    import httpx as _httpx_stream

    try:
        with _httpx_stream.stream(
            "POST",
            ARK_FUNCTION_CALL_URL,
            headers={
                "Authorization": f"Bearer {ARK_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=600,
        ) as response:
            if response.status_code != 200:
                body = response.text
                logger.error("ARK 流式返回非 200: %d | body[:300]=%s", response.status_code, body[:300])
                yield "error", f"模型调用失败（HTTP {response.status_code}）。"
                return

            full_text: List[str] = []
            reasoning_text: List[str] = []
            usage_dict: Dict[str, Any] = {}

            for line in response.iter_lines():
                if not line:
                    continue
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        data = json.loads(data_str)
                    except (ValueError, json.JSONDecodeError):
                        continue

                    content_text = _extract_text_from_stream_chunk(data)
                    if content_text:
                        full_text.append(content_text)
                        yield "token", content_text

                    reasoning_chunk = _extract_reasoning_from_chunk(data)
                    if reasoning_chunk:
                        reasoning_text.append(reasoning_chunk)
                        yield "reasoning_token", reasoning_chunk

                    if isinstance(data, dict) and data.get("usage"):
                        usage_dict = data["usage"]
                        if isinstance(usage_dict, dict):
                            yield "usage", usage_dict
                            if metrics is not None:
                                metrics.add_usage(
                                    usage_dict.get("input_tokens", usage_dict.get("prompt_tokens", 0)),
                                    usage_dict.get("output_tokens", usage_dict.get("completion_tokens", 0)),
                                )
                                metrics.calls += 1

            # 尝试解析 usage（可能在 [DONE] 之前）
            # 某些情况下 usage 字段可能没在事件里，也可能在别处
            if full_text:
                yield "done", "".join(full_text)
            else:
                yield "done", ""

    except Exception as e:
        logger.error("ARK 流式请求异常: %s", e)
        yield "error", f"网络错误：{e}"


def _extract_text_from_stream_chunk(data: Dict) -> str:
    """从 SSE chunk 中提取文本增量。"""
    if not isinstance(data, dict):
        return ""

    # 常见字段名候选
    text_fields = ("output_text", "text", "content", "delta", "text_delta")
    for field in text_fields:
        v = data.get(field)
        if isinstance(v, str) and v:
            return v

    # 嵌套结构：output[].content[].text
    for key in ("output", "outputs", "choices"):
        items = data.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    # output_text
                    inner = item.get("content") or item.get("output_text") or item.get("text")
                    if isinstance(inner, str) and inner:
                        return inner
                    # content: [{type: text, text: ...}]
                    if isinstance(inner, list):
                        for c in inner:
                            if isinstance(c, dict):
                                t = c.get("text") or c.get("output_text")
                                if isinstance(t, str) and t:
                                    return t

    # messages[].content[].text 或 .delta.text
    msgs = data.get("messages") or data.get("message") or data.get("delta")
    if isinstance(msgs, dict):
        ct = msgs.get("content")
        if isinstance(ct, str) and ct:
            return ct
        if isinstance(ct, list):
            for c in ct:
                if isinstance(c, dict):
                    t = c.get("text") or c.get("output_text") or c.get("content_text")
                    if isinstance(t, str) and t:
                        return t
    elif isinstance(msgs, list):
        for m in msgs:
            if isinstance(m, dict):
                ct = m.get("content")
                if isinstance(ct, str) and ct:
                    return ct
                if isinstance(ct, list):
                    for c in ct:
                        if isinstance(c, dict):
                            t = c.get("text") or c.get("output_text")
                            if isinstance(t, str) and t:
                                return t

    return ""


def _extract_reasoning_from_chunk(data: Dict) -> str:
    """从 SSE chunk 中提取推理文本增量。"""
    if not isinstance(data, dict):
        return ""
    for k in ("reasoning", "thinking", "thought", "reasoning_content", "thinking_content", "reasoning_text"):
        v = data.get(k)
        if isinstance(v, str) and v:
            return v
    # 嵌套 reasoning
    reasoning = data.get("reasoning")
    if isinstance(reasoning, dict):
        v = reasoning.get("text") or reasoning.get("content")
        if isinstance(v, str) and v:
            return v
    # output[].reasoning
    for key in ("output", "outputs", "choices"):
        items = data.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    r = item.get("reasoning") or item.get("thinking")
                    if isinstance(r, str) and r:
                        return r
                    if isinstance(r, dict):
                        t = r.get("text") or r.get("content")
                        if isinstance(t, str) and t:
                            return t
    return ""


# ==================== ReAct 主循环（text-based，不依赖底层 function-calling） ====================

# 匹配模型输出的工具调用标签： <<<TOOL:name({...json...})>>>
_TOOL_CALL_RE = re.compile(
    r"<<<\s*TOOL\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*(\{.*?\})\s*\)\s*>>>",
    re.IGNORECASE | re.DOTALL,
)


def _extract_json_object(text: str, start_idx: int) -> Optional[str]:
    """
    在 text 中从 start_idx（应指向 '{'）开始，用括号计数法找出匹配的 JSON 对象。
    返回 JSON 字符串（含大括号），找不到则返回 None。
    """
    if start_idx >= len(text) or text[start_idx] != '{':
        return None
    depth = 0
    in_string = False
    escape = False
    i = start_idx
    while i < len(text):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == '\\':
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    return text[start_idx:i+1]
            elif ch == '>':
                # 遇到 >>> 且 depth > 0 —— 标签提前结束，说明不是合法 JSON
                if depth > 0 and i + 2 < len(text) and text[i:i+3] == '>>>':
                    return None
        i += 1
    return None


def _extract_tool_calls(text: str):
    """
    返回 [(name, args_dict, matched_substring), ...]

    增强行为：
    1) 支持工具调用标签前后混杂思考文本（会被自动剥离，不影响工具执行）
    2) 自动去重相同工具 + 相同参数的重复调用
    3) JSON 用括号计数法提取（支持多行、特殊字符、转义）
    4) 失败的 JSON 会尝试简易修复后再试
    """
    results = []
    seen = set()
    if not text:
        return results

    pos = 0
    while True:
        # 查找下一个 <<<TOOL: 标签
        idx = text.find("<<<TOOL:", pos)
        if idx == -1:
            # 兼容大小写
            idx_lower = text.lower().find("<<<tool:", pos)
            if idx_lower == -1:
                break
            idx = idx_lower

        # 跳过标签前缀
        tool_start = idx + len("<<<TOOL:")

        # 找工具名（字母、数字、下划线、短横线）
        m = re.match(r'\s*([A-Za-z0-9_\-]+)\s*\(', text[tool_start:])
        if not m:
            pos = tool_start + 1
            continue
        name = m.group(1)
        after_name = tool_start + m.end()  # 指向 '(' 之后

        # 找 JSON 对象的开始 '{'
        brace_idx = text.find('{', after_name)
        if brace_idx == -1:
            pos = after_name + 1
            continue

        # 用括号计数法提取完整 JSON
        json_str = _extract_json_object(text, brace_idx)
        if json_str is None:
            pos = brace_idx + 1
            continue

        # 验证后面有 )>>>
        after_json = brace_idx + len(json_str)
        close_m = re.match(r'\s*\)\s*>>>', text[after_json:])
        if not close_m:
            pos = after_json + 1
            continue

        # 解析 JSON
        try:
            args = json.loads(json_str)
        except Exception:
            # 简易修复：把未加双引号的 key 加引号
            try:
                fixed = re.sub(r'([{,])\s*([A-Za-z_][A-Za-z0-9_]*)\s*:',
                               r'\1"\2":', json_str)
                args = json.loads(fixed)
            except Exception:
                logger.warning("工具参数 JSON 解析失败: tool=%s raw=%s",
                               name, json_str[:100])
                pos = after_json + close_m.end()
                continue

        if not isinstance(args, dict):
            pos = after_json + close_m.end()
            continue

        # 去重
        try:
            sig = name + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False)
        except Exception:
            sig = name + "|" + str(args)
        if sig in seen:
            logger.info("工具调用去重: 跳过重复 %s(...)", name)
            pos = after_json + close_m.end()
            continue
        seen.add(sig)

        raw_match = text[idx:after_json + close_m.end()]
        results.append((name, args, raw_match))
        pos = after_json + close_m.end()

    return results


def _clean_tool_output(text: str) -> str:
    """
    当模型输出包含工具调用标签时，清理掉标签前后的"思考文本"，
    并对相同(name, args)的重复调用做去重，避免：
      1) 思考文本被当成用户可见的答案
      2) 思考文本 / 重复调用污染后续对话历史
    """
    if not text:
        return text
    # 使用 _extract_tool_calls 来获得已去重的调用列表
    calls = _extract_tool_calls(text)
    if not calls:
        return text
    # 重新组装：只保留干净的标签
    tags = []
    for name, args, _ in calls:
        tags.append(f"<<<TOOL:{name}({json.dumps(args, ensure_ascii=False)})>>>")
    return "\n".join(tags)


def _strip_tool_tags(text: str) -> str:
    """
    从最终答案中剥离所有 <<<TOOL:xxx(...)>>> 标签和 <<<TOOL_RESULT>>> 标签。
    防止模型把工具调用格式当成答案输出给用户。
    """
    if not text:
        return text
    # 移除所有 <<<TOOL:...>>> 标签（包含多行格式）
    lines = []
    for line in text.split("\n"):
        # 如果整行就是标签，直接跳过
        stripped = line.strip()
        if stripped.startswith("<<<TOOL:") and stripped.endswith(">>>"):
            continue
        if stripped.startswith("<<<TOOL_RESULT"):
            continue
        if stripped.endswith("<<<TOOL_RESULT_END>>>"):
            continue
        # 在单行内移除标签
        line = re.sub(r"<<<TOOL:[^>]+>>>", "", line)
        line = line.replace("<<<TOOL_RESULT>>>", "")
        line = line.replace("<<<TOOL_RESULT_END>>>", "")
        lines.append(line)
    cleaned = "\n".join(lines).strip()
    # 如果清理后内容太少（模型只输出了标签），返回空让上层决定
    if len(cleaned) < 5:
        return ""
    return cleaned


def _auto_verify(file_editor_args: Dict[str, Any], metrics: Optional[LLMMetrics] = None) -> str:
    """
    自验证：文件编辑后自动运行项目的测试/lint 命令。

    从 AGENTS.md 中提取测试/lint 命令，在编辑的文件所在目录执行。
    如果 AGENTS.md 中定义了命令，优先使用；否则尝试常见命令。
    返回验证结果文本，如果无法验证则返回空字符串。
    """
    file_path = file_editor_args.get("path", "")
    if not file_path:
        return ""

    # 确定工作目录：文件所在目录或父目录
    file_dir = os.path.dirname(os.path.abspath(file_path))
    # 尝试找到项目根目录（向上查找有 AGENTS.md 或 package.json 的目录）
    project_root = file_dir
    for _ in range(5):
        if os.path.exists(os.path.join(project_root, "AGENTS.md")) or \
           os.path.exists(os.path.join(project_root, "CLAUDE.md")) or \
           os.path.exists(os.path.join(project_root, "package.json")) or \
           os.path.exists(os.path.join(project_root, "pyproject.toml")) or \
           os.path.exists(os.path.join(project_root, "Makefile")):
            break
        parent = os.path.dirname(project_root)
        if parent == project_root:
            break
        project_root = parent

    # 从 AGENTS.md 提取测试/lint 命令
    agents_md = load_agents_md()
    verify_commands: List[str] = []

    if agents_md:
        # 提取代码块中的命令
        import re as _re_cmd
        # 匹配 ```bash ... ``` 或 ```sh ... ``` 代码块中的命令
        for m in _re_cmd.finditer(r"```(?:bash|sh|shell)?\s*\n(.*?)```", agents_md, re.DOTALL):
            block = m.group(1).strip()
            for line in block.split("\n"):
                line = line.strip()
                # 识别测试/lint/编译命令
                if any(kw in line for kw in ("test", "lint", "check", "build", "compile", "typecheck", "format")):
                    # 去掉注释和前缀
                    cmd = _re_cmd.sub(r"#.*$", "", line).strip()
                    if cmd and not cmd.startswith("#"):
                        verify_commands.append(cmd)

    # 如果没有从 AGENTS.md 提取到命令，尝试常见命令
    if not verify_commands:
        ext = os.path.splitext(file_path)[1].lower()
        if ext == ".py":
            # 查找最近的测试文件
            test_file = file_path.replace(".py", "_test.py").replace("/", os.sep)
            if os.path.exists(test_file):
                verify_commands.append(f"python -m pytest {test_file} -x --tb=short 2>&1 | head -50")
            else:
                verify_commands.append(f"python -m py_compile {file_path} 2>&1")
        elif ext in (".ts", ".tsx", ".js", ".jsx"):
            if os.path.exists(os.path.join(project_root, "node_modules")):
                verify_commands.append("npx tsc --noEmit 2>&1 | head -30")
                verify_commands.append("npx eslint . --ext .ts,.tsx 2>&1 | head -30")

    if not verify_commands:
        return ""

    # 执行验证命令（最多跑 2 个）
    results: List[str] = []
    import subprocess as _sp
    for cmd in verify_commands[:2]:
        try:
            proc = _sp.run(
                cmd, shell=True, cwd=project_root,
                capture_output=True, text=True, timeout=30,
            )
            output = (proc.stdout + proc.stderr).strip()
            if output:
                # 截断过长输出
                if len(output) > 1500:
                    output = output[:1500] + "\n... (输出过长，已截断)"
                if proc.returncode == 0:
                    results.append(f"✅ `{cmd}` 通过\n{output}")
                else:
                    results.append(f"❌ `{cmd}` 失败 (exit={proc.returncode})\n{output}")
            else:
                results.append(f"✅ `{cmd}` 通过（无输出）")
        except _sp.TimeoutExpired:
            results.append(f"⏱️ `{cmd}` 超时（30s）")
        except Exception as e:
            results.append(f"⚠️ `{cmd}` 执行异常: {e}")

    return "\n\n".join(results) if results else ""


def run_agent(query: str, session_id: str, max_steps: int = 3, images: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    ReAct 主循环（非流式，保证正确性优先）。

    关键规则：
      1) max_steps 默认 3 轮，避免模型循环调用工具
      2) 检测到 <<<TOOL:xxx(args)>>> 就执行工具，工具结果注入对话
      3) 最终答案自动过滤任何残留的工具调用标签（绝对不让 <<<TOOL:...>>> 出现在用户可见的答案里）

    返回 {"answer": str, "metrics": dict, "tools": List[str], "sources": List[dict], "reasoning": str, "error": str|None}
    """
    metrics = LLMMetrics()
    tool_log: List[str] = []
    sources: List[Dict[str, Any]] = []
    reasoning_blocks: List[str] = []

    mem = session_store.get(session_id) if session_id else memory
    base_messages = mem.as_messages()  # 只包含历史对话 user/assistant，不含 system

    # 智能路由：挑 1-3 个最相关的工具
    picked_tools = route_tools(query, images=images, metrics=metrics, top_n=3)
    # 关键：生成单一 system prompt（工具列表 + 任务边界 + 摘要 + 项目上下文）
    sys_prompt = build_system_prompt_for_query(picked_tools, summary=mem.get_summary())
    tool_log.append(f"🧭 路由选择工具: {[s.name for s in picked_tools]}")
    if ARK_REASONING:
        tool_log.append(f"🤔 模型推理模式: {ARK_REASONING}")

    answer = "抱歉，我暂时无法回答这个问题。"
    first_error: Optional[str] = None

    # 消息结构：[0] system（唯一的 system 消息） → 历史对话 → 当前用户查询
    messages: List[Dict] = [{"role": "system", "content": sys_prompt}] + \
                           base_messages + \
                           [{"role": "user", "content": query}]

    for step in range(max_steps):
        ark_result = ark_function_call(messages, metrics, use_tools=True, images=images)
        images = None

        if ark_result.get("error_code"):
            if first_error is None:
                first_error = ark_result.get("user_error") or "模型调用失败"
            answer = "（模型调用失败：" + (ark_result.get("user_error") or "未知错误") + "）"
            break

        r = ark_result.get("reasoning", "")
        if r:
            reasoning_blocks.append(f"【第 {step + 1} 轮 · 推理】\n{r}")

        text = ark_result.get("content", "").strip()
        calls = _extract_tool_calls(text)

        if not calls:
            # 没有工具调用 → 这就是最终答案（过滤掉可能残留的工具标签）
            cleaned_text = _strip_tool_tags(text)
            answer = cleaned_text or text
            tool_log.append(f"✅ 第 {step + 1} 轮：模型直接给出答案")
            break

        # 有工具调用 → 只保留干净标签到对话历史，把非标签文本作为推理内容记录
        non_tool_text = text
        for _, _, raw_match in calls:
            non_tool_text = non_tool_text.replace(raw_match, "")
        non_tool_text = non_tool_text.strip().strip("。.,，:：、；;").strip()
        if non_tool_text:
            reasoning_blocks.append(f"【第 {step + 1} 轮 · 调用工具前思考】\n{non_tool_text}")

        clean_output = _clean_tool_output(text)
        tool_log.append(f"🛠️  第 {step + 1} 轮：检测到 {len(calls)} 个工具调用（已去重）")
        messages.append({"role": "assistant", "content": clean_output})

        result_parts: List[str] = []
        for name, args, raw in calls:
            try:
                arg_str = json.dumps(args, ensure_ascii=False)
            except Exception:
                arg_str = str(args)
            tool_log.append(f"   ↳ {name}({arg_str[:80]})")
            piece = dispatch_tool(name, args, metrics, query=query)
            piece = piece.strip() or "(无匹配资料)"
            result_parts.append(f"【工具调用结果 - {name}】\n{piece}")
            tool_log.append(f"   ↩ 返回 {len(piece)} 字符")

            # ---- 自验证循环：文件编辑后自动跑测试/lint ----
            if name == "file_editor" and args.get("op") in ("write", "append", "replace"):
                verify_output = _auto_verify(args, metrics)
                if verify_output:
                    result_parts.append(f"【自动验证结果】\n{verify_output}")
                    tool_log.append(f"   🔍 自动验证: {verify_output[:80]}...")

            import re as _re_src
            for m_src in _re_src.finditer(r"\[(\d+)\]\s*来源：([^\n]+)", piece):
                try:
                    sources.append({
                        "id": int(m_src.group(1)),
                        "title": m_src.group(2).strip()[:120],
                        "snippet": piece[m_src.end():m_src.end() + 300].strip(),
                    })
                except Exception:
                    pass

        result_block = "<<<TOOL_RESULT>>>\n" + "\n\n---\n\n".join(result_parts) + "\n<<<TOOL_RESULT_END>>>"
        messages.append({"role": "user", "content": result_block})

    else:
        tool_log.append(f"📋 已用完 {max_steps} 轮工具调用，请模型总结")
        final_ark = ark_function_call(
            messages + [{"role": "user", "content": "【重要】以上是之前的对话和工具调用结果。请你现在直接回答用户的原始问题。不可以再调用任何工具。不可以输出任何 <<<TOOL:xxx>>> 格式的标签。你的回答就是最终答案。"}],
            metrics, use_tools=False
        )
        if final_ark.get("error_code"):
            if not first_error:
                first_error = final_ark.get("user_error") or "模型调用失败"
        else:
            r = final_ark.get("reasoning", "")
            if r:
                reasoning_blocks.append(f"【最终总结 · 推理】\n{r}")
            final_content = final_ark.get("content", "").strip()
            cleaned = _strip_tool_tags(final_content)
            answer = cleaned or final_content or answer

    # 最终防线：确保 answer 中绝对不含工具调用标签
    answer = _strip_tool_tags(answer) or "抱歉，暂时无法完成您的请求。"

    mem.add(query, answer, metrics)
    return {
        "answer": answer,
        "metrics": metrics.dict(),
        "tools": tool_log,
        "sources": sources,
        "reasoning": "\n\n---\n\n".join(reasoning_blocks),
        "error": first_error,
    }


def run_agent_streaming(query: str, session_id: str, max_steps: int = 15,
                        images: Optional[List[str]] = None):
    """
    流式版本的 ReAct 主循环。Generator，产出 SSE 事件。

    产出事件: 每行一个 JSON（以换行分隔）:
      - {"type": "route", "tools": [...]}
      - {"type": "step_start", "step": n, "text": "..."}
      - {"type": "think", "text": "..."}         (推理文本/思考)
      - {"type": "token", "text": "..."}          (模型文本增量
      - {"type": "tool_call", "name": "...", "args": {...}}
      - {"type": "tool_result", "name": "...", "text": "..."}
      - {"type": "error", "text": "..."}
      - {"type": "answer_start"}
      - {"type": "answer_token", "text": "..."}
      - {"type": "done", "answer": "...", "metrics": {...}}
    """
    metrics = LLMMetrics()
    tool_log: List[str] = []
    sources: List[Dict[str, Any]] = []
    reasoning_acc: List[str] = []

    mem = session_store.get(session_id) if session_id else memory
    base_messages = mem.as_messages()  # 只包含历史对话 user/assistant，不含 system

    picked_tools = route_tools(query, images=images, metrics=metrics, top_n=3)
    tool_names = [s.name for s in picked_tools]
    tool_log.append(f"🧭 路由选择工具: {tool_names}")
    yield {"type": "route", "tools": tool_names}
    yield {"type": "step_start", "step": 0, "text": f"🧭 路由选择工具: {tool_names}"}

    if ARK_REASONING:
        tool_log.append(f"🤔 模型推理模式: {ARK_REASONING}")

    # 关键改动：只生成一个 system prompt（工具列表 + 任务边界 + 摘要 + 项目上下文）
    sys_prompt = build_system_prompt_for_query(picked_tools, summary=mem.get_summary())
    answer = ""
    first_error: Optional[str] = None

    # 消息结构：[0] system（唯一的 system 消息） → 历史对话 → 当前用户查询
    messages: List[Dict] = [{"role": "system", "content": sys_prompt}] + \
                           base_messages + \
                           [{"role": "user", "content": query}]

    for step in range(max_steps):
        step_display = step + 1
        yield {"type": "step_start", "step": step_display,
               "text": f"🛠️  第 {step_display} 轮：调用模型中..."}

        # 【关键改动】工具调用轮次使用非流式调用 —— 更快、更可靠、
        # 模型一次返回完整文本，便于可靠地解析工具调用
        ark_result = ark_function_call(messages, metrics, use_tools=True, images=images)
        images = None

        if ark_result.get("error_code"):
            if first_error is None:
                first_error = ark_result.get("user_error") or "模型调用失败"
            answer = "（模型调用失败：" + (ark_result.get("user_error") or "未知错误") + "）"
            yield {"type": "error", "text": answer}
            break

        r = ark_result.get("reasoning", "")
        if r:
            reasoning_acc.append(f"【第 {step_display} 轮 · 推理】\n{r}")
            # 把推理文本 yield 给用户（作为 think 事件，不影响答案流）
            yield {"type": "think", "text": r}

        text = ark_result.get("content", "").strip()
        calls = _extract_tool_calls(text)

        if not calls:
            # 模型没有调用工具 —— 直接用非流式结果作为答案（已经是完整文本）
            # 不再重新流式调用，避免思考过程混入答案
            answer = text
            tool_log.append(f"✅ 第 {step_display} 轮：模型直接给出答案")
            
            yield {"type": "answer_start"}
            yield {"type": "answer_token", "text": answer}
            break

        # 检测到工具调用：只保留干净标签到 messages，避免思考文本污染
        clean_output = _clean_tool_output(text)
        tool_log.append(f"🛠️  第 {step_display} 轮：检测到 {len(calls)} 个工具调用（已去重）")
        messages.append({"role": "assistant", "content": clean_output})

        # 把 content 中标签以外的文本作为"模型思考"yield 出来（不影响答案）
        # 这样用户能看到模型在想什么，但这些文字不会出现在最终答案里
        non_tool_text = text
        for _, _, raw_match in calls:
            non_tool_text = non_tool_text.replace(raw_match, "")
        non_tool_text = non_tool_text.strip().strip("。.,，:：").strip()
        if non_tool_text and len(non_tool_text) > 10:
            reasoning_acc.append(f"【第 {step_display} 轮 · 调用工具前思考】\n{non_tool_text}")
            yield {"type": "think", "text": non_tool_text}

        result_parts: List[str] = []
        for name, args, raw in calls:
            try:
                arg_str = json.dumps(args, ensure_ascii=False)
            except Exception:
                arg_str = str(args)
            tool_log.append(f"   ↳ {name}({arg_str[:80]})")
            yield {"type": "tool_call", "name": name, "args": args}

            piece = dispatch_tool(name, args, metrics, query=query)
            piece = piece.strip() or "(无匹配资料)"
            result_parts.append(f"【工具调用结果 - {name}】\n{piece}")
            tool_log.append(f"   ↩ 返回 {len(piece)} 字符")

            # 展示工具结果前半部分（避免过长）
            display_piece = piece[:500] + ("..." if len(piece) > 500 else "")
            yield {"type": "tool_result", "name": name, "text": display_piece}

            # 自验证
            if name == "file_editor" and args.get("op") in ("write", "append", "replace"):
                verify_output = _auto_verify(args, metrics)
                if verify_output:
                    result_parts.append(f"【自动验证结果】\n{verify_output}")
                    tool_log.append(f"   🔍 自动验证: {verify_output[:80]}...")
                    yield {"type": "tool_result", "name": "auto_verify", "text": verify_output}

        result_block = "<<<TOOL_RESULT>>>\n" + "\n\n---\n\n".join(result_parts) + "\n<<<TOOL_RESULT_END>>>"
        messages.append({"role": "user", "content": result_block})

    else:
        # 用完 max_steps 步，强制总结（使用非流式调用，确保思考和答案完全分开）
        tool_log.append(f"📋 已用完 {max_steps} 轮工具调用，请模型总结")
        yield {"type": "step_start", "step": max_steps + 1, "text": "📋 总结中..."}

        final_result = ark_function_call(
            messages + [{"role": "user",
                        "content": "（请根据以上对话与工具结果，直接给出最终答案。不要再输出工具调用标签。）"}],
            metrics, use_tools=False
        )

        if final_result.get("error_code"):
            if not first_error:
                first_error = final_result.get("user_error") or "总结失败"
            answer = "（总结失败：" + (final_result.get("user_error") or "未知错误") + "）"
        else:
            answer = final_result.get("content", "").strip()
            # reasoning 只记录，不混入答案
            r = final_result.get("reasoning", "")
            if r:
                reasoning_acc.append(f"【总结 · 推理】\n{r}")
                yield {"type": "think", "text": r}

        yield {"type": "answer_start"}
        yield {"type": "answer_token", "text": answer}

    mem.add(query, answer, metrics)
    yield {"type": "done", "answer": answer, "metrics": metrics.dict(),
           "tools": tool_log, "sources": sources,
           "reasoning": "\n\n---\n\n".join(reasoning_acc),
           "error": first_error}


# ==================== Web API ====================
@app.get("/", response_class=HTMLResponse)
def index():
    return CHAT_HTML


@app.post("/send")
async def send_endpoint(req: Request):
    try:
        data = await req.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    msg = (data.get("message") or "").strip()
    session_id = (data.get("session_id") or "").strip() or generate_session_id()
    images = data.get("images") or []
    if not isinstance(images, list):
        images = []

    if not msg and not images:
        resp = JSONResponse({
            "ans": "请输入消息或上传图片后再提问。",
            "metrics": {},
            "tools": [],
            "sources": [],
            "session_id": session_id,
            "error": None,
        })
        resp.set_cookie(key="session_id", value=session_id, max_age=60 * 60 * 24 * 30)
        return resp

    result = run_agent(msg, session_id, images=images)
    logger.info("Round done | prompt=%d comp=%d cost=¥%.4f calls=%d session=%s",
                result["metrics"].get("prompt_tokens", 0), result["metrics"].get("completion_tokens", 0),
                result["metrics"].get("cost_yuan", 0), result["metrics"].get("calls", 0), session_id[:12])

    resp = JSONResponse({
        "ans": result["answer"],
        "metrics": result["metrics"],
        "tools": result["tools"],
        "sources": result["sources"],
        "reasoning": result.get("reasoning", ""),
        "session_id": session_id,
        "error": result.get("error"),
    })
    resp.set_cookie(key="session_id", value=session_id, max_age=60 * 60 * 24 * 30)
    return resp


@app.post("/send_stream")
async def send_stream_endpoint(req: Request):
    try:
        data = await req.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    msg = (data.get("message") or "").strip()
    session_id = (data.get("session_id") or "").strip() or generate_session_id()
    images = data.get("images") or []
    if not isinstance(images, list):
        images = []

    async def event_generator():
        # 先返回 session_id
        yield f"data: {json.dumps({'type': 'session', 'session_id': session_id}, ensure_ascii=False)}\n\n"

        if not msg and not images:
            err = f"data: {json.dumps({'type': 'error', 'text': '请输入消息后再提问。'}, ensure_ascii=False)}\n\n"
            yield err
            yield f"data: {json.dumps({'type': 'done', 'answer': '', 'metrics': {}, 'tools': [], 'sources': [], 'session_id': session_id, 'error': None}, ensure_ascii=False)}\n\n"
            return

        # 同步执行 agent（在事件循环中跑，简化处理）
        final_done = None
        try:
            for event in run_agent_streaming(msg, session_id, images=images):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                if event.get("type") == "done":
                    final_done = event
        except Exception as exc:
            logger.error("流式 agent 异常: %s", exc)
            yield f"data: {json.dumps({'type': 'error', 'text': f'执行异常: {exc}'}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'answer': '', 'metrics': {}, 'tools': [], 'sources': [], 'session_id': session_id, 'error': str(exc)}, ensure_ascii=False)}\n\n"
            return

        logger.info(
            "流式轮次完成 | session=%s", session_id[:12]
        )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ==================== 前端 HTML ====================
CHAT_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="utf-8">
    <title>智能助手</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdn.jsdelivr.net/npm/highlight.js@11.9.0/styles/github.min.css" rel="stylesheet">
    <script src="https://cdn.jsdelivr.net/npm/marked@12.0.2/marked.min.js"></script>
    <script src="https://cdn.jsdelivr.net/npm/highlight.js@11.9.0/lib/highlight.min.js"></script>
    <style>
        body{background:#f0f2f5;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
        .box{max-width:860px;margin:20px auto;background:white;border-radius:16px;overflow:hidden;box-shadow:0 4px 20px rgba(0,0,0,.06)}
        .header{background:linear-gradient(135deg,#667eea,#764ba2);color:white;padding:18px 24px;font-weight:600;font-size:18px}
        .chat{height:560px;overflow-y:auto;padding:20px;background:#fafbfc}
        .msg-row{margin:14px 0;display:flex;flex-direction:column}
        .msg-row.me{align-items:flex-end}
        .msg-row.bot{align-items:flex-start}
        .bubble{padding:10px 14px;border-radius:18px;white-space:pre-wrap;word-break:break-word;line-height:1.65;max-width:82%}
        .msg-row.me .bubble{background:linear-gradient(135deg,#667eea,#764ba2);color:white;border-radius:18px 18px 4px 18px}
        .msg-row.bot .bubble{background:white;border:1px solid #e5e7eb;border-radius:18px 18px 18px 4px}
        .msg-row.me img.user-img{max-width:220px;border-radius:12px;margin-top:4px;display:block}
        .msg-row.bot .bubble img{max-width:380px;border-radius:8px;margin:6px 0}
        .msg-row.bot .bubble pre{background:#f6f8fa;padding:10px 12px;border-radius:8px;overflow-x:auto;font-size:13px;margin:6px 0}
        .msg-row.bot .bubble code{background:#f3f4f6;padding:1px 5px;border-radius:4px;font-size:13px}
        .msg-row.bot .bubble pre code{background:transparent;padding:0}
        .msg-row.bot .bubble table{border-collapse:collapse;margin:6px 0}
        .msg-row.bot .bubble table th,.msg-row.bot .bubble table td{border:1px solid #e5e7eb;padding:4px 8px}
        .meta{color:#888;font-size:12px;margin-top:4px;padding-left:8px}
        .tool-log{background:#f8f9fa;border-left:3px solid #764ba2;padding:6px 10px;margin:4px 0 4px 8px;color:#555;font-size:12px;font-family:ui-monospace,monospace;white-space:pre-wrap;border-radius:4px;max-width:82%}
        .src-wrap{margin:4px 0 4px 8px;max-width:82%}
        .src-toggle{background:#eef2ff;color:#4338ca;border:none;padding:5px 10px;font-size:12px;border-radius:6px;cursor:pointer}
        .src-toggle:hover{background:#e0e7ff}
        .src-list{display:none;margin-top:6px}
        .src-item{background:#fdfdfd;border:1px solid #e5e7eb;border-radius:8px;padding:8px 10px;margin-top:4px;font-size:12px;color:#555}
        .src-item .src-title{font-weight:600;color:#374151}
        .src-item .src-snippet{color:#6b7280;margin-top:3px;white-space:pre-wrap}
        .reasoning-wrap{margin:4px 0 4px 8px;max-width:82%}
        .reasoning-toggle{background:#fef3c7;color:#92400e;border:none;padding:5px 10px;font-size:12px;border-radius:6px;cursor:pointer}
        .reasoning-toggle:hover{background:#fde68a}
        .reasoning-body{display:none;margin-top:6px;background:#fffbeb;border:1px dashed #fbbf24;border-radius:8px;padding:10px;font-size:12px;color:#78350f;white-space:pre-wrap;line-height:1.6}
        .err-bubble{background:#fff1f0!important;color:#b71d1d!important;border:1px solid #ffccc7!important}
        .typing .bubble::after{content:"...";animation:blink 1.2s infinite}
        @keyframes blink{0%,50%{opacity:.2}51%,100%{opacity:1}}
        .input-area{padding:15px;border-top:1px solid #eee}
        .img-preview{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:8px}
        .img-preview .thumb{position:relative;border:1px solid #e5e7eb;border-radius:8px;padding:3px}
        .img-preview .thumb img{width:64px;height:64px;object-fit:cover;border-radius:6px;display:block}
        .img-preview .thumb button{position:absolute;top:-6px;right:-6px;background:#ef4444;color:white;border:none;border-radius:50%;width:20px;height:20px;font-size:12px;line-height:18px;cursor:pointer;padding:0}
        .hint{color:#888;font-size:12px;margin-top:6px;text-align:center}
        .send-row{display:flex;gap:8px;align-items:flex-start}
        .send-row textarea{flex:1;resize:vertical;min-height:70px;max-height:220px}
        .send-row .btns{display:flex;flex-direction:column;gap:6px}
        .send-row button{white-space:nowrap}
    </style>
</head>
<body>
    <div class="box">
        <div class="header">🤖 智能助手（本地知识库 + 多模态 + 工具调用）</div>
        <div class="chat" id="chat"></div>
        <div class="input-area">
            <div class="img-preview" id="imgPreview"></div>
            <div class="send-row">
                <textarea id="msg" class="form-control" placeholder="输入问题，点击发送按钮或按 Enter 发送..." autocomplete="off" rows="3"></textarea>
                <div class="btns">
                    <label class="btn btn-outline-secondary" style="cursor:pointer">
                        📎 图片
                        <input type="file" id="fileInput" accept="image/*" multiple style="display:none">
                    </label>
                    <button onclick="send()" class="btn btn-primary" id="btn">发送</button>
                </div>
            </div>
            <div class="hint">支持多轮对话 · Session 隔离 · Markdown 渲染 · 图片输入 · 引用溯源</div>
        </div>
    </div>
    <script>
        marked.setOptions({
            highlight: function(code, lang){
                try{ if(lang && hljs.getLanguage(lang)) return hljs.highlight(code,{language:lang}).value; }catch(e){}
                try{ return hljs.highlightAuto(code).value; }catch(e){ return code; }
            },
            breaks: true,
            gfm: true
        });
        const chat = document.getElementById("chat");
        const input = document.getElementById("msg");
        const fileInput = document.getElementById("fileInput");
        const imgPreview = document.getElementById("imgPreview");
        let selectedImages = []; // {name, dataUrl}

        let sessionId = localStorage.getItem("session_id") || "";

        // （已移除：Enter 键不再直接触发发送，请点击"发送"按钮或在多行文本编辑区输入）
        // 如果你想恢复回车键发送，把下面这段注释解开：
        // input.addEventListener("keydown", function(e){
        //     if(e.key === "Enter" && !e.shiftKey){
        //         e.preventDefault();
        //         send();
        //     }
        // });
        fileInput.addEventListener("change", function(e){
            const files = Array.from(e.target.files || []);
            files.forEach(f => {
                if(f.size > 5*1024*1024){ alert("图片过大：" + f.name + "（限 5MB）"); return; }
                const reader = new FileReader();
                reader.onload = function(ev){
                    const item = {name: f.name, dataUrl: ev.target.result};
                    selectedImages.push(item);
                    renderPreview();
                };
                reader.readAsDataURL(f);
            });
            fileInput.value = "";
        });
        function renderPreview(){
            imgPreview.innerHTML = "";
            selectedImages.forEach((it, idx) => {
                const div = document.createElement("div");
                div.className = "thumb";
                div.innerHTML = '<img src="' + it.dataUrl + '" alt=""><button title="移除" onclick="removeImg(' + idx + ')">×</button>';
                imgPreview.appendChild(div);
            });
        }
        function removeImg(idx){
            selectedImages.splice(idx, 1);
            renderPreview();
        }
        function scrollBottom(){ chat.scrollTop = chat.scrollHeight; }
        function addUserMsg(text, images){
            const row = document.createElement("div");
            row.className = "msg-row me";
            const b = document.createElement("div");
            b.className = "bubble";
            b.textContent = text || "（图片）";
            row.appendChild(b);
            if(images && images.length){
                images.forEach(im => {
                    const img = document.createElement("img");
                    img.src = im;
                    img.className = "user-img";
                    row.appendChild(img);
                });
            }
            chat.appendChild(row);
            scrollBottom();
        }
        function addBotMsg(htmlText, isError){
            const row = document.createElement("div");
            row.className = "msg-row bot";
            const b = document.createElement("div");
            b.className = "bubble" + (isError ? " err-bubble" : "");
            b.innerHTML = htmlText;
            row.appendChild(b);
            chat.appendChild(row);
            scrollBottom();
            return row;
        }
        function addTyping(){
            const row = document.createElement("div");
            row.className = "msg-row bot typing";
            const b = document.createElement("div");
            b.className = "bubble";
            b.textContent = "正在思考";
            row.appendChild(b);
            chat.appendChild(row);
            scrollBottom();
            return row;
        }
        function addToolLog(logs){
            if(!logs || !logs.length) return;
            const d = document.createElement("div");
            d.className = "tool-log";
            d.textContent = logs.join("\\n");
            chat.appendChild(d);
            scrollBottom();
        }
        function addSources(sources){
            if(!sources || !sources.length) return;
            const wrap = document.createElement("div");
            wrap.className = "src-wrap";
            const btn = document.createElement("button");
            btn.className = "src-toggle";
            btn.textContent = "📖 参考资料（" + sources.length + "）▼";
            const list = document.createElement("div");
            list.className = "src-list";
            sources.forEach(s => {
                const it = document.createElement("div");
                it.className = "src-item";
                const title = document.createElement("div");
                title.className = "src-title";
                title.textContent = "[" + (s.id || "") + "] " + (s.title || "来源");
                const sn = document.createElement("div");
                sn.className = "src-snippet";
                sn.textContent = s.snippet || "";
                it.appendChild(title);
                it.appendChild(sn);
                list.appendChild(it);
            });
            btn.onclick = function(){
                if(list.style.display === "block"){ list.style.display = "none"; btn.textContent = "📖 参考资料（" + sources.length + "）▼"; }
                else { list.style.display = "block"; btn.textContent = "📖 参考资料（" + sources.length + "）▲"; }
            };
            wrap.appendChild(btn);
            wrap.appendChild(list);
            chat.appendChild(wrap);
            scrollBottom();
        }
        function addMeta(metrics){
            if(!metrics) return;
            const m = document.createElement("div");
            m.className = "meta";
            m.textContent = "prompt " + (metrics.prompt_tokens||0) + "t · comp " + (metrics.completion_tokens||0) + "t · cost ¥" + (metrics.cost_yuan||0) + " · calls " + (metrics.calls||0);
            chat.appendChild(m);
            scrollBottom();
        }
        function addReasoning(text){
            if(!text) return;
            const wrap = document.createElement("div");
            wrap.className = "reasoning-wrap";
            const btn = document.createElement("button");
            btn.className = "reasoning-toggle";
            btn.textContent = "🧠 模型推理过程 ▼";
            const body = document.createElement("div");
            body.className = "reasoning-body";
            body.textContent = text;
            btn.onclick = function(){
                if(body.style.display === "block"){ body.style.display = "none"; btn.textContent = "🧠 模型推理过程 ▼"; }
                else { body.style.display = "block"; btn.textContent = "🧠 模型推理过程 ▲"; }
            };
            wrap.appendChild(btn);
            wrap.appendChild(body);
            chat.appendChild(wrap);
            scrollBottom();
        }
        async function send(){
            const btn = document.getElementById("btn");
            const m = input.value.trim();
            if((!m && !selectedImages.length) || btn.disabled) return;

            const imageUrls = selectedImages.map(it => it.dataUrl);
            addUserMsg(m, imageUrls);
            input.value = "";
            const prevImages = selectedImages.slice();
            selectedImages = [];
            renderPreview();

            btn.disabled = true; btn.textContent = "发送中...";
            let botBubble = null;
            let toolSection = null;
            let toolLogDiv = null;
            let thinkSection = null;
            let thinkBody = null;
            let accumulatedAnswer = "";

            try {
                const response = await fetch("/send", {
                    method:"POST",
                    headers:{"Content-Type":"application/json"},
                    body: JSON.stringify({message: m, session_id: sessionId, images: imageUrls})
                });

                const data = await response.json();
                sessionId = data.session_id || sessionId;
                localStorage.setItem("session_id", sessionId);

                // 创建答案气泡
                botBubble = document.createElement("div");
                botBubble.className = "bubble";
                botBubble.innerHTML = marked.parse(data.ans || "（无响应）");
                const row = document.createElement("div");
                row.className = "msg-row bot";
                row.appendChild(botBubble);
                chat.appendChild(row);
                scrollBottom();

                // 显示工具调用日志
                if(data.tools && data.tools.length){
                    toolLogDiv = document.createElement("div");
                    toolLogDiv.className = "msg-row bot tool-log";
                    toolSection = document.createElement("div");
                    toolSection.className = "bubble tool-section";
                    toolSection.innerHTML = '<strong>🛠️ 工作流程</strong><hr style="margin:8px 0;border:none;border-top:1px solid #e5e7eb;">';
                    data.tools.forEach(function(toolLine){
                        const d = document.createElement("div");
                        d.style.cssText = "font-size:12px;color:#6b7280;margin:2px 0;padding:3px 8px;background:#f9fafb;border-radius:6px;";
                        d.textContent = toolLine;
                        toolSection.appendChild(d);
                    });
                    toolLogDiv.appendChild(toolSection);
                    chat.appendChild(toolLogDiv);
                }

                // 显示推理过程
                if(data.reasoning){
                    addReasoning(data.reasoning);
                }

                // 显示参考资料
                if(data.sources && data.sources.length){
                    addSources(data.sources);
                }

                // 显示成本信息
                if(data.metrics){
                    addMeta(data.metrics);
                }

                // 显示错误
                if(data.error){
                    const errRow = document.createElement("div");
                    errRow.className = "msg-row bot";
                    const errB = document.createElement("div");
                    errB.className = "bubble err-bubble";
                    errB.textContent = "⚠️ " + data.error;
                    errRow.appendChild(errB);
                    chat.appendChild(errRow);
                }
            }catch(e){
                addBotMsg("网络错误，请重试。<br><small>" + String(e) + "</small>", true);
            }finally{
                btn.disabled = false; btn.textContent = "发送";
                input.focus();
                scrollBottom();
            }
        }
        input.focus();
    </script>
</body>
</html>
"""




# ==================== 启动 ====================
session_store = SessionStore()


if __name__ == "__main__":
    if not ARK_API_KEY or not MODEL_EP_ID:
        logger.warning("未设置 ARK_API_KEY 或 MODEL_EP_ID 环境变量，请先配置。")
    logger.info("启动 Agent 服务: http://127.0.0.1:8899")
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8899)
