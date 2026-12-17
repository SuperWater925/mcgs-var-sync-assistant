"""MCGS name planning, independent from the native channel selector."""

from collections.abc import Iterable
import hashlib
import re
import unicodedata

from engine.ir.models import CanonicalTagIR

HMI_NAME_BYTES = 512
_KEYWORDS = frozenset(
    "if then else elseif endif for to step next while wend endwhile do loop true false and or not xor "
    "select case endselect sub endsub function endfunction return mod dim const break continue end".split()
)
_ILLEGAL = re.compile(r"[^\w]")
_PUNCTUATION = re.compile(r"[^\w]+")
_NATIVE_BRANCH = re.compile(r"(?=\.(Tags|Blocks|UDTs)\..)", re.IGNORECASE)


def alias_error(name) -> str:
    if not isinstance(name, str) or not name.strip():
        return "empty_alias"
    if any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in name):
        return "control_character"
    if name.startswith("$"):
        return "system_alias"
    if name != name.strip():
        return "outer_whitespace"
    return ""


def _identifier(name):
    if not name.strip("_"):
        return "PLC_Tag"
    return "PLC_" + name if name[0].isdigit() or name.casefold() in _KEYWORDS else name


def native_name(hmi_platform: str, driver_id: str, device_name: str, native_channel_path: str) -> str:
    """Name hints never grant write capability. Preserve known driver spellings."""
    if not native_channel_path or any(ord(c) < 32 for c in device_name + native_channel_path):
        raise ValueError("原厂命名需要有效的通道路径")
    if driver_id == "h5u_modbustcp":
        stem = native_channel_path
    elif driver_id in ("siemens_s7plus", "inovance_freetag", "siemens_smart200"):
        stem = _ILLEGAL.sub("_", native_channel_path)
        if hmi_platform == "mcgs_pro" and driver_id == "siemens_s7plus":
            stem = re.sub(r"_+", "_", stem)
    else:
        return strict_name(native_channel_path)
    prefix = _ILLEGAL.sub("_", device_name) + "_" if device_name else ""
    return _identifier(prefix + stem)


def native_driver(binding):
    if binding is None:
        return None
    driver = binding.hmi_driver.casefold() or "auto"
    module = str(binding.hmi_options.get("observed_ui_module") or "").casefold()
    if driver == "auto":
        from engine.adapters.hmi.driver_registry import classify_ui_driver, evaluate_driver_compatibility
        if module:
            driver = classify_ui_driver(module).driver_id
        else:
            driver = evaluate_driver_compatibility(binding.plc_platform, binding.hmi_platform)["resolved_driver"]
    if driver in ("siemens_s7plus", "inovance_freetag"):
        return driver
    if binding.hmi_platform == "mcgs_pro":
        if driver == "siemens_smart200" and (not module or "smart200" in module):
            return driver
        if driver == "modbus_tcp" and "h5u" in module:
            return "h5u_modbustcp"
    return None


def _native_markers(path):
    for marker in _NATIVE_BRANCH.finditer(path):
        if marker.start() and path.count('"', 0, marker.start()) % 2 == 0:
            yield marker


def native_roots(path):
    """Possible boundaries only. A branch label inside a quoted identifier is data."""
    return [path[:marker.start()] for marker in _native_markers(path or "")]


def _structured_member(branch, tail, tag):
    """Match all declared components, including scope, table and array indices."""
    table = tag.container_kind.casefold() in ("plc_tag_table", "tag_table", "tagtable")
    if branch.casefold() != ("tags" if table else "blocks") or not tag.symbol_parts:
        return False
    expected = [*([tag.unit_name] if tag.unit_name else ()), *tag.folder_path]
    if table:
        expected.append(tag.container_name)
    for part in tag.symbol_parts:
        expected.extend(part if isinstance(part, (list, tuple)) else [part])
    actual = []
    for part in re.split(r'\.(?=(?:[^"]*"[^"]*")*[^"]*$)', tail):
        match = re.fullmatch(r'("(?:[^"]|"")*"|[^"\[\]]+)((?:\[-?\d+(?:\s*,\s*-?\d+)*\])*)', part)
        if not match:
            return False
        name, indices = match.groups()
        actual.append(name[1:-1].replace('""', '"') if name.startswith('"') else name)
        actual.extend(map(int, re.findall(r"-?\d+", indices)))
    return expected == actual


