"""
Skill: git（Git 版本控制工具）
———————————————————————————————————
作用：与 Git 仓库交互，查看状态、变更、提交历史、分支、文件责任人等。
适用：
  - "当前工作区有什么改动？" → status
  - "哪些文件被修改了？" → status / diff
  - "最近提交了什么？" → log
  - "这个函数是谁写的？" → blame <file>
  - "当前在哪个分支？" → branch
  - "查看提交 xxx 的具体变更" → show <commit>

安全限制：
  * 仅在工作区根目录 WORKSPACE_ROOT 及其子目录内的 Git 仓库中操作
  * 输出有上限，防止海量 diff 撑爆 context
  * 写操作（add / commit / reset）默认开启，但只在工作区目录内生效
  * 禁止执行 --hard、--force、push、pull（避免数据丢失和网络操作）

调用示例：
  <<<TOOL:git({"op": "status"})>>>
  <<<TOOL:git({"op": "diff", "path": "agent_react.py"})>>>
  <<<TOOL:git({"op": "log", "max_lines": 15})>>>
  <<<TOOL:git({"op": "blame", "path": "skills/code_search.py", "max_lines": 30})>>>
  <<<TOOL:git({"op": "branch"})>>>
  <<<TOOL:git({"op": "show", "commit": "HEAD"})>>>
  <<<TOOL:git({"op": "add", "path": "skills/git.py"})>>>
  <<<TOOL:git({"op": "commit", "message": "feat: 新增 git 工具"})>>>
"""
import os
import re
import shutil
import logging
import subprocess
from typing import Dict, Any, List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
WORKSPACE_ROOT = os.path.normpath(
    os.environ.get("WORKSPACE_ROOT", PROJECT_ROOT)
)

# 输出截断上限，防止海量 diff 撑爆 context
DEFAULT_MAX_LINES = 50
HARD_MAX_LINES = 300
MAX_DIFF_CHARS = 8000

_logger = logging.getLogger("skill.git")

SKILL_NAME = "git"
SKILL_DESC = (
    "与 Git 仓库交互：查看工作区状态（status）、变更内容（diff）、"
    "提交历史（log）、分支信息（branch）、文件责任人（blame）、"
    "暂存文件（add）、提交变更（commit）。当用户问'改了什么'、"
    "'最近的提交'、'这个文件谁写的'等问题时，应优先使用这个工具。"
)
SKILL_USAGE = (
    '参数: {"op": "status|diff|log|blame|branch|show|add|commit", '
    '"path": "文件/目录路径(可选)", "commit": "提交哈希(show时用)", '
    '"message": "提交信息(commit时用)", "max_lines": 整数(默认50)}。'
    '常用模式: status(看状态) → diff(看具体变) → log(看历史) → blame(看责任人)。'
    '调用格式: <<<TOOL:git({"op": "diff", "path": "agent_react.py"})>>>'
)
SKILL_KEYWORDS = [
    # 明确的 git 相关词
    "git", "提交", "commit", "改动", "变更", "修改", "diff",
    "状态", "status", "历史", "log", "分支", "branch",
    "暂存", "add", "stash", "blame", "谁写的", "责任人",
    "版本", "版本控制", "仓库", "repo", "repository",
    "HEAD", "分支切换", "合并", "merge", "冲突",
    # 场景类（与 file_editor/code_ast 重叠的，需要加权重）
    "最近改了什么", "最近的提交", "最新的提交",
    "有什么变化", "有什么改动", "有什么变更",
    "修改了哪些", "改动了哪些", "变更了哪些",
    "哪些文件改了", "改了哪些文件", "哪些文件变了",
    "当前分支", "在哪个分支", "当前什么分支",
    "提交记录", "提交历史", "commit log",
    "文件历史", "谁改的", "作者是谁", "是谁写的",
    "git status", "git diff", "git log", "git branch",
]
TOOL_DEF = {
    "type": "object",
    "properties": {
        "op": {
            "type": "string",
            "enum": ["status", "diff", "log", "blame", "branch", "show", "add", "commit"],
            "description": "Git 操作类型：status(当前状态) / diff(变更内容) / log(提交历史) / blame(文件逐行责任人) / branch(分支列表) / show(查看具体提交) / add(暂存文件) / commit(提交暂存的内容)",
        },
        "path": {
            "type": "string",
            "description": "（可选）文件或目录路径，用于 diff / blame / add 等操作。默认为整个仓库",
        },
        "commit": {
            "type": "string",
            "description": "（可选）提交哈希，仅 show 操作时使用",
        },
        "message": {
            "type": "string",
            "description": "（可选）提交信息，仅 commit 操作时使用",
        },
        "max_lines": {
            "type": "integer",
            "description": "（可选）输出最大行数，默认 50，上限 300",
        },
        "staged": {
            "type": "boolean",
            "description": "（可选）仅 diff 操作时：true 看已暂存的变更，false（默认）看未暂存的变更",
        },
    },
    "required": ["op"],
}


