"""Project-specific PLC selection and HMI alias planning.

For each binding, give build_plan the FilterResult.diff_tags view, then call
name_plan_additions before publishing the plan. Only AliasLockTableIO.apply
changes the ledger. None of these operations writes to an HMI.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from functools import lru_cache
import csv
import hashlib
import io
import json
from pathlib import Path
import re

from engine.ir.models import CanonicalTagIR as Tag, DiffAction, JsonModel, SyncPlan, encode
from .naming import (alias_error, alias_stem, allocate_hmi_name, channel_root, native_driver, native_path,
                     planned_name, strict_name, strict_tag_name)
from .registry_db import RegistryDB


def _tags(rows) -> list[Tag]:
    return [Tag.from_dict(t) if isinstance(t, dict) else t for t in rows]


def _index(rows: Iterable[Tag]) -> dict[str, Tag]:
    result = {}
    for row in rows:
        if not isinstance(row, Tag) or not row.canonical_key.strip():
            raise ValueError("变量必须具有非空 canonical_key")
        key = row.canonical_key.casefold()
        if key in result:
            raise ValueError(f"重复的 canonical_key {row.canonical_key}")
        result[key] = row
    return result


def _config(value, cls):
    if value is None:
        return cls()
    if isinstance(value, cls):
        return value
    if isinstance(value, dict):
        return cls.from_dict(value)
    raise ValueError(f"需要 {cls.__name__} 配置对象")


@lru_cache(maxsize=256)
def _compile(pattern: str, ignore_case: bool, replacement: str | None = None) -> re.Pattern:
    """Reject ambiguous nested repetitions, not ordinary captures, assertions or alternation."""
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("正则表达式不能为空")
    flags = re.I if ignore_case else 0
    parser = re._parser

    def check(tokens, repeating=False):
        # Unwrap captures before deciding if a repeat consumes a whole outer
        # iteration. A mandatory delimiter makes (word+ separator)+ distinct.
        seq = list(tokens)
        while len(seq) == 1 and seq[0][0] == parser.SUBPATTERN:
            seq = list(seq[0][1][-1])
        for i, (op, arg) in enumerate(seq):
            if op in (parser.MAX_REPEAT, parser.MIN_REPEAT):
                lower, upper, body = arg
                unbounded = upper == parser.MAXREPEAT
                if repeating and lower != upper and upper > 1 and (
                        len(seq) == 1 or body.getwidth()[0] == 0 or
                        parser.SubPattern(tokens.state, seq[:i] + seq[i + 1:]).getwidth()[0] == 0 or
                        any(t[0] == parser.ANY for t in body)):
                    raise ValueError("正则表达式包含可能导致大量回溯的嵌套重复")
                check(body, unbounded)
            elif op == parser.SUBPATTERN:
                check(arg[-1], repeating and len(seq) == 1)
            elif op == parser.BRANCH:
                options = arg[1]
                # The parser factors (a|aa) into a(?:|a).
                if repeating and any(branch.getwidth()[0] == 0 for branch in options):
                    if i == 0 or any(branch and (branch[0] == seq[0] or branch[0][0] == parser.ANY)
                                     for branch in options):
                        raise ValueError("正则表达式包含重复的重叠分支")
                for branch in options:
                    check(branch, repeating and len(seq) == 1)
            elif op in (parser.ASSERT, parser.ASSERT_NOT, parser.POSSESSIVE_REPEAT):
                check(arg[-1])
            elif op == parser.ATOMIC_GROUP:
                check(arg)

    try:
        check(parser.parse(pattern, flags))
        compiled = re.compile(pattern, flags)
        if replacement is not None:
            compiled.sub(replacement, "")  # validate capture references even without a match
        return compiled
    except (re.error, IndexError, OverflowError, RecursionError) as exc:
        raise ValueError(f"正则表达式或替换模板无效 {pattern!r}: {exc}") from exc


def _path(tag: Tag) -> str:
    path = tag.symbolic_path or tag.logical_address or tag.canonical_key
    return path


@dataclass
class NamingRuleSet(JsonModel):
    """Steps run left to right. Each has kind 'prefix' or 'regex', pattern and replacement.

    The last stage folds path punctuation to separator and trims boundary
    separators. The native allocator still sanitizes non-MCGS characters.
    """
    steps: list[dict] = field(default_factory=list)
    separator: str = "_"
    strip: bool = True
    ignore_case: bool = False

    @classmethod
    def from_dict(cls, data):
        return cls(**{f.name: data[f.name] for f in fields(cls) if f.name in data})

    def __post_init__(self):
        if not isinstance(self.steps, list):
            raise ValueError("命名步骤应为列表")
        if not isinstance(self.separator, str):
            raise ValueError("分隔符须为字符串")
        if type(self.strip) is not bool or type(self.ignore_case) is not bool:
            raise ValueError("strip 和 ignore_case 必须是布尔值")
        for step in self.steps:
            if not isinstance(step, dict) or not {"kind", "pattern", "replacement"}.issubset(step):
                raise ValueError("每个命名步骤须包含 kind、pattern、replacement")
            kind, pattern, repl = step["kind"], step["pattern"], step["replacement"]
            if kind not in ("prefix", "regex") or not isinstance(pattern, str) or not pattern:
                raise ValueError("命名步骤必须使用 prefix 或 regex，并提供非空模式")
            if not isinstance(repl, str):
                raise ValueError("命名模式或替换文本无效")
            if kind == "regex":
                _compile(pattern, self.ignore_case, repl)

    def transform(self, path: str) -> str:
        text = path
        for step in self.steps:
            pattern, repl = step["pattern"], step["replacement"]
            if step["kind"] == "prefix":
                head = text[:len(pattern)]
                if head == pattern or (self.ignore_case and head.casefold() == pattern.casefold()):
                    text = repl + text[len(pattern):]
            else:
                text = _compile(pattern, self.ignore_case, repl).sub(repl, text)
        sep = self.separator
        text = re.sub(r"[.\[\]/]+", lambda _: sep, text)
        if self.strip:
            text = text.strip()
            if sep:
                while text.startswith(sep):
                    text = text[len(sep):]
                while text.endswith(sep):
                    text = text[:-len(sep)]
        return text


def _assign(tags, rules, existing, reserved, channel_locks=(), *, allow_hash_fallback=False,
            report_conflicts=False, binding=None, root=None, pending=None):
    if type(allow_hash_fallback) is not bool:
        raise ValueError("allow_hash_fallback 必须为布尔值")
    config = _config(rules, NamingRuleSet)
    custom = config != NamingRuleSet()
    source, baseline = _index(tags), _index(existing)
    used = {s.casefold() for s in reserved if s}
    lock_names = set(channel_locks)
    names, collisions, blocked = {}, set(), {}
    if pending is None:
        pending = getattr(existing, "pending_aliases", {})
    # A refreshed baseline is the actual device, not the requested name.
    # Keep its identity until this key is genuinely an addition.
    if baseline and pending:
        pending = {key: row for key, row in pending.items() if key not in baseline}
    for key, tag in source.items():
        if key in pending:
            row = pending[key]
            source[key] = replace(tag, hmi_var_name=row["hmi_var_name"], alias_locked=row["alias_locked"])

    def reject(key, message):
        if not report_conflicts:
            raise ValueError(message)
        blocked[key] = message
        names[key] = ""

    # Multiple channels can deliberately use the same object. Only implicit
    # allocations must avoid existing names; never rename an explicit alias.
    first_explicit = {}
    for rows in (baseline, source):
        for key, tag in rows.items():
            if rows is source and not tag.alias_locked and key not in pending:
                continue
            name = tag.hmi_var_name
            if tag.alias_locked:
                err = alias_error(name)
                if err:
                    if rows is source:
                        reject(key, "锁定别名为空或含非法字符")
                        continue
                    raise ValueError(f"锁定别名无效 {tag.canonical_key}: {err}")
                lock_names.add(name.casefold())
            if not name:
                continue
            folded = name.casefold()
            if key in names and names[key] != name:
                raise ValueError(f"锁定别名与台账不一致 {tag.canonical_key}")
            if rows is source:
                first = first_explicit.setdefault(folded, key)
                if folded in used:
                    collisions.update((first, key))
            names[key] = name
            used.add(folded)
    candidates = defaultdict(list)
    for key in sorted(source):
        if key in names:
            continue
        try:
            path = _path(source[key])
            if native_driver(binding) and not custom:
                name = planned_name(binding, source[key], root=root)
                candidates[name.casefold()].append(key)
                names[key] = name
            elif allow_hash_fallback:
                preferred = config.transform(path)
                if alias_stem(preferred).casefold() in lock_names:
                    collisions.add(key)
                names[key] = allocate_hmi_name(preferred, path, used, allow_hash_fallback=True)
            else:
                # Compute the whole batch before choosing any winner. If two
                # PLC paths normalize to the same name neither may auto-apply.
                name = strict_name(config.transform(path)) if custom else strict_tag_name(source[key])
                candidates[name.casefold()].append(key)
                names[key] = name
        except ValueError as exc:
            reject(key, str(exc))
    for folded, keys in candidates.items():
        if folded in used or len(keys) > 1:
            owner = ("锁定别名" if folded in lock_names else "已有变量" if folded in used else "本批新增变量")
            for key in keys:
                reject(key, f"实时库变量名「{names[key]}」与{owner}重名（不区分大小写），请显式指定其他别名")
    result = []
    for key, tag in source.items():
        old = baseline.get(key, tag)
        result.append(replace(tag, hmi_var_name=names[key], alias_locked=old.alias_locked or tag.alias_locked,
                              hmi_var_id=old.hmi_var_id, hmi_channel_path=old.hmi_channel_path, rw_dir=old.rw_dir))
    return result, collisions, blocked


def apply_naming_rules(tags: Iterable[Tag], rules: NamingRuleSet | dict | None = None, *,
                       existing: Iterable[Tag] = (), reserved: Iterable[str] = (),
                       allow_hash_fallback: bool = False) -> list[Tag]:
    """Return named copies in source order. existing is one target's ledger."""
    return _assign(tags, rules, existing, reserved, allow_hash_fallback=allow_hash_fallback)[0]


