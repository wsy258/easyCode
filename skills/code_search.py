"""
Skill: code_search（代码搜索与查找）
————————————————————————————————————————
作用：在项目代码库中快速搜索内容和查找文件，支持文件名匹配、内容正则匹配。
适用：
  - "帮我找到 handleSubmit 函数的定义"
  - "哪些文件里引用了 AUTH_TOKEN？"
  - "项目里有哪些 .tsx 文件？"
  - "App.tsx 在哪个目录下？"

安全限制：
  * 禁止搜索系统目录（/etc, /var, /usr, /proc, /sys 等）
  * 禁止搜索密钥目录（~/.ssh, ~/.aws, ~/.kube 等）
  * 禁止搜索二进制文件和敏感文件（.env, *.pem, *.key 等）
  * 单次最多返回 MAX_RESULTS 条匹配，避免 token 爆炸

调用示例：
  <<<TOOL:code_search({"op": "grep", "pattern": "handleSubmit", "path": "/Users/bytedance/my_kb"})>>>
  <<<TOOL:code_search({"op": "grep", "pattern": "def route", "path": ".", "file_type": "py"})>>>
  <<<TOOL:code_search({"op": "grep", "pattern": "import.*router", "path": ".", "file_type": "tsx"})>>>
  <<<TOOL:code_search({"op": "find", "pattern": "App.tsx", "path": "."})>>>
  <<<TOOL:code_search({"op": "find", "pattern": "*.test.*", "path": "/Users/bytedance/my_kb"})>>>
"""
import os
import re
import logging
from typing import Dict, Any, List, Optional, Tuple

SKILL_NAME = "code_search"
SKILL_DESC = "在指定目录下搜索代码内容（按关键词/正则匹配所有文件）。当你不知道具体文件路径时，应该先调用它来定位相关文件。支持按文件类型过滤。"
SKILL_USAGE = (
    'grep模式: op="grep", pattern="关键词或正则", path="目录路径", file_type="ts|js|py|...", max_results=20;'
    'find模式: op="find", pattern="文件名通配符如 *.ts", path="目录路径";'
    ' 调用格式: <<<TOOL:code_search({"op": "grep", "pattern": "...", "path": "/path/to/dir", "file_type": "ts"})>>>'
)
SKILL_KEYWORDS = [
    # 动作类
    "搜索", "查找", "搜索代码", "代码搜索", "查找文件", "文件查找",
    "检索", "搜一下", "在哪", "在哪里", "定位",
    # 方法类
    "grep", "ripgrep", "find", "搜索文件", "搜索内容",
    # 技术类
    "函数定义", "类定义", "import", "引用", "调用", "匹配",
    # 常用搜索意图（扩展：与 read_file 共享触发词
    "哪些文件", "哪个文件", "找到", "找出",
    # 触发词：让"看看+分析意图"也能命中
    "看看", "看看这个", "看看那个", "看看这个文件",
    "文件", "这个文件", "那个文件", "代码文件", "里面有", "里面的",
    "接口", "api", "API", "函数", "方法", "路由", "端点", "endpoint",
    "py", "ts", "tsx", "js", "jsx", "vue", "java", "go",
    "有哪些", "哪些函数", "哪些接口", "哪些方法",
]
TOOL_DEF = {
    "type": "object",
    "properties": {
        "op": {
            "type": "string",
            "enum": ["grep", "find"],
            "description": "操作类型：grep 搜索文件内容；find 搜索文件名",
        },
        "pattern": {
            "type": "string",
            "description": "搜索关键词（grep: 支持正则；find: 支持通配符 *）",
        },
        "path": {
            "type": "string",
            "description": "要搜索的目录路径（绝对路径或相对工作区的相对路径）。默认当前工作目录",
        },
        "file_type": {
            "type": "string",
            "description": "（可选）文件类型过滤：py/ts/tsx/js/jsx/vue/css/json/yaml/yml/md/go/rs/java/kt 等。默认所有文本文件",
        },
        "max_results": {
            "type": "integer",
            "description": "（可选）最多返回多少条匹配结果。默认 20",
        },
        "case_sensitive": {
            "type": "boolean",
            "description": "（可选）是否区分大小写。默认 false",
        },
    },
    "required": ["op", "pattern"],
}

_logger = logging.getLogger("skill.code_search")

# 工作区根目录
PROJECT_ROOT = os.path.normpath(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)

