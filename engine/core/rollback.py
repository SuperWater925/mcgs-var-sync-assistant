"""Verified project snapshots and same-volume, per-file atomic rollback."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from uuid import uuid4


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _path(value: str | Path) -> Path:
    """Resolve the directory but never follow a substituted target symlink."""
    path = Path(value)
    return path.parent.resolve() / path.name


def _stamp(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Not a regular file: {path}")
    return info.st_ino, info.st_size, info.st_mtime_ns


def _sidecar(path: Path) -> Path:
    # MCGS appends to the complete name. Neither <stem>.bak nor
    # <project>.user.bak is a managed sidecar.
    return path.with_name(path.name + ".bak")


def _regular(path: Path, *, optional=False):
    stamp = _stamp(path)
    if optional and stamp is None:
        return None
    if stamp is None:
        raise ValueError(f"备份核验失败，{path.name} 缺失或并非独立常规文件")
    return stamp


def sidecar_digest(project: Path) -> str | None:
    side = _sidecar(project)
    before = _regular(side, optional=True)
    if before is None:
        return None
    digest = _sha256(side)
    if _regular(side) != before:
        raise ValueError("读取期间工程旁的 .bak 已变化，请重新扫描")
    return digest


def _copy_checked(source: Path, target: Path, digest: str | None) -> str:
    """One source pass for new snapshots, always independently re-read staging."""
    if digest is None:
        hasher = sha256()
        with source.open("rb", buffering=0) as reader, target.open("xb") as writer:
            size = os.fstat(reader.fileno()).st_size
            block = memoryview(bytearray(512 * 1024))
            while count := reader.readinto(block):
                chunk = block[:count]
                hasher.update(chunk)
                writer.write(chunk)
            if writer.tell() != size:
                raise RuntimeError("Project changed during backup")
        digest = hasher.hexdigest()
    else:
        # A restore must compare with the original ledger digest.
        shutil.copyfile(source, target)
    if _sha256(target) != digest:
        raise ValueError(f"SHA-256 mismatch: {source}")
    return digest


def create_backup(
    source_path: str | Path,
    backup_root: str | Path,
    *,
    backup_id: str | None = None,
) -> dict:
    """Publish a new snapshot only after independently checking both copies."""
    if backup_id is None:
        backup_id = "backup_" + uuid4().hex
    if not re.fullmatch(r"[A-Za-z0-9_-]+", backup_id):
        raise ValueError("Invalid backup_id")
    source = _path(source_path)
    bak = _sidecar(source)
    before = _stamp(source), _regular(bak, optional=True)
    if before[0] is None:
        raise FileNotFoundError(source)
    _regular(source)

    root = Path(backup_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    folder = root / backup_id
    if folder.exists():
        raise FileExistsError(folder)
    saved = folder / ("original" + source.suffix)
    manifest = folder / "manifest.json"
    with tempfile.TemporaryDirectory(dir=root, prefix=".snapshot-") as work:
        staged = Path(work) / saved.name
        original_sha = _copy_checked(source, staged, None)
        bak_sha = None
        if before[1] is not None:
            bak_sha = _copy_checked(bak, _sidecar(staged), None)
        if before != (_regular(source), _regular(bak, optional=True)):
            raise RuntimeError("Project changed during backup")
        record = {
            "backup_id": backup_id,
            "source_path": str(source),
            "source_sha256": original_sha,
            "backup_path": str(saved),
            "bak_path": str(_sidecar(saved)) if bak_sha else None,
            "bak_sha256": bak_sha,
            "manifest_path": str(manifest),
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        (Path(work) / manifest.name).write_text(
            json.dumps(_portable(record), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.rename(work, folder)
    return record


_IMAGES = ("manifest_path", "backup_path", "bak_path")


def _portable(record):
    # Only the snapshot moves. Keep the destination identity independent of cwd.
    return {key: Path(value).name if key in _IMAGES and value else value
            for key, value in record.items()}


def read_manifest(path):
    manifest = _path(path)
    record = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("Invalid backup manifest")
    for key in _IMAGES:
        if record.get(key):
            image = Path(record[key])
            if not image.is_absolute():
                if image.name != record[key] or image.name in (".", ".."):
                    raise ValueError("Invalid backup image path")
                record[key] = str(manifest.parent / image)
    return record


def _snapshot(manifest_path, expected_source, expected_record):
    manifest = _path(manifest_path)
    if manifest.name != "manifest.json":
        raise ValueError("Invalid backup manifest path")
    _regular(manifest)
    record = read_manifest(manifest)
    if not isinstance(record, dict) or not isinstance(record.get("source_path"), str):
        raise ValueError("Invalid backup manifest")
    # A ledger row additionally carries the publication and baseline. Compare
    # every immutable manifest field, not those transaction-specific columns.
    if expected_record is not None and any(
            k not in expected_record or expected_record[k] != v for k, v in record.items()):
        raise ValueError("独立备份清单与本次备份记录不一致")
    source = _path(record["source_path"])
    if expected_source is not None and source != _path(expected_source):
        raise ValueError("Backup belongs to a different project")
    folder = manifest.parent
    saved = folder / ("original" + source.suffix)
    if (
        record.get("backup_id") != folder.name
        or Path(record.get("manifest_path") or "") != manifest
        or source.is_relative_to(folder)
        or Path(record["source_path"]) != source
        or Path(record.get("backup_path") or "") != saved
        or not re.fullmatch("[0-9a-f]{64}", str(record.get("source_sha256")))
        or "bak_path" not in record or "bak_sha256" not in record
    ):
        raise ValueError("Backup identity mismatch")

    files = []
    if record["bak_path"] is not None:
        if (Path(record["bak_path"]) != _sidecar(saved)
                or not re.fullmatch("[0-9a-f]{64}", str(record["bak_sha256"]))):
            raise ValueError("Invalid sidecar path")
        files.append((_sidecar(saved), _sidecar(source), record["bak_sha256"]))
    elif record["bak_sha256"] is not None or _stamp(_sidecar(saved)) is not None:
        raise ValueError("Missing sidecar entry")
    files.append((saved, source, record.get("source_sha256")))
    for payload, live, _ in files:
        _regular(payload)
        if live.exists() and payload.samefile(live):
            raise ValueError("备份文件与当前文件指向同一对象")
    return record, source, files


def verify_snapshot(target, sha, backup):
    """Authenticate the original independent copies even after a native close repacks Jet."""
    if not isinstance(backup, dict) or not backup.get("manifest_path"):
        raise ValueError("缺少与当前工程匹配的独立备份")
    record, source, files = _snapshot(backup["manifest_path"], target, backup)
    if record["source_sha256"] != sha:
        raise ValueError("工程前像与独立备份不匹配")
    for payload, _, digest in files:
        if _sha256(payload) != digest:
            raise ValueError(f"独立备份 {payload.name} 的 SHA-256 与清单不一致")
    return record, source


def verified_delete_checkpoint(target, backup, digest):
    """Stu can rotate the saved delete step into .bak while adding channels."""
    step = Path(backup["manifest_path"]).parent / "steps" / "backup_after_delete" / "manifest.json"
    if not digest or not step.exists():
        return False
    _regular(step)
    record = read_manifest(step)
    if record.get("manifest_path") != str(step) or record.get("backup_id") != step.parent.name:
        return False
    verify_snapshot(target, record["source_sha256"], record)
    if record["source_sha256"] == digest:
        return True
    # A data-edit in the same submission may have rotated a later, checked
    # intermediate image. Require the independent sidecar AND final image.
    step = step.parent.parent / "backup_after_comments" / "manifest.json"
    if not step.exists():
        return False
    _regular(step)
    record = read_manifest(step)
    if (record.get("manifest_path") != str(step) or record.get("backup_id") != step.parent.name
            or record.get("bak_sha256") != digest or record.get("source_sha256") != backup.get("published_sha256")):
        return False
    verify_snapshot(target, backup["published_sha256"], record)
    return True


def verify_backup(target, sha, backup, *, online=False, rotated_at_close=False):
    """Verify immutable copies separately from the editor-managed live .bak.

    During an online session the editor may copy the *current* project into
    its sidecar between catalog reads. Only this byte-identical preimage is
    acceptable. A closed-editor handoff pins that observation until publish.
    """
    record, source = verify_snapshot(target, sha, backup)
    before = _regular(source)
    live = sidecar_digest(source)
    rotated = live == sha and live != record["bak_sha256"]
    if rotated_at_close:
        allowed = rotated
    else:
        allowed = live == record["bak_sha256"] or (online is True and rotated)
    if not allowed:
        raise ValueError(f"{source.suffix[1:].upper()}.bak 已变化，无法核实为本次备份或已确认的工程前像，已拦截写入")
    if _sha256(source) != sha or before != _regular(source):
        raise ValueError("真实工程前像已变化，请重新扫描")
    return rotated


_UNSET = object()

# A clean-close session must distinguish private candidate writes from the
# first attempted replacement of the live project (or its restored sidecar).
_publication_guard = ContextVar("publication_guard", default=None)


@contextmanager
def guard_publication(check):
    token = _publication_guard.set(check)
    try:
        yield
    finally:
        _publication_guard.reset(token)


def before_publication(project):
    check = _publication_guard.get()
    if check is not None:
        check(project)


def restore_backup(
    manifest_path: str | Path, *, expected_source: str | Path | None = None,
    expected_record=None, expected_project_sha256=None, expected_bak_sha256=_UNSET,
) -> dict:
    """Stage both images on the target volume and undo partial replacements.

    If the snapshot had no sidecar, a later independent .bak is left intact.
    A caller restoring a known publication can pin both live hashes, including
    confirmed absence (None), up to the start of the replacement.
    """
    record, source, files = _snapshot(manifest_path, expected_source, expected_record)

    # Use the target directory even if the snapshot repository is on another drive.
    work = Path(tempfile.mkdtemp(dir=source.parent, prefix=".restore-"))
    replaced = []
    preserve = False
    try:
        before = {target: _regular(target, optional=True) for _, target, _ in files}
        if expected_bak_sha256 is not _UNSET:
            before[_sidecar(source)] = _regular(_sidecar(source), optional=True)
        if expected_project_sha256 is not None and (
                before[source] is None or _sha256(source) != expected_project_sha256):
            raise ValueError("写入后工程已变化，禁止用旧备份覆盖")
        if expected_bak_sha256 is not _UNSET and sidecar_digest(source) != expected_bak_sha256:
            raise ValueError("工程旁的 .bak 已变化，禁止覆盖")
        for payload, target, digest in files:
            if _stamp(payload) is None:
                raise FileNotFoundError(payload)
            _copy_checked(payload, work / payload.name, digest)
            if before[target] is not None:
                _copy_checked(target, work / ("undo-" + payload.name), _sha256(target))
        if any(_regular(path, optional=True) != stamp for path, stamp in before.items()):
            raise RuntimeError("Project changed during restore")

        before_publication(source)
        try:
            for payload, target, digest in files:
                os.replace(work / payload.name, target)
                replaced.append((target, work / ("undo-" + payload.name)))
                if _sha256(target) != digest:
                    raise ValueError(f"Restored file verification failed: {target}")
        except BaseException:
            try:
                for target, undo in reversed(replaced):
                    if before[target] is None:
                        target.unlink()
                    else:
                        os.replace(undo, target)
            except OSError as error:
                preserve = True
                raise RuntimeError(f"Rollback incomplete; recovery copies kept in {work}") from error
            raise
    finally:
        if not preserve:
            shutil.rmtree(work)
    return {
        "backup_id": record["backup_id"],
        "restored_path": str(source),
        "sha256": record["source_sha256"],
    }
