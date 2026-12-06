from typing import Annotated

from pydantic import BeforeValidator

from pluri_api.domain.enums import RateLimitScope
from pluri_api.domain.models import DomainModel, PositiveInt, Text


def _weight_table(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        raise ValueError("request weights must be a table of operation name to weight")
    cleaned: dict[str, int] = {}
    for name, weight in value.items():
        if not isinstance(name, str) or name == "" or len(name) > 128:
            raise ValueError("operation name is invalid")
        if isinstance(weight, bool) or not isinstance(weight, int) or weight <= 0:
            raise ValueError("weight must be a positive whole number")
        cleaned[name] = weight
    return cleaned


class RateLimitPolicy(DomainModel):
    """One venue rate-limit window. No limiter runs from this model."""

    name: Text
    window_seconds: PositiveInt
    max_weight: PositiveInt
    scope: RateLimitScope


class RateLimitConfig(DomainModel):
    """Declared limits and the default weight of each operation. Contracts only."""

    policies: list[RateLimitPolicy]
    default_request_weights: Annotated[dict[str, int], BeforeValidator(_weight_table)]
