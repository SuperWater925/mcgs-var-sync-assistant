"""Keep reviewed, full-length S7Plus aliases through the isolated native planner."""
import hashlib
import json
from pathlib import Path
import sys

from engine.core.naming import alias_error, same_native_path
from engine.bridge_paths import portable_bundle


# Local Pro S7Plus managed scalar-name validation, not a general ObjData limit.
_PRO_INPUTS = {
    "source_manifest_sha256": "delivery/source/source-and-dependency-manifest.json",
    "source_catalog_sha256": "abi-adapter/catalogs/source-addresses.json",
}
PRO_LEGACY_REASON = ("当前加载的是旧版 Pro 在线桥或长名桥未通过核验（62 字节限制），"
                     "请更新或重载桥，或关闭工程改用离线 offline_mcp 保留原名")
_INSTALL_ONLY = object()


def _installed_pro_bridge(expected=_INSTALL_ONLY):
    """Re-read the active skill pointer, release contract and actual packaged DLL."""
    from .mcgs_stu_bridge import _skill_root
    from .s7_cache import _local

    try:
        def component(base, relative):
            path = (base / relative).resolve(strict=True)
            if not path.is_relative_to(base):
                raise ValueError("release path outside component")
            return _local(path)

        skill = _skill_root().resolve(strict=True)
        pointer = json.loads(component(skill, "turnkey-location.json").read_bytes())
        engine = pointer["packaged_engine_sha256"].lower()
        contract = pointer["source_contract"]
        if expected is not _INSTALL_ONLY and (not isinstance(expected, str) or expected.lower() != engine):
            return False
        root = portable_bundle(skill) or Path(pointer["bundle_root"])
        if not root.is_absolute():
            return False
        root = root.resolve()
        bundle = json.loads(component(root, "bundle.json").read_bytes())
        dll = (root / bundle["business_engine"]).resolve()
        if (not dll.is_relative_to(root) or bundle["release"] != pointer["release"]
                or not pointer["release"]):
            return False
        metadata = dll.parent / "portable-engine-manifest.json"
        if not metadata.resolve().is_relative_to(root):
            return False
        release = json.loads(_local(metadata).read_bytes())
        if release["file"].casefold() != dll.name.casefold() or release["sha256"].lower() != engine:
            return False
        for key, relative in _PRO_INPUTS.items():
            expected_sha = contract[key].lower()
            if release[key].lower() != expected_sha:
                return False
            file = component(skill, Path("assets/pro-native-bridge") / relative)
            if hashlib.sha256(file.read_bytes()).hexdigest() != expected_sha:
                return False
        with _local(dll).open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == engine
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return False


def check_selection(family, device, path, alias, locked, reviewed_path="", *, source_path=None):
    """Re-validate against the actual tree, including the device's current root."""
    if not isinstance(path, str) or not path.strip() or any(ord(c) < 32 for c in path):
        raise ValueError("原厂通道路径为空或含控制字符")
    if (reviewed_path and not same_native_path(reviewed_path, path)
            and not (family == "mcgs_pro" and source_path and same_native_path(reviewed_path, source_path))):
        raise ValueError(f"原厂通道路径已变化，请重新扫描。计划 {reviewed_path}，实际 {path}")
    if alias_error(alias):
        raise ValueError("变量名为空、受系统保护或含首尾空白或控制字符")
    # The caller verifies the selected PLC symbol and the planned name.
    # Older requests may lack a reviewed path. An alias is never a path proof.


def check_online_budget(platform, items, *, engine_sha256=None, capabilities=None):
    """Long names follow the pinned live engine's capability, including compatible older builds.

    The packaged DLL is an installation check only. It cannot attest the running
    editor. The caller pins the capability receipt to the same editor generation.
    """
    mode = {"mcgs_pro": "offline_mcp", "mcgs_stu": "offline_mcs"}[platform]
    longest = max((len((item["var_name"] if isinstance(item, dict) else item.hmi_var_name)
                       .encode("utf-16-le")) for item in items), default=0)
    if longest > 512:
        raise ValueError(f"S7Plus 在线变量名最长为 512 字节 UTF-16LE（256 个 UTF-16 单元），"
                         f"本批最长 {longest} 字节，请关闭工程后使用离线模式 {mode} 保留原名")
    if platform == "mcgs_pro" and longest > 62:
        if capabilities is not None:
            if engine_sha256 is not None and (
                    not isinstance(engine_sha256, str) or len(engine_sha256) != 64
                    or any(ch not in "0123456789abcdef" for ch in engine_sha256)
                    or not isinstance(capabilities, dict)
                    or capabilities.get("engine_sha256", engine_sha256) != engine_sha256):
                raise ValueError(PRO_LEGACY_REASON)
            features = capabilities.get("features", capabilities) if isinstance(capabilities, dict) else {}
            name = "pro-s7plus-name-512/v1"
            feature = features.get(name) if isinstance(features, dict) else None
            supported = (feature is True or isinstance(features, (list, tuple)) and name in features or
                         isinstance(feature, dict) and feature.get("registered", True) is True
                         and feature.get("state") in (None, "located", "available", "supported")
                         and (feature.get("state") is not None or feature.get("supported") is True
                              or feature.get("available") is True)
                         and feature.get("supported", True) is True and feature.get("available", True) is True
                         and feature.get("native_action_executed", False) is False)
            if not supported:
                raise ValueError(PRO_LEGACY_REASON)
        return True
    return False


def exact_s7_plan(codec, *, allocation_paths=None, **kwargs):
    """Only the allocation policy changes. Codec byte proofs remain mandatory."""
    if not sys.flags.isolated:
        raise RuntimeError("原厂归档规划仅允许在隔离工作进程中执行")
    owner = codec
    if kwargs.get("project_family") == "Pro":
        import pro_s7plus_sync as owner
    selected = set(kwargs["explicit_tags"])
    chosen = [ch for ch in kwargs["selection"].channels if ch.path in selected]
    if len(chosen) != len(selected) or {ch.path for ch in chosen} != selected:
        raise ValueError("选中的原厂通道路径未完整解析")
    if allocation_paths is not None:
        # Probe DTOs use the raw tree. The Pro allocator is called only after
        # the codec has independently reconstructed the saved channel paths.
        if (kwargs.get("project_family") != "Pro" or allocation_paths.keys() != selected
                or len(set(allocation_paths.values())) != len(selected)):
            raise ValueError("Pro 选点与分配路径不是一一对应")
        aliases = {allocation_paths[ch.path]: ch.hmi_name for ch in chosen}
    else:
        aliases = {ch.path: ch.hmi_name for ch in chosen}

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
