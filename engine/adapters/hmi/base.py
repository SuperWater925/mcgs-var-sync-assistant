from abc import ABC, abstractmethod
from dataclasses import dataclass
from hashlib import file_digest
from pathlib import Path
from tempfile import gettempdir
from typing import Iterable

from engine.core.execution import writable
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffItem, HmiChannelSnapshot


@dataclass(frozen=True)
class HmiCapabilities:
    platform: str
    add: bool = False
    update: bool = False
    change_path: bool = False
    delete: bool = False
    reference_scan: bool = False
    cascade_rename: bool = False
    online_f4: bool = False
    offline_transaction: bool = False


@dataclass
class Execution:
    channels: list[HmiChannelSnapshot]
    upserts: list[CanonicalTagIR]
    removed: list[str]
    details: list[dict]

    @property
    def accepted_ids(self) -> set[str]:
        return {d["item_id"] for d in self.details if d["accepted"]}


class IHmiTargetAdapter(ABC):
    capabilities: HmiCapabilities

    def __init__(self, state_dir=None):
        self.state_dir = Path(state_dir) if state_dir is not None else Path(gettempdir()) / "PlcMcgsSync"

    def _check_platform(self, binding):
        if binding.hmi_platform != self.capabilities.platform:
            raise NotImplementedError(f"{self.capabilities.platform} 适配器不支持此 HMI 平台")

    def _can_write(self, binding):
        self._check_platform(binding)
        return writable(binding)

    def _native_binding(self, binding):
        """Resolve only direct auto calls. Orchestrated calls have an explicit route."""
        self._check_platform(binding)
        writable(binding, required=True)
        if (binding.hmi_mode == "auto"
                or binding.hmi_mode == "online_stu" and not binding.hmi_options.get("connection")
                or binding.hmi_mode == "online_pro" and not all(
                    binding.hmi_options.get(k) for k in ("scope_config", "scope_sha256"))):
            from .auto_route import resolve_route
            binding = resolve_route(binding, self.state_dir)
        if binding.hmi_mode not in ("offline_mcs", "offline_mcp", "online_stu", "online_pro"):
            raise ValueError("未解析到可用的 HMI 工程访问模式")
        if binding.hmi_mode in ("offline_mcs", "offline_mcp"):
            from .auto_route import assert_offline_available
            assert_offline_available(binding)
        return binding

    def path(self, binding: BindingConfig) -> Path:
        from .driver_registry import local_project_path
        self._check_platform(binding)
        path = local_project_path(binding.hmi_project_path)
        if path.suffix.casefold() != self.project_extension.casefold() or not path.stat().st_size:
            raise ValueError(f"请选择非空的 {self.project_extension} 工程文件")
        return path

    def fingerprint(self, binding):
        with self.path(binding).open("rb") as stream:
            return file_digest(stream, "sha256").hexdigest()

    @abstractmethod
    def snapshot(self, binding: BindingConfig) -> list[HmiChannelSnapshot]:
        """A complete snapshot. An unreadable source must raise, never return an empty list."""

    @abstractmethod
    def read_references(self, channel: HmiChannelSnapshot) -> list[str]:
        """Return verified references or raise when evidence is unavailable."""

    @abstractmethod
    def execute(self, binding: BindingConfig, items: Iterable[DiffItem], *,
                rename_modes: dict[str, str], dry_run: bool = True) -> Execution:
        """Run the selected changes only."""
