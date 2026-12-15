"""Keep reviewed, full-length S7Plus aliases through the isolated native planner."""
import hashlib
import json
from pathlib import Path
import sys

from engine.core.naming import native_name
from engine.bridge_paths import portable_bundle


# Local Pro S7Plus managed scalar-name validation, not a general ObjData limit.
_PRO_SOURCE = {
    "source_manifest_sha256": "a105299430a3d350425bf3d8362931eedf55c655c93e40e2bdf140a5dd7d7940",
    "source_catalog_sha256": "0dfea2aa4af384b247ed3c0c253d03d0c98b550d43527e5fefca0f51720ae75a",
}
PRO_LONG_ENGINE = "e71adbb8104367a487e963ad05721738e10456dea0702f374c4647a6cab4ba83"
PRO_LEGACY_REASON = ("当前加载的是旧版 Pro 在线桥或长名桥未通过核验（62 字节限制），"
                     "请更新或重载桥，或关闭工程改用离线 offline_mcp 保留原名")
_INSTALL_ONLY = object()


def _installed_pro_bridge():
    """Re-read the active skill pointer, release contract and actual packaged DLL."""
    from .mcgs_stu_bridge import _skill_root
    from .s7_cache import _local

    try:
        skill = _skill_root()
        pointer = json.loads(_local(skill / "turnkey-location.json").read_bytes())
        if (pointer["schema"] != 1 or pointer["packaged_engine_sha256"] != PRO_LONG_ENGINE
                or any(pointer["source_contract"][k] != v for k, v in _PRO_SOURCE.items())):
            return False
        root = portable_bundle(skill) or Path(pointer["bundle_root"])
        if not root.is_absolute():
            return False
        bundle = json.loads(_local(root / "bundle.json").read_bytes())
        if (bundle["release"] != pointer["release"]
                or bundle["business_engine"] != "engine/business/McgsEngineering.Portable.dll"):
            return False
        folder = root / "engine/business"
        release = json.loads(_local(folder / "portable-engine-manifest.json").read_bytes())
        if (release["schema"] != "mcgs-portable-engine-release/v1"
                or release["file"] != "McgsEngineering.Portable.dll"
                or release["sha256"] != PRO_LONG_ENGINE
                or any(release[k] != v for k, v in _PRO_SOURCE.items())):
            return False
        with _local(folder / release["file"]).open("rb") as dll:
            return hashlib.file_digest(dll, "sha256").hexdigest() == PRO_LONG_ENGINE
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return False


def check_selection(family, device, path, alias, locked, reviewed_path=""):
    """Re-validate against the actual tree, including the device's current root."""
    if reviewed_path and reviewed_path != path:
        raise ValueError(f"原厂通道路径已变化，请重新扫描。计划 {reviewed_path}，实际 {path}")
    if not locked and alias != native_name(family, "siemens_s7plus", device, path):
        raise ValueError(f"变量名与原厂通道 {path} 不一致，请重新扫描")


def check_online_budget(platform, items, *, engine_sha256=_INSTALL_ONLY):
    """Check the entire batch. The Pro dispatcher must also pass its live digest."""
    mode = {"mcgs_pro": "offline_mcp", "mcgs_stu": "offline_mcs"}[platform]
    longest = max((len((item["var_name"] if isinstance(item, dict) else item.hmi_var_name)
                       .encode("utf-16-le")) for item in items), default=0)
    if longest > 512:
        raise ValueError(f"S7Plus 在线变量名最长为 512 字节 UTF-16LE（256 个 UTF-16 单元），"
                         f"本批最长 {longest} 字节，请关闭工程后使用离线模式 {mode} 保留原名")
    if platform == "mcgs_pro" and longest > 62:
        if ((engine_sha256 is not _INSTALL_ONLY and engine_sha256 != PRO_LONG_ENGINE)
                or not _installed_pro_bridge()):
            raise ValueError(PRO_LEGACY_REASON)
        return True
    return False


def exact_s7_plan(codec, **kwargs):
    """Only the allocation policy changes. Codec byte proofs remain mandatory."""
    if not sys.flags.isolated:
        raise RuntimeError("原厂归档规划仅允许在隔离工作进程中执行")
    owner = codec
    if kwargs.get("project_family") == "Pro":
        import pro_s7plus_sync as owner
    selected = set(kwargs["explicit_tags"])
    aliases = {ch.path: ch.hmi_name for ch in kwargs["selection"].channels if ch.path in selected}
    if aliases.keys() != selected:
        raise ValueError("选中的原厂通道路径未完整解析")

    def allocate(preferred, identity, reserved, **_):
        if not preferred or aliases.get(identity) != preferred or any(ord(c) < 32 for c in preferred):
            raise ValueError("原厂分配名称与所选通道不符")
        if preferred.casefold() in reserved:
            raise ValueError(f"原厂实时库变量名「{preferred}」重名，已拒绝写入")
        reserved.add(preferred.casefold())
        return preferred

    # Each invocation runs in a disposable -I -B worker. The Pro planner
    # imports the allocator by value. Never modify any installed skill file.
    original = owner.allocate_hmi_name
    try:
        owner.allocate_hmi_name = allocate
        return codec.plan_s7plus_sync(**kwargs)
    finally:
        owner.allocate_hmi_name = original