def name_plan_additions(plan: SyncPlan, rules: NamingRuleSet | dict, *, existing: Iterable[Tag] = (),
                        hmi_channels=(), allow_hash_fallback: bool = False,
                        preserve_source: bool = False, binding=None, verified_root=None) -> SyncPlan:
    """Apply naming after build_plan, preserving prior review decisions and non-ADD aliases."""
    if binding and not rules:
        rules = binding.hmi_options.get("naming_rules", binding.plc_filter.get("naming_rules"))
    channels = list(hmi_channels or ())
    additions = [i.new_tag for i in plan.items if i.action == DiffAction.ADD and i.new_tag]
    if not additions:
        return plan
    # Existing channels may intentionally share a variable. They reserve
    # that spelling once and need not have distinct aliases themselves.
    driver = native_driver(binding)
    root = None
    if driver == "siemens_s7plus":
        if binding.hmi_platform == "mcgs_pro":
            root = verified_root or getattr(hmi_channels, "root_alias", None)
        root = root or channel_root(channels)
    options = binding.hmi_options if binding else {}
    pending = getattr(existing, "pending_aliases", options.get("pending_aliases", {}))
    channels.extend(existing)
    channel_locks = {c.hmi_var_name.casefold() for c in channels if c.alias_locked and c.hmi_var_name}
    named, collisions, blocked = _assign(
        additions, rules, (), (c.hmi_var_name for c in channels), channel_locks,
        allow_hash_fallback=allow_hash_fallback, report_conflicts=True, binding=binding, root=root, pending=pending)
    by_key = _index(named)
    items = []
    for item in plan.items:
        if item.action == DiffAction.ADD and item.new_tag:
            key = item.canonical_key.casefold()
            tag = by_key[key]
            # A pre-imported alias is post-collection metadata. Carry it to
            # the native planner without changing PLC content hashes.
            retain = preserve_source and key not in pending
            item = replace(item, hmi_var_name=tag.hmi_var_name, alias_locked=tag.alias_locked,
                           new_tag=item.new_tag if retain else tag)
            if driver:
                try:
                    item = replace(item, native_channel_path=native_path(binding, item.new_tag, root))
                except ValueError as exc:
                    blocked[key] = str(exc)
                    item = replace(item, hmi_var_name="")
                if driver in ("siemens_smart200", "h5u_modbustcp"):
                    item = replace(item, reason=item.reason + "（按存量通道样本命名，自动创建 unverified，仅供只读比对）")
            elif binding is not None:
                item = replace(item, reason=item.reason + "（unverified，未验证驱动原厂命名，仅供只读比对）")
            if key in blocked:
                item = replace(item, execution_tier="require_confirm", cleanup_mode="name_conflict",
                               reason="实时库命名冲突：" + blocked[key])
            elif item.cleanup_mode == "name_conflict":
                item = replace(item, cleanup_mode="", reason="命名冲突已按规则解决，请确认新别名")
            elif key in collisions and item.execution_tier == "auto_apply":
                item = replace(item, execution_tier="require_confirm", reason="所选名称已被使用，请确认变量共用或改用其他名称")
        items.append(item)
    return replace(plan, items=items)


