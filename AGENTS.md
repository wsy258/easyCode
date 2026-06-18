# AGENTS.md — 项目上下文与规范

## 项目概述
这是一个基于 ReAct 模式的 AI 智能助手（Agent），使用火山方舟 API 作为 LLM 后端。
项目根目录: /Users/bytedance/my_kb/

## 项目结构
- agent_react.py — 主入口，包含 Web 服务、ReAct 循环、工具路由
- skills/ — 工具模块目录
  - read_file.py — 文件读取/目录列表
  - file_editor.py — 文件编辑（read/write/append/delete/replace）
  - code_executor.py — 代码执行/测试运行
  - knowledge_base.py — 本地知识库检索
  - web_search.py — 联网搜索
  - calculator.py — 数学计算
  - vision.py — 图片理解
- memory_web.json — 会话记忆持久化文件

## 启动方式
```bash
cd /Users/bytedance/my_kb && python3 agent_react.py
```
服务运行在 http://127.0.0.1:8899

## 技术栈
- Python 3.9+
- FastAPI (Web 框架)
- 火山方舟 API (/api/v3/responses)
- 前端: 原生 HTML + JavaScript (内嵌在 CHAT_HTML 变量中)

## 代码规范
- Python 文件使用 4 空格缩进
- 函数和类使用中文注释
- 工具模块顶层定义: SKILL_NAME, SKILL_DESC, SKILL_KEYWORDS, TOOL_DEF
- 工具模块入口函数: execute(args, *, query="", logger=None) -> str

## 测试命令
```bash
# 语法检查
python3 -m py_compile agent_react.py
python3 -m py_compile skills/*.py

# 启动服务（手动测试）
python3 agent_react.py
```
