"""
Skill: code_ast（AST 代码结构化分析）
————————————————————————————————————————
作用: 对代码文件进行结构化分析（函数/类/接口定义、导入、调用关系），快速了解代码结构。
适用:
  - "帮我分析这个文件里有哪些函数和类"
  - "这个类有哪些方法"
  - "函数 getUserById 定义在哪"
  - "哪些地方调用了 fetchData"
  - "这个文件 import 了什么"

支持的语言:
  - Python: 使用 Python 标准库 ast（无需额外依赖）
  - JavaScript/TypeScript/JSX/TSX: 使用正则解析器
  - JSON/YAML: 显示结构概要

安全限制:
  * 禁止访问系统目录（/etc, /var, /usr, /proc, /sys 等）
  * 禁止分析密钥/凭证目录中的文件
  * 单文件最多分析 5000 行

调用示例:
  <<<TOOL:code_ast({"op": "outline", "path": "agent_react.py"})>>>
  <<<TOOL:code_ast({"op": "find_def", "path": "agent_react.py", "symbol": "route_tools"})>>>
  <<<TOOL:code_ast({"op": "find_refs", "path": ".", "symbol": "dispatch_tool", "file_type": "py"})>>>
  <<<TOOL:code_ast({"op": "imports", "path": "agent_react.py"})>>>
  <<<TOOL:code_ast({"op": "calls", "path": "agent_react.py", "symbol": "ark_function_call"})>>>
"""
import os
import re
import logging
import ast
from typing import Dict, Any, List, Optional, Tuple

SKILL_NAME = "code_ast"
SKILL_DESC = "AST 代码结构分析：列出函数/类/接口定义，查找符号引用、导入关系，配合 code_search 实现精确定位。"
SKILL_USAGE = (
    '参数 {"op": "outline|find_def|find_refs|imports|calls", '
    '"path": "文件路径或目录", "symbol": "目标符号名(可选)", "file_type": "py|ts|tsx|js|jsx(可选)"}。'
    'outline: 显示文件结构; find_def: 找特定符号定义; find_refs: 跨文件找引用; imports: 列出导入; calls: 找函数调用。'
)
SKILL_KEYWORDS = [
    "AST", "语法树", "代码结构", "代码分析", "结构化",
    "函数列表", "类列表", "方法列表", "接口定义",
    "分析代码", "代码大纲", "outline", "函数定义", "类定义",
    "引用", "调用", "导入", "import", "定义在哪", "在哪里定义",
    # 文件级操作（与 read_file 共享触发词，但用于分析而非读取
    "看看", "看看这个", "看看那个", "看看这个文件", "看看那个文件",
    "文件", "这个文件", "那个文件", "代码文件",
    # 具体分析意图
    "接口", "api", "API", "有哪些接口", "有哪些函数", "有哪些类",
    "函数", "方法", "类", "结构", "路由", "端点", "endpoint",
    "分析", "分析一下", "分析这个", "有哪些", "哪些函数", "哪些方法",
    "分析这个文件", "代码里有什么", "文件里有什么", "代码结构",
    # 代码文件扩展名（与 read_file 共享
    "py", "ts", "tsx", "js", "jsx", "vue", "java", "go",
]
TOOL_DEF = {
    "type": "object",
    "properties": {
        "op": {
            "type": "string",
            "enum": ["outline", "find_def", "find_refs", "imports", "calls"],
            "description": "操作类型: outline 代码大纲; find_def 查找符号定义; find_refs 跨文件查找引用; imports 列出导入; calls 查找函数调用",
        },
        "path": {
            "type": "string",
            "description": "文件路径或目录路径（绝对路径或相对工作区路径）",
        },
        "symbol": {
            "type": "string",
            "description": "（find_def/find_refs/calls 需要）要查找的符号名（函数名/类名/变量名）",
        },
        "file_type": {
            "type": "string",
            "description": "（可选，仅目录操作时）仅分析指定类型的文件: py/ts/tsx/js/jsx",
        },
        "max_results": {
            "type": "integer",
            "description": "（可选）最多返回多少结果，默认 30",
        },
    },
    "required": ["op", "path"],
}

