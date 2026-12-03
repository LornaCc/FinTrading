"""Public data provider contracts. Secrets and HTTP response bodies never enter events."""
from dataclasses import dataclass, field
from typing import Protocol


class ProviderError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True)
class Capability:
    provider: str
    available: bool
    reason: str
    markets: tuple[str, ...]
    tools: tuple[str, ...]
    limits: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "provider": self.provider, "available": self.available,
            "reason": self.reason, "markets": list(self.markets),
            "tools": list(self.tools), "limits": dict(self.limits),
        }


class FinancialProvider(Protocol):
    """Wind adapters can implement this same contract after actual authorization."""
    def capability(self) -> Capability: ...
    def resolve_entities(self, query: str, market: str | None = None) -> dict: ...
    def get_financial_metrics(self, entity_id: str, metrics: list[str],
                              period_start: str | None = None,
                              period_end: str | None = None,
                              cutoff_date: str | None = None) -> dict: ...
    def search_filings(self, entity_id: str | None = None, query: str = "",
                       limit: int = 5, cutoff_date: str | None = None) -> dict: ...


class WindProvider:
    """Registration point only: no guessed API or invented authorization."""
    def capability(self) -> Capability:
        return Capability("wind", False, "Wind 接口预留；尚未接入授权 SDK 或 API", (), (), {})


def valid_date(value: str | None, field: str) -> str | None:
    from datetime import date
    import re
    if value is None:
        return None
    try:
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except (ValueError, TypeError):
        raise ProviderError("invalid_params", f"{field} 必须为 YYYY-MM-DD 日期") from None


def valid_limit(value: int, maximum: int = 20) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ProviderError("invalid_params", f"limit 必须为 1-{maximum} 的整数")
    return value
