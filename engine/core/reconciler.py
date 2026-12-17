"""Initial reconciliation of a complete PLC export with Stu/Pro catalogues.

No operation in this module writes a project. A clean reference report is a
point-in-time observation. Executors must validate fresh evidence on commit.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from difflib import SequenceMatcher
from enum import StrEnum
import hashlib
import json
import re
from typing import Any

from engine.ir.models import CanonicalTagIR, HmiChannelSnapshot, JsonModel, new_id, utc_now
from .naming import channel_root, native_driver, planned_name


@dataclass
class HmiVariableRecord(JsonModel):
    var_name: str
    var_id: int
    mcgs_kind: int
    comment: str = ""
    is_system: bool = False
    bound_channels: tuple[str, ...] = ()

    def __post_init__(self):
        if (not isinstance(self.var_name, str) or not self.var_name.strip()
                or type(self.var_id) is not int or type(self.mcgs_kind) is not int
                or type(self.is_system) is not bool or not isinstance(self.comment, str)
                or not isinstance(self.bound_channels, (list, tuple))
                or any(not isinstance(p, str) or not p.strip() for p in self.bound_channels)):
            raise ValueError("ObjData 变量身份、类型或绑定目录不完整")
        self.bound_channels = tuple(self.bound_channels)


class ReconcileAction(StrEnum):
    MATCHED = "MATCHED"
    PLC_RENAMED_IN_HMI = "PLC_RENAMED_IN_HMI"
    PLC_DELETED_CHANNEL = "PLC_DELETED_CHANNEL"
    ORPHAN_HMI_VARIABLE = "ORPHAN_HMI_VARIABLE"
    PLC_ONLY_NEW = "PLC_ONLY_NEW"
    TYPE_OR_ACCESS_MISMATCH = "TYPE_OR_ACCESS_MISMATCH"


@dataclass
class _LocatedChannel(HmiChannelSnapshot):
    """Additional evidence supplied by catalogues with a previous PLC layout."""
    container_name: str = ""
    db_bit_offset: int | None = None
    logical_address: str | None = None


@dataclass
class IndexedStuChannel(HmiChannelSnapshot):
    """An absent member is evidence only for the PLC index actually queried."""
    manifest_sha256: str = ""
    # These PLC keys may veto ADD/DELETE, never authorize an inferred binding.
    disputed_table_keys: list[str] = field(default_factory=list)


def stu_index_digest(rows):
    def identity(row):
        if isinstance(row, CanonicalTagIR):
            return (row.symbolic_path, row.container_kind, row.container_name, row.db_number,
                    row.unit_name, row.folder_path, row.symbol_parts)
        return (row["plc_tag"], row["container_kind"], row.get("gvl"), row.get("db_number"),
                row.get("unit_name"), row.get("folder_path", []), row["symbol_parts"])

    keys = sorted(json.dumps(identity(r), ensure_ascii=False, separators=(",", ":")) for r in rows)
    return hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()


def _as_channel(value):
    if not isinstance(value, dict):
        return value
    if "manifest_sha256" in value:
        return IndexedStuChannel.from_dict(value)
    if {"container_name", "db_bit_offset", "logical_address"} & value.keys():
        return _LocatedChannel.from_dict(value)
    return HmiChannelSnapshot.from_dict(value)


@dataclass
class ReconcileItem(JsonModel):
    action: ReconcileAction
    item_id: str = field(default_factory=lambda: new_id("recon"))
    channel: HmiChannelSnapshot | None = None
    variable: HmiVariableRecord | None = None
    plc_tag: CanonicalTagIR | None = None
    cleanup_mode: str = ""
    execution_tier: str = "require_confirm"
    blocked_by_references: bool = False
    hmi_references: list[str] = field(default_factory=list)
    reason: str = ""
    confidence: float = 1.0
    rename_modes: tuple[str, ...] = ()
    approved_channel_paths: tuple[str, ...] = ()
    hmi_var_name: str = ""
    # An approved set alone says nothing about *why* each peer retired.
    missing_channel_paths: tuple[str, ...] = ()
    revoked_by_path: dict[str, CanonicalTagIR] = field(default_factory=dict)

    def __post_init__(self):
        self.action = ReconcileAction(self.action)
        self.rename_modes = tuple(self.rename_modes)
        paths = self.approved_channel_paths
        if (not isinstance(paths, (list, tuple)) or any(not isinstance(p, str) or not p.strip() for p in paths)
                or len({p.casefold() for p in paths}) != len(paths)):
            raise ValueError("获准退役的路径无效或重复")
        self.approved_channel_paths = tuple(paths)
        missing = self.missing_channel_paths
        if (not isinstance(missing, (list, tuple)) or any(not isinstance(p, str) or not p for p in missing)
                or len(set(missing)) != len(missing) or not isinstance(self.revoked_by_path, dict)):
            raise ValueError("逐通道退役证据无效或重复")
        self.missing_channel_paths = tuple(missing)
        self.revoked_by_path = {p: CanonicalTagIR.from_dict(t) if isinstance(t, dict) else t
                                for p, t in self.revoked_by_path.items()}
        if any(not isinstance(p, str) or not p.strip() or not isinstance(t, CanonicalTagIR)
               for p, t in self.revoked_by_path.items()):
            raise ValueError("逐通道撤权证据无效")
        self.channel = _as_channel(self.channel)
        for name, cls in (("variable", HmiVariableRecord), ("plc_tag", CanonicalTagIR)):
            value = getattr(self, name)
            if isinstance(value, dict):
                setattr(self, name, cls.from_dict(value))
        if not self.hmi_var_name:
            if self.variable:
                self.hmi_var_name = self.variable.var_name
            elif self.channel:
                self.hmi_var_name = self.channel.hmi_var_name

    @property
    def hmi_channel(self):
        return self.channel

    @property
    def canonical_key(self):
        return (self.plc_tag or self.channel).canonical_key if self.plc_tag or self.channel else ""

    @property
    def symbolic_path(self):
        return (self.plc_tag or self.channel).symbolic_path if self.plc_tag or self.channel else ""


@dataclass
class ReconcilePlan(JsonModel):
    items: list[ReconcileItem] = field(default_factory=list)
    policy: str = "option_a"
    plan_id: str = field(default_factory=lambda: new_id("reconcile"))
    generated_at: str = field(default_factory=utc_now)
    summary: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.policy not in ("option_a", "option_b"):
            raise ValueError("未知对账策略")
        self.items = [ReconcileItem.from_dict(i) if isinstance(i, dict) else i for i in self.items]
        if len({i.item_id for i in self.items}) != len(self.items):
            raise ValueError("对账项 ID 重复")
        counts = Counter(i.action.value for i in self.items)
        self.summary = dict(total_items=len(self.items), by_action=dict(counts),
                            adoptable_count=counts["MATCHED"],
                            auto_apply_count=sum(i.execution_tier == "auto_apply" for i in self.items),
                            require_confirm_count=sum(i.execution_tier == "require_confirm" for i in self.items),
                            blocked_count=sum(i.blocked_by_references for i in self.items))


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


def _path(channel):
    return channel.hmi_channel_path or channel.symbolic_path


def protected_name(name):
    return not isinstance(name, str) or name.startswith("$")


def _system(var):
    name = _get(var, "var_name")
    return (_get(var, "is_system") is not False or not isinstance(name, str)
            or not name.strip() or protected_name(name))


def business_scanned(reference) -> bool:
    """Exclude resources with no executable variable bindings."""
    gaps = _get(reference, "uncovered_areas")
    complete = _get(reference, "scan_complete")
    if not isinstance(gaps, (list, tuple)) or type(complete) is not bool:
        return False
    if not gaps:
        return complete
    return all(isinstance(gap, str) and (gap.partition(":")[0] in {
        "SecurityGroup", "SecurityUser", "System/MCGSLINGUIST", "System/MCGS_FONT_DATA"}
        or gap.startswith("System/MCGS_PICTURE_")
        or gap in {"WndDevice:S7Plus private payload", "WndDevice:Pro private payload",
                   "WndDevice:FreeTag private payload", "System/ObjData:unverified numeric attributes"})
        for gap in gaps)


def _binding_error(ch, var):
    if (not var or type(ch.hmi_var_id) is not int or ch.hmi_var_id != var.var_id
            or not 0 <= var.var_id < 0xffffffff or ch.hmi_var_name != var.var_name):
        return "通道绑定与 ObjData 的变量 ID 或名称不一致"
    if (var.mcgs_kind not in (1, 2, 3) or type(ch.mcgs_kind) is not int
            or ch.mcgs_kind != var.mcgs_kind):
        return "通道和 ObjData 的标量类型不一致"
    if var.bound_channels and _path(ch) not in var.bound_channels:
        return "ObjData 的通道绑定清单与当前路径不一致"
    return ""


def _paths(rows, var):
    """Decode Track K channel edges, rejecting unknown or contradictory identity."""
    if not isinstance(rows, (list, tuple)):
        raise ValueError("缺少完整的通道绑定清单")
    paths = []
    for row in rows:
        if isinstance(row, str):
            path = row
        else:
            if (_get(row, "editable", True) is not True or _get(row, "protected", False)
                    or _get(row, "driver_id") == "unknown"):
                raise ValueError("关联通道位于受保护或未知驱动设备，禁止删除实时库变量")
            choices = [_get(row, k) for k in ("hmi_channel_path", "tag_name", "path")]
            path = next((value for value in choices if value), None)
            if any(value and value != path for value in choices):
                raise ValueError("设备引用记录包含相互矛盾的路径")
            for key, expected in (("var_id", var.var_id), ("hmi_var_id", var.var_id),
                                  ("var_name", var.var_name), ("hmi_var_name", var.var_name)):
                actual = _get(row, key, expected)
                if type(actual) is not type(expected) or actual != expected:
                    raise ValueError("引用清单中的通道绑定归属不符")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("无法识别引用清单中的通道路径")
        if _get(row, "ch_index") == -2 or _get(row, "is_system", False):
            raise ValueError("系统状态通道受保护")
        paths.append(path)
    return paths


def validate_cleanup_references(variable: HmiVariableRecord, channel: HmiChannelSnapshot | None,
                                reference: Any, *, bound_channels=None, linked_paths=None, manual=False) -> None:
    """Manual selection overrides business usage, never object or device identity.

    Pass one freshly scanned reference record, not the entire map. For an
    orphan, pass channel=None. Check each source separately so duplicated
    bindings cannot disappear into a set during consolidation. linked_paths
    is the executor's complete editable inventory, never a client allow-list.
    """
    if (not isinstance(variable, HmiVariableRecord) or _system(variable)
            or type(variable.var_id) is not int or not 0 <= variable.var_id < 0xffffffff
            or type(variable.mcgs_kind) is not int or variable.mcgs_kind not in (1, 2, 3)):
        raise ValueError("禁止清理系统变量或未核实的标量对象")
    if (type(_get(reference, "var_id")) is not int or _get(reference, "var_id") != variable.var_id
            or _get(reference, "var_name") != variable.var_name
            or _get(reference, "is_system") is not False):
        raise ValueError("引用扫描缺失、变量身份不符或未排除系统变量")
    if manual is not True and not business_scanned(reference):
        raise ValueError("引用扫描不完整，存在未覆盖区域")
    if manual is not True and _get(reference, "external_references") not in ([], ()):
        raise ValueError("存在外部引用或缺少完整的外部引用清单")
    if channel is not None:
        error = _binding_error(channel, variable)
        if error or not _path(channel) or (manual is not True and channel.references):
            raise ValueError(error or "通道身份未核实或仍有业务引用")
    allowed = _paths([_path(channel)], variable) if channel is not None else []
    if linked_paths is not None:
        paths = _paths(linked_paths, variable)
        if len({p.casefold() for p in paths}) != len(paths) or any(p not in paths for p in allowed):
            raise ValueError("联动删除的设备通道重复或缺少目标通道")
        allowed = paths
    if allowed and not _get(reference, "device_channels"):
        raise ValueError("引用清单缺少设备通道绑定")
    sources = [variable.bound_channels, _get(reference, "device_channels")]
    if bound_channels is not None:
        sources.append(bound_channels)
    for source in sources:
        paths = _paths(source, variable)
        if Counter(paths) != Counter(allowed):
            raise ValueError("变量仍绑定其他设备通道或存在重复绑定")


def linked_channel_paths(variable, channels, *, manual=False):
    """Corroborate identities of all editable rows before authorizing a group delete."""
    if variable is None:
        raise ValueError("未核实实时库变量身份")
    paths = []
    for ch in channels:
        error = _binding_error(ch, variable)
        if error or (manual is not True and ch.references) or not _path(ch):
            raise ValueError(error or "关联通道仍有业务引用或缺少设备路径")
        paths.append(_path(ch))
    return _paths(paths, variable)


def cascade_target(tag, ch, var, bound, names, *, binding=None):
    """Check a proposed destination against the entire pre-change ObjData catalogue."""
    if ch is None or not var or _binding_error(ch, var):
        raise ValueError("缺少可核实的原通道绑定")
    if tag.alias_locked or ch.alias_locked or _system(var):
        raise ValueError("别名已锁定或变量受保护，不能级联改名")
    if bound and _path(ch) not in bound:
        raise ValueError("缺少原通道的绑定证据")
    name = planned_name(binding, tag, root=channel_root([ch]))
    if protected_name(name):
        raise ValueError("目标名为受保护变量，不能级联改名")
    if name.casefold() in names and name.casefold() != var.var_name.casefold():
        raise ValueError(f"目标名「{name}」与既有实时库变量重名")
    return name


def _reference_labels(channel, variable, ref, bindings, *, group_delete=False):
    labels = []
    external = _get(ref, "external_references")
    for rows in (_get(channel, "references"), external):
        if isinstance(rows, (list, tuple)):
            for row in rows:
                if is_dataclass(row):
                    row = asdict(row)
                labels.append(row if isinstance(row, str) else json.dumps(row, ensure_ascii=False, default=str))
    if variable and channel is not None:
        if group_delete and bindings:
            # A matching inventory of editable links is part of the operation,
            # not a business reference. Coverage is checked separately, even
            # when a user requests a fresh per-variable scan at confirmation.
            try:
                if (Counter(_paths(variable.bound_channels, variable)) == Counter(bindings)
                        == Counter(_paths(_get(ref, "device_channels"), variable))):
                    return list(dict.fromkeys(labels))
            except ValueError:
                pass  # Keep the conflicting links visible below.
        for source in (bindings, variable.bound_channels, _get(ref, "device_channels")):
            try:
                paths = _paths(source, variable)
            except ValueError:
                continue  # Missing evidence is handled separately by the validator.
            for path, count in Counter(paths).items():
                if path != _path(channel) or count > 1:
                    labels.append(f"共享通道 {path}")
    return list(dict.fromkeys(labels))


def _eligible(tag):
    return (tag.eligibility == "eligible" and tag.external_accessible is not False
            and tag.external_visible is not False)


def _native_owner_key(channels, binding):
    """Resolve once across all observed owners, including occupied siblings."""
    from engine.adapters.hmi.stu_bindings import cpu_key
    keys = {ch.native_cpu for ch in channels if ch.native_cpu}
    if not keys:
        return None
    return cpu_key(keys, _get(binding, "plc_cpu"))


def _native_owner_matches(ch, binding, *, owner=None):
    if ch.occupancy_only or ch.unresolved_parts:
        return False
    if not ch.native_cpu:
        return True
    return ch.native_cpu == (owner if owner is not None else _native_owner_key([ch], binding))


def observed_tier(policy, ch, var, ref, bound):
    """Check a single-channel edit, including the business scan and ObjData identity."""
    labels = _reference_labels(ch, var, ref, bound)
    result = dict(execution_tier="require_confirm", hmi_references=labels,
                  blocked_by_references=bool(labels))
    try:
        validate_cleanup_references(var, ch, ref, bound_channels=bound)
    except ValueError as error:
        return result, str(error)
    if policy == "option_a" and not labels:
        result["execution_tier"] = "auto_apply"
    return result, ""


def _mismatch(tag, ch, var):
    reason = _binding_error(ch, var)
    if reason:
        return reason
    if not _eligible(tag):
        return "PLC 变量被过滤或仍需核实，不能据此清理"
    if (tag.mcgs_kind != var.mcgs_kind or ch.canonical_type and ch.canonical_type != tag.canonical_type
            or ch.string_length is not None and ch.string_length != tag.string_length):
        return "PLC 类型、字符串长度或 MCGS 类型不一致"
    if (ch.access and ch.access != tag.access or
            tag.external_writable is False and tag.access in ("RW", "WO")):
        return "PLC 和 HMI 读写权限不一致"
    # The inventory join can explicitly distinguish PLC RO from native-rw.
    native_ro = (tag.access == ch.access == "RO" and ch.rw_dir == 2 and
                 (tag.platform == "tia_portal" or tag.platform == "inovance_ifa" and tag.external_writable is False))
    if ch.rw_dir is not None and (type(ch.rw_dir) is not int or
            not native_ro and ch.rw_dir != {"RO": 0, "WO": 1, "RW": 2}.get(tag.access)):
        return "PLC 读写权限和 HMI 通道方向不一致"
    return ""


def _symbol(ch):
    return ch.symbolic_path or ch.canonical_key.partition("::")[2] or ch.hmi_channel_path


def _container(ch):
    # Native UI folders are not evidence of a PLC container. Prefer the
    # adapter's resolved symbolic path and accept optional collector hints.
    if getattr(ch, "container_name", None):
        return ch.container_name.casefold()
    parts = [part.strip('"').replace('""', '"') for part in
             re.findall(r'"(?:[^"]|"")*"|[^.]+', _symbol(ch))]
    if len(parts) < 2:
        return ""
    # Unqualified DB members use their leading container. For qualified
    # PLCopen and native channel paths, prefer the enclosing declaration.
    if ch.canonical_key.casefold().startswith(("codesys_plcopen::", "ifa::")) or any(
            part.casefold() in ("tags", "blocks") for part in parts[:-1]):
        return parts[-2].casefold()
    return parts[0].casefold()


def _clues(source, comment):
    offset = getattr(source, "db_bit_offset", None)
    if type(offset) is int:
        yield "offset", offset
    address = getattr(source, "logical_address", None)
    if address:
        yield "address", address.casefold()
    if comment and comment.strip():
        yield "comment", comment.strip().casefold()


def _pair_renames(missing, added):
    """Only mutual, separated best matches with a shared comment or address.

    Similar spelling alone cannot justify replacing an existing binding.
    Index concrete clues to avoid comparing every member of a large DB.
    """
    index = defaultdict(set)
    for key, tag in added.items():
        if not tag.container_name:
            continue
        group = tag.container_name.casefold(), tag.mcgs_kind, tag.canonical_type
        for clue in _clues(tag, tag.comment):
            index[group, clue].add(key)
    by_old, by_new = {}, {}

    def rank(table, key, peer, score):
        best, top, second = table.get(key, (None, 0, 0))
        if score > top:
            table[key] = peer, score, top
        elif score > second:
            table[key] = best, top, score

    for idx, (ch, var) in missing.items():
        if _binding_error(ch, var) or not ch.canonical_type or ch.canonical_type == "Unknown":
            continue
        group = _container(ch), ch.mcgs_kind, ch.canonical_type
        clues = set(_clues(ch, ch.comment or var.comment))
        targets = set()
        for clue in clues:
            targets.update(index.get((group, clue), ()))
        prefix = ch.canonical_key.partition("::")[0].casefold() if "::" in ch.canonical_key else ""
        for key in targets:
            tag = added[key]
            if (prefix and key.partition("::")[0] != prefix) or _mismatch(tag, ch, var):
                continue
            shared = dict(clues.intersection(_clues(tag, tag.comment)))
            names = (_symbol(ch).rsplit(".", 1)[-1], tag.symbolic_path.rsplit(".", 1)[-1])
            similarity = SequenceMatcher(None, names[0].casefold(), names[1].casefold(), autojunk=False).ratio()
            score = round(0.30 + 0.40 * ("offset" in shared or "address" in shared)
                          + 0.35 * ("comment" in shared) + 0.25 * similarity, 4)
            if (set(shared) == {"comment"} and shared["comment"] in ("备用", "spare", "预留", "未使用")):
                score = min(score, 0.60)
            rank(by_old, idx, key, score)
            rank(by_new, key, idx, score)
    pairs = {}
    for idx, (key, score, runner) in by_old.items():
        reverse, _, other = by_new[key]
        if idx == reverse and score >= 0.65 and score - max(runner, other) >= 0.06:
            pairs[idx] = key, min(score, 1.0)
    return pairs, set(by_old), set(by_new)


def reconcile(plc_tags, hmi_channels, hmi_variables, reference_map=None, policy="option_a", *,
              binding=None, detached=frozenset()) -> ReconcilePlan:
    """Reconcile full snapshots. No variable is treated as unused by default."""
    if policy not in ("option_a", "option_b"):
        raise ValueError("未知对账策略")
    refs = reference_map if isinstance(reference_map, Mapping) else {}
    plc, symbols, variables, by_id = {}, defaultdict(list), {}, {}
    for tag in plc_tags:
        if isinstance(tag, dict):
            tag = CanonicalTagIR.from_dict(tag)
        key = tag.canonical_key.casefold()
        if not key or key in plc:
            raise ValueError("PLC 规范键缺失或重复")
        plc[key] = tag
        if tag.symbolic_path:
            symbols[tag.symbolic_path.casefold()].append(key)
    for var in hmi_variables:
        if isinstance(var, dict):
            var = HmiVariableRecord.from_dict(var)
        name = var.var_name.casefold()
        if name in variables or var.var_id in by_id:
            raise ValueError("ObjData 变量名或 ID 重复")
        variables[name] = by_id[var.var_id] = var

    channels = [_as_channel(ch) for ch in hmi_channels]
    native_owner = _native_owner_key(channels, binding) or ""
    bindings = defaultdict(list)
    peers = defaultdict(list)
    keys, matches = [], Counter()
    disputed = set()
    occupied = set()
    manifest_sha = None
    incomplete_index = False
    disputed_tables = set()
    for idx, ch in enumerate(channels):
        # Even a broken binding protects *both* its claimed ID and name
        # from being falsely classified as unused internal variables.
        ids = {ch.hmi_var_id}
        var = variables.get(ch.hmi_var_name.casefold())
        if var:
            ids.add(var.var_id)
        for var_id in ids:
            bindings[var_id].append(_path(ch))
            peers[var_id].append(ch)
        indexed = isinstance(ch, IndexedStuChannel)
        if indexed and manifest_sha is None:
            manifest_sha = stu_index_digest(plc.values())
        raw_stu = (ch.native_scope == "selected" and _get(binding, "hmi_mode") == "offline_mcs"
                   and ch.symbolic_path == ch.hmi_channel_path and not indexed)
        if (raw_stu or not _native_owner_matches(ch, binding, owner=native_owner)
                or indexed and ch.manifest_sha256 != manifest_sha):
            # Retain all of the edges above, but never match, adopt or grant
            # cleanup rights to a foreign or unresolved native member.
            occupied.add(idx)
            if (indexed and ch.disputed_table_keys and ch.native_scope == "unresolved"
                    and native_owner and ch.native_cpu == native_owner and ch.manifest_sha256 == manifest_sha):
                disputed_tables.update(ch.disputed_table_keys)
            elif ch.native_scope in ("selected", "unknown", "unresolved"):
                incomplete_index = True
            disputed.add(idx)
            keys.append("")
            continue
        key = ch.canonical_key.casefold()
        candidates = symbols.get(_symbol(ch).casefold(), [])
        if not key and len(candidates) == 1:
            key = candidates[0]
        if candidates and key not in candidates:
            # A stale canonical key must never cause a delete/add pair for
            # a symbol that is actually present on both sides.
            disputed.add(idx)
            matches.update(candidates)
        if not key:
            key = _symbol(ch).casefold()
        keys.append(key)
        matches[key] += 1

    added = {k: t for k, t in plc.items() if k not in matches and _eligible(t)}
    missing = {i: (ch, by_id.get(ch.hmi_var_id)) for i, ch in enumerate(channels)
               if i not in disputed and keys[i] not in plc and _symbol(ch) and matches[keys[i]] == 1}
    pairs, ambiguous_old, ambiguous_new = _pair_renames(missing, added)
    # Keep any competing rename clues ambiguous on both sides.
    pairs = {i: pair for i, pair in pairs.items() if pair[0] not in disputed_tables}
    # Prove retirement over the complete peer set before coalescing an ID.
    # A missing point cannot speak for its live, pending or disputed siblings.
    retirement = {}
    for idx, ch in enumerate(channels):
        tag = plc.get(keys[idx])
        if (idx in missing and idx not in pairs and idx not in ambiguous_old or
                tag and idx not in disputed and matches[keys[idx]] == 1
                and tag.eligibility != "pending_validation"
                and tag.symbolic_path.casefold() == _symbol(ch).casefold()
                and (tag.external_accessible is False or tag.external_visible is False)):
            retirement[id(ch)] = tag
    grouped = set()
    destinations = set()
    items = []

    def emit(action, reason, **values):
        items.append(ReconcileItem(action, item_id=f"recon_{len(items)+1:04d}", reason=reason, **values))

    ordinary = "auto_apply" if policy == "option_a" else "require_confirm"
    for idx, ch in enumerate(channels):
        if idx in occupied:
            continue
        key = keys[idx]
        tag = plc.get(key)
        var = by_id.get(ch.hmi_var_id) or variables.get(ch.hmi_var_name.casefold())
        record = dict(channel=ch, variable=var, plc_tag=tag)
        if (idx in disputed or not _symbol(ch) or matches[key] > 1 or
                tag and tag.symbolic_path.casefold() != _symbol(ch).casefold()):
            emit(ReconcileAction.TYPE_OR_ACCESS_MISMATCH, "通道路径缺失、重复或与规范键不符", **record)
        elif tag and tag.external_visible is not False and tag.external_accessible is not False:
            error = _mismatch(tag, ch, var)
            if error:
                if (_eligible(tag) and tag.mcgs_kind in (1, 2, 3)
                        and not (tag.external_writable is False and tag.access != "RO")
                        and not _binding_error(ch, var)):
                    proof, detail = observed_tier(policy, ch, var, refs.get(ch.hmi_var_name.casefold()),
                                                  bindings[ch.hmi_var_id])
                    record.update(proof)
                    if detail:
                        error += f"，{detail}"
                emit(ReconcileAction.TYPE_OR_ACCESS_MISMATCH, error, **record)
            else:
                emit(ReconcileAction.MATCHED, "路径、绑定和类型一致", execution_tier="no_action", **record)
        elif idx in pairs:
            target, confidence = pairs[idx]
            record["plc_tag"] = added.pop(target)
            modes = ("cascade_rename", "keep_hmi_alias")
            reason = "同一容器内发现高置信度路径变更，默认同步修改通道和实时库变量名"
            try:
                destinations.add(planned_name(binding, record["plc_tag"], root=channel_root([ch])).casefold())
                cascade_target(record["plc_tag"], ch, var, bindings[ch.hmi_var_id], variables, binding=binding)
            except ValueError as exc:
                locked = ch.alias_locked or record["plc_tag"].alias_locked
                modes = ("keep_hmi_alias",) if locked else ()
                reason = "别名已锁定，仅更新通道路径，保留实时库名称" if locked else str(exc)
                if not locked:
                    record["cleanup_mode"] = "cascade_conflict"
            ref = refs.get(ch.hmi_var_name.casefold())
            proof, detail = observed_tier(policy, ch, var, ref, bindings[ch.hmi_var_id])
            if detail:
                reason += f"，{detail}"
            if not modes:
                proof["execution_tier"] = "require_confirm"
            emit(ReconcileAction.PLC_RENAMED_IN_HMI, reason, **proof,
                 confidence=confidence, rename_modes=modes, **record)
        else:
            ref = refs.get(var.var_name.casefold()) if var else None
            bound = bindings.get(ch.hmi_var_id, [])
            labels = _reference_labels(ch, var, ref, bound, group_delete=True)
            mode = "review_only"
            reason = "PLC 路径不存在" if tag is None else "PLC 已取消外部访问或可见性"
            try:
                if idx in ambiguous_old:
                    raise ValueError("存在未确定的重命名候选，需先核对")
                if any(id(peer) not in retirement for peer in peers[ch.hmi_var_id]):
                    raise ValueError("仍有存活或未核实的共享通道，禁止整组删除")
                linked = linked_channel_paths(var, peers[ch.hmi_var_id])
                validate_cleanup_references(var, ch, ref, bound_channels=bound, linked_paths=linked)
                if var.var_id in grouped:
                    continue
                grouped.add(var.var_id)
                mode = "delete_channel_and_variable"
                proof = {_path(peer): retirement[id(peer)] for peer in peers[var.var_id]}
                record.update(missing_channel_paths=tuple(p for p, t in proof.items() if t is None),
                              revoked_by_path={p: t for p, t in proof.items() if t is not None})
                labels = []
                if len(linked) > 1:
                    reason += f"，将联动删除全部 {len(linked)} 条关联通道及实时库变量"
            except ValueError as error:
                reason += f"，{error}"
            emit(ReconcileAction.PLC_DELETED_CHANNEL, reason, cleanup_mode=mode,
                 approved_channel_paths=tuple(linked) if mode == "delete_channel_and_variable" else (),
                 execution_tier=ordinary if mode == "delete_channel_and_variable" else "require_confirm",
                 blocked_by_references=bool(labels), hmi_references=labels, **record)

    reserved = set(variables) | {ch.hmi_var_name.casefold() for ch in channels} | destinations
    # Detect collisions before allocating either member of a normalized pair.
    targets = Counter()
    root = channel_root(hmi_channels) if native_driver(binding) == "siemens_s7plus" else None
    for tag in added.values():
        try:
            targets[planned_name(binding, tag, root=root).casefold()] += 1
        except ValueError:
            continue  # Report the precise validation error on the item below.
    reserved.update(name for name, count in targets.items() if count > 1)
    for key, tag in sorted(added.items()):
        if key in disputed_tables:
            emit(ReconcileAction.PLC_ONLY_NEW, "变量表已变化，请核实原通道与 PLC 符号的对应关系",
                 plc_tag=tag, cleanup_mode="review_only")
            continue
        if incomplete_index and tag.platform == "tia_portal":
            emit(ReconcileAction.PLC_ONLY_NEW, "设备归属或 PLC 清单未核实，不能推断为新增",
                 plc_tag=tag, cleanup_mode="review_only")
            continue
        try:
            alias = planned_name(binding, tag, root=root)
            if protected_name(alias):
                raise ValueError(f"实时库变量名「{alias}」受保护")
            if alias.casefold() in reserved:
                raise ValueError(f"实时库变量名「{alias}」重名（不区分大小写）")
            reserved.add(alias.casefold())
        except ValueError as exc:
            emit(ReconcileAction.PLC_ONLY_NEW, f"实时库命名冲突：{exc}",
                 cleanup_mode="review_only" if key in ambiguous_new else "name_conflict",
                 plc_tag=tag)
            continue
        uncertain = key in ambiguous_new
        emit(ReconcileAction.PLC_ONLY_NEW, "疑似重命名，需核对" if uncertain else "PLC 新增合规变量",
             plc_tag=tag, hmi_var_name=alias,
             execution_tier="auto_apply" if policy == "option_a" and not uncertain else "require_confirm")

    for name, var in sorted(variables.items()):
        # Never automatically free a name that blocked a pending add/rename.
        if bindings.get(var.var_id) or _system(var) or name in targets or name in destinations:
            continue
        ref = refs.get(name)
        try:
            validate_cleanup_references(var, None, ref, bound_channels=())
        except ValueError as exc:
            # A referenced local script/recipe variable isn't evidence of a
            # deleted PLC symbol. Offer review only for exact former bindings.
            if (var.var_id, var.var_name) not in detached or var.bound_channels:
                continue
            if ref is not None:
                try:
                    validate_cleanup_references(var, None, ref, bound_channels=(), manual=True)
                except ValueError:
                    continue
            labels = _reference_labels(None, var, ref, ())
            emit(ReconcileAction.ORPHAN_HMI_VARIABLE, f"原 PLC 绑定已移除，{exc}", variable=var,
                 cleanup_mode="review_only", blocked_by_references=bool(labels), hmi_references=labels)
            continue
        emit(ReconcileAction.ORPHAN_HMI_VARIABLE, "未绑定设备且业务扫描未发现引用",
             variable=var, cleanup_mode="delete_variable", execution_tier=ordinary)
    return ReconcilePlan(items=items, policy=policy)


def build_adopted_mappings(plan: ReconcilePlan) -> list[CanonicalTagIR]:
    """Produce only verified current mappings, ready for RegistryDB.save_mappings."""
    result = []
    for item in plan.items:
        if item.action != ReconcileAction.MATCHED:
            continue
        tag, ch, var = item.plc_tag, item.channel, item.variable
        if (not tag or not ch or _mismatch(tag, ch, var)
                or _symbol(ch).casefold() != tag.symbolic_path.casefold()
                or ch.canonical_key and ch.canonical_key.casefold() != tag.canonical_key.casefold()):
            raise ValueError("待采纳的绑定与对账证据不一致")
        # Adopt the observed HMI comment. A different PLC comment should be
        # offered as a metadata update, not reported as unexplained HMI drift.
        result.append(replace(tag, hmi_channel_path=_path(ch), hmi_var_name=var.var_name,
                              comment=ch.comment if ch.comment is not None else var.comment, content_hash="",
                              hmi_var_id=var.var_id, alias_locked=ch.alias_locked, rw_dir=ch.rw_dir))
    return result


class Reconciler:
    """Stateless façade for callers that inject services as objects."""
    reconcile = staticmethod(reconcile)
    build_adopted_mappings = staticmethod(build_adopted_mappings)
    validate_cleanup_references = staticmethod(validate_cleanup_references)
