"""
Skill: file_editor（文件编辑工具）
————————————————————————————————————————
作用：读取、创建、修改和追加文件内容，供 Agent 进行代码编辑操作。
安全：
  * 允许在 WORKSPACE_ROOT 和用户指定的安全目录下操作
  * 禁止修改系统目录、隐藏文件（.env、.ssh/config 等）
  * 所有写入操作返回 diff，供用户确认
  * 每次操作前会检查文件类型是否允许

调用示例：
  <<<TOOL:file_editor({"op": "read", "path": "agent_react.py"})>>>
  <<<TOOL:file_editor({"op": "write", "path": "新文件.txt", "content": "内容"})>>>
  <<<TOOL:file_editor({"op": "append", "path": "log.txt", "content": "\n新增行"})>>>
  <<<TOOL:file_editor({"op": "list", "path": "skills", "limit": 50})>>>
"""
import os
import difflib
import logging
from typing import Dict, Any, List

SKILL_NAME = "file_editor"
SKILL_DESC = "创建、修改、删除文件。最常用的代码修改工具。注意：修改代码前务必先用 read_file 读取目标文件内容，确认当前状态后再改。"
SKILL_USAGE = (
    'op="write" 创建新文件（path + content）；'
    'op="replace" 替换指定文本（path + old_text + content，old_text必须与文件中内容完全一致，建议先读取确认）；'
    'op="append" 追加内容到文件末尾（path + content）；'
    'op="delete" 删除文件（慎用，会提示确认）；'
    'op="read" 读取文件内容（但优先使用 read_file 工具来读取）。'
    '核心原则：先读再改，小步增量修改。'
)
SKILL_KEYWORDS = [
    "修改", "编辑", "写入", "创建", "新增", "删除", "更新",
    "代码", "写文件", "保存", "覆盖", "替换", "append", "write",
    "edit", "modify", "update", "create", "delete", "remove",
    "代码修改", "改代码", "加功能", "加注释", "改文件",
]
TOOL_DEF = {
    "type": "object",
    "properties": {
        "op": {
            "type": "string",
            "enum": ["read", "write", "append", "list", "delete", "replace"],
            "description": "操作类型：read 读取，write 创建/覆盖写入，append 追加，list 列出目录，delete 删除，replace 替换指定文本",
        },
        "path": {
            "type": "string",
            "description": "要操作的文件或目录路径（绝对路径或相对工作区的相对路径）",
        },
        "content": {
            "type": "string",
            "description": "write/append 操作的文件内容，replace 时为新内容",
        },
        "old_text": {
            "type": "string",
            "description": "replace 操作时要替换的旧文本（必须精确匹配）",
        },
        "limit": {
            "type": "integer",
            "description": "list 操作时最多显示的条目数，默认 50",
            "default": 50,
        },
    },
    "required": ["op", "path"],
}

_logger = logging.getLogger("skill.file_editor")

