#!/usr/bin/env python3
"""
Agent 终端交互模式（REPL）。
直接调用 agent_react.py 的核心逻辑，无需 Web 服务。

使用方式:
    python3 chat_repl.py           # 启动终端交互
    python3 chat_repl.py --stream  # 启用流式输出
    python3 chat_repl.py --verbose # 显示详细信息（推理、工具调用、成本）

交互命令（以 / 开头）:
    /help       显示帮助
    /reset      重置会话（清空历史）
    /clear      清屏
    /stream     切换流式/非流式模式
    /verbose    切换详细/简洁模式
    /session    显示当前 session_id
    /exit       退出
    Ctrl+D      退出
"""

import os
import sys
import time
import signal
import logging

# === 终端颜色（ANSI） ===
class C:
    RESET   = "\033[0m"
    BOLD    = "\033[1m"
    DIM     = "\033[2m"
    RED     = "\033[31m"
    GREEN   = "\033[32m"
    YELLOW  = "\033[33m"
    BLUE    = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN    = "\033[36m"
    GRAY    = "\033[90m"
    BG_CYAN = "\033[46m\033[30m"

def _color_supported() -> bool:
    try:
        return sys.stdout.isatty()
    except Exception:
        return True

if not _color_supported():
    for _k in list(vars(C).keys()):
        if _k.startswith("_"):
            continue
        setattr(C, _k, "")

# === 导入 Agent 核心（需放在项目根目录） ===
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(SCRIPT_DIR)
sys.path.insert(0, SCRIPT_DIR)

try:
    import agent_react as _agent
except ImportError as e:
    print(f"{C.RED}导入 agent_react 失败: {e}{C.RESET}")
    print(f"{C.GRAY}请确认 chat_repl.py 与 agent_react.py 在同一目录下。{C.RESET}")
    sys.exit(1)

from agent_react import run_agent, run_agent_streaming, generate_session_id

# 降低 agent 日志噪音（在 REPL 中只打印关键信息）
_agent.logger.setLevel(logging.WARNING)


# =========================================================================
#  终端交互 —— REPL 主循环
# =========================================================================

class ReplConfig:
    stream  = "--stream"  in sys.argv
    verbose = "--verbose" in sys.argv
    session_id = generate_session_id()


def _banner() -> str:
    """欢迎语，显示版本与可用工具。"""
    tools_count = len(_agent.load_skills()) if hasattr(_agent, "load_skills") else "N/A"
    api_ready = bool(_agent.ARK_API_KEY and _agent.MODEL_EP_ID)
    api_status = f"{C.GREEN}✓{C.RESET}" if api_ready else f"{C.RED}✗{C.RESET} 请设置 ARK_API_KEY / MODEL_EP_ID"

    return f"""
{C.BOLD}{C.CYAN}╔══════════════════════════════════════════════════════════╗{C.RESET}
{C.BOLD}{C.CYAN}║{C.RESET}  {C.BOLD}🤖 AI Agent · 终端交互模式{C.RESET}                            {C.BOLD}{C.CYAN}║{C.RESET}
{C.BOLD}{C.CYAN}╚══════════════════════════════════════════════════════════╝{C.RESET}

  · API 状态: {api_status}
  · 已注册工具: {tools_count} 个
  · 当前会话: {C.MAGENTA}{ReplConfig.session_id}{C.RESET}
  · 输出模式: {C.CYAN}{"流式" if ReplConfig.stream else "非流式"}{C.RESET}
  · 详细模式: {C.CYAN}{"开启" if ReplConfig.verbose else "关闭"}{C.RESET}

{C.GRAY}输入对话内容即可提问。输入 /help 查看命令，/exit 退出。{C.RESET}
"""


def _help_text() -> str:
    return f"""
{C.BOLD}可用命令（以 / 开头）:{C.RESET}
  {C.CYAN}/help      {C.RESET}显示此帮助
  {C.CYAN}/reset     {C.RESET}重置会话（清空历史对话）
  {C.CYAN}/clear     {C.RESET}清屏
  {C.CYAN}/stream    {C.RESET}切换流式 / 非流式输出
  {C.CYAN}/verbose   {C.RESET}切换详细 / 简洁模式
  {C.CYAN}/session   {C.RESET}查看当前 session_id
  {C.CYAN}/exit      {C.RESET}退出（或按 Ctrl+D）

{C.BOLD}提示:{C.RESET}
  · 支持多轮对话，历史记录会自动传递给模型
  · 会自动选择合适的工具（git / 代码搜索 / 文件编辑等）
  · 代码助手可直接修改项目文件，必要时先让它「读一下文件」
"""


