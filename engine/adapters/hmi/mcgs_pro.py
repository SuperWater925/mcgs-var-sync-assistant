"""McgsPro native target. SChlInfo does not have Stu's rw_dir field."""
from __future__ import annotations

from dataclasses import dataclass, replace

from engine.ir.models import BindingConfig, HmiChannelSnapshot
from .base import Execution, HmiCapabilities, IHmiTargetAdapter
from .mcgs_stu import McgsStuAdapter


@dataclass
class ProBindingConfig(BindingConfig):
    """Compatibility constructor with Pro defaults for direct bridge users."""

    hmi_platform: str = "mcgs_pro"
    hmi_mode: str = "auto"

    def __post_init__(self):
        if self.hmi_platform != "mcgs_pro":
            raise ValueError("无效的 McgsPro 平台")
        super().__post_init__()


def _channels(rows):
    return [replace(row, rw_dir=None, references=None) for row in rows]


class McgsProAdapter(IHmiTargetAdapter):
    project_extension = ".MCP"
    capabilities = HmiCapabilities("mcgs_pro", add=True, update=True, online_f4=True, offline_transaction=True)
    to_operation = staticmethod(McgsStuAdapter.to_operation)

    def __init__(self, state_dir=None, *, runner=None):
        super().__init__(state_dir)
        self.runner = runner

    def capabilities_for(self, binding):
        if not self._can_write(binding):
            return HmiCapabilities("mcgs_pro")
        return HmiCapabilities("mcgs_pro", add=True, update=True,
                               change_path=binding.hmi_mode in ("auto", "offline_mcp"),
                               cascade_rename=binding.hmi_mode in ("auto", "offline_mcp"),
                               offline_transaction=binding.hmi_mode in ("auto", "offline_mcp"),
                               online_f4=binding.hmi_mode in ("auto", "online_pro"))

    def snapshot(self, binding, *, raw_root=None) -> list[HmiChannelSnapshot]:
        if not self._can_write(binding):
            from .readonly_inventory import read_inventory
            return read_inventory(binding)[0]
        binding = self._native_binding(binding)
        if binding.hmi_mode == "offline_mcp":
            from .mcgs_pro_bridge import read_offline
            rows, _ = read_offline(binding, raw_root=raw_root)
        elif binding.hmi_mode == "online_pro":
            from .mcgs_pro_bridge import read_online
            rows = read_online(binding, raw_root=raw_root, runner=self.runner)
        else:
            raise ValueError("未解析到有效的 McgsPro 工程访问模式")
        return _channels(rows)

    def snapshot_full(self, binding, *, raw_root=None, tags=()):
        if not self._can_write(binding):
            from .readonly_inventory import read_inventory
            return read_inventory(binding, plc_tags=tags)
        from .mcgs_pro_bridge import read_inventory
        return read_inventory(self._native_binding(binding), raw_root=raw_root, runner=self.runner)

    def read_references(self, channel: HmiChannelSnapshot) -> list[str]:
        if channel.references is None:
            raise ValueError("McgsPro 缺少完整引用扫描证据")
        return list(channel.references)

    def execute(self, binding, items, *, rename_modes=None, dry_run=True,
                raw_root=None, expected_sha256=None, backup=None, run_id=None) -> Execution:
        if type(dry_run) is not bool:
            raise ValueError("dry_run 必须为布尔值")
        from .mcgs_pro_bridge import execute_real
        binding = self._native_binding(binding)
        result = execute_real(binding, list(items), rename_modes=rename_modes, dry_run=dry_run, raw_root=raw_root,
                              expected_sha256=expected_sha256, backup=backup, run_id=run_id,
                              runner=self.runner)
        return replace(result, channels=_channels(result.channels),
                       upserts=[replace(tag, rw_dir=None) for tag in result.upserts],
                       details=[dict(detail, rw_dir=None) for detail in result.details])
