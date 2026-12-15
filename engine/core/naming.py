"""Strict PLC-derived MCGS variable names.

The 62-byte limit is the importer's budget, not a vendor scalar-name limit.
Use a single case-folded reservation set when planning a whole project.
"""

from collections.abc import Iterable
import hashlib
import re

from engine.ir.models import CanonicalTagIR

HMI_NAME_BYTES = 62
_KEYWORDS = frozenset(
    "if then else elseif endif for to step next while wend endwhile do loop true false and or not xor "
    "select case endselect sub endsub function endfunction return mod dim const break continue end".split()
)
_ILLEGAL = re.compile(
    r"[^A-Za-z0-9_\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f\U00030000-\U000323af]"
)
_PUNCTUATION = re.compile(_ILLEGAL.pattern + "+")


def native_name(hmi_platform: str, driver_id: str, device_name: str, native_channel_path: str) -> str:
    """Confirmed archive spellings. No alias compression across device families."""
    key = hmi_platform, driver_id
    if not device_name or not native_channel_path or any(
            ord(c) < 32 for c in device_name + native_channel_path):
        raise ValueError("原厂命名需要有效的设备名和通道路径")
    if key == ("mcgs_stu", "siemens_s7plus"):
        stem = re.sub(r'[.\[\]"/]', '_', native_channel_path)
    elif key == ("mcgs_stu", "inovance_freetag"):
        stem = re.sub(r'[.\[\]]', '_', native_channel_path)
    elif key == ("mcgs_pro", "siemens_s7plus"):
        stem = re.sub(r'[._\[\]]+', '_', native_channel_path)
    elif key == ("mcgs_pro", "siemens_smart200"):
        stem = native_channel_path.replace(".", "_")
    elif key == ("mcgs_pro", "h5u_modbustcp"):
        stem = native_channel_path
    else:
        raise ValueError("unverified：该驱动尚无原厂命名证据，仅允许只读比对")
    return device_name + "_" + stem


def native_driver(binding):
    if binding is None:
        return None
    driver = binding.hmi_driver
    if driver == "auto":
        driver = {"tia_portal": "siemens_s7plus", "inovance_ifa": "inovance_freetag"}.get(binding.plc_platform)
    if driver == "siemens_s7plus" or (driver == "inovance_freetag" and binding.hmi_platform == "mcgs_stu"):
        return driver
    if binding.hmi_platform == "mcgs_pro":
        module = binding.hmi_options.get("observed_ui_module")
        if driver == "siemens_smart200" and module in (None, "smart200_ex.ui"):
            return driver
        if driver == "modbus_tcp" and module == "h5u_modbustcp.ui":
            return "h5u_modbustcp"
    return None


def channel_root(channels):
    roots = {path.split(".", 1)[0] for ch in channels
             if (path := ch.hmi_channel_path) and path.partition(".")[2].startswith(("Tags.", "Blocks."))}
    if len(roots) > 1:
        raise ValueError("设备中 S7Plus 根别名不唯一，无法确定原厂通道路径")
    return next(iter(roots), "PLC")


def native_path(binding, tag, root=None):
    """Use the same complete channel selector as the write planner."""
    driver = native_driver(binding)
    if driver == "inovance_freetag":
        return tag.hmi_channel_path or re.sub(r"\[-?\d+(?:,-?\d+)+\]",
                                              lambda m: m[0].replace(",", "]["), tag.symbolic_path)
    if driver != "siemens_s7plus":
        return tag.hmi_channel_path or tag.logical_address or tag.symbolic_path
    path = binding.hmi_options.get("native_paths", {}).get(tag.symbolic_path)
    if not path:
        if binding.hmi_options.get("native_paths_file"):
            raise ValueError(f"原厂符号树未唯一匹配「{tag.symbolic_path}」，无法确定通道路径")
        path = tag.hmi_channel_path or tag.symbolic_path
    head, _, tail = path.partition(".")
    if tail.startswith(("Tags.", "Blocks.")):
        if not root and head != binding.plc_cpu:
            root = head
    elif tag.container_kind.casefold() in ("plc_tag_table", "tag_table", "tagtable"):
        tail = "Tags." + tag.container_name + "." + tag.symbolic_path
    else:
        tail = "Blocks." + tag.symbolic_path
    return (root or "PLC") + "." + tail