def _native_parts(path, *, owner=None, table="", tag=None):
    """Use decoded ownership first and complete structural evidence for repeated branches."""
    if not path:
        return None
    if owner is not None:
        marker = _NATIVE_BRANCH.match(path, len(owner)) if owner and path.startswith(owner) else None
        return (path, owner, marker[1], path[len(owner) + len(marker[1]) + 2:]) if marker else None
    matches = []
    for marker in _native_markers(path):
        index, branch = marker.start(), marker[1]
        matches.append((path, path[:index], branch, path[index + len(branch) + 2:]))
        if not table and tag is None and len(matches) > 1:
            return None
    if tag is not None and len(matches) > 1 and tag.symbol_parts:
        matches = [m for m in matches if _structured_member(m[2], m[3], tag)]
    if table and len(matches) > 1:
        matches = [m for m in matches if m[2].casefold() == "tags" and _without_table(m[3], table) is not None]
    return matches[0] if len(matches) == 1 else None


def native_root(path, *, owner=None, tag=None):
    """A dotted path alone cannot prove which nested Tags/Blocks belongs to a PLC."""
    parts = _native_parts(path, owner=owner, tag=tag)
    return parts[1] if parts else None


def same_native_path(left, right):
    """Only the reserved path segment is case insensitive."""
    if left == right:
        return True
    a, b = _native_parts(left), _native_parts(right)
    return bool(a and b and a[1] == b[1] and a[2].casefold() == b[2].casefold() and a[3] == b[3])


def channel_root(channels):
    """Return a common alias only if every identified channel agrees."""
    verified = getattr(channels, "root_alias", None)
    if verified:
        return verified
    roots = {}
    for ch in channels:
        if getattr(ch, "occupancy_only", False):
            continue
        root = native_root(ch.hmi_channel_path, owner=getattr(ch, "native_root", "") or None,
                           tag=ch if isinstance(ch, CanonicalTagIR) else None)
        if root:
            roots.setdefault(root.casefold(), root)
        elif any(_native_markers(ch.hmi_channel_path or "")):
            return None
    return next(iter(roots.values())) if len(roots) == 1 else None


def pro_paths(paths, channels, *, root_alias=None, tags=()):
    """Use the same flat DB names as the saved host when G2 adds folders.

    Only a complete, already bound symbol can establish a prefix. The
    detached driver tree must independently prove type and uniqueness.
    """
    root_alias = root_alias or getattr(channels, "root_alias", None)
    groups = getattr(channels, "root_groups", {}) if root_alias else {}
    # Resolve a repeated branch in the detached alias before localizing the
    # table. Afterwards its name will no longer match the source tag.
    by_symbol = {tag.symbolic_path: tag for tag in tags} if root_alias else {}
    source = {key: _native_parts(path, tag=by_symbol.get(key)) for key, path in paths.items()}
    roots = {part[1] for part in source.values() if part}
    single_root = root_alias if by_symbol and len(roots) == 1 and all(source.values()) else None
    moved = {}
    for ch in channels:
        old = _native_parts(ch.hmi_channel_path, owner=root_alias)
        fresh = source.get(ch.symbolic_path)
        if not old or not fresh or old[2].casefold() != fresh[2].casefold():
            continue
        if old[2].casefold() == "tags":
            # Table literals can contain dots. Prefer the full PLC member
            # when it has been attested by both the old and new selectors.
            member = ch.symbolic_path
            if not member or not all(p.endswith("." + member) for p in (old[3], fresh[3])):
                member = old[3].rpartition(".")[2]
            container = old[3][:-(len(member) + 1)]
        else:
            container, _, member = old[3].partition(".")
            if not fresh[3].endswith("." + old[3]):
                continue
        if not container or not member or not fresh[3].endswith("." + member):
            continue
        # Only a shared, fully identified symbol can prove a table rename
        # or added group. A sibling CPU never inherits this projection.
        key = (fresh[1].casefold(), fresh[2].casefold())
        prefix = fresh[3][:-len(member)]
        moved.setdefault(key, {}).setdefault(prefix, set()).add(container + ".")
    moved = {root: {p: aliases for p, aliases in prefixes.items() if aliases != {p}}
             for root, prefixes in moved.items()}
    if not single_root and not any(moved.values()):
        return paths
    result = {}
    for symbol, path in paths.items():
        result[symbol] = path
        match = source[symbol]
        if not match:
            continue
        branch = match[2].casefold()
        if single_root and symbol in by_symbol:
            path = ".".join((single_root, groups.get(branch, match[2]), match[3]))
            result[symbol] = path
        prefixes = moved.get((match[1].casefold(), branch), {})
        matches = [(p, choices) for p, choices in prefixes.items() if match[3].startswith(p)]
        if not matches:
            continue
        if len(matches) != 1 or len(matches[0][1]) != 1:
            raise ValueError("Pro 数据块或变量表分组路径不唯一，无法安全选点")
        prefix, choices = matches[0]
        result[symbol] = path[:-len(match[3])] + next(iter(choices)) + match[3][len(prefix):]
    if len({p.casefold() for p in result.values()}) != len(result):
        raise ValueError("Pro 数据块或变量表存在同名符号，无法安全选点")
    return result


