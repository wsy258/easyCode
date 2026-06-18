# 🤖 AI Agent — 代码开发助手

基于火山方舟 API 的 ReAct 模式 AI Agent。定位为**资深代码开发助手**，擅长阅读、修改、测试项目代码，自带本地知识库和多模态（图片理解）能力。

**现在支持 MCP (Model Context Protocol)** — 可以连接任意 MCP Server 扩展能力，默认集成 CodeGraph 语义代码分析。

支持两种交互方式：
- **🌐 Web 界面** — 浏览器聊天，适合日常工作
- **💻 终端界面** — REPL 风格，适合 SSH / 服务器环境

---

## ✨ 功能特性

### 核心能力
| 能力 | 说明 |
|------|------|
| 💬 多轮对话 | 自动记忆历史上下文，支持连续追问；按 session_id 隔离 |
| 🧭 智能路由 | 根据问题自动选择最合适的工具；代码分析任务优先使用 CodeGraph |
| 🔧 **内置工具 + MCP 扩展** | 10 个内置工具 + 任意 MCP Server 动态注册（CodeGraph 已预置） |
| 🔍 CodeGraph 语义分析 | 基于 AST 的项目级索引，支持 symbol 搜索/调用关系/影响分析 |
| 💭 推理模式 | 可选开启模型自身的推理/思考（`ARK_REASONING`） |
| 💰 成本估算 | 实时显示 token 消耗与人民币成本 |
| 📋 智能上下文管理 | 双阶段保护：8K token 硬截断 + 3K token 触发 LLM 自动总结 |
| 📄 项目背景注入 | `AGENTS.md` 内容自动注入 system prompt，让模型了解项目结构 |

### 支持的工具

**内置工具**（10 个，启动即注册）

| 工具 | 能力 | 典型问题 |
|------|------|----------|
| **code_search** | 关键词/正则搜索代码内容 | "哪里使用了XXX？" "给我搜一下 XX 函数" |
| **read_file** | 读取已知路径的文件/目录 | "读一下 agent_react.py" |
| **file_editor** | 创建/修改/删除文件 | "把这个函数改成 XX" "新建一个文件" |
| **code_executor** | 执行命令行操作（白名单） | "跑一下测试" "检查语法" |
| **code_ast** | AST 结构分析（函数/类/接口） | "这个文件有哪些函数？" "XX 在哪定义？" |
| **git** | Git 仓库交互（status/diff/log/blame/commit） | "最近改了什么？" "谁写的这行？" |
| **search_knowledge_base** | 本地私有知识库检索 | "作者的简介？" "项目文档 XX" |
| **web_search** | 联网搜索 | "最新的新闻？" "查一下 XX" |
| **vision** | 图片理解 / 多模态 | "这张图片里有什么？" |
| **calculator** | 数学计算 | "123 × 456 = ?" |

**MCP 动态工具**（通过 `mcp_servers.json` 配置，启动时自动发现）

| 工具 | 能力 | 典型问题 |
|------|------|----------|
| **codegraph_explore** | 语义探索：symbols + 调用关系 + 代码（主工具） | "分析一下这个项目的架构" "这个函数做了什么" |
| **codegraph_search** | 符号搜索（比 code_search 更精准，基于 AST） | "哪里定义了 route_tools？" |
| **codegraph_callers** | 调用者分析（谁调用了某个 symbol） | "dispatch_tool 被谁调用？" |
| **codegraph_node** | 读取文件或单个符号的源码 | "read_file 的完整实现" |
| **mcp** | 通用 MCP 桥接（兜底：手动指定 server + tool） | "调用 filesystem 的 read_file" |

> 可在 `mcp_servers.json` 中添加任意 MCP Server，工具自动出现在 Agent 可用工具列表中。

---

## 🚀 快速开始

### 1. 配置环境变量

```bash
# 必填：火山方舟 API 凭证
export ARK_API_KEY="your-api-key-here"
export MODEL_EP_ID="ep-your-model-endpoint"

# 可选：自定义
export ARK_REASONING=""             # 空=关闭；low/medium/high 开启模型自身推理
export ARK_MAX_OUTPUT_TOKENS=16384  # 输出 token 上限（推理模式建议加大）
export COST_INPUT=0.002             # 1K 输入 token 成本（¥）
export COST_OUTPUT=0.008            # 1K 输出 token 成本（¥）
export MAX_CONTEXT_TOKENS=8000      # 历史对话 token 上限（超过从最旧开始丢弃）
export SUMMARY_TRIGGER_TOKENS=3000  # 触发自动总结的阈值（超过则调用 LLM 压缩旧对话）
```

### 2. [可选] 安装并初始化 CodeGraph MCP Server

CodeGraph 提供代码语义分析能力。不装也能用，但强烈建议：

```bash
# 2a. 安装 CodeGraph（npm 方式最简单；也可用 curl 安装脚本）
npm install -g @colbymchenry/codegraph

# 2b. 在项目目录建立代码索引（只需跑一次；代码大改动后可重跑）
cd /path/to/your/project
codegraph init -i
```

