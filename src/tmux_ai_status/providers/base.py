"""Abstract Provider adapter interface and provider registry."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

from tmux_ai_status.models import StatusEvent


@dataclass(frozen=True)
class ProviderCapabilities:
    waiting: bool = False
    permission_request: bool = False
    background: bool = False
    interrupt: bool = False
    error: bool = False
    session_end: bool = False


class ProviderAdapter(ABC):
    """Maps a specific AI CLI tool's lifecycle hook payloads into normalized StatusEvents.

    Providers must NEVER write directly to tmux or terminal TTYs.
    """

    name: str
    app: str
    capabilities = ProviderCapabilities()

    @abstractmethod
    def parse_hook(self, payload: Mapping[str, Any]) -> Optional[StatusEvent]:
        """Convert a hook payload dict into a StatusEvent, or None to ignore."""

    def hook_response(self, payload: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """Return the JSON response object expected on stdout by the AI CLI."""
        return {}

    def should_skip_delivery(self) -> Optional[str]:
        """Optional guard returning a skip reason (e.g., active legacy hook)."""
        return None

    def resolve_pane_id(
        self,
        tmux: Any,
        default_pane_id: str,
        payload: Mapping[str, Any],
    ) -> Optional[str]:
        """Resolve the target tmux pane_id for this hook invocation.

        Defaults to ``default_pane_id`` (from ``$TMUX_PANE``). Providers whose
        hooks execute inside a shared background daemon can override this to
        map ``session_id`` to the actual live tmux pane.
        """
        return default_pane_id


_REGISTRY: Dict[str, ProviderAdapter] = {}


def register_provider(adapter: ProviderAdapter, *aliases: str) -> None:
    _REGISTRY[adapter.name.lower()] = adapter
    for alias in aliases:
        _REGISTRY[alias.lower()] = adapter


def get_provider(name: str) -> ProviderAdapter:
    key = name.strip().lower()
    if key not in _REGISTRY:
        raise KeyError(f"unknown provider: {name!r}")
    return _REGISTRY[key]


def list_providers() -> Dict[str, ProviderAdapter]:
    return dict(_REGISTRY)
