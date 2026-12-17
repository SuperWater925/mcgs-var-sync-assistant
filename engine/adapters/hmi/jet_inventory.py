"""Read a pinned private McgsStu/Pro copy without invoking a database provider.

Used inside the isolated codec workers only. This view is deliberately not
an ACE baseline: it has no writable snapshot or per-field update manifest.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

from engine.core.hmi_reference_scanner import _Jet, _REQUIRED


_KEYS = {"System": "strName", "Stgy": "iStgyID", "Trigger": "iID",
         "WndUser": "iID", "WndControl": "iID", "WndDevice": "iWndDevID"}
# Match the existing offline tool's export boundary. Never visit account
# tables or expose private System settings to reference/alias matching.
_PUBLIC_SYSTEM = re.compile(
    r"ObjData|ObjPointerRule|StgyAndTrigger|MCGS_RECIPE_.+|MCGSVER|MCGSTPCSize|"
    r"ProWndBGColor|MCGS_PICTURE_.+|MCGSLINGUIST|VARCOLLECTTABLE|VARCOLLECTTABLEWND", re.I)
_PROTECTED = {"SecurityGroup", "SecurityUser"}


def _tables(jet):
    local = {}
    for row in jet.records(2):
        name = row["Name"]
        if row["Type"] in (4, 6):
            continue  # Never follow external database links.
        if row["Type"] != 1 or name.startswith("MSys"):
            continue
        if name in local or row["Id"] in local.values():
            raise ValueError("Jet 表名或表标识重复")
        local[name] = row["Id"]
    if not _REQUIRED.issubset(local):
        raise ValueError("缺少 System 或 WndDevice 核心表")
    return local


class JetInventory:
    """Read only System and WndDevice unless a full static check is requested."""

    def __init__(self, project: Path, expected_sha256: str, family: str, *, references=False):
        data = Path(project).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise ValueError("Jet 离线副本与本次工程前像不符")
        jet = _Jet(data)
        tables = _tables(jet)
        from mcgs_family import identify_family
        from mcgs_native_zip import unpack_if_wrapped

        self.rows = {}
        self._blobs = {}
        self.index = dict(sha256=expected_sha256)
        # Expose the table catalogue and loaded row keys for the codecs.
        # No ACE value fingerprints are produced or used for a write here.
        self.fp = {"fingerprints": {name: {} for name in tables}}
        for name in ("System", "WndDevice"):
            self._read(jet, name, tables[name], references)
        version = unpack_if_wrapped(self.blob("System", "MCGSVER", "lbContext")).decode("utf-16le").rstrip("\0")
        if family not in ("Stu", "Pro") or identify_family(version) != family:
            raise ValueError("Jet 设备清单与 MCGSVER 工程家族不一致")
        self.index.update(project_family=family, project_version=version)
        self.blob("System", "ObjData", "lbContext")
        if references:
            for name in sorted(tables.keys() - _PROTECTED - {"System", "WndDevice"}):
                self._read(jet, name, tables[name], True)

    def _read(self, jet, name, table_id, references):
        fields = jet.columns(table_id)
        for ordinal, record in enumerate(jet.records(table_id)):
            value = record.get(_KEYS[name]) if name in _KEYS else ordinal
            if name == "System":
                if not isinstance(value, str) or not _PUBLIC_SYSTEM.fullmatch(value):
                    continue
                if not references and value not in {"ObjData", "MCGSVER"}:
                    continue
            elif type(value) is not int or (name == "WndDevice" and value < 0):
                raise ValueError(f"无效的 {name} 行号")
            key = str(value)
            if (name, key) in self.rows:
                raise ValueError(f"{name} 存在重复行号")
            self.fp["fingerprints"][name][key] = {}
            row = self.rows[name, key] = {}
            for field in fields:
                item = record.get(field)
                if isinstance(item, bytes):
                    self._blobs[name, key, field] = item
                    # native_tool uses the presence of 'file' as its BLOB
                    # marker and asks blob() for its bytes. No disk export.
                    item = {"file": None, "bytes": len(item)}
                row[field] = item

    def blob(self, table, key, field):
        try:
            return self._blobs[table, str(key), field]
        except KeyError:
            raise ValueError(f"Jet 归档缺少 {table}/{key}/{field}") from None

    def strategy_pair(self):
        # Use the same two-container round-trip check for targeted static
        # scans. This method is never needed by the two-table fast path.
        from native_tool import Export
        return Export.strategy_pair(self)