# 允许的文件扩展名（文本文件）
ALLOWED_EXTS = {
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".vue", ".css", ".scss", ".html",
    ".json", ".yaml", ".yml", ".toml", ".ini", ".md", ".txt", ".go", ".rs",
    ".java", ".kt", ".swift", ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php",
    ".sh", ".bash", ".zsh", ".sql", ".lua", ".r", ".m", ".mm",
}

# 禁止访问的路径前缀
DENIED_PREFIXES = (
    "/etc/", "/var/", "/usr/", "/bin/", "/sbin/",
    "/lib/", "/lib32/", "/lib64/", "/libx32/", "/opt/",
    "/proc/", "/sys/", "/dev/", "/boot/", "/tmp/", "/run/", "/mnt/", "/media/",
    "/root/", "/private/etc/",
    os.path.expanduser("~/.ssh/"),
    os.path.expanduser("~/.aws/"),
    os.path.expanduser("~/.gcp/"),
    os.path.expanduser("~/.kube/"),
    os.path.expanduser("~/.gnupg/"),
    os.path.expanduser("~/.config/gcloud/"),
    os.path.expanduser("~/.docker/"),
    "/.ssh/", "/.aws/", "/.gcp/", "/.kube/", "/.gnupg/",
)

# 禁止的文件名/目录名
DENIED_FILENAMES = {
    ".env", ".pem", ".key", ".p12", ".pfx", ".cer", ".crt",
    "id_rsa", "id_dsa", "id_ed25519", "id_ecdsa",
    "credentials", "secret", "secrets", "access_token", "token",
}

# 跳过的目录（如 node_modules, .git 等）
SKIP_DIRS = {
    "node_modules", ".git", ".svn", ".hg", ".idea", ".vscode",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".tox",
    "dist", "build", ".next", ".turbo", ".nuxt", ".cache",
    "vendor", "venv", "virtualenv", ".venv", "env",
    "target", "out", "coverage", ".DS_Store",
}

MAX_RESULTS = 20
MAX_FILES_SCAN = 5000  # 最多扫描多少文件


def _is_allowed_path(path: str) -> bool:
    norm = os.path.normpath(path)
    lower = norm.lower()
    for prefix in DENIED_PREFIXES:
        p = prefix.rstrip("/")
        if lower == p or lower.startswith(p + "/"):
            return False

    parts = lower.split(os.sep)
    for part in parts:
        if part in {".ssh", ".aws", ".gcp", ".kube", ".gnupg", ".docker"}:
            return False

    # 检查路径中是否包含拒绝文件名
    basename = os.path.basename(norm).lower()
    for denied in DENIED_FILENAMES:
        if denied in basename:
            return False

    return True


def _resolve_path(user_path: str) -> Tuple[str, str]:
    rel = user_path.strip().lstrip("/\\")
    if not rel:
        return PROJECT_ROOT, ""

    if os.path.isabs(user_path.strip()):
        full = os.path.normpath(user_path.strip())
    else:
        full = os.path.normpath(os.path.join(PROJECT_ROOT, rel))

    if not _is_allowed_path(full):
        return "", f"禁止访问该路径: {user_path}"

    return full, ""


def _should_skip_file(filepath: str, file_type: Optional[str]) -> bool:
    ext = os.path.splitext(filepath)[1].lower()

    if file_type:
        target_ext = "." + file_type.lower().lstrip(".")
        if ext != target_ext:
            return True

    if ext and ext not in ALLOWED_EXTS:
        return True

    basename = os.path.basename(filepath).lower()
    for denied in DENIED_FILENAMES:
        if denied in basename:
            return True

    return False


