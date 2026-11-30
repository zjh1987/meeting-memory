"""录音内容质量门槛：过短或只有口头语时不进入纪要与历史记录。"""

import re

MIN_HAN_CHARS = 50
MIN_MEANINGFUL_CHARS = 25
MIN_UNIQUE_CHARS = 10

HAN = re.compile(r"[\u4e00-\u9fff]")
FILLERS = (
    "怎么说呢", "也就是说", "这个这个", "那个那个", "对对对",
    "嗯嗯", "啊啊", "呃呃", "哦哦", "然后", "就是", "这个", "那个",
    "好的", "谢谢", "嗯", "啊", "呃", "哦", "噢", "唉", "对",
)


def analyze(segments: list[dict], min_chars: int = MIN_HAN_CHARS) -> tuple[bool, str]:
    """返回 (是否跳过, 原因)。只统计汉字，口头语不计入有效内容。"""
    text = "".join(str(item.get("text") or "") for item in segments)
    total = len(HAN.findall(text))
    if total < min_chars:
        return True, f"转写仅 {total} 个汉字，少于 {min_chars} 个，已跳过"
    cleaned = text
    for token in FILLERS:
        cleaned = cleaned.replace(token, "")
    meaningful_chars = HAN.findall(cleaned)
    meaningful = len(meaningful_chars)
    unique = len(set(meaningful_chars))
    if meaningful < MIN_MEANINGFUL_CHARS or unique < MIN_UNIQUE_CHARS:
        return True, (f"未识别到实质性内容（有效汉字 {meaningful}，"
                      f"不同汉字 {unique}），已跳过")
    return False, ""
