"""Prove a saved Stu comment delta without issuing any editor requests."""
from __future__ import annotations

from base64 import b64decode, b64encode
from hashlib import sha256
from pathlib import Path
import struct
import subprocess

from engine.core.comments import checked_comment
from engine.core.hmi_reference_scanner import _Jet
from engine.core.reconciler import protected_name
from engine.core.rollback import _regular, _sha256
from .driver_registry import local_project_path
from .jet_inventory import _tables
from .mcgs_stu_bridge import _skill_root
from .stu_equivalence import _contents, _row_digest


def _expected_objdata(job):
    """Run only in the isolated codec worker. No connection or database access."""
    from mcgs_family import identify_family
    from mcgs_native_zip import unpack_if_wrapped
    import mcs_device_freetag as ft
    from mcs_device_s7plus import checked_objdata

    version = unpack_if_wrapped(b64decode(job["version"], validate=True))
    if identify_family(version.decode("utf-16le").rstrip("\0")) != "Stu":
        return None
    raw = b64decode(job["objects"], validate=True)
    header, objects = checked_objdata(raw)
    by_name = {o.name.value: o for o in objects}
    for name, (ident, kind, before, after) in job["changes"].items():
        obj = by_name.get(name)
        if (obj is None or (obj.id, obj.kind, obj.comment.value) != (ident, kind, before)
                or protected_name(name) or before == after or checked_comment(after) != after):
            return None
        obj.comment = ft.obj_arch.new_string(after)
    expected = ft.serialize_objdata_blob(raw, header, objects)
    checked_objdata(expected)
    return sha256(expected).hexdigest()


def _fingerprint(raw):
    jet = _Jet(raw)
    tables = _tables(jet)
    contents = _contents(jet, tables)
    system = tables["System"]
    rows = list(jet.records(system))
    record, = (r for r in rows if r.get("strName") == "ObjData")
    version, = (r["lbContext"] for r in rows if r.get("strName") == "MCGSVER")
    # Set aside only this exact field. Preserve every other column, all
    # duplicate row counts and the full schema in the comparison.
    fields = jet.columns(system)
    counts = contents["System"][1]
    counts[_row_digest(fields, record)] -= 1
    counts[_row_digest(fields, dict(record, lbContext=None))] += 1
    return contents, version, record["lbContext"]


def _prove_images(before, after, changes):
    from .stu_daemon import read_stu_copy

    if not changes or before == after:
        return False
    for ident, kind, old, new in changes.values():
        if (type(ident) is not int or not 0 <= ident < 0xffffffff
                or type(kind) is not int or kind not in (1, 2, 3)
                or not isinstance(old, str) or not isinstance(new, str)):
            return False
    source, version, old_objects = _fingerprint(before)
    result, _, new_objects = _fingerprint(after)
    if source != result or old_objects == new_objects:
        return False
    # Never send any other table to the worker. It reconstructs the *only*
    # acceptable target from the original records and the approved strings.
    job = dict(skill=str(_skill_root()), read_kind="comment_proof", operations=[], dry_run=True,
               version=b64encode(version).decode("ascii"), objects=b64encode(old_objects).decode("ascii"),
               changes=changes)
    return read_stu_copy(Path(__file__).resolve().parent, job) == sha256(new_objects).hexdigest()


def prove_comment_only(original: Path, current: Path, changes: dict[str, tuple[int, int, str, str]], *,
                       original_sha256: str | None = None, current_sha256: str | None = None) -> bool:
    """Check exact name -> (native ID, type, old text, new text) against two pinned files."""
    try:
        paths = local_project_path(original), local_project_path(current)
        if (paths[0] == paths[1] or any(p.suffix.lower() != ".mcs" for p in paths)
                or not isinstance(changes, dict)):
            return False
        stamps = tuple(_regular(path) for path in paths)
        images = tuple(path.read_bytes() for path in paths)
        pins = tuple(sha256(raw).hexdigest() for raw in images)
        return (all(pin is None or pin.lower() == actual
                    for pin, actual in zip((original_sha256, current_sha256), pins))
                and _prove_images(*images, changes)
                and tuple(_sha256(p) for p in paths) == pins
                and tuple(_regular(p) for p in paths) == stamps)
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, OSError, OverflowError,
            struct.error, subprocess.SubprocessError, RuntimeError):
        return False