def _grep(pattern: str, root_dir: str, file_type: Optional[str],
          max_results: int, case_sensitive: bool) -> str:
    try:
        flags = 0 if case_sensitive else re.IGNORECASE
        compiled = re.compile(pattern, flags)
    except re.error as e:
        return f"(正则表达式无效: {e})"

    results: List[str] = []
    scanned = 0
    matched_files = 0
    total_matches = 0

    for dirpath, dirnames, filenames in os.walk(root_dir):
        # 过滤掉跳过的目录（in-place 修改）
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_DIRS and not d.startswith(".")
        ]

        for filename in filenames:
            if scanned >= MAX_FILES_SCAN:
                break
            filepath = os.path.join(dirpath, filename)

            if _should_skip_file(filepath, file_type):
                continue

            try:
                scanned += 1
                with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()

                file_matches: List[str] = []
                for line_num, line in enumerate(lines, 1):
                    if compiled.search(line):
                        line_stripped = line.rstrip("\n").rstrip("\r")
                        # 限制单行输出长度
                        if len(line_stripped) > 200:
                            line_stripped = line_stripped[:200] + "..."
                        file_matches.append(f"  L{line_num}: {line_stripped}")

                        total_matches += 1
                        if total_matches >= max_results:
                            break

                if file_matches:
                    matched_files += 1
                    try:
                        display = os.path.relpath(filepath, root_dir)
                    except ValueError:
                        display = filepath
                    results.append(f"📄 {display}")
                    results.extend(file_matches)

                    if total_matches >= max_results:
                        break

            except (PermissionError, OSError):
                continue

        if total_matches >= max_results:
            break

    if not results:
        return f"(未在 {os.path.basename(root_dir)} 中找到匹配 '{pattern}' 的内容。已扫描 {scanned} 个文件)"

    header = f"找到 {total_matches} 处匹配（共 {matched_files} 个文件，扫描 {scanned} 个文件）"
    if total_matches >= max_results:
        header += f"（已达 max_results={max_results} 上限，可能还有更多结果）"
    return header + "\n\n" + "\n".join(results)


def _find(pattern: str, root_dir: str, file_type: Optional[str],
          max_results: int, case_sensitive: bool) -> str:
    if "*" in pattern or "?" in pattern:
        regex_pat = "^" + pattern.replace("*", ".*").replace("?", ".") + "$"
        compiled = re.compile(regex_pat, re.IGNORECASE if not case_sensitive else 0)
    else:
        compiled = None

    matches: List[str] = []
    scanned = 0

    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_DIRS and not d.startswith(".")
        ]

        for filename in filenames:
            if scanned >= MAX_FILES_SCAN:
                break

            filepath = os.path.join(dirpath, filename)
            if not _is_allowed_path(filepath):
                continue

            ext = os.path.splitext(filename)[1].lower()
            if file_type:
                target_ext = "." + file_type.lower().lstrip(".")
                if ext != target_ext:
                    continue
            elif ext and ext not in ALLOWED_EXTS:
                continue

            if compiled:
                matched = compiled.search(filename)
            else:
                matched = (pattern in filename) if case_sensitive else (pattern.lower() in filename.lower())

            if matched:
                try:
                    display = os.path.relpath(filepath, root_dir)
                except ValueError:
                    display = filepath
                matches.append(f"📄 {display}")

                if len(matches) >= max_results:
                    break

    if not matches:
        return f"(未找到文件名匹配 '{pattern}' 的文件)"

    header = f"找到 {len(matches)} 个匹配文件"
    if len(matches) >= max_results:
        header += f"（已达 max_results={max_results} 上限，可能还有更多）"
    return header + "\n\n" + "\n".join(matches)


def execute(args: Dict[str, Any], *, query: str = "", logger=None) -> str:
    log = logger or _logger
    op = str(args.get("op", "")).strip().lower()
    pattern = str(args.get("pattern", "")).strip()
    user_path = str(args.get("path", "")).strip() or "."
    file_type = args.get("file_type")
    if file_type is not None:
        file_type = str(file_type).strip().lower() or None

    try:
        max_results = int(args.get("max_results", MAX_RESULTS))
    except (ValueError, TypeError):
        max_results = MAX_RESULTS
    max_results = min(max(1, max_results), 50)

    case_sensitive = args.get("case_sensitive", False)

    if op not in {"grep", "find"}:
        return f"(code_search: op 必须是 'grep' 或 'find'，当前为 '{op}')"
    if not pattern:
        return "(code_search: 缺少 pattern 参数)"

    full_path, err = _resolve_path(user_path)
    if err:
        return f"(路径不合法: {err})"

    if not os.path.isdir(full_path):
        return f"(目录不存在: {user_path})"

    log.info("code_search %s pattern='%s' in %s (type=%s, max=%d)",
             op, pattern, full_path, file_type, max_results)

    if op == "grep":
        return _grep(pattern, full_path, file_type, max_results, case_sensitive)
    else:  # find
        return _find(pattern, full_path, file_type, max_results, case_sensitive)
