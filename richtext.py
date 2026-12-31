# -*- coding: utf-8 -*-
"""文案的写法：<ce:ID> 是 Premium emoji，<a:https://网址>文字</a> 是文字链接，<b>文字</b> 是粗体。
可以互相套用；没有成对的标记当成普通文字。后台页面里有一份相同规则的 JS（parseText）。"""
import html
import re
from typing import List, Optional

CE_PATTERN = re.compile(r"[<＜]\s*ce\s*[:：]\s*(\d+)\s*[>＞]", re.IGNORECASE)
TOKEN = re.compile(CE_PATTERN.pattern + r"|<a:((?:https?|tg)://[^\s<>]+)>|<(b)>|</(a|b)>", re.IGNORECASE)


def parse(src: str) -> List[tuple]:
    """拆成树：("text", 文字)、("ce", ID)、("a", 网址, 内容)、("b", None, 内容)。"""
    stack, last = [["", None, [], ""]], 0       # [种类, 网址, 内容, 原本的写法]

    def spill():        # 没有收尾的标记变回普通文字
        _, _, kids, raw = stack.pop()
        stack[-1][2] += [("text", raw), *kids]

    for m in TOKEN.finditer(src):
        stack[-1][2].append(("text", src[last:m.start()]))
        last = m.end()
        ce, url, bold, close = m.groups()
        kind = "a" if url else "b" if bold else (close or "").lower()
        is_open = any(x[0] == kind for x in stack)
        if ce:
            stack[-1][2].append(("ce", ce))
        elif close and is_open:
            while stack[-1][0] != kind:
                spill()
            _, link, kids, _ = stack.pop()
            stack[-1][2].append((kind, link, kids))
        elif close or is_open:                  # 多余的收尾，或同一种标记重复套用
            stack[-1][2].append(("text", m.group()))
        else:
            stack.append([kind, url, [], m.group()])
    stack[-1][2].append(("text", src[last:]))
    while len(stack) > 1:
        spill()
    return [x for x in stack[0][2] if x[1] or len(x) > 2]


def _walk(nodes: List[tuple]):
    for x in nodes:
        yield x
        if len(x) > 2:
            yield from _walk(x[2])


def plain_text(src: str, alts: Optional[dict] = None) -> str:
    """只留下看得见的文字：Premium emoji 换成普通 emoji，链接和粗体只留文字。"""
    return "".join((alts or {}).get(x[1], "🙂") if x[0] == "ce" else x[1] for x in _walk(parse(src or "")) if len(x) == 2)


def render_text(src: str, alts: Optional[dict] = None, plain: bool = False):
    """有 Premium emoji、文字链接或粗体时转成 HTML，否则原样发送。返回 (文字, parse_mode)。
    alts：emoji ID → 对应的普通 emoji，显示不了 Premium emoji 的地方会看到它；plain：emoji 全部改用普通的，其他照旧。"""
    src, alts = src or "", alts or {}
    tree = parse(src)
    if not any(x[0] in "ab" or x[0] == "ce" and not plain for x in _walk(tree)):
        return plain_text(src, alts), None

    def one(x) -> str:
        if x[0] == "text":
            return html.escape(x[1], quote=False)
        if x[0] == "ce":
            alt = alts.get(x[1], "🙂")
            return alt if plain else f'<tg-emoji emoji-id="{x[1]}">{alt}</tg-emoji>'
        inner = "".join(map(one, x[2]))
        return f"<b>{inner}</b>" if x[0] == "b" else f'<a href="{html.escape(x[1])}">{inner}</a>'
    return "".join(map(one, tree)), "HTML"