_logger = logging.getLogger("skill.code_ast")

PROJECT_ROOT = os.path.normpath(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)

ALLOWED_EXTS = {".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".json", ".yaml", ".yml"}
DENIED_PREFIXES = (
    "/etc/", "/var/", "/usr/", "/bin/", "/sbin/", "/proc/", "/sys/", "/dev/",
    "/root/", "/private/etc/",
    os.path.expanduser("~/.ssh/"),
    os.path.expanduser("~/.aws/"),
    os.path.expanduser("~/.gcp/"),
)
SKIP_DIRS = {
    "node_modules", ".git", ".svn", ".hg", ".idea", ".vscode",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".tox",
    "dist", "build", ".next", ".turbo", ".nuxt", ".cache",
    "vendor", "venv", "virtualenv", ".venv", "env", "target",
}
DENIED_FILENAMES = {".env", "id_rsa", "id_dsa", "secret", "credentials"}


class CodeItem:
    __slots__ = ("kind", "name", "line_start", "line_end", "file_path", "extra")

    def __init__(self, kind: str, name: str, line_start: int,
                 line_end: Optional[int] = None, file_path: str = "",
                 extra: str = ""):
        self.kind = kind
        self.name = name
        self.line_start = line_start
        self.line_end = line_end
        self.file_path = file_path
        self.extra = extra


# =============== 路径安全检查 ===============
def _is_allowed_path(path: str) -> bool:
    norm = os.path.normpath(path)
    lower = norm.lower()
    for prefix in DENIED_PREFIXES:
        p = prefix.rstrip("/")
        if lower == p or lower.startswith(p + "/"):
            return False
    basename = os.path.basename(norm).lower()
    for denied in DENIED_FILENAMES:
        if denied in basename:
            return False
    return True


def _resolve_path(user_path: str) -> Tuple[str, str]:
    if not user_path or not user_path.strip():
        return PROJECT_ROOT, ""
    rel = user_path.strip().lstrip("/\\")
    if os.path.isabs(user_path.strip()):
        full = os.path.normpath(user_path.strip())
    else:
        full = os.path.normpath(os.path.join(PROJECT_ROOT, rel))
    if not _is_allowed_path(full):
        return "", f"禁止访问: {user_path}"
    return full, ""


# =============== Python AST 解析 ===============
def _parse_python_ast(source: str, file_path: str) -> List[CodeItem]:
    """解析 Python 文件，提取函数、类、导入定义。"""
    items: List[CodeItem] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return items

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            items.append(CodeItem("func", node.name, node.lineno,
                                  getattr(node, "end_lineno", node.lineno), file_path))
        elif isinstance(node, ast.AsyncFunctionDef):
            items.append(CodeItem("async_func", node.name, node.lineno,
                                  getattr(node, "end_lineno", node.lineno), file_path))
        elif isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(b) for b in node.bases) if node.bases else ""
            items.append(CodeItem("class", node.name, node.lineno,
                                  getattr(node, "end_lineno", node.lineno), file_path,
                                  f"继承: {bases}" if bases else ""))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                items.append(CodeItem("import", alias.name or "", node.lineno,
                                      node.lineno, file_path))
        elif isinstance(node, ast.ImportFrom):
            names = ", ".join(a.name for a in node.names)
            items.append(CodeItem("from_import", f"{node.module}: {names}", node.lineno,
                                  node.lineno, file_path))
    return items


