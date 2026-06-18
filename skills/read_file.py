"""
Skill: read_file（读取本地文件）
————————————————————————————————————————
作用：在本机安全范围内读取文本文件内容或列出目录，供模型引用作答。
适用：用户问"帮我看看 xxx.py 里写了什么"或"列出某个目录的内容"之类的问题。

安全限制：
  * 禁止访问系统目录（/etc, /var, /usr, /bin, /sbin, /proc, /sys, /dev 等）
  * 禁止访问常见密钥/凭证目录（~/.ssh, ~/.aws, ~/.gcp, ~/.kube, ~/.gnupg 等）
  * 禁止读取敏感文件（.env, *.pem, *.key, credentials, id_rsa 等）
  * 只允许读取文本文件（按扩展名白名单）
  * 不允许通过符号链接逃逸到非用户目录
  * 单文件最多读取 MAX_READ_BYTES 字节，避免 token 爆炸

调用示例：
  <<<TOOL:read_file({"op": "read", "path": "/Users/bytedance/Downloads/灯火/apps/admin/src/App.tsx"})>>>
  <<<TOOL:read_file({"op": "read", "path": "agent_react.py"})>>>
  <<<TOOL:read_file({"op": "read", "path": "agent_react.py", "offset": 50000})>>>
  <<<TOOL:read_file({"op": "read", "path": "agent_react.py", "offset": 50000, "limit": 30000})>>>
  <<<TOOL:read_file({"op": "list", "path": "/Users/bytedance/Downloads/灯火/apps"})>>>
  <<<TOOL:read_file({"op": "list", "path": "."})>>>
"""
import os
import logging
from typing import Dict, Any, List

SKILL_NAME = "read_file"
SKILL_DESC = "读取已知路径的单个文件内容，或列出目录下的文件。只有当你已经知道具体的文件路径时使用。"
SKILL_USAGE = (
    'read模式: op="read", path="/absolute/path/to/file";'
    'list模式: op="list", path="/absolute/path/to/dir";'
    ' 调用格式: <<<TOOL:read_file({"op": "read", "path": "/path/to/file"})>>>'
)
SKILL_KEYWORDS = [
    # 操作类
    "读取", "查看", "读", "显示", "列出", "列表", "目录", "文件",
    # 对象类
    "代码", "源代码", "文件内容", "配置文件", "代码文件",
    # 具体操作词（出现在用户请求中的常见词）
    "看看", "看一下", "查一下", "查看一下",
    # 技术词
    "tsx", "ts", "jsx", "js", "py", "json", "yaml", "yml",
]
TOOL_DEF = {
    "type": "object",
    "properties": {
        "op": {
            "type": "string",
            "enum": ["read", "list"],
            "description": "操作类型：read 读取文件内容，list 列出目录内容",
        },
        "path": {
            "type": "string",
            "description": "要读取的文件路径或要列出的目录路径（绝对路径或相对工作区根目录的相对路径）",
        },
        "offset": {
            "type": "integer",
            "description": "（可选，仅 op=read）从文件第几个字节开始读取，默认 0。用于分段读取大文件",
        },
        "limit": {
            "type": "integer",
            "description": "（可选，仅 op=read）最多读取多少字节，默认 50000。单次最多 100000",
        },
    },
    "required": ["op", "path"],
}

_logger = logging.getLogger("skill.read_file")

