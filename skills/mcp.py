"""
MCP 桥接 Skill —— 让 Agent 原生支持 MCP (Model Context Protocol) 工具
================================================================

工作方式:
  1) 启动时读取 mcp_servers.json 配置
  2) 连接每个 MCP Server，发现其所有 tools
  3) 把每个 MCP tool 注册为一个本地 SkillInfo（与 skills/git.py 等一样参与路由）
  4) Agent 可以像调用其他 skill 一样调用它们: <<<TOOL:filesystem.read_file({...})>>>

MCP 工具命名:
  为避免不同 MCP Server 之间的同名冲突，使用 "{server_name}.{tool_name}" 格式
  例如: "filesystem.read_file"、"github.search"

本模块同时也作为一个通用 skill，可用通用方式调用:
  <<<TOOL:mcp({"server": "filesystem", "tool": "read_file", "args": {"path": "/tmp/x"}})>>>
"""

import os
import sys
import json
import logging
from typing import Dict, List, Any, Optional

logger = logging.getLogger("skill.mcp")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# ============================================================================
#  Skill 元信息（供 load_skills() AST 解析识别）
# ============================================================================

SKILL_NAME = "mcp"
SKILL_DESC = "MCP (Model Context Protocol) 工具桥接。可以连接外部 MCP Server，使用其提供的工具（文件系统、Git、Slack、GitHub 等）。如果你的问题涉及文件、仓库、远程服务，可优先尝试 mcp 相关工具。"
SKILL_USAGE = (
    '参数: {"server": "MCP Server 名", "tool": "工具名", "args": {...}}。'
    '示例: <<<TOOL:mcp({"server": "filesystem", "tool": "read_file", "args": {"path": "/tmp/test.txt"}})>>>'
)
SKILL_KEYWORDS = [
    "mcp", "model context protocol", "外部工具", "外部服务",
    "filesystem", "文件系统", "read file", "写文件",
    "git", "github", "slack", "notification",
]
TOOL_DEF = {
    "type": "object",
    "properties": {
        "server": {"type": "string", "description": "MCP Server 名称（例如 filesystem, github）"},
        "tool": {"type": "string", "description": "工具名称（例如 read_file, write_file）"},
        "args": {"type": "object", "description": "工具的参数（JSON 对象）"},
    },
    "required": ["server", "tool"],
}

# ============================================================================
#  核心 —— MCP Manager 全局实例
# ============================================================================

from skills import mcp_client as _mcp_core

_MANAGER: Optional[_mcp_core.MCPManager] = None


def get_manager(config_path: Optional[str] = None) -> _mcp_core.MCPManager:
    """获取或初始化全局 MCP Manager（懒加载）。"""
    global _MANAGER
    if _MANAGER is not None:
        return _MANAGER

    config_path = config_path or os.path.join(ROOT, "mcp_servers.json")
    _MANAGER = _mcp_core.load_mcp_servers_from_config(config_path)
    return _MANAGER


# ============================================================================
#  MCP 工具 → Agent Skill 动态注册
# ============================================================================

def _schema_to_tool_def(input_schema: Dict[str, Any]) -> Dict[str, Any]:
    """将 MCP inputSchema 转为 Agent 使用的 TOOL_DEF 格式。

    MCP 规范: JSON Schema
    Agent TOOL_DEF: JSON Schema (properties, required, type)
    两者完全兼容 → 直接返回即可。
    """
    if not input_schema or not isinstance(input_schema, dict):
        return {"type": "object", "properties": {}, "required": []}
    return input_schema