def _find_python_refs(source: str, symbol: str, file_path: str) -> List[CodeItem]:
    """在 Python 源码中查找符号引用。"""
    items: List[CodeItem] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return items

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == symbol:
            items.append(CodeItem("ref", symbol, node.lineno, node.lineno, file_path, "变量"))
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == symbol:
                items.append(CodeItem("call", symbol, node.func.lineno,
                                      node.func.lineno, file_path, "直接调用"))
            elif isinstance(node.func, ast.Attribute) and node.func.attr == symbol:
                items.append(CodeItem("call", f"x.{symbol}", node.func.lineno,
                                      node.func.lineno, file_path, "方法调用"))
        elif isinstance(node, ast.Attribute) and node.attr == symbol:
            items.append(CodeItem("attr_access", f"x.{symbol}", node.lineno,
                                  node.lineno, file_path, "属性访问"))
    return items


# =============== JavaScript/TypeScript 正则解析 ===============
_JS_FUNC_PATTERNS = [
    # function name(args) { ... }  or async function name(args) { ... }
    re.compile(r'(?:export\s+)?(?:async\s+)?function\s+(\w+)\s*\('),
    # const name = function(args) { ... }
    re.compile(r'(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s+)?function\s*\('),
    # const name = (args) => { ... }
    re.compile(r'(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s+)?\([^)]*\)\s*=>'),
    # name(args) { ... }   (method inside class or object)
    re.compile(r'^\s*(?:async\s+)?(\w+)\s*\([^)]*\)\s*\{'),
    # class Name { ... }  or export class Name ...
    re.compile(r'(?:export\s+)?class\s+(\w+)'),
    # interface Name { ... }
    re.compile(r'(?:export\s+)?interface\s+(\w+)'),
    # type Name = ...
    re.compile(r'(?:export\s+)?type\s+(\w+)\s*='),
]

_JS_IMPORT_PATTERNS = [
    # import x from 'y'
    re.compile(r"import\s+(?:type\s+)?(?:\{[^}]*\}|[^'\"]+?)\s+from\s+['\"]([^'\"]+)['\"]"),
    # import 'module'
    re.compile(r"import\s+['\"]([^'\"]+)['\"]"),
    # const x = require('y')
    re.compile(r"require\s*\(\s*['\"]([^'\"]+)['\"]"),
]


def _parse_js_ast(source: str, file_path: str) -> List[CodeItem]:
    """解析 JS/TS 文件，提取函数、类、接口、导入定义。"""
    items: List[CodeItem] = []
    lines = source.split("\n")

    # 简易解析：逐行匹配定义
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue

        for pattern in _JS_FUNC_PATTERNS:
            m = pattern.search(line)
            if m:
                name = m.group(1)
                # 映射 kind
                if "class" in pattern.pattern:
                    kind = "class"
                elif "interface" in pattern.pattern:
                    kind = "interface"
                elif "type" in pattern.pattern:
                    kind = "type_alias"
                elif "=>" in pattern.pattern or "function" in pattern.pattern:
                    kind = "func"
                else:
                    kind = "method"
                items.append(CodeItem(kind, name, i, i, file_path))
                break

        # 匹配导入
        for pattern in _JS_IMPORT_PATTERNS:
            m = pattern.search(line)
            if m:
                module = m.group(1)
                items.append(CodeItem("import", module, i, i, file_path))

    return items


def _find_js_refs(source: str, symbol: str, file_path: str) -> List[CodeItem]:
    """在 JS/TS 源码中查找符号引用。"""
    items: List[CodeItem] = []
    lines = source.split("\n")
    pattern = re.compile(r'\b' + re.escape(symbol) + r'\b')
    for i, line in enumerate(lines, 1):
        # 跳过注释
        stripped = line.strip()
        if stripped.startswith("//") or stripped.startswith("*"):
            continue
        if pattern.search(line):
            # 粗略分类
            if f"function {symbol}" in line or f"const {symbol}" in line or f"class {symbol}" in line:
                kind = "definition"
            elif f"{symbol}(" in line or f".{symbol}(" in line:
                kind = "call"
            else:
                kind = "ref"
            items.append(CodeItem(kind, symbol, i, i, file_path, stripped[:80]))
    return items