def _without_table(path, table):
    """Strip the complete table literal. Periods inside a table are data."""
    for label in (table, f'"{table}"') if table else ():
        prefix = label + "."
        if path[:len(prefix)].casefold() == prefix.casefold():
            return path[len(prefix):]
    return None


def _tag_member(path, table):
    member = _without_table(path, table)
    if member is not None:
        return member
    # Older exports may provide a quoted table only in the native selector.
    quoted = re.match(r'^"(?:[^"]|"")+"\.(.+)$', path)
    if quoted:
        return quoted[1]
    return path.partition(".")[2] or path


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
    cpu = binding.plc_cpu.rsplit("/", 1)[-1]
    is_table = tag.container_kind.casefold() in ("plc_tag_table", "tag_table", "tagtable")
    table = tag.container_name if is_table else ""
    # A raw PLC symbol may itself start with a table named Tags or Blocks.
    match = _native_parts(path, table=table, tag=tag)
    if (path == tag.symbolic_path and _without_table(path, table) is not None
            and (not match or len(table) > len(match[1]))):
        head, tail = cpu, "Tags." + path
    elif match:
        head = match[1]
        tail = path[len(head) + 1:]
    elif any(_native_markers(path)) and not path.casefold().startswith(("tags.", "blocks.")):
        # Preserve a full native selector for later validation against its
        # scalar owner. Replacing the first prefix could retarget a sibling.
        return path
    else:
        head = cpu
        if path.casefold().startswith(("tags.", "blocks.")):
            tail = path
        elif is_table:
            tail = ".".join(filter(None, ("Tags", table, path)))
        else:
            tail = "Blocks." + path
    aliases = binding.hmi_options.get("root_aliases") or {}
    # The symbol tree may contain the bare CPU name while the selected
    # station is qualified. Never borrow the selected alias for a sibling.
    selected = head.casefold() in {cpu.casefold(), binding.plc_cpu.casefold()}
    keys = [binding.plc_cpu, head] if selected else [head]
    lookup = {k.casefold(): v for k, v in aliases.items()
              if isinstance(k, str) and isinstance(v, str) and v.strip()}
    alias = next((lookup[k.casefold()] for k in keys if k.casefold() in lookup), None)
    if selected and not alias and cpu:
        matches = [v for k, v in lookup.items() if k.rsplit("/", 1)[-1] == cpu.casefold()]
        if len(matches) == 1 and "/" not in binding.plc_cpu:
            alias, = matches
    saved = binding.hmi_options.get("saved_root_alias") if selected or not cpu else None
    if binding.hmi_platform == "mcgs_pro" and root and (selected or not cpu):
        # A current catalog or reviewed ADD takes precedence over an old hint.
        saved = root
    if not head and not root and len(lookup) == 1:
        alias = next(iter(lookup.values()))
    effective = alias or saved or (root if selected or not aliases or not head else None) or head
    return f"{effective}.{tail}" if effective else tail


