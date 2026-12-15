"""Use a single newline convention for PLC and HMI comment comparison."""


def normalize_comment(value: str | None) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("变量注释必须为文本")
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def checked_comment(value: str | None) -> str:
    """StuDataEditing.PlanVariableText and StuDataCreation accept UTF-16 strings."""
    text = normalize_comment(value)
    if "\0" in text:
        raise ValueError("变量注释含 NUL 空字符，无法写入 Stu")
    try:
        length = len(text.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        raise ValueError("变量注释不是有效的 UTF-16 文本") from None
    if length > 32768:
        raise ValueError("变量注释超过 Stu 原生接口的 32768 个 UTF-16 单元上限，禁止截断")
    return text