def _strings(values, field_name):
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)) or not all(isinstance(v, str) for v in values):
        raise ValueError(f"{field_name} 需要字符串列表")
    # Blank spreadsheet filter cells must not turn into an exclude-all regex.
    return [v for v in values if v.strip()]


@dataclass
class TagFilterRuleSet(JsonModel):
    """AND across dimensions, OR inside each list. Regex uses search over the full path."""
    include_containers: list[str] = field(default_factory=list)
    exclude_containers: list[str] = field(default_factory=list)
    include_prefixes: list[str] = field(default_factory=list)
    exclude_prefixes: list[str] = field(default_factory=list)
    include_regex: list[str] = field(default_factory=list)
    exclude_regex: list[str] = field(default_factory=list)
    canonical_types: list[str] = field(default_factory=list)
    mcgs_kinds: list[int] = field(default_factory=list)
    access: list[str] = field(default_factory=list)
    ignore_case: bool = True
    retain_revoked: bool = True

    def __post_init__(self):
        if type(self.ignore_case) is not bool or type(self.retain_revoked) is not bool:
            raise ValueError("ignore_case 和 retain_revoked 必须是布尔值")
        for name in ("include_containers", "exclude_containers", "include_prefixes", "exclude_prefixes",
                     "include_regex", "exclude_regex", "canonical_types", "access"):
            setattr(self, name, _strings(getattr(self, name), name))
        if not isinstance(self.mcgs_kinds, (list, tuple)) or any(
                type(k) is not int or k not in (1, 2, 3) for k in self.mcgs_kinds):
            raise ValueError("mcgs_kinds 仅允许 1、2、3")
        self.mcgs_kinds = list(self.mcgs_kinds)
        self.access = [v.upper() for v in self.access]
        if set(self.access) - {"RO", "WO", "RW"}:
            raise ValueError("access 仅允许 RO、WO、RW")
        for pattern in self.include_regex + self.exclude_regex:
            _compile(pattern, self.ignore_case)

    def _matcher(self):
        fold = str.casefold if self.ignore_case else str
        include = set(map(fold, self.include_containers))
        exclude = set(map(fold, self.exclude_containers))
        prefixes = tuple(map(fold, self.include_prefixes))
        excluded = tuple(map(fold, self.exclude_prefixes))
        types = {t.casefold() for t in self.canonical_types}
        allow = [_compile(p, self.ignore_case) for p in self.include_regex]
        deny = [_compile(p, self.ignore_case) for p in self.exclude_regex]

        def reasons(tag):
            path = _path(tag)
            container, symbol = fold(tag.container_name), fold(path)
            if tag.external_accessible is False:
                yield "external_access_revoked"
            if tag.external_visible is False:
                yield "external_visibility_revoked"
            if tag.eligibility != "eligible":
                yield tag.eligibility
            if include and container not in include:
                yield "include_containers"
            if container in exclude:
                yield "exclude_containers"
            if prefixes and not symbol.startswith(prefixes):
                yield "include_prefixes"
            if excluded and symbol.startswith(excluded):
                yield "exclude_prefixes"
            if allow and not any(p.search(path) for p in allow):
                yield "include_regex"
            for pattern in deny:
                if pattern.search(path):
                    yield "exclude_regex:" + pattern.pattern
            if types and tag.canonical_type.casefold() not in types:
                yield "canonical_type"
            if self.mcgs_kinds and tag.mcgs_kind not in self.mcgs_kinds:
                yield "mcgs_kind"
            if self.access and tag.access not in self.access:
                yield "access"

        return reasons