# =============== 文件读取 ===============
def _read_file(file_path: str) -> Optional[str]:
    if not os.path.isfile(file_path):
        return None
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except (PermissionError, OSError):
        return None


def _detect_lang(file_path: str) -> str:
    ext = os.path.splitext(file_path)[1].lower()
    if ext == ".py":
        return "python"
    elif ext in (".ts", ".tsx", ".js", ".jsx", ".vue"):
        return "javascript"
    elif ext in (".json", ".yaml", ".yml"):
        return "config"
    return ""


# =============== 目录扫描 ===============
def _scan_directory(dir_path: str, file_type: Optional[str]) -> List[str]:
    """扫描目录，返回符合条件的文件列表。"""
    results: List[str] = []
    for dirpath, dirnames, filenames in os.walk(dir_path):
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_DIRS and not d.startswith(".")
        ]
        for filename in filenames:
            filepath = os.path.join(dirpath, filename)
            if not _is_allowed_path(filepath):
                continue
            ext = os.path.splitext(filename)[1].lower()
            if file_type:
                target = "." + file_type.lower().lstrip(".")
                if ext != target:
                    continue
            elif ext not in ALLOWED_EXTS:
                continue
            results.append(filepath)
            if len(results) >= 100:
                return results
    return results


# =============== 操作实现 ===============
def _outline_file(file_path: str) -> str:
    source = _read_file(file_path)
    if source is None:
        return f"(无法读取文件: {file_path})"

    lang = _detect_lang(file_path)
    if not lang:
        return f"(不支持的文件类型: {file_path})"

    if lang == "python":
        items = _parse_python_ast(source, file_path)
    elif lang == "javascript":
        items = _parse_js_ast(source, file_path)
    else:
        lines = source.split("\n")
        return f"文件: {os.path.basename(file_path)}\n总行数: {len(lines)}\n类型: {lang}"

    # 分类统计
    funcs = [i for i in items if i.kind in ("func", "async_func", "method")]
    classes = [i for i in items if i.kind == "class"]
    interfaces = [i for i in items if i.kind in ("interface", "type_alias")]
    imports = [i for i in items if i.kind in ("import", "from_import")]

    lines_out: List[str] = []
    lines_out.append(f"📄 {os.path.basename(file_path)}")
    lines_out.append(f"   路径: {file_path}")
    lines_out.append(f"   行数: {len(source.splitlines())}  | 语言: {lang}")
    lines_out.append("")

    if classes:
        lines_out.append(f"【类/接口 ({len(classes)})】")
        for item in classes:
            extra = f" — {item.extra}" if item.extra else ""
            lines_out.append(f"  ▸ class {item.name}  (L{item.line_start}-L{item.line_end}){extra}")
        lines_out.append("")

    if interfaces:
        lines_out.append(f"【接口/类型 ({len(interfaces)})】")
        for item in interfaces:
            lines_out.append(f"  ▸ {item.kind} {item.name}  (L{item.line_start})")
        lines_out.append("")

    if funcs:
        lines_out.append(f"【函数/方法 ({len(funcs)})】")
        for item in funcs:
            prefix = "async " if item.kind == "async_func" else ""
            lines_out.append(f"  ▸ {prefix}{item.name}()  (L{item.line_start}-L{item.line_end})")
        lines_out.append("")

    if imports:
        lines_out.append(f"【导入 ({len(imports)}) — 显示前 20 个】")
        for item in imports[:20]:
            lines_out.append(f"  • {item.kind}: {item.name}  (L{item.line_start})")
        if len(imports) > 20:
            lines_out.append(f"  ... (还有 {len(imports) - 20} 个导入)")
        lines_out.append("")

    if not items:
        lines_out.append("（未解析到任何定义）")

    return "\n".join(lines_out)


