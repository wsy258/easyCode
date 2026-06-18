"""
Skill: vision（多模态 / 图片理解）
————————————————————————————————————
作用: 当用户问题里提到"看看这张图"、"图片里有什么"、或上传了图片后，
      模型可以显式调用此工具来分析图片内容；实际由火山方舟 /api/v3/responses
      的多模态能力完成推理。
注意: 默认情况下 main agent 会把用户上传的图片自动注入到最后一条 user 消息里，
      不需要手动调这个 skill。这个 skill 主要是让 LLM 在多轮推理中有一个
      "重新看图/换角度看图" 的显式工具节点。

调用示例:
  <<<TOOL:vision({"images": ["data:image/jpeg;base64,/9j/4AAQ..."],
                   "question": "帮我描述这张图片的内容"})>>>
"""
import json
import logging
from typing import Dict, Any, List, Optional

try:
    import agent_react as _main  # 主脚本中的 ark_function_call / metrics 工具
except Exception:
    _main = None

SKILL_NAME = "vision"
SKILL_DESC = "图片理解/多模态分析。当问题里包含图片或需要看图时使用。"
SKILL_KEYWORDS = [
    "图片", "图像", "看图", "照片", "截图", "视觉", "vision",
    "image", "photo", "picture", "多模态", "识别", "描述图片",
]
SKILL_USAGE = (
    '参数 {"images": ["data:image/xxx;base64,...", ...], "question": "针对图片的问题(可选)"}。 '
    '例如: <<<TOOL:vision({"images": [...], "question": "描述图片内容"})>>> '
    '（images 为前端上传的图片 base64 或 data URL；若用户仅上传图片未指定 question，可省略 question。）'
)
TOOL_DEF = {
    "type": "object",
    "properties": {
        "images": {
            "type": "array",
            "items": {"type": "string"},
            "description": "图片列表，每项是 base64 data URL，例如 data:image/jpeg;base64,/9j/4AAQ...",
        },
        "question": {
            "type": "string",
            "description": "可选。针对图片的具体问题；为空时使用默认'请描述这张图片'。",
        },
    },
    "required": ["images"],
}

_logger = logging.getLogger("skill.vision")
_MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 单张 < 5MB 的粗略校验（字符数）


def _estimate_bytes(data_url: str) -> int:
    s = data_url
    if "," in s:
        s = s.split(",", 1)[1]
    return len(s) * 3 // 4


def execute(args: Dict[str, Any], *, query: str = "", logger=None, metrics=None) -> str:
    log = logger or _logger
    images = args.get("images") or []
    if not isinstance(images, list):
        images = [images]
    # 兼容纯文本 query（模型可能把图片地址塞在 query 里而不是 images 数组）
    fallback_images = [q for q in [str(query or "")] if q.startswith("data:image")]
    if not images and fallback_images:
        images = fallback_images
    images = [str(x) for x in images if x]

    if not images:
        return "(vision 工具调用缺少图片；请先上传图片或在 images 参数中提供图片的 base64。)"

    # 基本大小校验
    too_large = [i + 1 for i, img in enumerate(images) if _estimate_bytes(img) > _MAX_IMAGE_BYTES]
    if too_large:
        return f"(图片过大：第 {', '.join(map(str, too_large))} 张超过 5MB；请压缩后重试。)"

    if _main is None or not hasattr(_main, "ark_function_call"):
        return "(当前环境无法调用主模块；请在 agent 主进程中使用此工具。)"

    q = (str(args.get("question") or "") or "请描述这张图片的内容，并回答用户的问题。").strip()

    # 构造一条仅用于工具结果的独立消息（不污染对话上下文）
    inner_messages = [
        {"role": "system", "content": "你是一个多模态助手，可以看图回答。"},
        {"role": "user", "content": q},
    ]

    try:
        # 用本地 metrics 占位（如果未提供）
        local_metrics = metrics
        if local_metrics is None and hasattr(_main, "LLMMetrics"):
            local_metrics = _main.LLMMetrics()

        res = _main.ark_function_call(inner_messages, local_metrics, use_tools=False, images=images)
        content = (res or {}).get("content", "").strip()
        err_code = (res or {}).get("error_code")
        if err_code:
            return f"(图片理解工具调用失败：{res.get('user_error') or res.get('error_msg') or err_code})"
        if not content:
            return "(图片理解工具返回空内容，请换一张更清晰的图片重试。)"
        return f"【图片理解结果 - 共 {len(images)} 张】\n{content}"
    except Exception as e:
        log.exception("vision 工具执行异常")
        return f"(图片理解工具执行异常: {e})"
