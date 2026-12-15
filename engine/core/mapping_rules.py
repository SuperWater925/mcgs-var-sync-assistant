"""Project-specific PLC selection and HMI alias planning.

For each binding, give build_plan the FilterResult.diff_tags view, then call
name_plan_additions before publishing the plan. Only AliasLockTableIO.apply
changes the ledger. None of these operations writes to an HMI.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import unicodedata

from engine.ir.models import CanonicalTagIR as Tag, DiffAction, JsonModel, SyncPlan, encode
from .naming import (alias_stem, allocate_hmi_name, channel_root, native_driver, native_path,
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


def _alias_error(name) -> str:
    if not isinstance(name, str) or not name.strip():
        return "empty_alias"
    if any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in name):
        return "control_character"
    if name != name.strip():
        return "outer_whitespace"
    return ""


@lru_cache(maxsize=256)
def _compile(pattern: str, ignore_case: bool, replacement: str | None = None) -> re.Pattern:
    """Validate a bounded subset of Python re for user-entered rules.

    CPython 3.14 exposes no timeout for re. Inspect the parsed expression so
    escaping and character classes cannot disguise nested/ambiguous repeats.
    """
    if not isinstance(pattern, str) or not 1 <= len(pattern) <= 512:
        raise ValueError("正则表达式须为 1 至 512 个字符")
    flags = re.I if ignore_case else 0
    parser = re._parser
    repeats = large_repeats = branches = 0
    previous_large = False

    def check(tokens, repeated=False):
        nonlocal repeats, large_repeats, branches, previous_large
        for op, arg in tokens:
            if op in (parser.MAX_REPEAT, parser.MIN_REPEAT, parser.POSSESSIVE_REPEAT):
                lower, upper, body = arg
                if repeated or lower > 1024 or (upper != parser.MAXREPEAT and upper > 1024):
                    raise ValueError("正则表达式包含嵌套或过大的重复")
                repeats += 1
                if repeats > 8:
                    raise ValueError("正则表达式重复项过多")
                variable = upper != lower
                if variable and upper > 8:
                    large_repeats += 1
                    if large_repeats > 2 or previous_large:
                        raise ValueError("正则表达式含相邻或过多宽范围重复")
                    previous_large = True
                check(body, True)
            elif op == parser.LITERAL and not repeated:
                previous_large = False
            elif op == parser.SUBPATTERN:
                check(arg[-1], repeated)
            elif op == parser.BRANCH:
                branches += 1
                if branches > 6:
                    raise ValueError("正则表达式分支组过多")
                if repeated:
                    raise ValueError("正则表达式不支持重复的分支")
                for branch in arg[1]:
                    check(branch)
            elif op in (parser.ASSERT, parser.ASSERT_NOT, parser.GROUPREF, parser.GROUPREF_EXISTS):
                raise ValueError("正则表达式不支持环视或模式内反向引用")
            elif op == parser.ATOMIC_GROUP:
                check(arg, repeated)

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
    if len(path) > 4096:
        raise ValueError("变量路径超过 4096 字符")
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

    def __post_init__(self):
        if not isinstance(self.steps, list) or len(self.steps) > 64:
            raise ValueError("命名步骤应为不超过 64 项的列表")
        if not isinstance(self.separator, str) or len(self.separator) > 16:
            raise ValueError("分隔符长度不得超过 16")
        if type(self.strip) is not bool or type(self.ignore_case) is not bool:
            raise ValueError("strip 和 ignore_case 必须是布尔值")
        for step in self.steps:
            if not isinstance(step, dict) or set(step) != {"kind", "pattern", "replacement"}:
                raise ValueError("每个命名步骤须包含 kind、pattern、replacement")
            kind, pattern, repl = step["kind"], step["pattern"], step["replacement"]
            if kind not in ("prefix", "regex") or not isinstance(pattern, str) or not pattern:
                raise ValueError("命名步骤必须使用 prefix 或 regex，并提供非空模式")
            if not isinstance(repl, str) or len(repl) > 512 or len(pattern) > 512:
                raise ValueError("命名模式或替换文本无效")
            if kind == "regex":
                _compile(pattern, self.ignore_case, repl)

    def transform(self, path: str) -> str:
        if len(path) > 4096:
            raise ValueError("命名输入超过 4096 字符")
        text = path
        for step in self.steps:
            pattern, repl = step["pattern"], step["replacement"]
            if step["kind"] == "prefix":
                head = text[:len(pattern)]
                if head == pattern or (self.ignore_case and head.casefold() == pattern.casefold()):
                    text = repl + text[len(pattern):]
            else:
                text = _compile(pattern, self.ignore_case, repl).sub(repl, text)
            if len(text) > 4096:
                raise ValueError("命名转换中间结果超过 4096 字符")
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
            report_conflicts=False, binding=None, root=None):
    if type(allow_hash_fallback) is not bool:
        raise ValueError("allow_hash_fallback 必须为布尔值")
    config = _config(rules, NamingRuleSet)
    custom = config != NamingRuleSet()
    source, baseline = _index(tags), _index(existing)
    used = {s.casefold() for s in reserved if s}
    lock_names = set(channel_locks)
    owners, names, collisions, blocked = {}, {}, set(), {}

    def reject(key, message):
        if not report_conflicts:
            raise ValueError(message)
        blocked[key] = message
        names[key] = ""

    # A baseline reserves all its native names. A source lock without a
    # baseline must not take an occupied name from a different channel.
    for rows in (baseline, source):
        for key, tag in rows.items():
            if rows is source and not tag.alias_locked:
                continue
            name = tag.hmi_var_name
            if tag.alias_locked:
                err = _alias_error(name)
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
            if rows is source and folded in used and owners.get(folded) != key:
                message = f"锁定别名「{name}」已被其他通道占用（不区分大小写）"
                previous = owners.get(folded)
                if previous in source and previous not in baseline:
                    reject(previous, message)
                reject(key, message)
                continue
            if owners.setdefault(folded, key) != key:
                raise ValueError(f"台账别名冲突 {name}")
            names[key] = name
            used.add(folded)
    candidates = defaultdict(list)
    for key in sorted(source):
        if key in names:
            continue
        try:
            path = _path(source[key])
            if native_driver(binding):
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
                        preserve_source: bool = False, binding=None) -> SyncPlan:
    """Apply naming after build_plan, preserving prior review decisions and non-ADD aliases."""
    channels = list(hmi_channels or ())
    additions = [i.new_tag for i in plan.items if i.action == DiffAction.ADD and i.new_tag]
    if not additions:
        return plan
    # Existing channels may intentionally share a variable. They reserve
    # that spelling once and need not have distinct aliases themselves.
    driver = native_driver(binding)
    root = channel_root(channels) if driver == "siemens_s7plus" else None
    channels.extend(existing)
    channel_locks = {c.hmi_var_name.casefold() for c in channels if c.alias_locked and c.hmi_var_name}
    named, collisions, blocked = _assign(
        additions, rules, (), (c.hmi_var_name for c in channels), channel_locks,
        allow_hash_fallback=allow_hash_fallback, report_conflicts=True, binding=binding, root=root)
    by_key = _index(named)
    items = []
    for item in plan.items:
        if item.action == DiffAction.ADD and item.new_tag:
            key = item.canonical_key.casefold()
            tag = by_key[key]
            item = replace(item, hmi_var_name=tag.hmi_var_name, alias_locked=tag.alias_locked,
                           new_tag=item.new_tag if preserve_source else tag)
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
                item = replace(item, execution_tier="require_confirm", reason="命名规则与锁定别名冲突，请确认新别名")
        items.append(item)
    return replace(plan, items=items)


def _strings(values, field_name):
    if isinstance(values, str):
        values = [values]
    if (not isinstance(values, (list, tuple)) or len(values) > 256
            or not all(isinstance(v, str) and v.strip() for v in values)):
        raise ValueError(f"{field_name} 需要非空字符串列表")
    return list(values)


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
            baseline = list(existing.get(target, ()))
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
_REQUIRED = {"canonical_key", "hmi_var_name", "alias_locked"}


def _columns(labels):
    keys = [_HEADER_MAP.get(str(label).strip().casefold()) for label in labels]
    if None in keys or len(keys) != len(set(keys)) or not _REQUIRED.issubset(keys):
        raise ValueError("表头重复、未知，或缺少 canonical_key / hmi_var_name / alias_locked")
    return keys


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
    row["alias_locked"] = _locked(row["alias_locked"])
    return row


def _snapshot(mappings: dict[str, Tag]) -> str:
    # The PLC hash deliberately excludes alias locks and native IDs.
    rows = [(key, t.symbolic_path, t.hmi_var_name, t.alias_locked, t.hmi_var_id, t.hmi_channel_path, t.content_hash)
            for key, t in sorted(mappings.items())]
    return hashlib.sha256(encode(rows).encode("utf-8")).hexdigest()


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
    """CSV uses BOM UTF-8 on export and accepts UTF-8 and GBK. JSON is UTF-8.

    Previews accept file paths, bytes or in-memory text. Pass binding_id to
    preview for an applicable plan. Unbound plans are reports only. Only canonical_key,
    hmi_var_name and alias_locked drive edits. The comment is informational.
    """

    @staticmethod
    def export_csv(tags, path: str | Path | None = None, *, chinese_headers=False) -> bytes:
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow([aliases[0] if chinese_headers else key for key, aliases in _HEADERS.items()])
        for tag in tags:
            writer.writerow([_csv_safe(value) for value in _export_row(tag).values()])
        data = stream.getvalue().encode("utf-8-sig")
        if path is not None:
            Path(path).write_bytes(data)
        return data

    @staticmethod
    def export_json(tags, path: str | Path | None = None) -> str:
        data = json.dumps([_export_row(tag) for tag in tags], ensure_ascii=False, indent=2, allow_nan=False)
        if path is not None:
            Path(path).write_bytes(data.encode("utf-8"))
        return data

    @staticmethod
    def _read(source, kind):
        if isinstance(source, Path) or (isinstance(source, str) and "\n" not in source
                                        and source.lower().endswith("." + kind)):
            source = Path(source).read_bytes()
        if isinstance(source, bytes):
            try:
                source = source.decode("utf-8-sig")
            except UnicodeDecodeError:
                if kind != "csv":
                    raise
                source = source.decode("gbk")
        if not isinstance(source, str):
            raise ValueError("对表文件须为路径、文本或字节")
        return source.removeprefix("\ufeff")

    @classmethod
    def preview_csv(cls, source, mappings, *, binding_id="") -> AliasImportPlan:
        try:
            reader = csv.reader(io.StringIO(cls._read(source, "csv"), newline=""), strict=True)
            keys = _columns(next(reader, []))
            rows = []
            for fields in reader:
                if not fields:
                    continue
                if len(fields) != len(keys):
                    raise ValueError(f"CSV 第 {reader.line_num} 行列数不符")
                rows.append(dict(zip(keys, map(_csv_raw, fields), strict=True)))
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
        if path.suffix.casefold() == ".csv":
            return cls.preview_csv(path, mappings, binding_id=binding_id)
        if path.suffix.casefold() == ".json":
            return cls.preview_json(path, mappings, binding_id=binding_id)
        raise ValueError("仅支持 CSV 和 JSON 对表")

    @staticmethod
    def preview(rows: Iterable[dict], mappings: Iterable[Tag], *, binding_id="") -> AliasImportPlan:
        current = _index(mappings)
        plan = AliasImportPlan(binding_id=binding_id, snapshot=_snapshot(current))
        projected = {k: t.hmi_var_name for k, t in current.items()}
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
            if old is None:
                plan.unknown_keys.append(canonical)
                error("unknown_key", "规范键不在当前绑定", number, canonical)
                continue
            if row.get("symbolic_path", old.symbolic_path) != old.symbolic_path:
                error("path_mismatch", "对表中的符号路径与台账不一致", number, canonical)
                continue
            name = row["hmi_var_name"]
            problem = _alias_error(name)
            if problem:
                error(problem, "别名须非空、无控制字符和首尾空白",
                      number, canonical)
                continue
            try:
                locked = _locked(row["alias_locked"])
            except ValueError as exc:
                error("invalid_lock", str(exc), number, canonical)
                continue
            if (old.hmi_var_name, old.alias_locked) == (name, locked):
                plan.unchanged.append(old.canonical_key)
            else:
                plan.updates.append(dict(canonical_key=old.canonical_key, hmi_var_name=name, alias_locked=locked))
                projected[key] = name

        # Check the complete final namespace, not sequential intermediate names.
        owners = {}
        for key, alias in projected.items():
            if not alias:
                continue
            other = owners.setdefault(alias.casefold(), key)
            if other != key:
                offender, peer = (key, other) if key in seen else (other, key)
                error("duplicate_alias", f"别名与 {current[peer].canonical_key} 冲突",
                      seen.get(offender), current[offender].canonical_key)
        if plan.ok:
            plan.checksum = plan._checksum()
        return plan

    @classmethod
    def apply(cls, db: RegistryDB, binding_id: str, plan: AliasImportPlan) -> int:
        """Revalidate under the ledger write lock. No partial edits, even for swaps."""
        if not plan.ok or not binding_id or plan.binding_id != binding_id:
            raise ValueError("对表预演有错误、未知键或绑定不匹配")
        if plan.checksum != plan._checksum():
            raise ValueError("预演内容已变化，请重新预演")
        with db.transaction() as conn:
            db.get_binding(binding_id)
            current = _index(db.list_mappings(binding_id))
            if plan.snapshot != _snapshot(current):
                raise ValueError("台账已变化，请重新预演")
            checked = cls.preview(plan.updates, current.values(), binding_id=binding_id)
            if not checked.ok or len(checked.updates) != len(plan.updates):
                raise ValueError("对表更新重新校验失败")
            for change in checked.updates:
                key = change["canonical_key"].casefold()
                tag = replace(current[key], hmi_var_name=change["hmi_var_name"], alias_locked=change["alias_locked"])
                # Preserve status, native identity and last_synced_at. set_alias would
                # reject the first half of a valid swap, save_mappings resets status.
                result = conn.execute(
                    "UPDATE tag_mappings SET hmi_var_name=?, alias_locked=?, tag_json=? "
                    "WHERE binding_id=? AND normalized_key=?",
                    (tag.hmi_var_name, tag.alias_locked, tag.to_json(), binding_id, key))
                if result.rowcount != 1:
                    raise ValueError("台账记录缺失，请重新预演")
            if checked.updates:
                db.invalidate(binding_id)
            return len(checked.updates)
