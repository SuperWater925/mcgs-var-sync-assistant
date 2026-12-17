"""Wire types for the collector-independent model and the local tray client."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
import re
from typing import ClassVar, Literal, Self
from uuid import uuid4


PLC_PLATFORMS = ("tia_portal", "inovance_ifa", "tabular_plc", "codesys_plcopen")
HMI_PLATFORMS = ("mcgs_stu", "mcgs_pro")
HMI_MODES = ("auto", "offline_mcs", "online_stu", "offline_mcp", "online_pro")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def encode(data) -> str:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class JsonModel:
    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(**data)

    def to_json(self) -> str:
        return encode(self.to_dict())

    @classmethod
    def from_json(cls, value: str) -> Self:
        return cls.from_dict(json.loads(value))


@dataclass
class BindingConfig(JsonModel):
    binding_id: str = field(default_factory=lambda: new_id("bind"))
    name: str = ""
    plc_platform: str = "tia_portal"
    plc_project_path: str = ""
    plc_cpu: str = ""  # Resolve a unique controller at scan time.
    plc_filter: dict = field(default_factory=dict)
    hmi_platform: str = "mcgs_stu"
    hmi_project_path: str = ""
    hmi_device: str = ""
    sync_policy: Literal["option_a", "option_b"] = "option_a"
    s7plus_direction_policy: Literal["native", "tia"] = "native"
    auto_watch_enabled: bool = False
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    hmi_mode: Literal["auto", "offline_mcs", "online_stu", "offline_mcp", "online_pro"] = "auto"
    hmi_options: dict = field(default_factory=dict)
    hmi_driver: str = "auto"

    def __post_init__(self):
        if not self.binding_id:
            self.binding_id = new_id("bind")
        if (not isinstance(self.binding_id, str) or not self.binding_id.strip(". ")
                or re.search(r"[/\\:\x00-\x1f]", self.binding_id)):
            raise ValueError("无效的 binding_id")
        if self.sync_policy not in ("option_a", "option_b"):
            raise ValueError("无效的 sync_policy")
        if self.s7plus_direction_policy not in ("native", "tia"):
            raise ValueError("无效的 s7plus_direction_policy")
        if not isinstance(self.plc_filter, dict) or type(self.auto_watch_enabled) is not bool:
            raise ValueError("plc_filter 必须为对象，auto_watch_enabled 必须为布尔值")
        if self.plc_platform not in PLC_PLATFORMS or self.hmi_platform not in HMI_PLATFORMS:
            raise ValueError("未知的 PLC 或 HMI 平台")
        if (not isinstance(self.hmi_mode, str) or not self.hmi_mode.strip()
                or self.hmi_mode.strip().casefold() == "simulation" or not isinstance(self.hmi_options, dict)):
            raise ValueError("无效的 hmi_mode 或 hmi_options")
        for key, value in vars(self).items():
            if key not in ("plc_filter", "auto_watch_enabled", "hmi_options") and not isinstance(value, str):
                raise ValueError(f"{key} 必须为字符串")
        if not self.plc_cpu.strip():
            self.plc_cpu = ""

    @property
    def cache_key(self):
        """Keep long, reserved and case-distinct identifiers out of Windows paths."""
        import hashlib
        if (re.fullmatch(r"[a-z0-9_-]{1,96}", self.binding_id)
                and not re.fullmatch(r"(con|nul|aux|prn|com[0-9]|lpt[0-9])", self.binding_id)):
            return self.binding_id
        return "id." + hashlib.sha256(self.binding_id.encode("utf-8")).hexdigest()


@dataclass
class CanonicalTagIR(JsonModel):
    schema_version: ClassVar[int] = 2
    canonical_key: str = ""
    normalized_key: str = ""
    platform: str = "tia_portal"
    addressing_mode: Literal["symbolic", "absolute", "hybrid"] = "symbolic"
    symbolic_path: str = ""
    symbol_parts: list[str | list[int]] = field(default_factory=list)
    container_name: str = ""
    container_kind: str = ""
    member_order: int | None = None
    logical_address: str | None = None
    db_number: int | None = None
    db_bit_offset: int | None = None
    address_area: str | None = None
    byte_offset: int | None = None
    bit_offset: int | None = None
    register_type: str | None = None
    byte_order: str | None = None
    iec_type: str = ""
    canonical_type: str = "Unknown"
    mcgs_kind: int | None = None
    string_length: int | None = None
    array_dimensions: list[dict] = field(default_factory=list)
    access: Literal["RO", "RW", "WO"] = "RO"
    external_accessible: bool | None = None
    external_visible: bool | None = None
    external_writable: bool | None = None
    eligibility: Literal["eligible", "excluded", "pending_validation"] = "eligible"
    exclusion_reasons: list[str] = field(default_factory=list)
    comment: str = ""
    comments_by_locale: dict[str, str] = field(default_factory=dict)
    source_file: str = ""
    source_modified_utc: str | None = None
    content_hash: str = ""
    # Populated only for baseline rows. Never include binding choices in PLC hashes.
    hmi_channel_path: str = ""
    hmi_var_id: int | None = None
    hmi_var_name: str = ""
    alias_locked: bool = False
    rw_dir: int | None = None
    comment_available: bool = True
    unit_name: str | None = None
    folder_path: list[str] = field(default_factory=list)

    def __post_init__(self):
        from engine.core.comments import normalize_comment
        if (self.unit_name is not None and not isinstance(self.unit_name, str)
                or not isinstance(self.folder_path, (tuple, list))
                or any(not isinstance(p, str) or not p for p in self.folder_path)):
            raise ValueError("无效的软件单元或分组路径")
        self.unit_name = self.unit_name or None
        self.folder_path = list(self.folder_path)
        self.comment = normalize_comment(self.comment)
        self.normalized_key = self.canonical_key.casefold()
        if self.addressing_mode not in ("symbolic", "absolute", "hybrid"):
            raise ValueError("无效的寻址方式")
        if not self.content_hash:
            payload = {k: v for k, v in vars(self).items()
                       if not k.startswith(("source_", "hmi_"))
                       and (k not in ("unit_name", "folder_path") or v)
                       and k not in ("content_hash", "alias_locked", "rw_dir")}
            raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
            self.content_hash = hashlib.sha256(raw).hexdigest()


@dataclass
class HmiChannelSnapshot(JsonModel):
    canonical_key: str = ""
    symbolic_path: str = ""
    hmi_channel_path: str = ""
    hmi_var_id: int | None = None
    hmi_var_name: str = ""
    alias_locked: bool = False
    canonical_type: str = ""
    mcgs_kind: int | None = None
    access: str = ""
    comment: str | None = None
    rw_dir: int | None = None
    references: list[str] | None = field(default_factory=list)
    string_length: int | None = None
    # The owner and alias come from the decoded root member, never a path prefix.
    native_cpu: str = ""
    native_root: str = ""
    native_scope: Literal["", "selected", "foreign", "unknown", "unresolved"] = ""
    unresolved_parts: list[str | int] = field(default_factory=list)

    @property
    def occupancy_only(self) -> bool:
        if not self.native_scope:
            return bool(self.native_cpu or self.native_root)
        return self.native_scope != "selected" or not self.native_cpu or not self.native_root


class DiffAction(StrEnum):
    ADD = "ADD"
    UPDATE_METADATA = "UPDATE_METADATA"
    UPDATE_ACCESS = "UPDATE_ACCESS"
    RENAME_CANDIDATE = "RENAME_CANDIDATE"
    UPDATE_TYPE = "UPDATE_TYPE"
    DELETE = "DELETE"
    VISIBILITY_REVOKED = "VISIBILITY_REVOKED"
    CONFLICT_HMI_DRIFT = "CONFLICT_HMI_DRIFT"
    ORPHAN_HMI_VARIABLE = "ORPHAN_HMI_VARIABLE"


@dataclass
class DiffItem(JsonModel):
    item_id: str = field(default_factory=lambda: new_id("diff"))
    action: DiffAction = DiffAction.ADD
    execution_tier: Literal["auto_apply", "require_confirm"] = "require_confirm"
    canonical_key: str = ""
    symbolic_path: str = ""
    old_symbolic_path: str | None = None
    hmi_var_name: str = ""
    alias_locked: bool = False
    old_type: str | None = None
    new_type: str | None = None
    old_comment: str = ""
    new_comment: str = ""
    confidence: float = 1.0
    requires_reference_check: bool = False
    hmi_references: list[str] | None = field(default_factory=list)
    reason: str = ""
    old_access: str | None = None
    new_access: str | None = None
    old_key: str | None = None
    old_tag: CanonicalTagIR | None = None
    new_tag: CanonicalTagIR | None = None
    hmi_var_id: int | None = None
    blocked_by_references: bool = False
    cleanup_mode: str = ""
    native_channel_path: str = ""
    approved_channel_paths: tuple[str, ...] = ()
    bound_channels: tuple[str, ...] = ()

    def __post_init__(self):
        self.action = DiffAction(self.action)
        paths = self.approved_channel_paths
        if (not isinstance(paths, (tuple, list)) or any(not isinstance(p, str) or not p for p in paths)
                or len({p.casefold() for p in paths}) != len(paths)):
            raise ValueError("获准退役的通道路径无效或重复")
        self.approved_channel_paths = tuple(paths)
        if not isinstance(self.bound_channels, (tuple, list)) or any(
                not isinstance(path, str) or not path.strip() for path in self.bound_channels):
            raise ValueError("绑定通道列表无效")
        self.bound_channels = tuple(self.bound_channels)
        for name in ("old_tag", "new_tag"):
            tag = getattr(self, name)
            if isinstance(tag, dict):
                setattr(self, name, CanonicalTagIR.from_dict(tag))

    def _wire_fields(self, row: dict) -> dict:
        # Keep older plan payloads stable when no cleanup evidence is present.
        if self.hmi_var_id is None:
            del row["hmi_var_id"]
        if self.blocked_by_references is False:
            del row["blocked_by_references"]
        if self.cleanup_mode == "":
            del row["cleanup_mode"]
        if not self.native_channel_path:
            del row["native_channel_path"]
        if not self.approved_channel_paths:
            row.pop("approved_channel_paths", None)
        if not self.bound_channels:
            row.pop("bound_channels", None)
        return row

    def to_dict(self) -> dict:
        return self._wire_fields(asdict(self))

    def public_dict(self) -> dict:
        return self._wire_fields({k: v for k, v in vars(self).items() if k not in ("old_tag", "new_tag")})


@dataclass
class SyncPlan(JsonModel):
    run_id: str = field(default_factory=lambda: new_id("run"))
    binding_id: str = ""
    policy: str = "option_a"
    generated_at: str = field(default_factory=utc_now)
    items: list[DiffItem] = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    hmi_mode: str = "auto"
    execution_mode: str = "read_only"
    real_write_supported: bool = False
    native_compile_verified: bool = False
    receipt: dict = field(default_factory=dict)

    def __post_init__(self):
        if not self.run_id:
            self.run_id = new_id("run")
        self.receipt = dict(self.receipt, hmi_mode=self.hmi_mode, execution_mode=self.execution_mode,
                            real_write_supported=self.real_write_supported,
                            native_compile_verified=self.native_compile_verified)
        self.items = [DiffItem.from_dict(i) if isinstance(i, dict) else i for i in self.items]
        safe = sum(i.execution_tier == "auto_apply" for i in self.items)
        self.summary = dict(total_items=len(self.items), auto_apply_count=safe,
                            require_confirm_count=len(self.items) - safe,
                            by_action=dict(Counter(i.action.value for i in self.items)))

    def to_dict(self) -> dict:
        return {**vars(self), "summary": deepcopy(self.summary),
                "items": [item.to_dict() for item in self.items]}

    def public_dict(self) -> dict:
        return {**vars(self), "items": [item.public_dict() for item in self.items]}