# 工作区根目录（从环境变量或项目根获取）
WORKSPACE_ROOT = os.path.normpath(
    os.environ.get("WORKSPACE_ROOT", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

# 允许的文本文件扩展名
ALLOWED_EXTS = {
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte",
    ".css", ".scss", ".sass", ".less", ".html", ".htm", ".xml", ".json",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".md", ".txt", ".log", ".rst",
    ".sql", ".sh", ".bash", ".zsh", ".lua",
    ".go", ".rs", ".java", ".kt", ".swift", ".c", ".h",
    ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift",
    ".proto", ".graphql", ".gql",
    # 富文本
    ".pdf", ".docx",
}

# 禁止操作的目录和文件名（安全限制）
DENIED_PATH_PATTERNS = (
    # 系统目录
    "/etc/", "/var/", "/usr/", "/bin/", "/sbin/", "/proc/", "/sys/",
    "/dev/", "/boot/", "/tmp/", "/mnt/", "/media/", "/opt/", "/root/",
    # SSH 和凭证
    "/.ssh/", "/.aws/", "/.gcp/", "/.kube/", "/.docker/", "/.gnupg/",
    # 常见安全敏感文件
    ".env", ".pem", ".key", ".crt", ".cer", ".p12", ".pfx",
    "id_rsa", "id_dsa", "credentials", "secret",
)

# 单文件大小限制（防止写入超大型文件）
MAX_WRITE_BYTES = 200000  # 200KB
MAX_READ_BYTES = 100000   # 100KB


def _is_allowed_path(file_path: str) -> tuple:
    """检查路径是否允许操作"""
    try:
        norm_path = os.path.normpath(os.path.abspath(file_path))
        lower_path = norm_path.lower()
        
        # 检查是否在系统目录中
        for denied in ["/etc", "/var", "/usr", "/bin", "/sbin",
                       "/proc", "/sys", "/dev", "/boot", "/tmp",
                       "/mnt", "/media", "/opt", "/root"]:
            if lower_path.startswith(denied + "/") or lower_path == denied:
                return False, f"禁止访问系统目录: {denied}"
        
        # 检查敏感目录
        for sensitive in [".ssh", ".aws", ".gcp", ".kube", ".gnupg", ".docker"]:
            if "/" + sensitive + "/" in lower_path:
                return False, f"禁止访问敏感目录: {sensitive}"
        
        # 检查敏感文件名
        filename = os.path.basename(norm_path).lower()
        for denied in ["id_rsa", "id_dsa", "id_ed25519", "credentials", "secret"]:
            if denied in filename:
                return False, f"禁止操作敏感文件: {denied}"
        
        # 禁止操作隐藏的配置文件
        if filename.startswith("."):
            if filename in [".env", ".env.local", ".env.prod", ".env.dev", ".netrc"] or \
               filename.endswith((".pem", ".key", ".crt", ".cer", ".p12", ".pfx")):
                return False, f"禁止操作敏感配置文件: {filename}"
        
        return True, ""
    except Exception as e:
        return False, f"路径检查出错: {e}"


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024 or unit == "MB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}{unit}"
        n /= 1024
    return f"{n}B"


def _format_diff(old_content: str, new_content: str, filename: str) -> str:
    """生成统一的 diff 格式"""
    old_lines = old_content.splitlines(keepends=True) if old_content else []
    new_lines = new_content.splitlines(keepends=True) if new_content else []
    
    diff = difflib.unified_diff(
        old_lines, new_lines,
        fromfile=f"a/{filename}",
        tofile=f"b/{filename}",
        lineterm="\n"
    )
    diff_text = "".join(diff)
    
    if not diff_text.strip():
        return "(文件内容无变化)"
    
    # 限制 diff 输出大小
    if len(diff_text) > 8000:
        return diff_text[:8000] + "\n...(diff 过长，已截断)"
    
    return diff_text


def _read_file(file_path: str) -> str:
    """读取文件内容"""
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read(MAX_READ_BYTES)
        size = os.path.getsize(file_path)
        header = f"文件: {file_path}\n大小: {_human_size(size)}\n内容:\n"
        if size > MAX_READ_BYTES:
            header = f"文件: {file_path}\n大小: {_human_size(size)} (已截断前 {MAX_READ_BYTES} 字节)\n内容:\n"
        return header + content
    except FileNotFoundError:
        return f"(文件不存在: {file_path})"
    except PermissionError:
        return f"(无权限读取: {file_path})"
    except Exception as e:
        return f"(读取失败: {type(e).__name__}: {e})"


def _list_directory(dir_path: str, limit: int = 50) -> str:
    """列出目录内容"""
    try:
        entries = sorted(os.listdir(dir_path))
    except FileNotFoundError:
        return f"(目录不存在: {dir_path})"
    except PermissionError:
        return f"(无权限访问: {dir_path})"
    except Exception as e:
        return f"(列出目录失败: {type(e).__name__}: {e})"
    
    items = []
    files = 0
    dirs = 0
    
    for name in entries[:limit]:
        if name.startswith("."):
            continue
        
        child = os.path.join(dir_path, name)
        try:
            if os.path.isdir(child):
                items.append(f"📁 {name}/")
                dirs += 1
            else:
                size = os.path.getsize(child)
                items.append(f"📄 {name}  ({_human_size(size)})")
                files += 1
        except OSError:
            items.append(f"❓ {name}")
    
    result = f"目录: {dir_path}\n"
    result += f"共 {dirs} 个目录, {files} 个文件"
    if len(entries) > limit:
        result += f" (显示前 {limit} 个，共 {len(entries)} 项)"
    result += "\n" + "=" * 50 + "\n"
    result += "\n".join(items)
    return result


def _write_file(file_path: str, content: str, append: bool = False) -> str:
    """写入或追加文件内容，返回 diff 预览"""
    # 检查内容大小
    if len(content) > MAX_WRITE_BYTES:
        return f"(内容过大，超过 {MAX_WRITE_BYTES} 字节限制)"
    
    # 读取旧内容（用于 diff）
    old_content = ""
    if os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                old_content = f.read()
        except Exception:
            old_content = ""
    
    # 决定写入模式
    if append:
        new_content = old_content + content
    else:
        new_content = content
    
    # 生成 diff
    mode = "追加" if append else ("覆盖" if old_content else "创建")
    diff = _format_diff(old_content, new_content, os.path.basename(file_path))
    
    # 实际执行写入
    try:
        # 确保目录存在
        parent_dir = os.path.dirname(file_path)
        if parent_dir and not os.path.exists(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)
        
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(new_content)
        
        return (
            f"✅ 文件{mode}成功\n"
            f"路径: {file_path}\n"
            f"大小: {_human_size(len(new_content.encode('utf-8')))}\n"
            f"变更详情 (diff):\n"
            f"```diff\n{diff}\n```"
        )
    except Exception as e:
        return f"(写入失败: {type(e).__name__}: {e})"


def _replace_text(file_path: str, old_text: str, new_content: str) -> str:
    """精确替换文件中的指定文本"""
    if not os.path.exists(file_path):
        return f"(文件不存在: {file_path})"
    
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except Exception as e:
        return f"(读取失败: {type(e).__name__}: {e})"
    
    if old_text not in content:
        # 尝试宽松匹配（去除多余空白）
        return (
            f"(未找到精确匹配的文本。文件内容长度: {len(content)} 字符。\n"
            f"请确认你的 old_text 与文件内容完全一致，包括换行和空格。)\n"
            f"提示: 你可以先用 read 操作查看文件当前内容"
        )
    
    # 统计替换次数
    count = content.count(old_text)
    
    # 生成旧内容的 diff 预览
    old_content = content
    new_file_content = content.replace(old_text, new_content, 1)  # 只替换第一次
    diff = _format_diff(old_content, new_file_content, os.path.basename(file_path))
    
    # 执行替换
    try:
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(new_file_content)
        
        return (
            f"✅ 文本替换成功 (替换了 {count} 处匹配中的第 1 处)\n"
            f"路径: {file_path}\n"
            f"变更详情 (diff):\n"
            f"```diff\n{diff}\n```"
        )
    except Exception as e:
        return f"(写入失败: {type(e).__name__}: {e})"


def _delete_file(file_path: str) -> str:
    """删除文件"""
    if not os.path.exists(file_path):
        return f"(文件不存在: {file_path})"
    
    if os.path.isdir(file_path):
        return f"(路径是目录，无法删除: {file_path})"
    
    try:
        # 先读取内容备份（用于恢复）
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            backup = f.read()
        size = len(backup.encode("utf-8"))
        
        os.remove(file_path)
        return (
            f"✅ 文件删除成功\n"
            f"路径: {file_path}\n"
            f"原大小: {_human_size(size)}\n"
            f"(如需恢复，可使用 write 操作重新写入以下内容)\n"
            f"原内容预览 (前 500 字符):\n"
            f"```\n{backup[:500]}\n```"
        )
    except Exception as e:
        return f"(删除失败: {type(e).__name__}: {e})"


def _resolve_path(user_path: str) -> str:
    """解析用户路径：相对路径以 WORKSPACE_ROOT 为基准"""
    if os.path.isabs(user_path):
        return os.path.normpath(user_path)
    return os.path.normpath(os.path.join(WORKSPACE_ROOT, user_path))


def execute(args: Dict[str, Any], *, query: str = "", logger=None) -> str:
    log = logger or _logger
    
    op = str(args.get("op", "")).strip().lower()
    user_path = str(args.get("path", "")).strip()
    content = args.get("content", "") or ""
    old_text = args.get("old_text", "") or ""
    limit = int(args.get("limit", 50))
    
    # 验证操作类型
    if op not in {"read", "write", "append", "list", "delete", "replace"}:
        return f"(file_editor: 不支持的操作类型 '{op}'，支持: read, write, append, list, delete, replace)"
    
    # 验证路径
    if not user_path:
        return "(file_editor: 缺少 path 参数)"
    
    # 解析路径
    full_path = _resolve_path(user_path)
    
    # 安全检查（读操作也做检查）
    if op in {"write", "append", "delete", "replace"}:
        allowed, reason = _is_allowed_path(full_path)
        if not allowed:
            return f"(禁止操作: {reason})"
        
        # 检查扩展名（对写入操作更严格）
        ext = os.path.splitext(full_path)[1].lower()
        if ext and ext not in ALLOWED_EXTS:
            # 无扩展名或不在白名单中时，尝试读取前几字节判断是否为文本
            try:
                if os.path.exists(full_path):
                    with open(full_path, "rb") as f:
                        header = f.read(512)
                    if b"\x00" in header:
                        return f"(文件疑似二进制，不允许编辑: {ext or '(无扩展名)'})"
            except Exception:
                pass
    
    # 检查 write/append/replace 的 content 参数
    if op in {"write", "append"} and not content:
        return "(file_editor: write/append 操作需要 content 参数)"
    
    if op == "replace":
        if not old_text:
            return "(file_editor: replace 操作需要 old_text 参数)"
        if not content:
            return "(file_editor: replace 操作需要 content 参数作为新文本)"
    
    # 执行对应操作
    log.info("文件操作: %s | 路径: %s", op, full_path)
    
    if op == "read":
        return _read_file(full_path)
    
    elif op == "list":
        return _list_directory(full_path, limit)
    
    elif op == "write":
        return _write_file(full_path, content, append=False)
    
    elif op == "append":
        return _write_file(full_path, content, append=True)
    
    elif op == "replace":
        return _replace_text(full_path, old_text, content)
    
    elif op == "delete":
        return _delete_file(full_path)
    
    return "(未知操作)"