### 3. [可选] 配置其他 MCP Server

复制示例文件，按需要添加更多 MCP Server（GitHub、文件系统等）：

```bash
cp mcp_servers.json.example mcp_servers.json
# 编辑 mcp_servers.json，填入 command + args
```

> **零配置也能用**：默认 `mcp_servers.json` 已包含 CodeGraph Server 定义（需先完成上面步骤 2）。如果没有 `mcp_servers.json`，Agent 会走纯内置工具模式，功能降级但依然可用。

### 4A. 使用 Web 界面（推荐默认方式）

```bash
cd /path/to/project
python3 agent_react.py
# 访问: http://127.0.0.1:8899
```

### 4B. 使用终端界面

```bash
cd /path/to/project
python3 chat_repl.py

# 带参数启动：
python3 chat_repl.py --stream     # 启用流式输出
python3 chat_repl.py --verbose    # 显示工具调用、推理过程、成本
```

终端界面支持命令：

| 命令 | 功能 |
|------|------|
| `/help` | 显示帮助 |
| `/reset` | 重置会话（清空历史对话） |
| `/clear` | 清屏 |
| `/stream` | 切换流式 / 非流式 |
| `/verbose` | 切换详细 / 简洁模式 |
| `/session` | 查看当前 session_id |
| `/exit` 或 Ctrl+D | 退出 |

---

## 🧠 上下文管理机制（它是怎么"记住"的）

```
用户消息 → ReAct 循环（临时调用工具）→ 最终答案 → 存入 memory_web.json
                                                              │
   ┌──────────────────────────────────────────────────────────┘
   │
   └→ 两阶段保护：
      ① 硬截断：只保留最近 10 轮对话（20 条消息）；如仍 > MAX_CONTEXT_TOKENS（8K）
         则从最旧开始每轮丢 2 条直到符合预算
      ② 自动总结：添加新消息后若总历史 > SUMMARY_TRIGGER_TOKENS（3K）
         调用 LLM 把旧对话压缩成 1 条 summary，只保留最近 6+ 轮原对话
```

- **隔离**：每个 `session_id` 有独立的 history 和 summary（文件：`memory_web.json`）
- **持久化**：每条回答后自动写入磁盘
- **项目背景**：`AGENTS.md`（约 500 字）会被注入每条 system prompt，让模型了解项目结构
- **工具选择**：每次查询都会重新路由，根据关键词匹配动态推荐 top-3 工具

---

## 🔌 MCP 集成指南

### 工作原理

```
Agent (agent_react.py)
  ├─ route_tools()  → 关键词匹配，排序工具
  └─ dispatch_tool(name, args)
         │
         ├─ 若 name 是内置 skill → 直接 execute()
         └─ 否则走 MCP 桥接 (skills/mcp.py)
                │
                └─ MCP 客户端 (skills/mcp_client.py)
                       └─ JSON-RPC 2.0 over stdio
                              └─ 外部 MCP Server (CodeGraph / GitHub / ...)
```

### 添加一个新的 MCP Server

1. **在 `mcp_servers.json` 中添加配置**：

```json
{
  "servers": {
    "codegraph": {
      "command": "codegraph",
      "args": ["serve", "--mcp", "--path", "/your/project/path"]
    },
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/path/to/allow"]
    }
  }
}
```

2. **重启 Agent** — 工具会被自动发现、注册，并出现在智能路由的推荐列表中

3. **验证**：在 Agent 中问 "分析一下项目结构"，应该会自动用 `codegraph_explore`

### MCP 工具是怎么被选中的？

MCP Server 的每个工具被登记为一个虚拟的 SkillInfo，与内置工具（code_search / read_file 等）平等地参与关键词路由。

- CodeGraph 的工具被标记为代码分析类，中文查询含 "分析/架构/调用/实现原理" 时会排在第 1 位
- MCP 工具的描述会被自动注入 system prompt，带 `[MCP] server_name:` 前缀

---

## 📁 项目结构

