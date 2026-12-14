"""Shared connector interface implemented by all real and mock connectors."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ConnectorHealth:
    """Health and configuration status for a connector."""

    connector: str
    configured: bool
    mock: bool
    healthy: bool
    detail: str = ""


@dataclass
class WriteResult:
    """Standardized result returned by write-capable connectors."""

    success: bool
    connector: str
    action_type: str
    mock: bool = False
    manual_required: bool = False
    message: str = ""
    external_id: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


class BaseConnector(ABC):
    """Base contract for every marketing connector (live and skeleton/mock)."""

    connector_name: str = "base"
    is_mock: bool = False

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if required credentials/settings are present."""

    def health_check(self) -> ConnectorHealth:
        """Return connectivity/configuration summary without throwing."""
        configured = self.is_configured()
        return ConnectorHealth(
            connector=self.connector_name,
            configured=configured,
            mock=self.is_mock,
            healthy=configured or self.is_mock,
            detail="Configured" if configured else ("Mock fixture mode" if self.is_mock else "Credentials not set"),
        )

    @abstractmethod
    def fetch_data(self, **kwargs: Any) -> dict[str, Any]:
        """Pull normalized marketing signals from the external API or mock fixture."""

    def execute_action(self, action_type: str, payload: dict[str, Any]) -> WriteResult:
        """Execute an approved write action. Read-only connectors keep the default."""
        return WriteResult(
            success=False,
            connector=self.connector_name,
            action_type=action_type,
            mock=self.is_mock,
            manual_required=True,
            message=f"Connector '{self.connector_name}' does not support direct write for '{action_type}'.",
        )