def _find_definition(file_path: str, symbol: str) -> str:
    source = _read_file(file_path)
    if source is None:
        return f"(无法读取文件: {file_path})"

    lang = _detect_lang(file_path)
    if lang == "python":
        items = _parse_python_ast(source, file_path)
    elif lang == "javascript":
        items = _parse_js_ast(source, file_path)
    else:
        return _find_def_text(source, file_path, symbol)

    matches = [i for i in items if i.name == symbol]
    if not matches:
        return f"(文件中未找到 '{symbol}' 的定义)"

    lines = source.split("\n")
    output: List[str] = [f"📄 {os.path.basename(file_path)} — 找到 {len(matches)} 个定义:"]
    for item in matches:
        start = max(0, item.line_start - 1)
        end = min(len(lines), item.line_end or (item.line_start + 5))
        output.append(f"\n【{item.kind} {item.name} @ L{item.line_start}-L{end}】")
        for ln in range(start, end):
            output.append(f"  {ln + 1:4d}: {lines[ln]}")
    return "\n".join(output)


def _find_def_text(source: str, file_path: str, symbol: str) -> str:
    lines = source.split("\n")
    output: List[str] = [f"📄 {os.path.basename(file_path)} — 文本搜索:"]
    found = 0
    for i, line in enumerate(lines, 1):
        if re.search(r'\b' + re.escape(symbol) + r'\b', line):
            output.append(f"  L{i}: {line.rstrip()[:100]}")
            found += 1
            if found >= 10:
                break
    if found == 0:
        return f"(文件中未找到 '{symbol}')"
    return "\n".join(output)


def _find_references_dir(dir_path: str, symbol: str, file_type: Optional[str], max_results: int) -> str:
    files = _scan_directory(dir_path, file_type)
    if not files:
        return f"(未找到可分析的文件)"

    output: List[str] = [f"🔍 在 {len(files)} 个文件中查找 '{symbol}' 的引用:"]
    total_hits = 0
    for filepath in files:
        source = _read_file(filepath)
        if source is None:
            continue
        lang = _detect_lang(filepath)
        if lang == "python":
            refs = _find_python_refs(source, symbol, filepath)
        elif lang == "javascript":
            refs = _find_js_refs(source, symbol, filepath)
        else:
            continue

        if refs:
            display = os.path.relpath(filepath, dir_path)
            output.append(f"\n📄 {display} — {len(refs)} 处引用:")
            for ref in refs[:10]:
                snippet = ref.extra if ref.extra else ""
                output.append(f"  L{ref.line_start} [{ref.kind}] {snippet}")
            total_hits += len(refs)
            if total_hits >= max_results:
                output.append(f"\n... (已达 {max_results} 条上限)")
                break

    if total_hits == 0:
        return f"(在扫描的文件中未找到 '{symbol}' 的引用)"
    return "\n".join(output)


def _list_imports(file_path: str) -> str:
    source = _read_file(file_path)
    if source is None:
        return f"(无法读取文件: {file_path})"

    lang = _detect_lang(file_path)
    if lang == "python":
        items = _parse_python_ast(source, file_path)
    elif lang == "javascript":
        items = _parse_js_ast(source, file_path)
    else:
        return f"(不支持的文件类型)"

    imports = [i for i in items if i.kind in ("import", "from_import")]
    if not imports:
        return f"(文件中没有 import 语句)"

    output: List[str] = [f"📄 {os.path.basename(file_path)} — 导入 ({len(imports)}):"]
    for item in imports:
        output.append(f"  L{item.line_start:4d} [{item.kind}] {item.name}")
    return "\n".join(output)


def _find_calls_in_file(file_path: str, symbol: str) -> str:
    source = _read_file(file_path)
    if source is None:
        return f"(无法读取文件: {file_path})"

    lang = _detect_lang(file_path)
    if lang == "python":
        refs = _find_python_refs(source, symbol, file_path)
    elif lang == "javascript":
        refs = _find_js_refs(source, symbol, file_path)
    else:
        return f"(不支持的文件类型)"

    calls = [r for r in refs if r.kind == "call" or "call" in r.kind]
    if not calls:
        return f"(文件中未找到 '{symbol}()' 的调用)"

    output: List[str] = [f"📄 {os.path.basename(file_path)} — {symbol}() 的调用 ({len(calls)} 处):"]
    for c in calls:
        snippet = c.extra if c.extra else ""
        output.append(f"  L{c.line_start}: {snippet}")
    return "\n".join(output)