@dataclass
class FilterResult(JsonModel):
    kept: list[Tag] = field(default_factory=list)
    filtered_out: list[Tag] = field(default_factory=list)
    reasons_by_key: dict[str, list[str]] = field(default_factory=dict)
    retained: list[Tag] = field(default_factory=list)
    reason_counts: dict[str, int] = field(default_factory=dict)

    def __post_init__(self):
        self.kept, self.filtered_out, self.retained = map(_tags, (self.kept, self.filtered_out, self.retained))
        self.reason_counts = dict(Counter(r for reasons in self.reasons_by_key.values() for r in reasons))

    @property
    def diff_tags(self) -> list[Tag]:
        return [*self.kept, *self.retained]


def filter_tags(tags: Iterable[Tag], rules: TagFilterRuleSet | dict | None = None, *,
                existing: Iterable[Tag] = (), retain_revoked: bool | None = None) -> FilterResult:
    """Retain filtered baseline keys for Diff only. A real disappearance remains a DELETE."""
    config = _config(rules, TagFilterRuleSet)
    retain = config.retain_revoked if retain_revoked is None else retain_revoked
    if type(retain) is not bool:
        raise ValueError("retain_revoked 必须是布尔值")
    baseline, match = _index(existing), config._matcher()
    kept, rejected, reasons_by_key, retained = [], [], {}, []
    for key, tag in _index(tags).items():
        reasons = list(dict.fromkeys(match(tag)))
        if not reasons:
            kept.append(tag)
            continue
        reasons_by_key[tag.canonical_key] = reasons
        rejected.append(tag)
        if retain and (key in baseline or tag.alias_locked or tag.hmi_var_id is not None):
            prior = baseline.get(key, tag)
            # Never fabricate a source permission change. Distinguish an explicit
            # denial from a policy exclusion and preserve any pending validation.
            eligibility = "pending_validation" if tag.eligibility == "pending_validation" else "excluded"
            retained.append(replace(
                tag, eligibility=eligibility,
                exclusion_reasons=list(dict.fromkeys([*tag.exclusion_reasons, *reasons])),
                hmi_var_name=prior.hmi_var_name, alias_locked=prior.alias_locked, hmi_var_id=prior.hmi_var_id,
                hmi_channel_path=prior.hmi_channel_path, rw_dir=prior.rw_dir, content_hash=""))
    return FilterResult(kept, rejected, reasons_by_key, retained)