def _print_metrics(metrics: dict):
    """打印成本 / tokens 信息。"""
    if not metrics or not isinstance(metrics, dict):
        return
    input_tk  = metrics.get("input_tokens", 0) or 0
    output_tk = metrics.get("output_tokens", 0) or 0
    total_tk  = metrics.get("total_tokens", input_tk + output_tk)
    cost_rmb  = (input_tk / 1000.0 * _agent.COST_PER_1K_INPUT) + \
                (output_tk / 1000.0 * _agent.COST_PER_1K_OUTPUT)
    print(f"{C.GRAY}　⎿ tokens: {total_tk} (输入 {input_tk} / 输出 {output_tk}) · 约 ¥{cost_rmb:.4f}{C.RESET}")


def _run_non_streaming(query: str):
    """非流式：一次返回完整答案。"""
    print(f"{C.DIM}　思考中...{C.RESET}", flush=True)
    t0 = time.time()

    result = run_agent(query, session_id=ReplConfig.session_id, max_steps=3)
    dt = time.time() - t0

    answer = result.get("answer", "")
    error  = result.get("error")

    if ReplConfig.verbose:
        tools = result.get("tools", [])
        if tools:
            print(f"{C.GRAY}　🛠️  工具:{C.RESET}")
            for t in tools:
                print(f"{C.GRAY}　   {t}{C.RESET}")
            print()

        reasoning = result.get("reasoning", "")
        if reasoning and "【" in reasoning:
            print(f"{C.YELLOW}　🤔 推理过程（截断前 600 字）:{C.RESET}")
            print(f"{C.GRAY}　   {reasoning[:600]}{C.RESET}")
            print()

    if error:
        print(f"{C.RED}　⚠️  {error}{C.RESET}")

    # 最终回答
    print(f"{C.BOLD}{C.GREEN}💡 回答：{C.RESET}")
    print(answer)

    if ReplConfig.verbose:
        print()
        _print_metrics(result.get("metrics", {}))
    print()


def _run_streaming(query: str):
    """流式：SSE 事件驱动输出。"""
    print(f"{C.DIM}　（流式模式）{C.RESET}", flush=True)

    answer_buffer = []
    answer_has_started = False
    tool_log_lines = []
    metrics = {}

    for evt in run_agent_streaming(query, session_id=ReplConfig.session_id, max_steps=15):
        if not isinstance(evt, dict):
            continue
        etype = evt.get("type")

        if etype == "route":
            tools = evt.get("tools", [])
            tool_log_lines.append(f"🧭 路由: {tools}")
            if ReplConfig.verbose:
                print(f"{C.GRAY}　🧭 路由选择工具: {tools}{C.RESET}")

        elif etype == "step_start":
            text = evt.get("text", "")
            if ReplConfig.verbose:
                print(f"{C.GRAY}　{text}{C.RESET}")

        elif etype == "think":
            text = evt.get("text", "")
            if ReplConfig.verbose and text:
                print(f"{C.YELLOW}　🤔 {text[:120]}...{C.RESET}")

        elif etype == "tool_call":
            name = evt.get("name", "?")
            args = evt.get("args", {})
            tool_log_lines.append(f"   ↳ {name}({str(args)[:60]})")
            if ReplConfig.verbose:
                print(f"{C.CYAN}　🔧 {name}({str(args)[:80]}){C.RESET}")

        elif etype == "tool_result":
            name = evt.get("name", "?")
            text = evt.get("text", "")
            tool_log_lines.append(f"   ↩ {name} 返回 {len(text)} 字符")
            if ReplConfig.verbose:
                display = text[:150].replace("\n", " ")
                print(f"{C.GRAY}　   结果预览: {display}...{C.RESET}")

        elif etype == "error":
            text = evt.get("text", "")
            print(f"{C.RED}　⚠️  {text}{C.RESET}")

        elif etype == "answer_start":
            if not answer_has_started:
                print()
                print(f"{C.BOLD}{C.GREEN}💡 回答：{C.RESET}", end="", flush=True)
                answer_has_started = True

        elif etype == "answer_token":
            tok = evt.get("text", "")
            if not answer_has_started:
                print()
                print(f"{C.BOLD}{C.GREEN}💡 回答：{C.RESET}", end="", flush=True)
                answer_has_started = True
            print(tok, end="", flush=True)
            answer_buffer.append(tok)

        elif etype == "done":
            metrics = evt.get("metrics", {})

    print()
    print()

    if ReplConfig.verbose:
        if tool_log_lines:
            print(f"{C.GRAY}　🛠️  工具:{C.RESET}")
            for t in tool_log_lines:
                print(f"{C.GRAY}　   {t}{C.RESET}")
            print()
        _print_metrics(metrics)
        print()