def _extract_keywords(tool: Dict[str, Any]) -> List[str]:
    """从 MCP tool 信息中抽取关键词（供 route_tools 匹配）。

    同时为常见 MCP Server 补充中文语义关键词，让中文查询也能正确命中。
    """
    name = str(tool.get("name", "")).lower()
    desc = str(tool.get("description", "")).lower()
    server = str(tool.get("_server_name", "")).lower()

    # 基础关键词：从 name/server/description 中抽取
    import re
    tokens = re.findall(r"[\u4e00-\u9fa5]{2,}|[A-Za-z][A-Za-z0-9_]+", desc)
    base_words = [name, server, name.replace("_", " ")] + tokens[:10]

    # 常见 MCP Server 的中文语义补充关键词
    zh_keywords = _MCP_ZH_KEYWORDS.get(server, [])
    # 按工具名补充更精确的关键词
    if server == "codegraph":
        if "search" in name:
            zh_keywords += ["代码搜索", "符号搜索", "查找函数", "符号", "定义"]
        elif "caller" in name:
            zh_keywords += ["调用者", "被谁调用", "谁在调用", "引用"]
        elif "impact" in name:
            zh_keywords += ["影响分析", "改代码", "修改影响", "影响范围"]
        elif "explore" in name:
            zh_keywords += ["代码分析", "分析代码", "架构分析", "代码架构",
                            "怎么工作", "如何实现", "实现原理", "工作原理",
                            "探索代码", "代码关系", "调用关系"]
        elif "node" in name or "read" in name:
            zh_keywords += ["读取代码", "查看代码", "代码片段", "读文件"]
        elif "status" in name:
            zh_keywords += ["索引状态", "代码索引", "状态"]
    elif server == "filesystem":
        zh_keywords += ["文件系统", "读写文件", "文件操作"]

    all_words = base_words + zh_keywords
    return [w for w in all_words if w and len(w) >= 2]


# 常见 MCP Server 类型的中文基础关键词（供中文 query 匹配）
_MCP_ZH_KEYWORDS: Dict[str, List[str]] = {
    "codegraph": [
        "代码", "分析", "架构", "调用", "函数", "方法",
        "符号", "索引", "依赖", "引用", "搜索", "查找",
        "impact", "caller", "explore", "code graph", "semantic",
    ],
    "filesystem": [
        "文件", "读", "写", "目录", "文件系统", "read", "write",
    ],
    "github": [
        "github", "仓库", "issue", "pr", "拉取", "git",
    ],
}


def register_mcp_tools() -> int:
    """将所有 MCP Server 的工具动态注册为 Agent Skill。

    1. 连接配置文件中的所有 MCP Server
    2. 为每个 tool 创建一个虚拟的 SkillInfo
    3. 注入到 agent_react._REGISTERED_SKILLS 中

    Returns:
        成功注册的工具数量
    """
    try:
        import agent_react as _agent
    except ImportError:
        logger.error("无法 import agent_react，可能当前目录不对")
        return 0

    manager = get_manager()
    if not manager.has_servers():
        logger.info("没有可连接的 MCP Server，跳过 MCP 工具注册")
        return 0

    all_tools = manager.list_all_tools()
    if not all_tools:
        logger.info("MCP Server 未暴露任何工具")
        return 0

    registered = 0
    for tool in all_tools:
        server_name = tool.get("_server_name", "unknown")
        orig_name = str(tool.get("name", ""))
        full_name = tool.get("_full_name") or f"{server_name}.{orig_name}"

        # 构造 SkillInfo（动态）
        input_schema = tool.get("inputSchema") or {}
        tool_def = _schema_to_tool_def(input_schema)
        description = str(tool.get("description", ""))
        keywords = _extract_keywords(tool)

        # 为 description 补充中文语义标签（帮助 route_tools 的中文 token 匹配）
        zh_tags = " ".join(k for k in keywords if any('\u4e00' <= c <= '\u9fa5' for c in k))
        if zh_tags:
            zh_suffix = f"。中文关键词: {zh_tags}"
        else:
            zh_suffix = ""

        # 创建虚拟 skill 模块（提供 execute 方法）
        # 使用工厂函数 + 显式绑定参数，避免 Python 闭包陷阱
        _srv = server_name
        _name = orig_name

        def _make_tool_executor(srv: str, tool: str):
            def _executor(args=None, *, query: str = "",
                          logger=None, **kwargs) -> str:
                mgr = get_manager()
                return mgr.call_tool(tool, args or {}, server_name=srv)
            return _executor

        class _MCPToolModule:
            """动态生成的 skill 模块，提供 execute() 方法。"""
            pass
        _MCPToolModule.execute = staticmethod(_make_tool_executor(_srv, _name))
        module = _MCPToolModule()

        # 构造 SkillInfo（直接访问 _agent 的类）
        full_desc = f"[MCP] {server_name}: {description}{zh_suffix}" if description else f"[MCP] {server_name}/{orig_name}"
        info = _agent.SkillInfo(
            name=full_name,
            desc=full_desc,
            usage=f"MCP 工具: {server_name}.{orig_name}。用法: <<<TOOL:{full_name}({{参数 JSON}})>>>",
            tool_def=tool_def,
            module_path=f"mcp://{server_name}/{orig_name}",  # 占位，便于调试
            keywords=keywords,
            _module=module,  # 不使用懒加载 —— 直接用我们的模块对象
        )
        _agent._REGISTERED_SKILLS[full_name] = info
        registered += 1
        logger.info("📋 注册 MCP skill: %s — %s", full_name, description[:80])

    if registered:
        logger.info("✅ 共注册 %d 个 MCP 工具", registered)
    return registered