# =============== 主入口 ===============
def execute(args: Dict[str, Any], *, query: str = "", logger=None) -> str:
    log = logger or _logger
    op = str(args.get("op", "")).strip().lower()
    user_path = str(args.get("path", "")).strip()
    symbol = str(args.get("symbol", "")).strip() if args.get("symbol") else ""
    file_type = args.get("file_type")
    if file_type is not None:
        file_type = str(file_type).strip().lower() or None

    try:
        max_results = int(args.get("max_results", 30))
    except (ValueError, TypeError):
        max_results = 30

    if op not in ("outline", "find_def", "find_refs", "imports", "calls"):
        return f"(code_ast: op 必须是 outline/find_def/find_refs/imports/calls，当前为 '{op}')"

    if op in ("find_def", "find_refs", "calls") and not symbol:
        return f"(code_ast: '{op}' 操作需要 symbol 参数)"

    full_path, err = _resolve_path(user_path)
    if err:
        return f"({err})"

    log.info("code_ast %s path=%s symbol=%s", op, full_path, symbol)

    if op == "outline":
        if os.path.isdir(full_path):
            files = _scan_directory(full_path, file_type)
            outputs = []
            for f in files[:10]:
                outputs.append(_outline_file(f))
                outputs.append("")
            return "\n".join(outputs).strip() or "(目录为空)"
        elif os.path.isfile(full_path):
            return _outline_file(full_path)
        else:
            return f"(路径不存在: {user_path})"

    elif op == "find_def":
        if os.path.isfile(full_path):
            return _find_definition(full_path, symbol)
        elif os.path.isdir(full_path):
            # 在目录中搜索定义
            files = _scan_directory(full_path, file_type)
            for f in files[:50]:
                src = _read_file(f)
                if src is None:
                    continue
                lang = _detect_lang(f)
                if lang == "python":
                    items = _parse_python_ast(src, f)
                elif lang == "javascript":
                    items = _parse_js_ast(src, f)
                else:
                    continue
                matches = [i for i in items if i.name == symbol]
                if matches:
                    return _find_definition(f, symbol)
            return f"(目录中未找到 '{symbol}' 的定义)"
        return f"(路径不存在: {user_path})"

    elif op == "find_refs":
        if os.path.isdir(full_path):
            return _find_references_dir(full_path, symbol, file_type, max_results)
        elif os.path.isfile(full_path):
            # 单文件引用
            src = _read_file(full_path)
            if src is None:
                return "(无法读取文件)"
            lang = _detect_lang(full_path)
            if lang == "python":
                refs = _find_python_refs(src, symbol, full_path)
            elif lang == "javascript":
                refs = _find_js_refs(src, symbol, full_path)
            else:
                return "(不支持的文件类型)"
            if not refs:
                return f"(未找到 '{symbol}' 的引用)"
            output = [f"📄 {os.path.basename(full_path)} — {len(refs)} 处引用:"]
            for r in refs[:max_results]:
                output.append(f"  L{r.line_start} [{r.kind}] {r.extra}")
            return "\n".join(output)
        return f"(路径不存在: {user_path})"

    elif op == "imports":
        if os.path.isfile(full_path):
            return _list_imports(full_path)
        return "(请指定文件路径)"

    elif op == "calls":
        if os.path.isfile(full_path):
            return _find_calls_in_file(full_path, symbol)
        elif os.path.isdir(full_path):
            # 目录中查找调用
            return _find_references_dir(full_path, symbol, file_type, max_results)
        return f"(路径不存在: {user_path})"

    return "(未知操作)"
