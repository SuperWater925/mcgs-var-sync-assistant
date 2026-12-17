"""PLC comment sources shared across the offline adapters."""
from __future__ import annotations

from collections.abc import Iterable
import re
from xml.etree import ElementTree as ET

from engine.core.comments import normalize_comment


_DEFAULT_LANGUAGES = ("zh-cn", "zh", "en-us", "en")
_COMMENT_NAMES = {"documentation", "comment", "description"}
_LANGUAGE_KEYS = {"lang", "language", "languagecode", "culture", "culturename", "locale"}


def _locale(key: str) -> str:
    return key.strip().replace("_", "-").casefold()


def comment_languages(filters: dict):
    """Use the same locale options for XML exports and translated table columns."""
    return next((filters[key] for key in ("comment_languages", "comment_language_priority",
                                          "language_priority", "preferred_languages") if filters.get(key)), None)


def localized_comment(values: dict, language_priority: Iterable[str] | str | None = None
                      ) -> tuple[str, dict[str, str]]:
    """Select a nonempty locale, preserving the original keys and stable fallback order."""
    comments = {k: normalize_comment(v) for k, v in values.items() if isinstance(k, str) and isinstance(v, str)}
    if isinstance(language_priority, str):
        language_priority = re.split(r"[,;|，；、\s]+", language_priority)
    preferred = [_locale(k) for k in language_priority or () if isinstance(k, str) and k.strip()]
    if not preferred:
        preferred = _DEFAULT_LANGUAGES

    def priority(key):
        lang = _locale(key)
        for rank, choice in enumerate(preferred):
            if lang == choice:
                return rank, 0
            if lang.startswith(choice + "-"):
                return rank, 1
        # Honour explicit choices before falling back to a related locale.
        for rank, choice in enumerate(preferred):
            if lang and lang.partition("-")[0] == choice.partition("-")[0]:
                return len(preferred) + rank, int("-" in lang)
        return len(preferred) * 2, 0

    first = min((key for key in comments if comments[key]), key=priority, default=None)
    return comments.get(first, ""), comments


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].casefold()


def xml_language(node: ET.Element) -> str:
    return next((v.strip() for k, v in node.attrib.items() if _local(k) in _LANGUAGE_KEYS and v.strip()), "")


def _documentation(node: ET.Element, language: str):
    """Search local documentation and vendor extensions, never a nested declaration."""
    for child in node:
        if _local(child.tag) in _COMMENT_NAMES:
            yield child, language
    for extra in node:
        if _local(extra.tag) not in {"adddata", "comments", "descriptions", "attributes"}:
            continue
        stack = [(extra, language)]
        while stack:
            item, inherited = stack.pop()
            tag = _local(item.tag)
            if tag in {"variable", "node", "symbol", "pou", "globalvars", "datatype",
                       "member", "userdefelement", "structmember", "structelement", "field", "typemember"}:
                continue
            name = next((v for k, v in item.attrib.items() if _local(k) == "name"), "")
            if tag in _COMMENT_NAMES or (
                    tag in {"attribute", "data"} and re.split(r"[/#.:]", name)[-1].casefold() in _COMMENT_NAMES):
                yield item, inherited
            else:
                lang = xml_language(item) or inherited
                stack.extend((child, lang) for child in reversed(item))


def _texts(doc: ET.Element, language: str) -> dict[str, str]:
    """Keep inline XHTML contiguous and split translated paragraphs by language."""
    buffers = {}

    def emit(element, inherited):
        lang = xml_language(element) or inherited
        chunks = buffers.setdefault(lang, [])
        if element.text:
            chunks.append(element.text)
        if not len(element) and not (element.text or "").strip():
            chunks.extend(v for k, v in element.attrib.items() if _local(k) in {"value", "text"})
        for child in element:
            child_lang = emit(child, lang)
            block = _local(child.tag) in ("br", "p", "div", "li")
            if block:
                parts = buffers[child_lang]
                if not parts or not parts[-1].endswith("\n") or _local(child.tag) == "br":
                    parts.append("\n")
            if child.tail and (not block or child.tail.strip()):
                chunks.append(child.tail)
        return lang

    emit(doc, language)
    return {k: normalize_comment("".join(chunks)) for k, chunks in buffers.items()}


def plcopen_comments(node: ET.Element, language_priority: Iterable[str] | str | None = None,
                     *, inherited_language: str = ""
                     ) -> tuple[str | None, dict[str, str]]:
    """An explicit empty comment clears inherited text only when no fallback exists."""
    values = {}
    language = xml_language(node) or inherited_language
    for doc, inherited in _documentation(node, language):
        for key, text in _texts(doc, inherited).items():
            if not values.get(key):
                values[key] = text
    for key, value in node.attrib.items():
        if _local(key) in _COMMENT_NAMES and not values.get(language):
            values[language] = normalize_comment(value)
    if not values:
        return None, {}
    selected, comments = localized_comment(values, language_priority)
    return selected, {key: text for key, text in comments.items() if key}


def plcopen_comment(node: ET.Element, language_priority: Iterable[str] | str | None = None) -> str | None:
    """Keep explicit empty documentation distinct from an undocumented symbol."""
    return plcopen_comments(node, language_priority)[0]
