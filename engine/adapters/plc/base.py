"""Source capabilities describe the protocol independently of installation state."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from engine.ir.models import BindingConfig, CanonicalTagIR


@dataclass(frozen=True)
class PlcCapabilities:
    platform: str
    project_extensions: tuple[str, ...]
    addressing_modes: tuple[str, ...]
    live_source: str
    offline_source: str
    incremental: bool
    implemented: bool = True


class IPlcSourceAdapter(ABC):
    capabilities: PlcCapabilities

    @abstractmethod
    def collect(self, binding: BindingConfig, *, raw_root: str | Path | None = None,
                force_full: bool = False) -> list[CanonicalTagIR]:
        """Return all leaves, including denied ones so loss of visibility is detectable."""
