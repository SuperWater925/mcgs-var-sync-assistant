"""Compare two pinned Stu images across a native Jet clean close.

Page locations, free space, deleted slots and physical row order can all change.
Only the validated, live table contents count. No field data or row digests
(in particular, no security-table contents) leave this comparison.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import datetime
from pathlib import Path
import struct

from engine.adapters.hmi.driver_registry import local_project_path
from engine.adapters.hmi.jet_inventory import _tables
from engine.core.hmi_reference_scanner import _Jet
from engine.core.rollback import _regular, _sha256


def _path(value):
    path = Path(value)
    project = path
    if project.suffix.lower() == ".bak":
        project = project.with_suffix("")
        if project.suffix.lower() == ".user":
            project = project.with_suffix("")
    if project.suffix.lower() != ".mcs":
        raise ValueError("Stu 等价核验仅接受本地 MCS 工程及其备份")
    local_project_path(project, require_file=False)
    return path.absolute()


def _row_digest(fields, row):
    # Length prefixes preserve field boundaries, NULL is distinct from empty
    # string/zero-length BLOB. Jet.decode already dereferenced long values.
    digest = hashlib.sha256()
    for field in fields:
        value = row.get(field)
        if value is None:
            digest.update(b"N")
        elif type(value) is bool:
            digest.update(b"T" if value else b"F")
        elif type(value) is int:
            digest.update(struct.pack("<cq", b"I", value))
        elif isinstance(value, float):
            digest.update(struct.pack("<cd", b"D", value))
        elif isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
            payload = value.isoformat().encode("ascii")
            digest.update(struct.pack("<cI", b"A", len(payload)) + payload)
        elif isinstance(value, (str, bytes)):
            text = isinstance(value, str)
            payload = value.encode("utf-16le") if text else value
            digest.update(struct.pack("<cQ", b"S" if text else b"B", len(payload)))
            digest.update(payload)
        else:
            raise ValueError("不支持的 Jet 字段类型")
    return digest.digest()


def _contents(jet, tables):
    result = {}
    for name, number in tables.items():
        fields = jet.columns(number)
        # Offset of a *variable* column in the fixed-width region is unused
        # and may contain arbitrary bytes after Jet repacks the table.
        schema = tuple((key, kind, col, fixed, size, offset if fixed else var)
                       for key, (kind, col, var, fixed, offset, size) in fields.items())
        variable = [var for _, _, var, fixed, _, _ in fields.values() if not fixed]
        if (number <= 2 or {col for _, _, col, _, _, _ in schema} != set(range(len(schema)))
                or sorted(variable) != list(range(len(variable)))
                or any(kind not in range(1, 13) for kind, *_ in fields.values())):
            raise ValueError("不支持的 Jet 表结构")
        rows = Counter(_row_digest(fields, row) for row in jet.records(number))
        result[name] = schema, rows
    return result


def _read(path, expected, *, full):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("Stu 工程或备份 SHA-256 与本次等价核验前像不符")
    try:
        jet = _Jet(raw)
        tables = _tables(jet)
        return _contents(jet, tables) if full else tables
    except (KeyError, ValueError, IndexError, TypeError, struct.error, OverflowError):
        raise ValueError("Stu 工程表逻辑核验失败，工程结构异常或无法完整读取") from None


def verify_equivalent(before: Path, after: Path, expected_before: str, expected_after: str) -> dict:
    """Verify both actual SHA-256 pins, then compare all live rows as multisets."""
    try:
        left, right = _path(before), _path(after)
        pins = str(expected_before).lower(), str(expected_after).lower()
        stamps = _regular(left), _regular(right)
        changed = pins[0] != pins[1]
        original = _read(left, pins[0], full=changed)
        if changed:
            current = _read(right, pins[1], full=True)
            different = sorted(name for name in original.keys() | current.keys()
                               if original.get(name) != current.get(name))
            if different:
                raise ValueError("Stu 关闭前后工程表存在逻辑差异，禁止写入（" + "、".join(different) + "）")
        if ((_regular(left), _regular(right)) != stamps
                or _sha256(right) != pins[1] or _sha256(left) != pins[0]):
            raise ValueError("Stu 工程表核验期间工程或备份 SHA-256 已变化")
    except OSError:
        raise ValueError("Stu 工程表核验无法读取工程或独立备份") from None
    return dict(tables_checked=len(original), logical_equivalence_verified=True,
                method="jet4" if changed else "sha256",
                before_sha256=pins[0], after_sha256=pins[1])
