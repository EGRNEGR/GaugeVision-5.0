import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    FiniteFloat,
    JsonValue,
    RootModel,
    ValidationInfo,
    field_validator,
    model_validator,
)


class EventSource(StrEnum):
    GAUGE_CV = "gauge_cv"
    SAFETY_CV = "safety_cv"


class EventType(StrEnum):
    GAUGE_THRESHOLD_BREACH = "GAUGE_THRESHOLD_BREACH"
    GAUGE_STALE = "GAUGE_STALE"
    CAMERA_SHIFTED = "CAMERA_SHIFTED"
    REJECTED_RATE = "REJECTED_RATE"
    OCCLUDED = "OCCLUDED"
    NO_HELMET = "NO_HELMET"
    NO_VEST = "NO_VEST"
    FALL_DETECTED = "FALL_DETECTED"
    ZONE_INTRUSION = "ZONE_INTRUSION"
    DROWSINESS_ALERT = "DROWSINESS_ALERT"
    FIRE_SMOKE = "FIRE_SMOKE"
    LOW_LIGHT_DEGRADED = "LOW_LIGHT_DEGRADED"


class IncidentStatus(StrEnum):
    NEW = "new"
    ACK = "ack"
    RESOLVED = "resolved"
    FALSE_POSITIVE = "false_positive"


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


def _wire_enum(enum: type[StrEnum]) -> BeforeValidator:
    return BeforeValidator(lambda value: enum(value) if isinstance(value, str) else value)


def _check_timestamp(value: str) -> str:
    datetime.fromisoformat(value)
    return value


SourceValue = Annotated[EventSource, _wire_enum(EventSource)]
EventTypeValue = Annotated[EventType, _wire_enum(EventType)]
StatusValue = Annotated[IncidentStatus, _wire_enum(IncidentStatus)]
StatusUpdateTarget = Annotated[
    Literal[IncidentStatus.ACK, IncidentStatus.RESOLVED, IncidentStatus.FALSE_POSITIVE],
    _wire_enum(IncidentStatus),
]
SeverityValue = Annotated[Severity, _wire_enum(Severity)]
NonEmptyString = Annotated[str, Field(min_length=1)]
CameraId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]
EventId = Annotated[
    str,
    Field(pattern=r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$"),
    AfterValidator(str.lower),
]
UtcTimestamp = Annotated[
    str,
    Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?Z$"),
    AfterValidator(_check_timestamp),
]
Fraction = Annotated[FiniteFloat, Field(ge=0, le=1)]


class _ContractModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class _Payload(_ContractModel):
    model_config = ConfigDict(extra="allow")


class _ThresholdPayload(_Payload):
    instrument_id: NonEmptyString
    value: FiniteFloat
    unit: str
    setpoint: Literal["LL", "L", "H", "HH"]
    setpoint_value: FiniteFloat


class _StalePayload(_Payload):
    instrument_id: NonEmptyString
    last_valid_ts: UtcTimestamp | None


class _ReasonPayload(_Payload):
    reason: str


class _RejectedRatePayload(_Payload):
    instrument_id: NonEmptyString
    rejected_rate: Fraction
    window_s: Annotated[FiniteFloat, Field(gt=0)]


class _OccludedPayload(_ReasonPayload):
    instrument_id: NonEmptyString


class _TrackPayload(_Payload):
    track_id: str | None


class _ZonePayload(_TrackPayload):
    zone_id: NonEmptyString


class _FireSmokePayload(_Payload):
    kind: Literal["fire", "smoke", "both"] = Field(alias="class")


_GAUGE_PAYLOADS = {
    EventType.GAUGE_THRESHOLD_BREACH: _ThresholdPayload,
    EventType.GAUGE_STALE: _StalePayload,
    EventType.CAMERA_SHIFTED: _ReasonPayload,
    EventType.REJECTED_RATE: _RejectedRatePayload,
    EventType.OCCLUDED: _OccludedPayload,
}
_SAFETY_PAYLOADS = {
    EventType.NO_HELMET: _TrackPayload,
    EventType.NO_VEST: _TrackPayload,
    EventType.FALL_DETECTED: _TrackPayload,
    EventType.ZONE_INTRUSION: _ZonePayload,
    EventType.DROWSINESS_ALERT: _TrackPayload,
    EventType.FIRE_SMOKE: _FireSmokePayload,
    EventType.LOW_LIGHT_DEGRADED: _ReasonPayload,
}
_PAYLOADS_BY_SOURCE = {
    EventSource.GAUGE_CV: _GAUGE_PAYLOADS,
    EventSource.SAFETY_CV: _SAFETY_PAYLOADS,
}


class EventEnvelope(_ContractModel):
    event_id: EventId
    timestamp: UtcTimestamp
    source: SourceValue
    camera_id: CameraId
    event_type: EventTypeValue
    severity: SeverityValue
    status: StatusValue
    confidence: Fraction | None
    crop_path: NonEmptyString | None
    payload: dict[str, JsonValue]

    @field_validator("crop_path")
    @classmethod
    def _check_relative_crop(cls, value: str | None) -> str | None:
        if value is not None:
            segments = re.split(r"[/\\]", value)
            if (
                not segments[0]
                or any(":" in segment for segment in segments)
                or "\0" in value
                or any(segment in {".", ".."} for segment in segments)
            ):
                raise ValueError("crop_path must be relative and contain no dot segments")
        return value

    @field_validator("payload")
    @classmethod
    def _check_payload(cls, value: dict[str, JsonValue], info: ValidationInfo) -> dict[str, JsonValue]:
        source = info.data.get("source")
        event_type = info.data.get("event_type")
        if source is not None and event_type is not None:
            payload_model = _PAYLOADS_BY_SOURCE[source].get(event_type)
            if payload_model is None:
                raise ValueError("event_type does not belong to source")
            payload_model.model_validate(value)
        return value


class IncidentListQuery(_ContractModel):
    source: SourceValue | None = None
    camera_id: CameraId | None = None
    event_type: EventTypeValue | None = None
    severity: SeverityValue | None = None
    status: StatusValue | None = None
    limit: int = Field(default=100, ge=1, le=500)


class IncidentStatusUpdate(_ContractModel):
    status: StatusUpdateTarget
    reason: str | None = None

    @model_validator(mode="after")
    def _check_target_status(self) -> Self:
        if self.status == IncidentStatus.FALSE_POSITIVE and not (self.reason or "").strip():
            raise ValueError("false_positive requires a non-blank reason")
        return self


IncidentResponse = EventEnvelope


class IncidentListResponse(RootModel[list[EventEnvelope]]):
    model_config = ConfigDict(strict=True)


class ErrorResponse(_ContractModel):
    detail: str


class RagCitation(_ContractModel):
    source_id: str
    document_id: str
    chunk_id: str
    source: str
    section_path: list[str]
    page_start: int | None
    page_end: int | None
    text: str


class RagQueryRequest(_ContractModel):
    query: NonEmptyString
    top_k: int = Field(default=8, ge=1, le=100)


class _RagResponse(_ContractModel):
    sources: list[RagCitation]
    refused: bool


class RagQueryResponse(_RagResponse):
    answer: str
    claims: list[dict[str, JsonValue]]
    is_reliable: bool
    faithfulness_score: Fraction | None
    refusal_reason: str | None


class RagSummarizeMultiRequest(_ContractModel):
    document_ids: list[NonEmptyString] = Field(min_length=1)


class RagSummarizeMultiResponse(_RagResponse):
    summary: str


class RagGenerateReportRequest(RagSummarizeMultiRequest):
    instructions: str


class RagGenerateReportResponse(_RagResponse):
    report_markdown: str
