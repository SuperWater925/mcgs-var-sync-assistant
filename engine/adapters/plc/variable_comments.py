"""PLC comment sources shared across the offline adapters."""
from __future__ import annotations

from xml.etree import ElementTree as ET

from engine.core.comments import normalize_comment


def localized_comment(values: dict) -> tuple[str, dict[str, str]]:
    """Select one nonempty language without changing the source locale keys."""
    comments = {k: normalize_comment(v) for k, v in values.items() if isinstance(v, str)}

    def priority(key):
        lang = key.strip().replace("_", "-").casefold()
        if lang == "zh-cn":
            return 0
        if lang == "zh" or lang.startswith("zh-"):
            return 1
        return 2 if lang == "en-us" else 3

    # min is stable, so ties follow declaration order, including the fallback.
    first = min((key for key in comments if comments[key]), key=priority, default=None)
    return comments.get(first, ""), comments


def plcopen_comment(node: ET.Element) -> str | None:
    """Keep explicit empty documentation distinct from an undocumented symbol."""
    names = ("documentation", "comment", "description")
    for doc in node:
        if doc.tag.rsplit("}", 1)[-1].casefold() not in names:
            continue
        # TC6 documentation may be plain text, XHTML paragraphs or inline
        # formatting. Inline markup must not insert spaces into identifiers.
        chunks = []

        def emit(element):
            if element.text:
                chunks.append(element.text)
            for child in element:
                emit(child)
                block = child.tag.rsplit("}", 1)[-1].casefold() in ("br", "p", "div")
                if block:
                    chunks.append("\n")
                if child.tail and (not block or child.tail.strip()):
                    chunks.append(child.tail)

        emit(doc)
        return normalize_comment("".join(chunks))
    for key, value in node.attrib.items():
        if key.rsplit("}", 1)[-1].casefold() in names:
            return normalize_comment(value)
    return None
