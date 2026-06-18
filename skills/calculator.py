"""
Skill: calculator（安全数学计算器）
————————————————————————————————————————
作用：执行常见的数学表达式（加减乘除、幂、括号、sqrt 等）。
适用：当用户问题需要精确的数值计算时使用。

调用示例：
  <<<TOOL:calculator({"expression": "23 * 456.7"})>>>
  <<<TOOL:calculator({"expression": "sqrt(16) + 2^10"})>>>
"""
import ast
import math
import logging
from typing import Dict, Any

SKILL_NAME = "calculator"
SKILL_DESC = "安全数学计算器，支持加减乘除、幂、括号、三角函数、平方根、对数等。"
SKILL_KEYWORDS = [
    "计算", "算", "数学", "加减", "乘除", "平方", "开方", "三角函数",
    "对数", "幂", "公式", "calc", "calculator", "math", "compute",
]
SKILL_USAGE = (
    '参数 {"expression": "数学表达式字符串"}。例如: '
    '<<<TOOL:calculator({"expression": "23 * 456.7 + sqrt(16)"})>>>'
)
TOOL_DEF = {
    "type": "object",
    "properties": {
        "expression": {
            "type": "string",
            "description": "待计算的数学表达式，例如 '123 * 45'、'sqrt(16)'、'2^10'、'sin(pi/2)'",
        }
    },
    "required": ["expression"],
}

_logger = logging.getLogger("skill.calc")

# 允许的安全函数与常量
_SAFE_BUILTINS = {
    "abs": abs, "min": min, "max": max, "round": round,
    "int": int, "float": float, "bool": bool,
}
_SAFE_MATH = {name: getattr(math, name) for name in dir(math) if not name.startswith("_")}
# 用户友好的 ^ 运算符替换：在计算前把 ^ 替换为 **


def _safe_eval(expr: str) -> Any:
    """仅允许常量、运算符、函数调用；禁止其他 AST 元素以确保安全。"""
    # 节点白名单：表达式壳 + 常量 + 各种运算符 + 函数调用 + 名字
    allowed_nodes = (
        ast.Expression,
        ast.Constant, ast.Num, ast.Str,  # 各种 Python 版本的常量
        ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
        ast.Call, ast.Name,
    )
    # 运算符白名单
    allowed_ops = (
        ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
        ast.UAdd, ast.USub, ast.Not, ast.Invert,
        ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
        ast.And, ast.Or,
    )

    tree = ast.parse(expr, mode="eval")
    for node in ast.walk(tree):
        # 运算符节点（Add/Mult/Pow 等）、上下文节点（Load/Store/Del）直接放行
        if isinstance(node, (ast.Load, ast.Store, ast.Del,
                               ast.Add, ast.Sub, ast.Mult, ast.Div,
                               ast.FloorDiv, ast.Mod, ast.Pow,
                               ast.UAdd, ast.USub, ast.Not, ast.Invert,
                               ast.Eq, ast.NotEq, ast.Lt, ast.LtE,
                               ast.Gt, ast.GtE, ast.And, ast.Or)):
            continue
        if not isinstance(node, allowed_nodes):
            raise ValueError(f"不支持的表达式元素: {type(node).__name__}")
        if isinstance(node, ast.BinOp) and not isinstance(node.op, allowed_ops):
            raise ValueError(f"不支持的运算符: {type(node.op).__name__}")
        if isinstance(node, ast.UnaryOp) and not isinstance(node.op, allowed_ops):
            raise ValueError(f"不支持的一元运算符: {type(node.op).__name__}")
        if isinstance(node, ast.Compare):
            for op in node.ops:
                if not isinstance(op, allowed_ops):
                    raise ValueError(f"不支持的比较运算符: {type(op).__name__}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise ValueError("只允许以 plain name 形式调用函数")
    env: Dict[str, Any] = {}
    env.update(_SAFE_BUILTINS)
    env.update(_SAFE_MATH)
    env["pi"] = math.pi
    env["e"] = math.e
    return eval(compile(tree, "<calculator>", "eval"), {"__builtins__": {}}, env)


def execute(args: Dict[str, Any], *, query: str = "", logger=None) -> str:
    log = logger or _logger
    expr = str(args.get("expression", "")).strip()
    if not expr:
        return "(计算器工具调用缺少 expression 参数)"
    # 规范化常见符号
    norm = expr.replace("^", "**").replace("×", "*").replace("÷", "/").replace("−", "-")
    try:
        value = _safe_eval(norm)
    except ZeroDivisionError:
        return "(计算错误: 除零)"
    except (ValueError, SyntaxError, NameError, TypeError) as e:
        return f"(计算错误: {e})"
    except Exception as e:
        return f"(未知计算错误: {e})"

    # 格式化为易读字符串
    if isinstance(value, float):
        if value.is_integer():
            s = str(int(value))
        else:
            s = f"{value:.10g}"
    else:
        s = str(value)

    log.info("计算: %s = %s", expr, s)
    return f"表达式: {expr}\n计算结果: {s}\n（如用于后续推理，请直接引用此结果。）"