# ============================================================================
#  本模块作为 skill 的入口（手动调用 MCP 工具的兜底路径）
# ============================================================================

def execute(args: Dict[str, Any], *, query: str = "", logger=None) -> str:
    """Skill 执行函数 —— 通用 MCP 工具调用入口。

    实际上大部分 MCP 工具已经通过 register_mcp_tools()
    以独立 skill 的形式注册，这个函数作为兜底/直接调用使用。
    """
    if not args or not isinstance(args, dict):
        return "(mcp: 参数必须是 JSON 对象，含 server + tool 字段)"

    server_name = args.get("server")
    tool_name = args.get("tool")
    tool_args = args.get("args") or args.get("arguments") or {}

    if not server_name or not tool_name:
        manager = get_manager()
        available = manager.list_servers()
        if not available:
            return "(mcp: 当前没有已配置的 MCP Server。请在 mcp_servers.json 中配置后重启 Agent。)"
        sample = manager.list_all_tools()[:3]
        hint = "\n".join(
            f"  · {t.get('_full_name')}: {str(t.get('description', ''))[:60]}"
            for t in sample
        )
        return (f"(mcp: 需要 'server' 和 'tool' 参数。\n"
                f"当前 MCP Server: {', '.join(available)}\n"
                f"可用工具示例:\n{hint})")

    manager = get_manager()
    return manager.call_tool(tool_name, tool_args, server_name=server_name)


# ============================================================================
#  便捷工具：在终端/脚本中快速测试 MCP 连接
# ============================================================================

def main():
    """命令行模式: python -m skills.mcp [server_name] [tool_name] [args_json]"""
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s | %(message)s")
    manager = get_manager()
    if not manager.has_servers():
        print("没有可连接的 MCP Server。请创建 mcp_servers.json。")
        print("示例:")
        print(json.dumps({
            "servers": {
                "filesystem": {
                    "command": "npx",
                    "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
                }
            }
        }, indent=2))
        return

    if len(sys.argv) < 3:
        # 展示所有 Server 和工具
        print("=== 已连接的 MCP Server ===")
        for srv in manager.list_servers():
            print(f"\n  Server: {srv}")
            tools = manager._servers[srv].list_tools()
            for t in tools:
                print(f"    - {t.get('name')}: {str(t.get('description', ''))[:80]}")
        print("\n用法: python -m skills.mcp <server> <tool> <args_json>")
        return

    srv, tool = sys.argv[1], sys.argv[2]
    args = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
    result = manager.call_tool(tool, args, server_name=srv)
    print(result)


if __name__ == "__main__":
    main()