# 工作区根目录（当前项目根），作为相对路径的基准
PROJECT_ROOT = os.path.normpath(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
WORKSPACE_ROOT = os.path.normpath(os.environ.get("WORKSPACE_ROOT", PROJECT_ROOT))

# 允许读取的文件扩展名（文本文件）
ALLOWED_EXTS = {
    # 文档类
    ".md", ".txt", ".json", ".log", ".rst", ".csv", ".tsv",
    # 前端
    ".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte",
    ".css", ".scss", ".sass", ".less", ".html", ".htm", ".xml",
    # 后端 & 脚本
    ".py", ".pyi", ".go", ".rs", ".java", ".kt", ".swift", ".c", ".h",
    ".cpp", ".hpp", ".cs", ".rb", ".php", ".sh", ".bash", ".zsh",
    # 配置
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".ini", ".env.example",
    # 其他文本格式
    ".sql", ".lua", ".r", ".m", ".mm", ".proto", ".graphql", ".gql",
    # 富文文件（特殊处理）
    ".pdf", ".docx",
}

# 禁止访问的路径前缀（这些是系统/敏感目录）
DENIED_PREFIXES = (
    # 系统核心目录
    "/etc/", "/var/", "/usr/", "/bin/", "/sbin/",
    "/lib/", "/lib32/", "/lib64/", "/libx32/", "/opt/",
    "/proc/", "/sys/", "/dev/", "/boot/",
    # 临时 & 运行目录
    "/tmp/", "/run/", "/mnt/", "/media/",
    # 根管理员目录
    "/root/", "/private/etc/",
    # 凭证 / 密钥类目录前缀（在 home 目录下也禁止）
    os.path.expanduser("~/.ssh/"),
    os.path.expanduser("~/.aws/"),
    os.path.expanduser("~/.gcp/"),
    os.path.expanduser("~/.kube/"),
    os.path.expanduser("~/.gnupg/"),
    os.path.expanduser("~/.config/gcloud/"),
    os.path.expanduser("~/.aws/"),
    os.path.expanduser("~/.npmrc"),
    os.path.expanduser("~/.docker/"),
    os.path.expanduser("~/.netrc"),
    os.path.expanduser("~/.zsh_history"),
    os.path.expanduser("~/.bash_history"),
    "/.ssh/", "/.aws/", "/.gcp/", "/.kube/", "/.gnupg/",
)

# 禁止访问的文件名（包含这些子串的文件名将被拒绝）
DENIED_FILENAMES = (
    ".env", ".env.local", ".env.prod", ".env.dev",
    "id_rsa", "id_dsa", "id_ed25519", "id_ecdsa",
    ".pem", ".key", ".p12", ".pfx", ".cer", ".crt",
    "credentials", "secret", "secrets", "access_token",
    ".npmrc", ".docker/config.json", ".netrc",
    "token", "passwd", "shadow",
)

MAX_READ_BYTES = 50000  # 单次默认最多读取 50KB
MAX_LIMIT_BYTES = 100000  # 单次绝对上限 100KB
MAX_PDF_PAGES = 15


def _read_plain_text(fpath: str, offset: int = 0, limit: int = MAX_READ_BYTES) -> str:
    """读取纯文本文件，支持 offset/limit 分段读取。"""
    limit = min(limit, MAX_LIMIT_BYTES)
    with open(fpath, "r", encoding="utf-8", errors="replace") as f:
        if offset > 0:
            f.seek(offset)
        return f.read(limit)


def _read_pdf(fpath: str) -> str:
    try:
        from langchain_community.document_loaders import PyPDFLoader
    except Exception:
        return "（缺少 pypdf 依赖: pip install pypdf）"
    try:
        loader = PyPDFLoader(fpath)
        pages = loader.load()
    except Exception as e:
        return f"（PDF 解析失败: {e}）"

    parts = []
    total = 0
    for idx, page in enumerate(pages[:MAX_PDF_PAGES], 1):
        txt = (page.page_content or "").strip()
        if not txt:
            continue
        header = f"—— 第 {idx} 页 ——\n"
        if total + len(header) + len(txt) > MAX_READ_BYTES:
            left = max(0, MAX_READ_BYTES - total - len(header))
            parts.append(header + txt[:left])
            total = MAX_READ_BYTES
            break
        parts.append(header + txt)
        total += len(header) + len(txt)
    if not parts:
        return "（PDF 内容为空或解析失败）"
    tail = ""
    pages_count = len(pages)
    if pages_count > MAX_PDF_PAGES or total >= MAX_READ_BYTES:
        tail = "\n（PDF 共 {p} 页，当前读取前 {n} 页或前 {b} 字节）".format(
            p=pages_count, n=MAX_PDF_PAGES, b=MAX_READ_BYTES,
        )
    return "\n\n".join(parts) + tail


def _read_docx(fpath: str) -> str:
    try:
        from langchain_community.document_loaders import Docx2txtLoader
    except Exception:
        return "（缺少 python-docx 依赖: pip install python-docx）"
    try:
        loader = Docx2txtLoader(fpath)
        docs = loader.load()
        text = "\n\n".join([d.page_content or "" for d in docs if (d.page_content or "").strip()])
    except Exception as e:
        return f"（DOCX 解析失败: {e}）"
    if len(text) > MAX_READ_BYTES:
        text = text[:MAX_READ_BYTES] + "\n（文件较大，已截前 {b} 字节）".format(b=MAX_READ_BYTES)
    return text or "（DOCX 内容为空或解析失败）"


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024 or unit == "MB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}{unit}"
        n /= 1024
    return f"{n}B"


def _is_allowed_path(full_path: str) -> (bool, str):
    """检查路径是否在允许访问的范围内。返回 (是否允许, 拒绝原因)。"""
    try:
        norm_path = os.path.normpath(full_path)
        lower_path = norm_path.lower()
        filename = os.path.basename(norm_path).lower()

        # 1. 禁止的路径前缀（同时检查路径本身和路径+斜杠）
        # 例如 /etc 也应该被匹配到（它不以 /etc/ 结尾）
        for prefix in DENIED_PREFIXES:
            p = prefix.lower().rstrip("/")
            # 精确等于该目录，或以该目录+斜杠开头
            if lower_path == p or lower_path.startswith(p + "/"):
                return False, f"禁止访问系统目录: {prefix.rstrip('/')}"

        # 2. 路径中包含敏感目录名
        path_parts = lower_path.split(os.sep)
        sensitive_dirs = {".ssh", ".aws", ".gcp", ".kube", ".gnupg", ".docker", "private", "secrets"}
        for part in path_parts:
            if part in sensitive_dirs:
                return False, f"禁止访问敏感目录: {part}"

        # 3. 禁止的文件名（精确匹配）
        for denied in DENIED_FILENAMES:
            if denied in filename:
                return False, f"禁止访问敏感文件: {denied}"

        # 4. 禁止读取文件开头为 "." 的隐藏配置文件（除 .env.example 外）
        if filename.startswith(".") and filename not in {".env.example"}:
            # 对以 . 开头的隐藏文件做更严格的限制
            restricted = {".env", ".pem", ".key", ".p12", ".pfx", ".cer", ".crt"}
            ext = os.path.splitext(filename)[1]
            if filename in restricted or ext in restricted:
                return False, f"禁止访问隐藏配置文件: {filename}"

        # 5. 符号链接检查：确保解析后不指向系统目录
        try:
            real_path = os.path.realpath(norm_path)
            lower_real = real_path.lower()
            for prefix in DENIED_PREFIXES:
                p = prefix.lower().rstrip("/")
                if lower_real == p or lower_real.startswith(p + "/"):
                    return False, f"符号链接指向禁止目录: {prefix.rstrip('/')}"
        except OSError:
            pass

        return True, ""
    except Exception as e:
        return False, f"路径检查出错: {e}"


def _resolve_path(user_path: str) -> (str, str):
    """解析用户提供的路径为绝对路径。返回 (full_path, 错误信息)。"""
    rel = user_path.strip().lstrip("/\\")
    if not rel:
        return "", "路径不能为空"

    # 如果用户给的是绝对路径，直接用
    if os.path.isabs(user_path.strip()):
        full_path = os.path.normpath(user_path.strip())
    else:
        # 相对工作区根目录
        full_path = os.path.normpath(os.path.join(WORKSPACE_ROOT, rel))

    # 安全检查
    allowed, reason = _is_allowed_path(full_path)
    if not allowed:
        return "", reason

    return full_path, ""


def _list_directory(dir_path: str) -> str:
    """列出目录内容"""
    # 先检查目录本身是否在允许范围内
    allowed, reason = _is_allowed_path(dir_path)
    if not allowed:
        return f"(禁止访问该目录: {reason})"

    try:
        entries = sorted(os.listdir(dir_path))
    except PermissionError:
        return "(无权限访问该目录)"
    except FileNotFoundError:
        return "(目录不存在)"

    items: List[str] = []
    file_count = 0
    dir_count = 0
    skipped = 0

    for name in entries:
        # 跳过隐藏文件和目录
        if name.startswith("."):
            skipped += 1
            continue

        child = os.path.join(dir_path, name)

        # 安全检查（不进入敏感子目录）
        allowed, _ = _is_allowed_path(child)
        if not allowed:
            skipped += 1
            continue

        try:
            if os.path.isdir(child):
                items.append(f"📁 {name}/")
                dir_count += 1
            else:
                ext = os.path.splitext(name)[1].lower()
                if ext and ext not in ALLOWED_EXTS:
                    # 对于非文本文件，只显示文件信息不显示内容
                    size = os.path.getsize(child)
                    items.append(f"📄 {name}  (非文本, {_human_size(size)})")
                else:
                    size = os.path.getsize(child)
                    items.append(f"📄 {name}  ({_human_size(size)})")
                file_count += 1
        except OSError:
            items.append(f"❓ {name}  (无法访问)")

    try:
        rel = os.path.relpath(dir_path, WORKSPACE_ROOT)
        if rel.startswith(".."):
            rel = dir_path
    except ValueError:
        rel = dir_path

    header = f"目录: {rel}（共 {dir_count} 个子目录，{file_count} 个文件"
    if skipped > 0:
        header += f"，已跳过 {skipped} 个隐藏/敏感条目"
    header += "）\n——————————————————\n"

    if items:
        if len(items) > 150:
            items = items[:150]
            items.append("... (目录内容过多，已截断)")
        return header + "\n".join(items)
    else:
        return header + "（空目录或无权限访问的条目）"


def execute(args: Dict[str, Any], *, query: str = "", logger=None) -> str:
    log = logger or _logger
    op = str(args.get("op", "")).strip().lower()
    user_path = str(args.get("path", "")).strip()

    # 验证操作类型
    if op not in {"read", "list"}:
        return f"(read_file: op 必须是 'read' 或 'list'，当前为 '{op}')"

    # 验证路径
    if not user_path:
        return "(read_file: 缺少 path 参数)"

    # 解析并安全检查路径
    full_path, err = _resolve_path(user_path)
    if err:
        return f"(路径不合法: {err})"

    if op == "list":
        if not os.path.exists(full_path):
            return f"(目录不存在: {user_path})"
        if not os.path.isdir(full_path):
            return f"(路径不是目录: {user_path})"
        return _list_directory(full_path)

    elif op == "read":
        if not os.path.exists(full_path):
            return f"(文件不存在: {user_path})"
        if not os.path.isfile(full_path):
            return f"(路径不是文件: {user_path})"

        # 检查文件扩展名
        ext = os.path.splitext(full_path)[1].lower()
        if ext and ext not in ALLOWED_EXTS:
            return (
                f"(不支持的文件类型: {ext}，"
                f"支持的类型: {', '.join(sorted(ALLOWED_EXTS))})"
            )

        # 解析 offset / limit
        offset = int(args.get("offset", 0))
        limit = int(args.get("limit", MAX_READ_BYTES))
        if offset < 0:
            offset = 0
        if limit <= 0:
            limit = MAX_READ_BYTES
        limit = min(limit, MAX_LIMIT_BYTES)

        try:
            size = os.path.getsize(full_path)

            if ext == ".pdf":
                content = _read_pdf(full_path)
                kind = "PDF"
            elif ext == ".docx":
                content = _read_docx(full_path)
                kind = "DOCX"
            else:
                content = _read_plain_text(full_path, offset=offset, limit=limit)
                kind = ext.lstrip(".").upper() if ext else "TXT"

            truncated = ""
            if ext not in (".pdf", ".docx"):
                content_length = len(content)
                bytes_read = offset + content_length
                if bytes_read < size:
                    remaining = size - bytes_read
                    truncated = (
                        f"\n（已读取 {offset}-{bytes_read} / 共 {size} 字节，"
                        f"剩余 {remaining} 字节。如需继续读取，请使用 offset={bytes_read}）"
                    )

            log.info("读取文件 %s (%d 字节, %s，offset=%d limit=%d 实际读取 %d 字符)",
                     user_path, size, kind, offset, limit, len(content))

            display_path = user_path
            try:
                rel = os.path.relpath(full_path, WORKSPACE_ROOT)
                if not rel.startswith(".."):
                    display_path = rel
            except ValueError:
                pass

            return (
                f"来源文件: {display_path}（{kind}, {_human_size(size)}）\n"
                f"——————————————————\n"
                f"{content}"
                f"{truncated}"
            )

        except PermissionError:
            return f"(没有权限读取文件: {user_path})"
        except Exception as e:
            return f"(读取文件失败: {type(e).__name__}: {e})"

    return "(read_file: 未知操作)"
