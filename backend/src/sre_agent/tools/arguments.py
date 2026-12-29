"""What a caller may ask for. Validated in code, whoever the caller is (SPEC §10)."""

from __future__ import annotations

from typing import Annotated, ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

HOUR = 3600
MAX_BUCKETS = 240
MAX_SERVICES = 50

Signal = Literal["error_rate", "latency", "cpu", "memory", "disk_io", "sockets", "request_rate"]
ALL_SIGNALS: tuple[Signal, ...] = (
    "error_rate",
    "latency",
    "cpu",
    "memory",
    "disk_io",
    "sockets",
    "request_rate",
)
ServiceName = Annotated[str, Field(min_length=1, max_length=100)]


class ToolArguments(BaseModel):
    """There is no environment argument: each server is bound to one environment before any call."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    max_window_s: ClassVar[int] = 3 * HOUR

    services: tuple[ServiceName, ...] = Field(
        min_length=1, max_length=MAX_SERVICES, description="Services from the environment's inventory."
    )
    start: int = Field(ge=0, description="Window start, epoch seconds.")
    end: int = Field(ge=0, description="Window end, epoch seconds, exclusive.")
    step_seconds: int = Field(default=60, ge=10, le=600, description="Bucket size.")

    @model_validator(mode="after")
    def _window_is_bounded(self) -> Self:
        length = self.end - self.start
        if length <= 0:
            raise ValueError("end must be after start")
        if length > self.max_window_s:
            raise ValueError(f"the window may not exceed {self.max_window_s // HOUR} hours")
        if length % self.step_seconds:
            raise ValueError("the window must be a whole number of steps")
        return self


class BucketedArguments(ToolArguments):
    @model_validator(mode="after")
    def _buckets_are_bounded(self) -> Self:
        if (self.end - self.start) // self.step_seconds > MAX_BUCKETS:
            raise ValueError(f"the window may not have more than {MAX_BUCKETS} buckets")
        return self


class MetricWindowArguments(BucketedArguments):
    signals: tuple[Signal, ...] = Field(default=ALL_SIGNALS, min_length=1, max_length=len(ALL_SIGNALS))


class TraceSampleArguments(BucketedArguments):
    pass


class SearchLogsArguments(BucketedArguments):
    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        pattern=r"^[^\x00-\x1f\x7f]*$",
        description="Words that must all appear in a line. Literal text, never a pattern.",
    )


class ListChangesArguments(ToolArguments):
    max_window_s: ClassVar[int] = 7 * 24 * HOUR