@dataclass
class HmiRouteRule(JsonModel):
    hmi_id: str
    filters: TagFilterRuleSet = field(default_factory=TagFilterRuleSet)
    naming: NamingRuleSet = field(default_factory=NamingRuleSet)

    def __post_init__(self):
        if not isinstance(self.hmi_id, str) or not self.hmi_id.strip() or self.hmi_id != self.hmi_id.strip():
            raise ValueError("HMI 路由标识不能为空或含首尾空格")
        self.filters = _config(self.filters, TagFilterRuleSet)
        self.naming = _config(self.naming, NamingRuleSet)


@dataclass
class RoutingReport(JsonModel):
    by_hmi: dict[str, list[Tag]]
    shared: dict[str, list[str]]
    unmatched: list[Tag]
    reasons_by_hmi: dict[str, dict[str, list[str]]]
    retained_by_hmi: dict[str, list[Tag]]

    def __post_init__(self):
        self.by_hmi = {target: _tags(rows) for target, rows in self.by_hmi.items()}
        self.retained_by_hmi = {target: _tags(rows) for target, rows in self.retained_by_hmi.items()}
        self.unmatched = _tags(self.unmatched)

    def diff_tags(self, hmi_id: str) -> list[Tag]:
        return [*self.by_hmi[hmi_id], *self.retained_by_hmi[hmi_id]]


@dataclass
class MultiHmiRouter(JsonModel):
    routes: list[HmiRouteRule]

    def __post_init__(self):
        self.routes = [_config(r, HmiRouteRule) for r in self.routes]
        if not self.routes or len({rule.hmi_id.casefold() for rule in self.routes}) != len(self.routes):
            raise ValueError("至少需要一台 HMI 且路由标识不得重复")

    def route(self, tags: Iterable[Tag], *, existing_by_hmi: Mapping[str, Iterable[Tag]] | None = None,
              reserved_by_hmi: Mapping[str, Iterable[str]] | None = None,
              allow_hash_fallback: bool = False) -> RoutingReport:
        """PLC data is shared. Native IDs, locks and aliases come from each target's ledger."""
        source = [replace(t, hmi_var_name="", alias_locked=False, hmi_var_id=None,
                          hmi_channel_path="", rw_dir=None) for t in _index(tags).values()]
        existing, reserved = existing_by_hmi or {}, reserved_by_hmi or {}
        unknown = (set(existing) | set(reserved)) - {r.hmi_id for r in self.routes}
        if unknown:
            raise ValueError(f"未知的 HMI 路由 {sorted(unknown)}")
        by_hmi, reasons, retained = {}, {}, {}
        hits = defaultdict(list)
        for route in self.routes:
            target = route.hmi_id
            baseline = existing.get(target, ())
            if not isinstance(baseline, (list, tuple)):
                baseline = list(baseline)
            result = filter_tags(source, route.filters, existing=baseline)
            by_hmi[target] = apply_naming_rules(result.kept, route.naming, existing=baseline,
                                                 reserved=reserved.get(target, ()),
                                                 allow_hash_fallback=allow_hash_fallback)
            reasons[target] = result.reasons_by_key
            retained[target] = result.retained
            for tag in result.kept:
                hits[tag.canonical_key].append(target)
        shared = {key: ids for key, ids in hits.items() if len(ids) > 1}
        unmatched = [tag for tag in source if tag.canonical_key not in hits]
        return RoutingReport(by_hmi, shared, unmatched, reasons, retained)


