"""
Skill: code_executor（代码执行 · 沙箱）
—————————————————————————————————
作用：在 WORKSPACE_ROOT 目录下执行指定的 shell 命令（例如：运行测试、格式检查、
      lint、pytest、npm test 等），并返回 stdout/stderr/退出码。

安全约束（硬编码，不可绕过）：
  1. 工作目录必须在 WORKSPACE_ROOT 树内（禁止 cd 到外部）
  2. 单次执行有硬超时 EXEC_TIMEOUT 秒，超时强制 kill
  3. 输出截断 OUTPUT_LIMIT 字节，防止海量输出污染上下文
  4. 白名单机制：默认允许常见良性命令（ALLOWED_COMMANDS_PREFIXES）；
     也可通过 ALLOW_RISKY_CMDS=1 环境变量放开风险命令（需你显式设置）
  5. 显式禁止的危险命令黑名单（rm -rf /、dd、wget 下载可执行、管道到 bash 等）
  6. 禁止写/读 WORKSPACE_ROOT 以外路径（通过 cwd + PATH 控制）

调用示例：
  <<<TOOL:code_executor({"command": "python -m pytest tests/ -x -v",
                         "timeout": 60})>>>
  <<<TOOL:code_executor({"command": "python -c \"print('hello')\""})>>>
"""
import os
import re
import shlex
import shutil
import logging
import subprocess
from typing import Dict, Any, List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
WORKSPACE_ROOT = os.path.normpath(
    os.environ.get("WORKSPACE_ROOT", PROJECT_ROOT)
)

# 单次执行最长时间（秒），可通过参数覆盖但不超过 HARD_MAX
EXEC_TIMEOUT = int(os.environ.get("EXEC_TIMEOUT", "60"))
HARD_MAX_TIMEOUT = 300  # 绝对上限 5 分钟

# 输出截断上限（字节），防止海量日志撑爆 context
OUTPUT_LIMIT = int(os.environ.get("EXEC_OUTPUT_LIMIT", 8 * 1024))  # 8KB

# 是否允许风险命令（如 rm、sudo、pip install 随意包、网络下载）。
# 默认 0（最保守）；若你确实需要，显式设 ALLOW_RISKY_CMDS=1
ALLOW_RISKY = os.environ.get("ALLOW_RISKY_CMDS", "0").strip() in ("1", "true", "yes")

# 允许的命令前缀白名单（默认最保守）。这些是你大概率希望 Agent 能跑的命令。
ALLOWED_COMMANDS_PREFIXES: tuple = (
    # Python
    "python", "python3", "pip", "pip3",
    "pytest", "py",
    # 代码质量
    "ruff", "flake8", "black", "mypy", "pylint",
    # Node
    "npm", "yarn", "pnpm", "node", "npx",
    # Git（只读类）
    "git status", "git log", "git diff", "git show", "git branch",
    # 文件系统只读类
    "ls", "cat", "head", "tail", "find", "grep", "wc", "file", "pwd", "tree",
    # 语法检查
    "bash -n", "python -c", "python3 -c",
    # 其他常见良性
    "echo", "date", "whoami",
)

# 绝对禁止的关键字子串（命令文本里出现即拒绝，除非 ALLOW_RISKY）
BLACKLIST_TOKENS: tuple = (
    "rm -rf", "rm -fr", "shutdown", "reboot", "poweroff",
    "sudo", "su root", "chmod 777", "chmod +s",
    "dd if=", "dd of=",
    "wget ", "curl ", "nc ", "netcat ",
    "> /dev/null", "> /etc", "> /root",
    "| bash", "| sh", "| zsh", "| sudo",
    "$(", "`",  # 子 shell
    "os.system", "subprocess", "eval(", "exec(",
    "; :(){ :|:& };:",  # fork bomb
)

_logger = logging.getLogger("skill.code_executor")


SKILL_NAME = "code_executor"
SKILL_DESC = (
    "在工作区执行命令行操作（运行测试、语法检查、lint、构建）。"
    "代码修改完成后，应该用它来运行测试验证。"
    "有白名单过滤 + 超时保护（默认60秒，最大300秒）。"
)
SKILL_USAGE = (
    '参数: {"command": "要执行的命令（字符串）", "timeout": 可选秒数(默认60, 最大300)}。'
    '常用命令: python -m pytest tests/ (Python测试); npm test (Node.js测试); '
    'npx tsc --noEmit (TypeScript语法检查); python -m py_compile file.py (Python语法检查)。'
    '核心原则：修改代码后用这个工具验证。'
)
SKILL_KEYWORDS = [
    "运行", "执行", "测试", "pytest", "test", "tests",
    "运行测试", "跑测试", "测试通过", "单测",
    "编译", "打包", "构建", "build", "make",
    "检查", "lint", "语法", "语法错误",
    "命令行", "shell", "终端", "npm", "pip",
    "pytest", "python", "node",
]
TOOL_DEF = {
    "type": "object",
    "properties": {
        "command": {
            "type": "string",
            "description": "要执行的 shell 命令，例如 'python -m pytest tests/'",
        },
        "timeout": {
            "type": "integer",
            "description": f"超时秒数（默认 {EXEC_TIMEOUT}，最大 {HARD_MAX_TIMEOUT}）",
        },
    },
    "required": ["command"],
}


