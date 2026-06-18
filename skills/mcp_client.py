"""
MCP (Model Context Protocol) 客户端 —— 支持多 MCP Server
==========================================================

功能:
  - 通过 stdio (子进程) 连接多个 MCP Server
  - 自动发现 MCP Server 暴露的工具列表
  - 统一调用接口：call_tool(server_name, tool_name, args)
  - 支持热插拔：运行时可新增/移除 MCP Server

协议: JSON-RPC 2.0 over stdio (Newline-delimited JSON)

参考: https://modelcontextprotocol.io

使用方式:
    manager = MCPManager()
    manager.add_server("filesystem", {
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "/path/to/project"]
    })
    tools = manager.list_all_tools()
    result = manager.call_tool("filesystem", "read_file", {"path": "/tmp/test.txt"})
    manager.cleanup()
"""

import os
import sys
import json
import time
import shlex
import signal
import logging
import subprocess
import importlib.util
from typing import Dict, List, Any, Optional, Tuple

logger = logging.getLogger("mcp_client")


# ============================================================================
#  MCP 进程管理（单个 MCP Server 的连接）
# ============================================================================

class MCPServerConnection:
    """与单个 MCP Server 的连接（JSON-RPC 2.0 over stdio）。"""

    def __init__(self, server_name: str, config: Dict[str, Any], timeout: float = 10.0):
        self.server_name = server_name
        self.config = config
        self.timeout = timeout
        self._proc: Optional[subprocess.Popen] = None
        self._request_id = 0
        self._initialized = False
        self._tools_cache: Optional[List[Dict[str, Any]]] = None

    # ---- 生命周期 ----

    def connect(self) -> bool:
        """启动子进程并发送 initialize 请求。"""
        if self._proc is not None:
            return True

        try:
            cmd = self.config.get("command")
            args = list(self.config.get("args") or [])
            cwd = self.config.get("cwd") or os.getcwd()

            if not cmd:
                logger.error("[%s] 缺少 command 配置", self.server_name)
                return False

            # 启动子进程（PIPE 连接 stdin/stdout/stderr）
            full_cmd = [cmd] + args
            logger.info("[%s] 启动 MCP Server: %s", self.server_name, " ".join(full_cmd))

            self._proc = subprocess.Popen(
                full_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                text=True,
                bufsize=1,
                env=self._build_env(),
            )

            # Step 1: 发送 initialize
            init_result = self._request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "clientInfo": {"name": "react-agent", "version": "1.0.0"},
            })
            if init_result is None:
                logger.error("[%s] initialize 失败", self.server_name)
                return False

            # Step 2: 发送 initialized/ready（有些 MCP Server 需要）
            try:
                self._notify("notifications/initialized", {})
            except Exception:
                pass

            self._initialized = True
            logger.info("[%s] 连接成功", self.server_name)
            return True

        except Exception as e:
            logger.exception("[%s] 连接异常: %s", self.server_name, e)
            self._safe_kill()
            return False

    def _build_env(self) -> Dict[str, str]:
        """构建子进程环境变量（继承当前环境，确保 PATH 完整）。"""
        env = os.environ.copy()
        # 确保 UTF-8 编码
        env["PYTHONIOENCODING"] = "utf-8"
        env["LANG"] = env.get("LANG", "en_US.UTF-8")
        return env

    def disconnect(self):
        """关闭连接。"""
        if self._proc:
            try:
                self._notify("shutdown", {})
            except Exception:
                pass
            self._safe_kill()
            self._proc = None
            self._initialized = False
            self._tools_cache = None

    def _safe_kill(self):
        """安全地终止子进程。"""
        if self._proc is None:
            return
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
        except Exception:
            pass
        try:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=3)
        except Exception:
            pass

    # ---- JSON-RPC 通信 ----

    def _request(self, method: str, params: Dict[str, Any] = None) -> Optional[Dict[str, Any]]:
        """发送 JSON-RPC 请求并等待响应。"""
        if self._proc is None:
            logger.error("[%s] 未连接", self.server_name)
            return None

        self._request_id += 1
        req = {
            "jsonrpc": "2.0",
            "id": self._request_id,
            "method": method,
            "params": params or {},
        }

        try:
            # 发送请求（一行 JSON + 换行）
            line = json.dumps(req, ensure_ascii=False)
            self._proc.stdin.write(line + "\n")
            self._proc.stdin.flush()

            # 读取响应（可能有多行，找到匹配 id 的响应即可）
            deadline = time.time() + self.timeout
            while time.time() < deadline:
                if self._proc.stdout is None:
                    break
                raw = self._proc.stdout.readline()
                if not raw:
                    break
                raw = raw.strip()
                if not raw or raw.startswith("#"):
                    continue

                try:
                    resp = json.loads(raw)
                except json.JSONDecodeError:
                    # 某些 MCP Server 输出非 JSON 文本，忽略
                    continue

                # 跳过 notification（无 id）
                if "id" not in resp:
                    # 打印到 stderr 的日志信息，忽略
                    continue

                # 匹配 id
                if resp.get("id") == self._request_id:
                    if "result" in resp:
                        return resp["result"]
                    elif "error" in resp:
                        logger.error("[%s] MCP 错误: %s", self.server_name, resp["error"])
                        return None
                    return resp
                else:
                    # 可能是之前请求的延迟响应，忽略
                    continue

            logger.error("[%s] 超时等待响应", self.server_name)
            return None

        except (BrokenPipeError, OSError) as e:
            logger.error("[%s] 管道断开: %s", self.server_name, e)
            self._safe_kill()
            return None
        except Exception as e:
            logger.exception("[%s] 请求异常: %s", self.server_name, e)
            return None

    def _notify(self, method: str, params: Dict[str, Any] = None):
        """发送 notification（无 id，无需响应）。"""
        if self._proc is None:
            return
        try:
            req = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            line = json.dumps(req, ensure_ascii=False)
            self._proc.stdin.write(line + "\n")
            self._proc.stdin.flush()
        except Exception:
            pass

    # ---- 工具操作 ----

    def list_tools(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """获取此 MCP Server 暴露的工具列表。"""
        if self._tools_cache is not None and not force_refresh:
            return self._tools_cache

        if not self._initialized and not self.connect():
            return []

        result = self._request("tools/list", {})
        if result is None:
            self._tools_cache = []
            return []

        tools = result.get("tools", []) or []
        self._tools_cache = tools
        logger.info("[%s] 发现 %d 个工具", self.server_name, len(tools))
        return tools

    def call_tool(self, tool_name: str, args: Dict[str, Any]) -> str:
        """调用一个工具，返回格式化的结果字符串。"""
        if not self._initialized and not self.connect():
            return f"(MCP Server '{self.server_name}' 连接失败)"

        result = self._request("tools/call", {
            "name": tool_name,
            "arguments": args or {},
        })
        if result is None:
            return f"(MCP 工具 '{tool_name}' 调用失败)"

        # MCP 工具返回格式:
        #   { "content": [ { "type": "text", "text": "..." }, ... ],
        #     "isError": bool }
        is_error = result.get("isError", False)
        content = result.get("content", [])

        if is_error:
            err_msg = " / ".join(
                item.get("text", str(item)) for item in content if item
            ) or "未知错误"
            return f"(MCP 工具错误: {err_msg})"

        # 格式化 content 为可读字符串
        lines: List[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = item.get("type", "text")
            if itype == "text":
                lines.append(item.get("text", ""))
            elif itype == "image":
                data = item.get("data", "") or ""
                mime = item.get("mimeType", "image")
                lines.append(f"[Image: {mime} ({len(data)} bytes)]")
            elif itype == "resource":
                resource = item.get("resource", {})
                lines.append(f"[Resource: {resource.get('uri', '?')}]")
                text = item.get("text")
                if text:
                    lines.append(text)
            else:
                lines.append(str(item))

        result_text = "\n".join(line for line in lines if line)
        return result_text.strip() or "(空结果)"

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None


# ============================================================================
#  MCP Manager（管理多个 MCP Server，提供统一接口）
# ============================================================================

class MCPManager:
    """管理多个 MCP Server 连接，提供统一发现和调用接口。"""

    def __init__(self):
        self._servers: Dict[str, MCPServerConnection] = {}
        self._server_tools: Dict[str, List[Dict[str, Any]]] = {}  # server_name → tools
        self._tool_to_server: Dict[str, str] = {}  # tool_name → server_name (for dispatch)

    # ---- Server 管理 ----

    def add_server(self, server_name: str, config: Dict[str, Any]) -> bool:
        """新增一个 MCP Server。返回是否成功连接并发现工具。"""
        conn = MCPServerConnection(server_name, config)
        if not conn.connect():
            return False

        self._servers[server_name] = conn

        # 发现工具
        tools = conn.list_tools()
        self._server_tools[server_name] = tools
        for t in tools:
            # 存储 "server_name.tool_name" → 便于路由（保留原名也存一份映射）
            full_name = f"{server_name}.{t.get('name', 'unknown')}"
            self._tool_to_server[t.get("name", "unknown")] = server_name
            self._tool_to_server[full_name] = server_name

        return True

    def remove_server(self, server_name: str):
        """移除一个 MCP Server。"""
        conn = self._servers.pop(server_name, None)
        if conn:
            conn.disconnect()
        # 清理相关缓存
        self._server_tools.pop(server_name, None)
        for t in list(self._tool_to_server.keys()):
            if self._tool_to_server[t] == server_name:
                del self._tool_to_server[t]

    def has_servers(self) -> bool:
        return len(self._servers) > 0

    def list_servers(self) -> List[str]:
        return list(self._servers.keys())

    # ---- 工具发现 ----

    def list_all_tools(self) -> List[Dict[str, Any]]:
        """获取所有 MCP Server 的工具列表（扁平化，带 server_name 前缀）。"""
        all_tools = []
        for server_name, conn in self._servers.items():
            for tool in conn.list_tools():
                tool = dict(tool)
                tool["_server_name"] = server_name
                tool["_full_name"] = f"{server_name}.{tool.get('name', 'unknown')}"
                all_tools.append(tool)
        return all_tools

    # ---- 工具调用 ----

    def call_tool(self, tool_name: str, args: Dict[str, Any],
                  server_name: Optional[str] = None) -> str:
        """调用一个 MCP 工具。

        Args:
            tool_name: 工具名（可以是原始名如 'read_file'，也可以是完整名如 'filesystem.read_file'）
            args: 工具参数
            server_name: 可选，指定 MCP Server；不填时自动推断
        """
        # 推断 server_name
        srv = server_name
        if not srv:
            # 1) 完整名 "server.tool" 格式
            if "." in tool_name and tool_name.split(".")[0] in self._servers:
                parts = tool_name.split(".", 1)
                srv = parts[0]
                tool_name = parts[1]
            # 2) 简单名 → 查找哪个 Server 有这个工具
            elif tool_name in self._tool_to_server:
                srv = self._tool_to_server[tool_name]
            # 3) fallback: 遍历所有 server 找匹配
            else:
                for sname, conn in self._servers.items():
                    tools = conn.list_tools()
                    if any(t.get("name") == tool_name for t in tools):
                        srv = sname
                        break

        if not srv or srv not in self._servers:
            available = ", ".join(self._servers.keys()) or "(无)"
            return f"(找不到 MCP Server '{srv or tool_name}'。当前可用: {available})"

        conn = self._servers[srv]
        return conn.call_tool(tool_name, args)

    # ---- 清理 ----

    def cleanup(self):
        """关闭所有连接。"""
        for name in list(self._servers.keys()):
            conn = self._servers.pop(name)
            conn.disconnect()

    def __del__(self):
        try:
            self.cleanup()
        except Exception:
            pass


# ============================================================================
#  配置文件加载（读取 mcp_servers.json）
# ============================================================================

def load_mcp_servers_from_config(config_path: str,
                                 manager: Optional[MCPManager] = None) -> MCPManager:
    """从 JSON 配置文件加载多个 MCP Server。

    配置文件格式:
    {
        "servers": {
            "filesystem": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-filesystem", "/path/to/project"]
            },
            "my_custom_server": {
                "command": "python",
                "args": ["-m", "my_mcp_server"]
            }
        }
    }
    """
    manager = manager or MCPManager()

    if not os.path.isfile(config_path):
        logger.info("MCP 配置文件不存在: %s", config_path)
        return manager

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config = json.load(f)
    except Exception as e:
        logger.error("读取 MCP 配置失败: %s", e)
        return manager

    servers = config.get("servers") or config.get("mcpServers") or {}
    if not isinstance(servers, dict):
        logger.error("MCP 配置格式错误: 'servers' 应为 dict")
        return manager

    for name, server_config in servers.items():
        if not isinstance(server_config, dict):
            continue
        manager.add_server(name, server_config)

    return manager