# ----------------------------------------------------------------------

def _dispatch_cmd(line: str) -> bool:
    """处理以 / 开头的命令。返回 True 表示已处理，无需走 AI。"""
    cmd = line.strip().lower().lstrip("/").strip()

    if cmd in ("help", "?"):
        print(_help_text())
        return True

    if cmd in ("exit", "quit", "q"):
        print(f"{C.DIM}再见！👋{C.RESET}")
        sys.exit(0)

    if cmd in ("clear", "cls", "c"):
        os.system("cls || clear")
        print(_banner())
        return True

    if cmd in ("reset", "new"):
        ReplConfig.session_id = generate_session_id()
        print(f"{C.CYAN}✓ 会话已重置，新 session_id: {ReplConfig.session_id}{C.RESET}")
        print()
        return True

    if cmd.startswith("stream"):
        ReplConfig.stream = not ReplConfig.stream
        print(f"{C.CYAN}✓ 输出模式: {'流式' if ReplConfig.stream else '非流式'}{C.RESET}")
        print()
        return True

    if cmd.startswith("verbose"):
        ReplConfig.verbose = not ReplConfig.verbose
        print(f"{C.CYAN}✓ 详细模式: {'开启' if ReplConfig.verbose else '关闭'}{C.RESET}")
        print()
        return True

    if cmd.startswith("session"):
        print(f"{C.CYAN}session_id: {ReplConfig.session_id}{C.RESET}")
        print()
        return True

    # 未识别命令：当作普通问题
    print(f"{C.YELLOW}未识别命令: /{cmd}（当作普通问题继续处理）{C.RESET}")
    return False


# ----------------------------------------------------------------------

def main():
    # Ctrl+C 优雅退出
    def _sigint(signum, frame):
        print()
        print(f"\n{C.DIM}已中断。输入 /exit 或按 Ctrl+D 退出。{C.RESET}")
    signal.signal(signal.SIGINT, _sigint)

    print(_banner())

    # API 校验（只警告，不阻止用户尝试）
    if not _agent.ARK_API_KEY or not _agent.MODEL_EP_ID:
        print(f"{C.YELLOW}⚠️  警告：未设置 ARK_API_KEY / MODEL_EP_ID。{C.RESET}")
        print(f"{C.GRAY}　  示例：export ARK_API_KEY='你的key' && export MODEL_EP_ID='ep-xxx'{C.RESET}")
        print()

    while True:
        try:
            line = input(f"{C.BOLD}{C.CYAN}>>> {C.RESET}").strip()
        except EOFError:  # Ctrl+D
            print()
            print(f"{C.DIM}再见！👋{C.RESET}")
            break
        except KeyboardInterrupt:  # Ctrl+C
            print()
            continue

        if not line:
            continue

        # 命令处理（以 / 开头）
        if line.startswith("/"):
            if _dispatch_cmd(line):
                continue
            # 未识别命令，继续走 AI（让它把 "/xxx ..." 当普通文本处理可能更自然；这里选择跳过）
            line = line.lstrip("/") + "（用户输入了斜杠命令，当作普通问题处理）"

        try:
            if ReplConfig.stream:
                _run_streaming(line)
            else:
                _run_non_streaming(line)
        except KeyboardInterrupt:
            print(f"\n{C.DIM}（已中断本次查询）{C.RESET}\n")
        except Exception as e:
            print(f"{C.RED}❌ 执行出错: {type(e).__name__}: {e}{C.RESET}")
            if ReplConfig.verbose:
                import traceback
                traceback.print_exc()
            print()


if __name__ == "__main__":
    main()
