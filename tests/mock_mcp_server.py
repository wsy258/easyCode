"""
模拟 MCP Server —— 用于测试 MCP 客户端和工具注册流程。
实现一个简单的 "echo" 和 "math" 工具，响应 JSON-RPC 2.0 请求。
"""
import sys
import json

def main():
    tools = [
        {
            "name": "echo",
            "description": "回显输入的文本。用来测试 MCP 连接。",
            "inputSchema": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "要回显的文本"}},
                "required": ["text"]
            }
        },
        {
            "name": "math_add",
            "description": "计算两个数的和。用来测试带参数的 MCP 工具调用。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "a": {"type": "number", "description": "第一个数"},
                    "b": {"type": "number", "description": "第二个数"}
                },
                "required": ["a", "b"]
            }
        },
        {
            "name": "get_status",
            "description": "获取系统状态信息（无参数）。",
            "inputSchema": {"type": "object", "properties": {}, "required": []}
        }
    ]

    # 逐行读取 stdin（JSON-RPC 请求）并响应
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        method = req.get("method", "")
        req_id = req.get("id")
        params = req.get("params", {}) or {}

        response = None

        if method == "initialize":
            response = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "mock-mcp-server", "version": "1.0.0"}
                }
            }

        elif method == "notifications/initialized":
            # notification，无响应
            continue

        elif method == "tools/list":
            response = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": tools}
            }

        elif method == "tools/call":
            tool_name = params.get("name")
            args = params.get("arguments", {}) or {}

            if tool_name == "echo":
                content = [{"type": "text", "text": args.get("text", "(无内容)")}]
                response = {"jsonrpc": "2.0", "id": req_id, "result": {"content": content}}

            elif tool_name == "math_add":
                result = args.get("a", 0) + args.get("b", 0)
                content = [{"type": "text", "text": f"{args.get('a')} + {args.get('b')} = {result}"}]
                response = {"jsonrpc": "2.0", "id": req_id, "result": {"content": content}}

            elif tool_name == "get_status":
                content = [{"type": "text", "text": "System OK. Time: " + __import__("time").strftime("%H:%M:%S")}]
                response = {"jsonrpc": "2.0", "id": req_id, "result": {"content": content}}

            else:
                response = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"未知工具: {tool_name}"}],
                        "isError": True
                    }
                }

        elif method == "shutdown":
            # 退出
            sys.exit(0)

        if response is not None and req_id is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