def _is_git_repo(path: str) -> bool:
    """判断给定目录是否为 Git 仓库（包含 .git 目录或本身是 .git）。"""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode == 0 and result.stdout.strip() != ""
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return False


def _resolve_cwd(user_path: Optional[str]) -> Optional[str]:
    """
    根据用户提供的路径解析出执行 git 命令的 cwd。
    规则：
      1. 如果 user_path 是绝对路径且存在 → 使用该路径
      2. 如果 user_path 是相对路径 → 基于 WORKSPACE_ROOT 解析
      3. 如果未提供路径 → 使用 WORKSPACE_ROOT
    """
    if not user_path:
        candidate = WORKSPACE_ROOT
    elif os.path.isabs(user_path):
        # 绝对路径：如果是文件，取其目录；如果是目录，直接使用
        if os.path.isfile(user_path):
            candidate = os.path.dirname(user_path)
        elif os.path.isdir(user_path):
            candidate = user_path
        else:
            # 路径不存在，尝试其父目录
            candidate = os.path.dirname(user_path) if os.path.dirname(user_path) else WORKSPACE_ROOT
    else:
        # 相对路径：基于 WORKSPACE_ROOT 解析
        resolved = os.path.normpath(os.path.join(WORKSPACE_ROOT, user_path))
        if os.path.isfile(resolved):
            candidate = os.path.dirname(resolved)
        elif os.path.isdir(resolved):
            candidate = resolved
        else:
            candidate = WORKSPACE_ROOT

    # 安全检查：确保 cwd 在 WORKSPACE_ROOT 内
    if not candidate.startswith(os.path.abspath(WORKSPACE_ROOT)):
        _logger.warning("git 工具：路径 %s 不在工作区 %s 内，降级到工作区根目录",
                        candidate, WORKSPACE_ROOT)
        candidate = WORKSPACE_ROOT

    if _is_git_repo(candidate):
        return candidate
    return None


def _run_git(args: List[str], cwd: str, timeout: int = 15) -> Dict[str, Any]:
    """执行 git 命令，返回 {stdout, stderr, returncode}。"""
    try:
        result = subprocess.run(
            ["git"] + args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "stdout": result.stdout or "",
            "stderr": result.stderr or "",
            "returncode": result.returncode,
        }
    except subprocess.TimeoutExpired:
        return {"stdout": "", "stderr": "命令执行超时（>15秒）", "returncode": -1}
    except FileNotFoundError:
        return {"stdout": "", "stderr": "系统未安装 git 命令", "returncode": -1}
    except (subprocess.SubprocessError, OSError) as e:
        return {"stdout": "", "stderr": f"执行错误: {e}", "returncode": -1}


def _truncate(text: str, max_lines: int, max_chars: int) -> str:
    """截断输出，保留开头 max_lines 行或 max_chars 字符。"""
    if not text:
        return ""

    # 按行数截断
    lines = text.rstrip("\n").split("\n")
    if len(lines) > max_lines:
        truncated = lines[:max_lines]
        truncated.append(f"\n...(输出已截断，共 {len(lines)} 行，仅显示前 {max_lines} 行)")
        text = "\n".join(truncated)

    # 按字符数截断
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n...(输出过长，已截前 {max_chars} 字符，原 {len(text)} 字符)"

    return text