_HEADERS = {
    "canonical_key": ("规范键", "变量键", "规范化键", "标准键"),
    "symbolic_path": ("符号路径", "符号地址", "变量路径"),
    "hmi_var_name": ("HMI变量名", "别名", "变量别名", "MCGS变量名", "MCGS别名", "HMI别名"),
    "alias_locked": ("别名锁定", "是否锁定", "锁定", "锁定别名"),
    "comment": ("注释", "备注", "描述"),
}
_HEADER_MAP = {s.casefold(): key for key, names in _HEADERS.items() for s in (key, *names)}
_REQUIRED = {"canonical_key", "hmi_var_name"}


def _columns(labels):
    keys = [_HEADER_MAP.get(str(label).strip().casefold()) for label in labels]
    # Several spreadsheet comment columns are descriptive only.
    mapped = [key for key in keys if key and key != "comment"]
    if len(mapped) != len(set(mapped)) or not _REQUIRED.issubset(mapped):
        raise ValueError("表头重复或缺少 canonical_key / hmi_var_name")
    return keys


def _alias_rows(tags, pending=None):
    """Overlay requested names on the alias table only, never on the baseline."""
    future = dict(getattr(tags, "pending_aliases", {}) if pending is None else pending)
    for tag in tags:
        row = future.pop(tag.normalized_key, None) if future else None
        if row and not tag.hmi_var_name.startswith("$"):
            tag = replace(tag, hmi_var_name=row["hmi_var_name"], alias_locked=row["alias_locked"])
        yield tag
    for row in future.values():
        yield Tag(**row)


def _locked(value) -> bool:
    if type(value) is bool:
        return value
    if type(value) not in (int, str):
        raise ValueError("无效的锁定标志")
    value = str(value).strip().casefold()
    if value in {"true", "1", "yes", "是", "锁定", "已锁定"}:
        return True
    if value in {"false", "0", "no", "否", "解锁", "未锁定"}:
        return False
    raise ValueError("锁定标志必须是明确的布尔值")


def _export_row(tag):
    if isinstance(tag, Mapping):
        row = {k: tag.get(k, "") for k in _HEADERS}
    else:
        row = {k: getattr(tag, k) for k in _HEADERS}
    row["alias_locked"] = _locked(row["alias_locked"] if row["alias_locked"] != "" else True)
    return row


def _alias_snapshot(tags):
    # Both the observed spelling and the proposed one can change after preview.
    actual = _index(tags)
    pending = getattr(tags, "pending_aliases", {})
    rows = [(key, t.symbolic_path, t.hmi_var_name, t.alias_locked, t.hmi_var_id, t.hmi_channel_path, t.content_hash)
            for key, t in sorted(actual.items())]
    future = [(key, row["canonical_key"], row["symbolic_path"], row["hmi_var_name"], row["alias_locked"])
              for key, row in sorted(pending.items())]
    snapshot = hashlib.sha256(encode([rows, future] if future else rows).encode("utf-8")).hexdigest()
    view = _index(_alias_rows(actual.values(), pending)) if pending else actual
    return view, snapshot


def _csv_safe(value):
    # Neutralize Excel formula prefixes, including after whitespace. Escape a
    # literal apostrophe too so that a CSV exported here round-trips exactly.
    if isinstance(value, str) and (value.startswith("'") or value.lstrip().startswith(("=", "+", "-", "@"))):
        return "'" + value
    return value


def _csv_raw(value):
    if value.startswith("'") and _csv_safe(value[1:]) == value:
        return value[1:]
    return value


@dataclass
class AliasImportPlan(JsonModel):
    updates: list[dict] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    unknown_keys: list[str] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    binding_id: str = ""
    snapshot: str = ""
    checksum: str = ""

    def _checksum(self):
        # A round-trip integrity check, not a signature or an authorization token.
        payload = [self.binding_id, self.snapshot, self.updates, self.unchanged, self.unknown_keys, self.errors]
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @property
    def ok(self) -> bool:
        return not self.errors and not self.unknown_keys