```
.
├── agent_react.py           # 🚀 主程序：ReAct 循环 + Web 服务 (FastAPI)
│   · Memory 类             #    单会话的历史/摘要管理
│   · SessionStore          #    多会话隔离仓库
│   · route_tools()         #    关键词路由（带 CodeGraph 优先规则）
│   · build_system_prompt_for_query()  #    动态生成 system prompt
│   · run_agent()           #    ReAct 主循环
│   · dispatch_tool()       #    工具调用分发（内置 + MCP）
│   · ark_function_call()   #    火山方舟 API 调用
│
├── chat_repl.py            # 💻 终端交互：REPL 模式
├── chat.py                 # 📜 旧版 LangChain 聊天（保留向后兼容）
│
├── AGENTS.md               # 📄 项目上下文（Agent 启动时注入 system prompt，前 500 字）
├── memory_web.json         # 💾 对话记忆持久化文件（自动生成，各 session 独立）
├── mcp_servers.json        # 🔌 MCP Server 配置（当前项目的 CodeGraph 等）
├── mcp_servers.json.example# 🔌 MCP Server 配置模板（可复制参考）
│
├── skills/                 # 🔧 工具模块目录（启动时自动扫描注册）
│   ├── code_search.py      #    代码内容搜索
│   ├── read_file.py        #    文件读取 / 目录列出
│   ├── file_editor.py      #    文件创建 / 修改 / 删除
│   ├── code_executor.py    #    代码执行（命令白名单）
│   ├── code_ast.py         #    AST 结构分析
│   ├── git.py              #    Git 仓库交互
│   ├── knowledge_base.py   #    本地私有知识库
│   ├── vision.py           #    图片理解
│   ├── web_search.py       #    联网搜索
│   ├── calculator.py       #    数学计算
│   │
│   ├── mcp_client.py       #    🔌 MCP 客户端：JSON-RPC over stdio, 多 Server 管理
│   └── mcp.py              #    🔌 MCP Skill 桥接：把 MCP 工具动态注册为 Agent Skill
│
├── tests/                  # 🧪 测试脚本（Mock MCP Server 等）
├── templates/              # 🎨 Web 模板
│   └── chat.html           #    聊天界面
├── docs/                   # 📚 本地知识库文档（被 search_knowledge_base 检索）
├── chroma_db/              # 💽 Chroma 向量数据库（自动生成）
├── ingest.py               # 📥 文档摄入脚本（构建知识库向量索引）
└── .codegraph/             # 📊 CodeGraph 项目索引（自动生成，不要提交到 git）
```

---

## 🔧 添加自定义工具

### 方式一：内置 Skill（推荐用于稳定的高频工具）

在 `skills/` 目录下新增 `your_tool.py`，遵循以下模板即可**自动注册**（无需改任何代码）：

```python
# skills/your_tool.py
SKILL_NAME = "your_tool"
SKILL_DESC = "一句话说明这个工具能做什么"
SKILL_USAGE = "参数: {\"key\": \"value\"}。典型问题：XX"
SKILL_KEYWORDS = ["关键词1", "关键词2"]   # 用于路由匹配

TOOL_DEF = {
    "type": "object",
    "properties": {
        "arg1": {"type": "string", "description": "参数说明"},
    },
    "required": ["arg1"],
}

def execute(args, *, query="", logger=None) -> str:
    """工具执行函数。返回文本结果。"""
    value = args.get("arg1", "")
    return f"处理结果: {value}"
```

保存后重启 Agent，工具自动出现在可用列表中。

### 方式二：MCP Server（推荐用于外部工具/服务）

1. 安装任何符合 MCP 协议的 Server
2. 在 `mcp_servers.json` 中配置
3. 重启 Agent — 工具会被**自动发现**并注册，参与智能路由

```json
{
  "servers": {
    "my_server": {
      "command": "npx",
      "args": ["-y", "@myorg/mcp-server-name"]
    }
  }
}
```

---

## 🎯 使用建议

### 代码开发场景
- **优先让 CodeGraph 理解项目**："分析一下这个项目的架构" — CodeGraph 会给出准确的符号/调用关系
- **改代码前先让它读**："帮我读一下 agent_react.py，然后改 XXX" — 避免凭空猜测
- **改完后跑测试**："改完了，帮我执行一下 `python3 -m py_compile agent_react.py` 验证语法"
- **不知路径时先搜**：CodeGraph 的 `codegraph_search` 比 `code_search` 更精准（符号级）

### Git 场景
- "最近有什么改动？" → `git status + diff`
- "这个文件是谁写的？" → `git blame`
- "最近 5 次 commit 的信息" → `git log`

### 与 MCP 工具交互
- 显式指名："用 codegraph_explore 分析一下 route_tools 函数"
- 自然提问即可，路由系统会根据关键词自动选择最合适的工具

### 技巧
- 使用 `--verbose` 参数查看推理过程，方便理解 Agent 的决策
- `/reset` 开启新对话，避免历史上下文污染
- 复杂问题拆成多步：先让它了解上下文，再逐步深入
- 想了解 Agent 自身架构？直接问 "分析一下 agent_react.py 的上下文管理" 😎

---

## ⚠️ 安全说明

- **code_executor** 使用命令白名单过滤 + 超时保护（默认 60s，最大 300s）
- **git** 仅限在当前工作区内操作，禁止 `--force`、`--hard` 等危险操作
- **file_editor** 无路径限制，可直接修改项目文件。重要操作建议手动备份后再执行
- **MCP Server** 遵循其自身的安全模型（如 filesystem server 限制在指定目录）
- 所有工具调用的参数与结果都会被模型看到（用于 ReAct 思考），不会泄露给外部

---

## 📝 License

本项目为作者私有工作助手。请勿分发。
