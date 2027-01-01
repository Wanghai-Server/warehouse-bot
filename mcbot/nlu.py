"""中文小工具：数量提取、口语清理、序号解析。"""
from __future__ import annotations

import re

CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
CN_UNITS = {"十": 10, "百": 100, "千": 1000}
CN_NUM_CHARS = "零〇一二两三四五六七八九十百千"

# 量词：只在这些字紧跟数字时才当成数量单位
MEASURE = "个块颗支把件张瓶桶份根条套对只枚粒组"

FILLERS = [
    "麻烦", "请帮我", "帮我", "给我", "我要", "我想", "想要", "需要", "来点", "拿点",
    "送到我身边", "送到身边", "我身边", "送过来", "送过来", "来一个", "来一组",
    "请问", "能不能", "可以", "一下", "一些", "那个", "这个",
    "拿", "取", "要", "把", "送", "给", "来", "请", "的", "吧", "呗", "吗", "呢",
    "啊", "了", "嗯", "谢谢", "我", "你", "帮我拿", "拿一些",
]

CANCEL_WORDS = ("取消", "不要了", "算了", "不用了", "不想要了", "放弃")
QUERY_WORDS = ("查库存", "查货", "还有多少", "还有吗", "库存", "有多少", "查询", "查一下", "有没有")
QUERY_PREFIX = re.compile(r"^(查一下|查查|查询|查|看看|有没有|还有)")
MENU_WORDS = ("菜单", "帮助", "help", "能做什么", "指令")


def normalize(text: str) -> str:
    """全角转半角、去空白、转小写（只对英文有效）。"""
    out = []
    for ch in text:
        code = ord(ch)
        if code == 0x3000:
            continue
        if 0xFF01 <= code <= 0xFF5E:
            ch = chr(code - 0xFEE0)
        if ch.isspace():
            continue
        out.append(ch)
    return "".join(out).lower()


def cn_to_int(s: str) -> int | None:
    if not s:
        return None
    total, section, number = 0, 0, 0
    for ch in s:
        if ch in CN_DIGITS:
            number = CN_DIGITS[ch]
        elif ch in CN_UNITS:
            unit = CN_UNITS[ch]
            if number == 0:
                number = 1
            section += number * unit
            number = 0
        else:
            return None
    return total + section + number


def _to_int(s: str) -> int | None:
    s = s.strip()
    if s.isdigit():
        return int(s)
    return cn_to_int(s)


def extract_qty(text: str, stack: int = 64) -> tuple[int | None, str]:
    """返回 (数量, 去掉数量后的文本)。识别 32 / 32个 / 一组 / 半组 / x32 / 十二个。"""
    # 1) 组
    m = re.search(r"(半|[" + CN_NUM_CHARS + r"]+|\d+)\s*组", text)
    if m:
        if m.group(1) == "半":
            qty = max(1, stack) // 2
        else:
            n = _to_int(m.group(1))
            qty = None if n is None else n * stack
        if qty:
            return qty, text[:m.start()] + text[m.end():]
    # 2) x32 / *32
    m = re.search(r"[xX×*]\s*(\d+)", text)
    if m:
        return int(m.group(1)), text[:m.start()] + text[m.end():]
    # 3) 阿拉伯数字（可跟一个量词）
    m = re.search(r"(\d+)\s*[" + MEASURE + r"]?", text)
    if m:
        return int(m.group(1)), text[:m.start()] + text[m.end():]
    # 4) 中文数字 + 量词
    m = re.search(r"([" + CN_NUM_CHARS + r"]+)\s*[" + MEASURE + r"]", text)
    if m:
        n = cn_to_int(m.group(1))
        if n:
            return n, text[:m.start()] + text[m.end():]
    # 5) 中文数字结尾，如“铁锭三”
    m = re.search(r"([" + CN_NUM_CHARS + r"]+)\s*$", text)
    if m and len(m.group(1)) <= 4 and not _looks_like_item_tail(m.group(1)):
        n = cn_to_int(m.group(1))
        if n:
            return n, text[:m.start()] + text[m.end():]
    return None, text


def _looks_like_item_tail(tail: str) -> bool:
    # 避免把“三叉戟”这类名字末尾误当数量
    return tail in ("叉", "叉戟")


def clean_phrase(text: str) -> str:
    s = text
    for w in sorted(FILLERS, key=len, reverse=True):
        s = s.replace(w, "")
    s = re.sub(r"[\s，,。.！!？?、~～:：;；\"'“”‘’（）()\[\]【】]+", "", s)
    return s.strip()


def parse_option(text: str, max_opt: int) -> int | None:
    """解析“1”“1号”“选2”“第二个”。"""
    s = text.strip()
    m = re.fullmatch(r"(?:选|第)?\s*(\d+)\s*(?:号|个)?", s)
    if m:
        n = int(m.group(1))
        return n if 1 <= n <= max_opt else None
    cn = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    for ch, n in cn.items():
        if s in (ch, ch + "号", "第" + ch + "个"):
            return n if n <= max_opt else None
    return None


def is_cancel(text: str) -> bool:
    return any(w in text for w in CANCEL_WORDS)


def is_query(text: str) -> bool:
    return any(w in text for w in QUERY_WORDS)


def is_menu(text: str) -> bool:
    return normalize(text) in {normalize(w) for w in MENU_WORDS}
