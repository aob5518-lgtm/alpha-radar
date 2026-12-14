import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_MESSAGE_BYTES = 64 * 1024
DECIMAL_PATTERN = r"^(0|[1-9][0-9]*)(\.[0-9]+)?$"
TIME_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$"
DecimalText = Annotated[str, Field(pattern=DECIMAL_PATTERN, min_length=1, max_length=128)]
TimestampText = Annotated[str, Field(pattern=TIME_PATTERN)]


def timestamp(value: datetime, *, microseconds: bool = False) -> str:
    if value.tzinfo is None:
        raise ValueError("Broadcast timestamps require a timezone")
    return (
        value.astimezone(UTC)
        .isoformat(timespec="microseconds" if microseconds else "milliseconds")
        .replace("+00:00", "Z")
    )


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class SignalData(WireModel):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    symbol: str = Field(pattern=r"^[A-Z0-9]{2,32}$")
    timeframe: Literal["10m", "30m", "1h", "1d"]
    direction: Literal["up", "down"]
    reference_price: DecimalText = Field(alias="referencePrice")
    score: DecimalText
    # Up to six increases at the maximum configured per-step factor of 10.
    doubling_multiplier: int | float = Field(default=1, alias="doublingMultiplier", ge=1, le=10**6)
    occurred_at: TimestampText = Field(alias="occurredAt")
    expires_at: TimestampText = Field(alias="expiresAt")

    @field_validator("reference_price")
    @classmethod
    def positive_price(cls, value: str) -> str:
        if Decimal(value) <= 0:
            raise ValueError("Reference price must be positive")
        return value

    @field_validator("score")
    @classmethod
    def bounded_score(cls, value: str) -> str:
        if not Decimal(0) <= Decimal(value) <= Decimal(100):
            raise ValueError("Score must be in [0, 100]")
        return value

    @model_validator(mode="after")
    def chronological(self) -> "SignalData":
        if self.expiry <= self.occurrence:
            raise ValueError("Signal expiry must follow occurrence")
        return self

    @property
    def occurrence(self) -> datetime:
        return datetime.fromisoformat(self.occurred_at)

    @property
    def expiry(self) -> datetime:
        return datetime.fromisoformat(self.expires_at)


class SignalMessage(WireModel):
    version: Literal[1]
    type: Literal["signal"]
    provider_id: str = Field(alias="providerId", pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    data: SignalData

    @field_validator("version", mode="before")
    @classmethod
    def integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Version must be a JSON integer")
        return value


class BroadcastEvent(WireModel):
    """Internal Redis envelope; only message is sent over the WebSocket."""

    qualified_at: TimestampText
    produced_at: str
    message: SignalMessage

    @model_validator(mode="after")
    def original_generation(self) -> "BroadcastEvent":
        datetime.fromisoformat(self.qualified_at)
        produced = datetime.fromisoformat(self.produced_at)
        if (
            not self.produced_at.endswith("Z")
            or timestamp(produced) != self.message.data.occurred_at
        ):
            raise ValueError("Original generation time must match the wire timestamp")
        return self

    @property
    def production(self) -> datetime:
        return datetime.fromisoformat(self.produced_at)


def unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def parse_event(payload: str | bytes) -> BroadcastEvent:
    size = len(payload.encode("utf-8")) if isinstance(payload, str) else len(payload)
    if size > MAX_MESSAGE_BYTES:
        raise ValueError("Broadcast exceeds the message size limit")
    value = cast(object, json.loads(payload, object_pairs_hook=unique_keys))
    return BroadcastEvent.model_validate(value)
