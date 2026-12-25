"""Abstract Provider adapter interface and provider registry."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, Mapping, Optional

from tmux_ai_status.models import StatusEvent


class ProviderAdapter(ABC):
    """Maps a specific AI CLI tool's lifecycle hook payloads into normalized StatusEvents.

    Providers must NEVER write directly to tmux or terminal TTYs.
    """

    name: str
    app: str

    @abstractmethod
    def parse_hook(self, payload: Mapping[str, Any]) -> Optional[StatusEvent]:
        """Convert a hook payload dict into a StatusEvent, or None to ignore."""

    def hook_response(self, payload: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """Return the JSON response object expected on stdout by the AI CLI."""
        return {}

    def should_skip_delivery(self) -> Optional[str]:
        """Optional guard returning a skip reason (e.g., active legacy hook)."""
        return None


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
