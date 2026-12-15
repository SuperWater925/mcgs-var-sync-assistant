"""Three-way, side-effect-free planning over the current *complete* PLC view.

Incremental collectors must merge unchanged blocks into this view. An absent
HMI snapshot (None) differs from an observed empty HMI (an empty iterable).
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import replace
from difflib import SequenceMatcher

from engine.ir.models import CanonicalTagIR as Tag, DiffAction as Action, DiffItem
from engine.ir.models import HmiChannelSnapshot as Channel, SyncPlan
from .mapping_rules import name_plan_additions
from .reconciler import protected_name
from .stale_mappings import live_tag


def protect_additions(plan):
    """Check final allocated names, including explicitly selected aliases."""
    blocked = {i.item_id for i in plan.items if i.action == Action.ADD and protected_name(i.hmi_var_name)}
    if not blocked:
        return plan
    return replace(plan, items=[
        replace(i, cleanup_mode="name_conflict", execution_tier="require_confirm", reason="实时库变量名受保护")
        if i.item_id in blocked else i for i in plan.items])


def _index(tags: Iterable[Tag]) -> dict[str, Tag]:
    result = {}
    for tag in tags:
        key = tag.canonical_key.casefold()
        if not key or key in result:
            raise ValueError(f"PLC 规范键为空或重复: {tag.canonical_key!r}")
        result[key] = tag
    return result


def _visible(tag: Tag) -> bool:
    return tag.external_accessible is not False and tag.external_visible is not False


def _eligible(tag: Tag) -> bool:
    return tag.eligibility == "eligible" and _visible(tag)


def _evidence(tag: Tag):
    # Omit absent values: two missing addresses do not corroborate a rename.
    if tag.db_bit_offset is not None:
        yield "offset", tag.db_bit_offset
    if tag.logical_address:
        yield "address", tag.logical_address.casefold()
    if tag.comment.strip():
        yield "comment", tag.comment.strip()


def _score(old: Tag, new: Tag) -> float:
    """Rank same-container/type candidates. Clamp only after comparing runners-up."""
    score = 0.30
    common = dict(set(_evidence(old)) & set(_evidence(new)))
    if "address" in common or "offset" in common:
        score += 0.35
    if "comment" in common:
        score += 0.25
    if old.member_order is not None and new.member_order is not None:
        score += 0.10 / (1 + abs(old.member_order - new.member_order))
    # Container prefixes would artificially inflate unrelated name matches.
    left, right = (t.symbolic_path.rsplit(".", 1)[-1].casefold() for t in (old, new))
    if left and right:
        score += 0.30 * SequenceMatcher(None, left, right, autojunk=False).ratio()
    return round(score, 5)


def _renames(removed: dict[str, Tag], added: dict[str, Tag]):
    """Require a mutual, unambiguous best match. Hold ambiguous adds for review."""
    def group(tag):
        return tag.platform, tag.container_name.casefold(), tag.container_kind, tag.canonical_type

    # Without a shared address/comment, only a declaration-order gap <= 1
    # can reach the threshold. Avoid cross-products across large PLC exports.
    index = defaultdict(set)
    for key, tag in added.items():
        for clue in _evidence(tag):
            index[group(tag), clue].add(key)
        if tag.member_order is not None:
            index[group(tag), ("order", tag.member_order)].add(key)

    def consider(ranks, key, match, score):
        # Keep the strongest and the runner-up only.
        best, best_score, second = ranks.get(key, (None, 0, 0))
        if score > best_score:
            ranks[key] = match, score, best_score
        elif score > second:
            ranks[key] = best, best_score, score

    by_old, by_new = {}, {}
    for key, tag in removed.items():
        if not tag.container_name or tag.canonical_type == "Unknown":
            continue
        clues = list(_evidence(tag))
        if tag.member_order is not None:
            clues.extend(("order", tag.member_order + i) for i in (-1, 0, 1))
        choices = set()
        for clue in clues:
            choices.update(index.get((group(tag), clue), ()))
        for match in choices:
            score = _score(tag, added[match])
            if score >= 0.65:
                consider(by_old, key, match, score)
                consider(by_new, match, key, score)
    paired = {}
    for key, (match, score, second) in by_old.items():
        other, _, runner_up = by_new[match]
        if key == other and score - max(second, runner_up) >= 0.04:
            paired[key] = match, min(score, 1.0)
    return paired, set(by_new), set(by_old) - paired.keys()


class _Snapshot:
    """Look up channels by PLC identity or by path for legacy catalogues."""
    def __init__(self, channels: Iterable[Channel] | None):
        self.available = channels is not None
        self.by_key = {}
        self.by_path = {}
        self.channels = list(channels) if self.available else []
        for channel in self.channels:
            for index, key in ((self.by_key, channel.canonical_key),
                               (self.by_path, channel.symbolic_path),
                               (self.by_path, channel.hmi_channel_path)):
                if key and index.setdefault(key.casefold(), channel) is not channel:
                    raise ValueError(f"HMI 快照存在重复绑定: {key}")

    def get(self, tag: Tag) -> Channel | None:
        return (self.by_key.get(tag.canonical_key.casefold())
                or self.by_path.get(tag.hmi_channel_path.casefold())
                or self.by_path.get(tag.symbolic_path.casefold()))

    @staticmethod
    def invalid(tag: Tag, channel: Channel) -> str:
        # Compare the identities reported by the *current* channel. A stale
        # numeric ID or alias in SQLite is never an identity constraint.
        if ((channel.canonical_key and channel.canonical_key.casefold() != tag.normalized_key)
                or channel.symbolic_path and tag.symbolic_path
                and channel.symbolic_path.casefold() != tag.symbolic_path.casefold()):
            return "触摸屏当前通道路径与 PLC 符号无法唯一对应，请核对设备绑定"
        if ((channel.hmi_var_id is None and tag.hmi_var_id is not None)
                or (channel.hmi_var_id is not None and (type(channel.hmi_var_id) is not int
                    or not 0 <= channel.hmi_var_id < 0xffffffff))
                or (not channel.hmi_var_name and tag.hmi_var_name)):
            return "当前通道缺少可核实的实时库变量编号或名称"
        return ""


def _access(old: Tag, new: Tag, channel: Channel | None, native: bool):
    """Return (reason, safe). A native direction never grants PLC privileges."""
    if channel and channel.rw_dir is not None and (
            type(channel.rw_dir) is not int or channel.rw_dir not in (0, 1, 2)):
        return "触摸屏当前通道方向无法核实", False
    native = (native and old.platform == "tia_portal" or
              old.platform == "inovance_ifa" and old.external_writable is False and old.rw_dir == 2)
    if new.external_writable is False and new.access in ("RW", "WO"):
        return "PLC 外部可写标记与读写权限不一致", False
    if old.access != new.access:
        return ("PLC 读写权限收紧或改变方向" if new.access != "RW" else "PLC 读写权限放宽"), True
    # A change in export completeness alone does not change MCGS direction.
    if old.external_writable is not None and new.external_writable is None:
        return "PLC 外部可写标记未核实", False
    if old.rw_dir is not None and new.rw_dir is not None and old.rw_dir != new.rw_dir:
        if not (native and old.access == new.access == "RO" and {old.rw_dir, new.rw_dir} == {0, 2}):
            return "通道方向变更", new.rw_dir in (0, 1, 2)
    return "", False


def build_plan(baseline_tags: Iterable[Tag], plc_tags: Iterable[Tag],
               hmi_channels: Iterable[Channel] | None = None, *, binding_id: str = "",
               policy: str = "option_a", s7plus_direction_policy: str = "native",
               run_id: str = "", allow_hash_fallback: bool = False,
               defer_naming: bool = False, binding=None) -> SyncPlan:
    if policy not in ("option_a", "option_b") or s7plus_direction_policy not in ("native", "tia"):
        raise ValueError("未知的同步策略或方向策略")
    baseline, plc = _index(baseline_tags), _index(plc_tags)
    hmi = _Snapshot(hmi_channels)
    invalid = {}
    if hmi.available:
        # A complete device inventory replaces historical target fields
        # BEFORE rename pairing and name allocation. Absence on both sides
        # calls for no native operation. A missing live PLC channel is ADD.
        for key, old in list(baseline.items()):
            ch = hmi.get(old)
            if ch is None:
                del baseline[key]
                if key in plc and old.alias_locked:
                    plc[key] = replace(plc[key], alias_locked=True, hmi_var_name=old.hmi_var_name)
                continue
            reason = hmi.invalid(old, ch)
            if reason:
                invalid[key] = reason
                continue
            baseline[key] = live_tag(old, ch, native=s7plus_direction_policy == "native")
        for key in plc.keys() - baseline.keys():
            tag = plc[key]
            ch = hmi.get(tag)
            if (ch and ch.hmi_var_name and ch.hmi_var_id is not None
                    and ch.mcgs_kind in (1, 2, 3) and not hmi.invalid(tag, ch)):
                baseline[key] = live_tag(tag, ch, native=s7plus_direction_policy == "native")
    # Missing documentation (notably a compiled iFA image) is not an
    # instruction to clear the database. Carry the observed note forward
    # even if a simultaneous type/access change is written.
    for key in baseline.keys() & plc.keys():
        new, old = plc[key], baseline[key]
        channel = hmi.get(old)
        if not new.comment_available:
            note = old.comment if channel is None or channel.comment is None else channel.comment
            plc[key] = replace(new, comment=note, content_hash="")
            baseline[key] = replace(old, comment=note, content_hash="")
    added = {k: t for k, t in plc.items() if k not in baseline and _eligible(t)}
    removed = {k: t for k, t in baseline.items() if k not in plc}
    pairs, suspects, ambiguous = _renames({k: t for k, t in removed.items() if k not in invalid}, added)
    items = []

    def emit(action, old, new, reason, *, safe=False, score=1.0):
        tag = new or old
        ch = hmi.get(old or new)
        # The rename preimage is immutable, even when the default action
        # cascades to the HMI variable. Allocate only genuinely new rows.
        name = (old and old.hmi_var_name) or (ch and ch.hmi_var_name) or ""
        is_locked = bool((old and old.alias_locked) or (ch and ch.alias_locked))
        needs_check = action in (Action.DELETE, Action.VISIBILITY_REVOKED, Action.RENAME_CANDIDATE)
        if action == Action.RENAME_CANDIDATE:
            reason += ("，别名已锁定，保留当前实时库名称" if is_locked else
                       "，默认同步修改通道和实时库变量名")
            safe = True
        references = ch.references if ch else (None if needs_check else [])
        if old:
            # Raw PLC comparisons can describe an isolated comment update
            # before usage is known. The inventory join still requires proof.
            eligible = not references if action == Action.UPDATE_METADATA else ch is not None and references == []
            safe = (safe and eligible and not protected_name(name)
                    and not (ch and (ch.hmi_channel_path or ch.symbolic_path).endswith(("通讯状态", "通信状态"))))
        items.append(DiffItem(
            item_id=f"diff_{len(items) + 1:03d}", action=action,
            execution_tier="auto_apply" if safe and policy == "option_a" else "require_confirm",
            canonical_key=tag.canonical_key, symbolic_path=tag.symbolic_path,
            old_key=old.canonical_key if old else None,
            old_symbolic_path=old.symbolic_path if old else None,
            hmi_var_name=name, hmi_var_id=old.hmi_var_id if old else None, alias_locked=is_locked,
            old_type=old.canonical_type if old else None, new_type=new.canonical_type if new else None,
            old_comment=old.comment if old else "", new_comment=new.comment if new else "",
            old_access=old.access if old else None, new_access=new.access if new else None,
            confidence=score, requires_reference_check=needs_check,
            hmi_references=list(references) if references is not None else None,
            blocked_by_references=bool(references), reason=reason,
            old_tag=old, new_tag=new))

    for key in sorted(baseline):
        old, new = baseline[key], plc.get(key)
        channel = hmi.get(old)
        drift = invalid.get(key)
        if drift:
            emit(Action.CONFLICT_HMI_DRIFT, old, new, drift)
        elif key in pairs and not hmi.get(added[pairs[key][0]]):
            match, score = pairs[key]
            emit(Action.RENAME_CANDIDATE, old, added.pop(match), "同容器成员疑似重命名", score=score)
        elif not new:
            uncertain = key in ambiguous or key in pairs
            emit(Action.DELETE, old, None, "存在未确定的重命名候选" if uncertain else "PLC 变量已删除",
                 safe=not uncertain)
        elif not _visible(new):
            emit(Action.VISIBILITY_REVOKED, old, new, "PLC 已取消外部访问或可见性", safe=True)
        elif (old.canonical_type, old.mcgs_kind, old.string_length) != (
                new.canonical_type, new.mcgs_kind, new.string_length):
            emit(Action.UPDATE_TYPE, old, new, "变量类型、MCGS 对象类型或字符串长度改变", safe=_eligible(new))
        elif new.eligibility == "pending_validation":
            emit(Action.CONFLICT_HMI_DRIFT, old, new, "PLC 信息待验证，无法确认当前 HMI 绑定")
        elif not _eligible(new):
            emit(Action.VISIBILITY_REVOKED, old, new, "变量不再符合选点条件，请核对过滤范围")
        elif old.symbolic_path != new.symbolic_path:
            emit(Action.RENAME_CANDIDATE, old, new, "同一规范键的符号路径改变")
        else:
            reason, safe = _access(old, new, channel, s7plus_direction_policy == "native")
            if reason:
                emit(Action.UPDATE_ACCESS, old, new, reason, safe=safe)
            # MCGS persists the selected comment, not the PLC locale dictionary.
            elif old.comment != new.comment:
                emit(Action.UPDATE_METADATA, old, new, "PLC 注释更新", safe=True)

    for key in sorted(added):
        tag = added[key]
        if hmi.get(tag):
            emit(Action.CONFLICT_HMI_DRIFT, None, tag, "当前通道存在，但无法核实唯一的实时库变量绑定")
            continue
        reason = "存在多个或冲突的重命名候选" if key in suspects else "PLC 新增合规变量"
        emit(Action.ADD, None, tag, reason, safe=key not in suspects)

    plan = SyncPlan(run_id=run_id, binding_id=binding_id, policy=policy, items=items)
    # Unified planning supplies its unbound ObjData names and explicit user
    # rules after the inventory join. Avoid allocating a preliminary alias.
    if defer_naming:
        return plan
    return protect_additions(name_plan_additions(
        plan, {}, existing=baseline.values(), hmi_channels=hmi.channels,
        allow_hash_fallback=allow_hash_fallback, preserve_source=True, binding=binding))
