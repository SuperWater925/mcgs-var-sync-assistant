"""Use a single newline convention for PLC and HMI comment comparison."""


def normalize_comment(value: str | None) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("变量注释必须为文本")
    return value.replace("\0", "").replace("\r\n", "\n").replace("\r", "\n").strip()


def checked_comment(value: str | None) -> str:
    """StuDataEditing.PlanVariableText and StuDataCreation accept UTF-16 strings."""
    text = normalize_comment(value)
    data = text.encode("utf-16-le", errors="replace")
    return data[:65536].decode("utf-16-le", errors="ignore")