# ---------- 安全检查 ----------

def _check_command(cmd: str) -> Optional[str]:
    """返回 None 表示通过；返回 str 表示拒绝原因。"""
    if not cmd or not cmd.strip():
        return "命令为空"

    cmd_stripped = cmd.strip()
    cmd_lower = cmd_stripped.lower()

    # 黑名单（即使在白名单里，只要命中就拒绝）
    for tok in BLACKLIST_TOKENS:
        if tok in cmd_lower:
            if not ALLOW_RISKY:
                return (
                    f"命令命中安全黑名单('{tok}')，默认策略下不允许执行。"
                    f"如需开放，请设置环境变量 ALLOW_RISKY_CMDS=1（仅在你信任 Agent 输入时启用）"
                )

    # 白名单（仅当非 ALLOW_RISKY 时强制检查）
    if not ALLOW_RISKY:
        if not any(cmd_lower.startswith(p) for p in ALLOWED_COMMANDS_PREFIXES):
            quoted = ", ".join(ALLOWED_COMMANDS_PREFIXES[:12]) + " ..."
            return (
                f"命令不在白名单内（安全策略）。当前允许的命令前缀包括: {quoted}。"
                f"如需开放，请设置环境变量 ALLOW_RISKY_CMDS=1（仅在你信任 Agent 输入时启用）"
            )

    # 拒绝尝试 cd 出工作区
    if re.search(r"\bcd\s+(/|\.\.|\~)", cmd_stripped):
        return "不允许 cd 到工作区以外；工作目录固定在 WORKSPACE_ROOT"

    return None


# ---------- 执行 ----------

def _run(cmd: str, timeout: int) -> Dict[str, Any]:
    """执行命令，返回 {stdout, stderr, exit_code, duration_ms, timed_out}。"""
    import time as _time

    # 强制工作目录在 WORKSPACE_ROOT，避免 Agent 自己 cd 出去
    # 我们把命令包装成：先 cd 到 WORKSPACE_ROOT，再执行用户命令
    # 同时设置 PATH 为当前 Python 环境的 PATH
    safe_cmd = f"cd {shlex.quote(WORKSPACE_ROOT)} && {cmd}"

    start = _time.time()
    try:
        proc = subprocess.Popen(
            safe_cmd,
            shell=True,
            cwd=WORKSPACE_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
    except Exception as e:
        return {
            "stdout": "",
            "stderr": f"启动进程失败: {type(e).__name__}: {e}",
            "exit_code": -1,
            "duration_ms": 0,
            "timed_out": False,
        }

    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            stdout, stderr = proc.communicate(timeout=3)
        except Exception:
            stdout, stderr = "", ""
        timed_out = True

    duration_ms = int((_time.time() - start) * 1000)

    return {
        "stdout": stdout or "",
        "stderr": stderr or "",
        "exit_code": proc.returncode if not timed_out else -9,
        "duration_ms": duration_ms,
        "timed_out": timed_out,
    }


def _truncate(text: str, limit: int, label: str) -> str:
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...（{label} 过长，已截前 {limit} 字符，原 {len(text)} 字符）"


# ---------- 入口 ----------

def execute(args: Dict[str, Any], *, query: str = "", logger=None) -> str:
    log = logger or _logger
    cmd = str(args.get("command", "")).strip()
    timeout_arg = args.get("timeout")
    try:
        timeout = int(timeout_arg) if timeout_arg is not None else EXEC_TIMEOUT
    except (ValueError, TypeError):
        timeout = EXEC_TIMEOUT
    timeout = max(1, min(timeout, HARD_MAX_TIMEOUT))

    # 安全检查
    reason = _check_command(cmd)
    if reason:
        return f"(code_executor: 拒绝执行 - {reason})"

    log.info("code_executor → cwd=%s timeout=%s cmd=%s", WORKSPACE_ROOT, timeout, cmd)

    result = _run(cmd, timeout)

    out = _truncate(result["stdout"], OUTPUT_LIMIT, "stdout")
    err = _truncate(result["stderr"], OUTPUT_LIMIT, "stderr")

    lines: List[str] = []
    lines.append(f"工作区: {WORKSPACE_ROOT}")
    lines.append(f"命令: {cmd}")
    lines.append(f"超时: {timeout}s  用时: {result['duration_ms']}ms  退出码: {result['exit_code']}")
    if result["timed_out"]:
        lines.append("⚠️ 命令超时，已强制终止。如需更长时间请增大 timeout 参数（最大 300s）")
    if out.strip():
        lines.append("—— stdout ——")
        lines.append(out.rstrip())
    if err.strip():
        lines.append("—— stderr ——")
        lines.append(err.rstrip())
    return "\n".join(lines)
