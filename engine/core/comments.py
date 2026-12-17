"""Use a single newline convention for PLC and HMI comment comparison."""


def normalize_comment(value: str | None) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("变量注释必须为文本")
    return value.replace("\0", "").replace("\r\n", "\n").replace("\r", "\n").strip()


def checked_comment(value: str | None, *, max_units: int | None = None) -> str:
    """StuDataEditing.PlanVariableText and StuDataCreation accept UTF-16 strings."""
    text = normalize_comment(value)
    data = text.encode("utf-16-le", errors="replace")
    if max_units is not None and len(data) > max_units * 2:
        raise ValueError(f"变量注释超过 {max_units} 个 UTF-16 单元，请缩短后再写入")
    return data[:65536].decode("utf-16-le", errors="ignore")