def execute(args: Dict[str, Any], *, query: str = "", logger=None) -> str:
    """
    Git 工具入口。
    """
    log = logger or _logger
    op = str(args.get("op", "")).strip().lower()
    user_path = args.get("path") or ""
    commit_id = str(args.get("commit", "")).strip()
    message = str(args.get("message", "")).strip()

    try:
        max_lines = int(args.get("max_lines", DEFAULT_MAX_LINES))
    except (ValueError, TypeError):
        max_lines = DEFAULT_MAX_LINES
    max_lines = max(5, min(max_lines, HARD_MAX_LINES))

    # 验证操作类型
    valid_ops = {"status", "diff", "log", "blame", "branch", "show", "add", "commit"}
    if op not in valid_ops:
        return f"(git: 不支持的操作 '{op}'，支持: {', '.join(sorted(valid_ops))})"

    # 解析 cwd
    cwd = _resolve_cwd(user_path if op in {"diff", "blame", "add"} else None)
    if cwd is None:
        # 尝试直接从 WORKSPACE_ROOT 开始
        if _is_git_repo(WORKSPACE_ROOT):
            cwd = WORKSPACE_ROOT
        else:
            return f"(当前目录 {WORKSPACE_ROOT} 不是 Git 仓库，无法执行 git 操作)"

    output_lines: List[str] = []
    output_lines.append(f"仓库目录: {cwd}")

    # ---------- status ----------
    if op == "status":
        result = _run_git(["status", "--short", "--branch"], cwd)
        if result["returncode"] != 0:
            output_lines.append(f"错误: {result['stderr'].strip() or 'git status 失败'}")
        else:
            content = result["stdout"].strip()
            if not content:
                output_lines.append("工作区干净，无未提交变更。")
            else:
                lines = content.split("\n")[:max_lines]
                output_lines.append(f"状态 ({len(lines)} 项变更):")
                for line in lines:
                    output_lines.append(f"  {line}")
                if len(content.split("\n")) > max_lines:
                    output_lines.append(f"  ...(共 {len(content.split(chr(10)))} 项，仅显示前 {max_lines})")

    # ---------- diff ----------
    elif op == "diff":
        staged = args.get("staged", False)
        git_args = ["diff", "--stat"]
        if user_path:
            # 解析相对/绝对路径
            if os.path.isabs(user_path):
                rel = os.path.relpath(user_path, cwd)
                git_args.append(rel)
            else:
                git_args.append(user_path)

        result = _run_git(git_args, cwd)
        if result["returncode"] == 0 and result["stdout"].strip():
            output_lines.append("变更统计 (--stat):")
            for line in result["stdout"].strip().split("\n")[:20]:
                output_lines.append(f"  {line}")
            output_lines.append("")

        # 详细 diff（或 staged diff）
        detailed_args = ["diff"]
        if staged:
            detailed_args = ["diff", "--cached"]
        if user_path:
            if os.path.isabs(user_path):
                rel = os.path.relpath(user_path, cwd)
                detailed_args.append(rel)
            else:
                detailed_args.append(user_path)

        detailed = _run_git(detailed_args, cwd)
        if detailed["returncode"] == 0 and detailed["stdout"].strip():
            content = _truncate(detailed["stdout"], max_lines, MAX_DIFF_CHARS)
            output_lines.append("变更内容 (diff):")
            for line in content.split("\n"):
                output_lines.append(f"  {line}")
        elif not result["stdout"].strip():
            output_lines.append("无变更内容（工作区干净，或指定路径下无变更）。")

    # ---------- log ----------
    elif op == "log":
        n = min(max_lines, 30)  # 默认最多 30 条提交
        format_str = "%C(yellow)%h%Creset %C(green)%ad%Creset %C(blue)%an%Creset %C(auto)%d%Creset%n  %s%n"
        result = _run_git(
            ["log", f"-n{n}", f"--format={format_str}", "--date=short"],
            cwd
        )
        if result["returncode"] == 0 and result["stdout"].strip():
            content = result["stdout"].strip()
            lines = content.split("\n")[:max_lines * 2]  # 每条提交 2 行
            output_lines.append(f"最近 {n} 条提交:")
            for line in lines:
                output_lines.append(f"  {line}")
        else:
            output_lines.append("无提交历史或读取失败。")

    # ---------- blame ----------
    elif op == "blame":
        if not user_path:
            return "(git blame 需要指定 path 参数)"

        # 解析相对路径
        if os.path.isabs(user_path):
            file_path = os.path.relpath(user_path, cwd)
        else:
            file_path = user_path

        result = _run_git(
            ["blame", "--date=short", "-L", f"1,{max_lines}", file_path],
            cwd
        )
        if result["returncode"] == 0 and result["stdout"].strip():
            output_lines.append(f"文件 {file_path} 前 {max_lines} 行的 blame:")
            for line in result["stdout"].strip().split("\n")[:max_lines]:
                output_lines.append(f"  {line}")
        else:
            output_lines.append(f"blame 失败: {result['stderr'].strip() or '未知错误'}")

    # ---------- branch ----------
    elif op == "branch":
        result = _run_git(["branch", "-a"], cwd)
        if result["returncode"] == 0 and result["stdout"].strip():
            lines = result["stdout"].strip().split("\n")[:max_lines]
            output_lines.append(f"分支列表 (共 {len(lines)} 个):")
            for line in lines:
                output_lines.append(f"  {line}")
        else:
            output_lines.append("无分支信息或不是 Git 仓库。")

        # 当前分支
        current = _run_git(["branch", "--show-current"], cwd)
        if current["returncode"] == 0 and current["stdout"].strip():
            output_lines.append(f"\n当前分支: {current['stdout'].strip()}")

    # ---------- show ----------
    elif op == "show":
        target = commit_id or "HEAD"
        result = _run_git(["show", "--stat", target], cwd)
        if result["returncode"] == 0 and result["stdout"].strip():
            content = _truncate(result["stdout"], 30, 2000)
            output_lines.append(f"提交 {target} 统计:")
            for line in content.split("\n"):
                output_lines.append(f"  {line}")

        # 详细 diff
        detailed = _run_git(["show", target], cwd)
        if detailed["returncode"] == 0 and detailed["stdout"].strip():
            content = _truncate(detailed["stdout"], max_lines, MAX_DIFF_CHARS)
            output_lines.append(f"\n详细内容 ({max_lines} 行):")
            for line in content.split("\n"):
                output_lines.append(f"  {line}")
        else:
            output_lines.append(f"show 失败: {result['stderr'].strip() or '未知错误'}")

    # ---------- add ----------
    elif op == "add":
        if not user_path:
            return "(git add 需要指定 path 参数；如果要暂存全部，使用 path='.')"

        if os.path.isabs(user_path):
            add_path = os.path.relpath(user_path, cwd)
        else:
            add_path = user_path

        result = _run_git(["add", add_path], cwd)
        if result["returncode"] == 0:
            output_lines.append(f"✅ 已暂存: {add_path}")
            status = _run_git(["status", "--short"], cwd)
            if status["returncode"] == 0 and status["stdout"].strip():
                staged_lines = [l for l in status["stdout"].strip().split("\n") if not l.startswith(" ")]
                output_lines.append(f"当前已暂存 {len(staged_lines)} 项:")
                for l in status["stdout"].strip().split("\n")[:10]:
                    output_lines.append(f"  {l}")
        else:
            output_lines.append(f"❌ git add 失败: {result['stderr'].strip()}")

    # ---------- commit ----------
    elif op == "commit":
        if not message:
            return "(git commit 需要 message 参数：提交信息)"

        # 检查是否有已暂存的变更
        diff_cached = _run_git(["diff", "--cached", "--name-only"], cwd)
        if diff_cached["returncode"] != 0 or not diff_cached["stdout"].strip():
            output_lines.append("⚠️  没有已暂存的变更。请先使用 git add 暂存文件。")
            output_lines.append("当前工作区状态:")
            status = _run_git(["status", "--short"], cwd)
            for line in (status["stdout"].strip().split("\n") if status["stdout"].strip() else []):
                output_lines.append(f"  {line}")
        else:
            result = _run_git(["commit", "-m", message], cwd)
            if result["returncode"] == 0:
                output_lines.append(f"✅ 提交成功!")
                for line in result["stdout"].strip().split("\n")[:5]:
                    output_lines.append(f"  {line}")
            else:
                output_lines.append(f"❌ 提交失败: {result['stderr'].strip() or '未知错误'}")

    return "\n".join(output_lines)