class AliasLockTableIO:
    """Export UTF-8. Accept spreadsheet UTF-16, UTF-8 and GB18030.

    Previews accept file paths, bytes or in-memory text. Pass binding_id to
    preview for an applicable plan. Unbound plans are reports only. Only canonical_key,
    hmi_var_name and alias_locked drive edits. The comment is informational.
    """

    @staticmethod
    def export_csv(tags, path: str | Path | None = None, *, chinese_headers=False) -> bytes:
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow([aliases[0] if chinese_headers else key for key, aliases in _HEADERS.items()])
        for tag in _alias_rows(tags):
            writer.writerow([_csv_safe(value) for value in _export_row(tag).values()])
        data = stream.getvalue().encode("utf-8-sig")
        if path is not None:
            Path(path).write_bytes(data)
        return data

    @staticmethod
    def export_json(tags, path: str | Path | None = None) -> str:
        data = json.dumps([_export_row(tag) for tag in _alias_rows(tags)], ensure_ascii=False, indent=2, allow_nan=False)
        if path is not None:
            Path(path).write_bytes(data.encode("utf-8"))
        return data

    @staticmethod
    def _read(source, kind):
        if isinstance(source, Path) or (isinstance(source, str) and "\n" not in source
                                        and source.lower().endswith("." + kind)):
            source = Path(source).read_bytes()
        if isinstance(source, bytes):
            if source.startswith((b"\xff\xfe", b"\xfe\xff")):
                source = source.decode("utf-16")
            elif b"\x00" in source[:128]:
                sample = source[:128]
                endian = "le" if sample[1::2].count(0) > sample[::2].count(0) else "be"
                source = source.decode("utf-16-" + endian)
            else:
                try:
                    source = source.decode("utf-8-sig")
                except UnicodeDecodeError:
                    source = source.decode("gb18030")
        if not isinstance(source, str):
            raise ValueError("对表文件须为路径、文本或字节")
        return source.removeprefix("\ufeff")

    @classmethod
    def preview_csv(cls, source, mappings, *, binding_id="") -> AliasImportPlan:
        try:
            text = cls._read(source, "csv").lstrip("\r\n")
            if text.lstrip().startswith("["):
                return cls.preview_json(text.encode("utf-8"), mappings, binding_id=binding_id)
            if text[:4].casefold() == "sep=":
                text = text.partition("\n")[2]
            for delimiter in (",", ";", "\t"):
                reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
                try:
                    keys = _columns(next(reader, []))
                except ValueError:
                    continue
                break
            else:
                raise ValueError("缺少规范键、变量名或表头重复")
            rows = []
            for fields in reader:
                if not any(cell.strip() for cell in fields):
                    continue
                if any(i >= len(fields) for i, key in enumerate(keys) if key in _REQUIRED):
                    raise ValueError(f"CSV 第 {reader.line_num} 行列数不符")
                rows.append({key: _csv_raw(value) for key, value in zip(keys, fields)
                             if key and (key != "alias_locked" or value.strip())})
        except (OSError, ValueError, csv.Error) as exc:
            return AliasImportPlan(binding_id=binding_id, errors=[dict(code="invalid_csv", message=str(exc))])
        return cls.preview(rows, mappings, binding_id=binding_id)

    @classmethod
    def preview_json(cls, source, mappings, *, binding_id="") -> AliasImportPlan:
        def unique(pairs):
            row = dict(pairs)
            if len(row) != len(pairs):
                raise ValueError("JSON 对表字段重复")
            return row

        try:
            rows = json.loads(cls._read(source, "json"), object_pairs_hook=unique)
            if not isinstance(rows, list):
                raise ValueError("JSON 对表须为数组")
        except (OSError, ValueError, RecursionError) as exc:
            return AliasImportPlan(binding_id=binding_id, errors=[dict(code="invalid_json", message=str(exc))])
        return cls.preview(rows, mappings, binding_id=binding_id)

    @classmethod
    def preview_file(cls, path, mappings, *, binding_id="") -> AliasImportPlan:
        path = Path(path)
        if path.suffix.casefold() in (".csv", ".tsv", ".txt"):
            return cls.preview_csv(path, mappings, binding_id=binding_id)
        if path.suffix.casefold() == ".json":
            return cls.preview_json(path, mappings, binding_id=binding_id)
        raise ValueError("请选择 CSV、TSV、TXT 或 JSON 名称表")

    @staticmethod
    def preview(rows: Iterable[dict], mappings: Iterable[Tag], *, binding_id="") -> AliasImportPlan:
        current, snapshot = _alias_snapshot(mappings)
        plan = AliasImportPlan(binding_id=binding_id, snapshot=snapshot)
        seen = {}

        def error(code, message, row, key=""):
            plan.errors.append(dict(code=code, row=row, canonical_key=key, message=message))

        for number, raw in enumerate(rows, 1):
            if not isinstance(raw, Mapping):
                error("invalid_row", "每行须为字段对象", number)
                continue
            try:
                row = dict(zip(_columns(raw), raw.values(), strict=True))
            except ValueError as exc:
                error("invalid_row", str(exc), number)
                continue
            canonical = row["canonical_key"]
            if not isinstance(canonical, str) or not canonical.strip():
                error("empty_key", "规范键为空", number)
                continue
            key = canonical.casefold()
            if key in seen:
                error("duplicate_key", f"规范键与第 {seen[key]} 条重复", number, canonical)
                continue
            seen[key] = number
            old = current.get(key)
            path = row.get("symbolic_path", "")
            if not isinstance(path, str) or (old and path and old.symbolic_path and path != old.symbolic_path):
                error("path_mismatch", "对表中的符号路径与台账不一致", number, canonical)
                continue
            if old and old.hmi_var_name.startswith("$"):
                error("system_alias", "系统变量受保护", number, canonical)
                continue
            name = row["hmi_var_name"]
            problem = alias_error(name)
            if problem:
                error(problem, "系统变量受保护" if problem == "system_alias" else "别名须非空、无控制字符和首尾空白",
                      number, canonical)
                continue
            try:
                locked = _locked(row.get("alias_locked", True))
            except ValueError as exc:
                error("invalid_lock", str(exc), number, canonical)
                continue
            if old and (old.hmi_var_name, old.alias_locked) == (name, locked):
                plan.unchanged.append(old.canonical_key)
            else:
                update = dict(canonical_key=old.canonical_key if old else canonical,
                              hmi_var_name=name, alias_locked=locked)
                if path and old is None:
                    update["symbolic_path"] = path
                plan.updates.append(update)
        # Repeated names deliberately share a variable; canonical keys remain unique.
        if plan.ok:
            plan.checksum = plan._checksum()
        return plan

    @classmethod
    def apply(cls, db: RegistryDB, binding_id: str, plan: AliasImportPlan) -> int:
        """Revalidate under the ledger write lock. No partial edits, even for swaps."""
        if not plan.ok or not binding_id or plan.binding_id != binding_id:
            raise ValueError("对表预演有错误或绑定不匹配")
        if plan.checksum != plan._checksum():
            raise ValueError("预演内容已变化，请重新预演")
        with db.transaction() as conn:
            db.get_binding(binding_id)
            rows = db.list_mappings(binding_id)
            current = _index(rows)
            if plan.snapshot != _alias_snapshot(rows)[1]:
                raise ValueError("台账已变化，请重新预演")
            checked = cls.preview(plan.updates, rows, binding_id=binding_id)
            if not checked.ok or len(checked.updates) != len(plan.updates):
                raise ValueError("对表更新重新校验失败")
            for change in checked.updates:
                key = change["canonical_key"].casefold()
                if key not in current or (key in rows.pending_aliases and
                        current[key].hmi_var_name.casefold() != change["hmi_var_name"].casefold()):
                    conn.execute("""
                        INSERT INTO pending_aliases(binding_id,normalized_key,canonical_key,symbolic_path,
                            hmi_var_name,alias_locked) VALUES(?,?,?,?,?,?)
                        ON CONFLICT(binding_id,normalized_key) DO UPDATE SET
                            hmi_var_name=excluded.hmi_var_name,alias_locked=excluded.alias_locked
                    """, (binding_id, key, change["canonical_key"], change.get("symbolic_path", ""),
                          change["hmi_var_name"], change["alias_locked"]))
                    continue
                if key in rows.pending_aliases:
                    conn.execute("DELETE FROM pending_aliases WHERE binding_id=? AND normalized_key=?",
                                 (binding_id, key))
                tag = replace(current[key], hmi_var_name=change["hmi_var_name"], alias_locked=change["alias_locked"])
                # Preserve status, native identity and last_synced_at across edits and swaps.
                result = conn.execute(
                    "UPDATE tag_mappings SET hmi_var_name=?, alias_locked=?, tag_json=? "
                    "WHERE binding_id=? AND normalized_key=?",
                    (tag.hmi_var_name, tag.alias_locked, tag.to_json(), binding_id, key))
                if result.rowcount != 1:
                    raise ValueError("台账记录缺失，请重新预演")
            if checked.updates:
                db.invalidate(binding_id)
            return len(checked.updates)