def reviewed_channel(binding, tag, expected, reviewed):
    """Check a reviewed ADD against the raw tree before the live selector check.

    Pro projects selected in plan_inventory may omit G2 folders or use
    saved table names. The bridge independently verifies the exact live
    path again in check_selection before it can use a projected name.
    """
    if not reviewed or expected == reviewed:
        return expected
    if native_driver(binding) == "siemens_s7plus":
        if same_native_path(expected, reviewed):
            return reviewed
        if binding.hmi_platform == "mcgs_pro" and binding.hmi_options.get("native_paths_file"):
            raw, saved = _native_parts(expected, tag=tag), _native_parts(reviewed, tag=tag)
            if raw and not saved:
                # The saved table may differ from the PLC table, so the full
                # source tag cannot disambiguate a dotted display alias. Require
                # one boundary with the original branch and complete member.
                branch = raw[2].casefold()
                member = _without_table(tag.symbolic_path, tag.container_name) or tag.symbolic_path
                candidates = []
                for owner in native_roots(reviewed):
                    part = _native_parts(reviewed, owner=owner)
                    if part and part[2].casefold() == branch and (
                            branch == "tags" and member and part[3].endswith("." + member)
                            or branch == "blocks" and part[3] == tag.symbolic_path):
                        candidates.append(part)
                if len(candidates) == 1:
                    saved, = candidates
                    expected = native_path(binding, tag, saved[1])
                    raw = _native_parts(expected, owner=saved[1])
            if raw and saved and raw[1] == saved[1] and raw[2].casefold() == saved[2].casefold():
                if raw[3] == saved[3]:
                    return reviewed
                symbol = tag.symbolic_path
                if raw[2].casefold() == "blocks":
                    if "." in saved[3] and saved[3] == symbol and raw[3].endswith("." + symbol):
                        return reviewed
                else:
                    member = _without_table(symbol, tag.container_name) or symbol
                    if member and all(p.endswith("." + member) for p in (raw[3], saved[3])):
                        return reviewed
    raise ValueError("实时库变量名对应的原厂通道与选点不符")


def planned_name(binding, tag, *, root=None, channel_path=None):
    if binding is not None:
        pending = binding.hmi_options.get("pending_aliases", {}).get(tag.normalized_key)
        if pending:
            return pending["hmi_var_name"]
    if tag.alias_locked and tag.hmi_var_name:
        return tag.hmi_var_name
    if binding is not None:
        rules = binding.hmi_options.get("naming_rules", binding.plc_filter.get("naming_rules"))
        if rules:
            # Import lazily: the rule planner also uses these native spelling helpers.
            from .mapping_rules import NamingRuleSet, apply_naming_rules
            if isinstance(rules, dict):
                rules = NamingRuleSet.from_dict(rules)
            if rules != NamingRuleSet():
                return apply_naming_rules([tag], rules)[0].hmi_var_name
    driver = native_driver(binding)
    if driver:
        path = channel_path if channel_path is not None else native_path(binding, tag, root)
        return native_name(binding.hmi_platform, driver, binding.hmi_device, path)
    return strict_tag_name(tag)


def alias_stem(preferred: str) -> str:
    return _identifier(_ILLEGAL.sub("_", preferred))


def strict_name(preferred: str) -> str:
    if not isinstance(preferred, str) or not preferred:
        raise ValueError("PLC 变量名不能为空")
    return _identifier(_PUNCTUATION.sub("_", preferred.rstrip("])）")))


def strict_tag_name(tag: CanonicalTagIR) -> str:
    """Map the PLC symbol independently of the native CPU or display alias."""
    path = tag.symbolic_path or tag.logical_address or tag.canonical_key.partition("::")[2] or tag.canonical_key
    is_table = tag.container_kind.casefold() in {"plc_tag_table", "tag_table", "tagtable"}
    table = tag.container_name if is_table else ""
    member = _without_table(path, table)
    match = _native_parts(path, table=table, tag=tag)
    if member is not None and (not match or len(table) > len(match[1])):
        path = member
    elif match and match[2].casefold() == "tags":
        path = _tag_member(match[3], tag.container_name)
    elif is_table and path.casefold().startswith("tags."):
        path = _tag_member(path[5:], table)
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
    for attempt in range(len(reserved) + 1):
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