def planned_name(binding, tag, *, root=None):
    driver = native_driver(binding)
    if driver:
        return native_name(binding.hmi_platform, driver, binding.hmi_device, native_path(binding, tag, root))
    return strict_tag_name(tag)


def alias_stem(preferred: str) -> str:
    """Compatibility spelling used only with the legacy allocator."""
    stem = _ILLEGAL.sub("_", preferred)
    if not stem.strip("_"):
        return "PLC_Tag"
    if stem[0].isdigit() or stem.casefold() in _KEYWORDS:
        return "PLC_" + stem
    return stem


def strict_name(preferred: str) -> str:
    # Replace a run such as "]." once, preserving every legal underscore
    # (including leading/trailing ones) in the original PLC identifier.
    if not isinstance(preferred, str) or not preferred:
        raise ValueError("PLC 变量名不能为空")
    name = _PUNCTUATION.sub("_", preferred.rstrip("])）"))
    if not name.strip("_") or name[0].isdigit() or name.casefold() in _KEYWORDS:
        raise ValueError(f"「{preferred}」无法用作实时库变量名，请显式指定合法别名")
    return name


def strict_tag_name(tag: CanonicalTagIR) -> str:
    """Map the PLC symbol, never an HMI channel path or device alias."""
    path = tag.symbolic_path or tag.logical_address or tag.canonical_key.partition("::")[2] or tag.canonical_key
    if tag.container_kind.casefold() in {"plc_tag_table", "tag_table", "tagtable"} or (
            tag.platform == "tia_portal" and not tag.container_kind and path.casefold().startswith("plc.tags.")):
        # SimaticML normally supplies the bare symbol. Replayed inventories
        # may still contain the table qualifier or the TIA host hierarchy.
        if path.casefold().startswith("plc.tags."):
            path = path.split(".", 3)[-1]
        elif tag.container_name and path.casefold().startswith(tag.container_name.casefold() + "."):
            path = path[len(tag.container_name) + 1:]
    return strict_name(path)


def allocate_hmi_name(preferred: str, identity: str, reserved: set[str], *,
                      allow_hash_fallback: bool = False) -> str:
    """Reserve and return an alias. The caller supplies casefolded names.

    Digest input and retry order match native/mcs_device_s7plus.py.
    Truncation can drop a final high surrogate, never half a rendered character.
    """
    if type(allow_hash_fallback) is not bool:
        raise ValueError("allow_hash_fallback 必须为布尔值")
    stem = alias_stem(preferred) if allow_hash_fallback else strict_name(preferred)
    encoded = stem.encode("utf-16-le")
    if (not allow_hash_fallback or len(encoded) <= HMI_NAME_BYTES) and stem.casefold() not in reserved:
        reserved.add(stem.casefold())
        return stem
    if not allow_hash_fallback:
        raise ValueError(f"实时库变量名「{stem}」重名（不区分大小写），请显式指定其他别名")
    prefix = encoded[:HMI_NAME_BYTES - 22].decode("utf-16-le", errors="ignore")
    for attempt in range(256):
        digest = hashlib.sha256(f"{identity}\0{attempt}".encode("utf-8")).hexdigest()[:10]
        candidate = f"{prefix}_{digest}"
        key = candidate.casefold()
        if key not in reserved:
            reserved.add(key)
            return candidate
    raise ValueError(f"无法为 {identity!r} 分配唯一 MCGS 别名")


def make_alias(symbolic_path: str, existing: Iterable[str] = (), *,
               alias_locked: bool = False, hmi_var_name: str = "",
               allow_hash_fallback: bool = False) -> str:
    """Resolve one alias without modifying the caller's collection.

    A locked name belongs to this mapping. Never truncate, suffix or sanitize it.
    """
    if alias_locked:
        if not hmi_var_name.strip():
            raise ValueError("锁定别名不能为空")
        return hmi_var_name
    return allocate_hmi_name(symbolic_path, symbolic_path, {n.casefold() for n in existing},
                             allow_hash_fallback=allow_hash_fallback)
