"""Validated public models for the knowledge ledger."""

from __future__ import annotations

import unicodedata
from datetime import UTC, date, datetime, time
from enum import StrEnum
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def utc_time(value: str | date | datetime) -> datetime:
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value)
        except ValueError:
            value = datetime.fromisoformat(value)
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError("datetime must include a timezone")
        return value.astimezone(UTC)
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=UTC)
    raise ValueError("expected an ISO date or timezone-aware datetime")


def nfc(value):
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            name = nfc(key)
            if isinstance(name, str) and any(
                isinstance(k, str) and k.strip() == name.strip() for k in result
            ):
                raise ValueError("duplicate normalised key")
            result[name] = nfc(item)
        return result
    if isinstance(value, (list, tuple)):
        return type(value)(nfc(item) for item in value)
    return value


class Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        str_strip_whitespace=True,
        revalidate_instances="always",
    )

    @model_validator(mode="before")
    @classmethod
    def unicode_nfc(cls, data):
        return nfc(data) if isinstance(data, dict) else data


NonEmpty = Annotated[str, Field(min_length=1)]
Count = Annotated[int, Field(ge=0, strict=True)]
PositiveCount = Annotated[int, Field(gt=0, strict=True)]
Measurement = Annotated[float, Field(strict=True)]


class MetricConfig(Model):
    name: NonEmpty
    unit: str | None = None
    aggregation: Literal["sum", "mean", "count", "min", "max", "none"] = "none"


class DatasetConfig(Model):
    dataset_id: NonEmpty
    source_id: NonEmpty
    grain: NonEmpty
    time_column: NonEmpty
    partition_columns: tuple[NonEmpty, ...] = Field(min_length=1)
    row_key: tuple[NonEmpty, ...] = ()
    timezone: str = "UTC"
    frequency: str | None = None
    calendar: str | None = None
    metrics: tuple[MetricConfig, ...] = ()
    schema_policy: Literal["strict", "compatible"] = "strict"
    metadata: dict[str, str] = Field(default_factory=dict)
    retain_partition_data: bool = False

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("unknown timezone") from exc
        return value

    @model_validator(mode="after")
    def unique_fields(self):
        for values in (
            self.partition_columns,
            self.row_key,
            tuple(m.name for m in self.metrics),
        ):
            if len(values) != len(set(values)):
                raise ValueError("duplicate dataset field")
        return self


class DatasetRevision(Model):
    revision_id: NonEmpty
    revision: PositiveCount
    config: DatasetConfig
    recorded_at: datetime

    @field_validator("recorded_at", mode="before")
    @classmethod
    def normalise_time(cls, value):
        return utc_time(value)


class KnowledgeScope(Model):
    dimensions: tuple[NonEmpty, ...] = ()
    conditions: dict[str, tuple[NonEmpty, ...]] = Field(default_factory=dict)

    @field_validator("dimensions")
    @classmethod
    def normalise_dimensions(cls, value):
        return tuple(sorted(set(value)))

    @field_validator("conditions")
    @classmethod
    def normalise_conditions(cls, value):
        if any(not key.strip() or not values for key, values in value.items()):
            raise ValueError("scope conditions require a name and values")
        return {
            key: tuple(sorted(set(values))) for key, values in sorted(value.items())
        }

    @field_validator("conditions", mode="before")
    @classmethod
    def reject_duplicate_normalised_keys(cls, value):
        if isinstance(value, dict):
            keys = [key.strip() for key in value if isinstance(key, str)]
            if len(set(keys)) != len(keys):
                raise ValueError("duplicate normalised condition name")
        return value


class ColumnType(Model):
    kind: Literal["column_type"] = "column_type"
    column: NonEmpty
    logical_type: NonEmpty
    physical_type: str | None = None


class Uniqueness(Model):
    kind: Literal["uniqueness"] = "uniqueness"
    columns: tuple[NonEmpty, ...] = Field(min_length=1)
    duplicate_count: Count
    eligible_count: Count

    @model_validator(mode="after")
    def counts(self):
        if self.duplicate_count > self.eligible_count or len(self.columns) != len(
            set(self.columns)
        ):
            raise ValueError("invalid uniqueness counts or columns")
        return self


class Missingness(Model):
    kind: Literal["missingness"] = "missingness"
    column: NonEmpty
    null_count: Count
    total_count: Count

    @model_validator(mode="after")
    def counts(self):
        if self.null_count > self.total_count:
            raise ValueError("null count exceeds total")
        return self


class RangeConstraint(Model):
    kind: Literal["range_constraint"] = "range_constraint"
    column: NonEmpty
    lower: Measurement | None = None
    upper: Measurement | None = None
    inclusive_lower: bool = True
    inclusive_upper: bool = True
    origin: Literal["candidate", "declared"] = "candidate"

    @model_validator(mode="after")
    def bounds(self):
        if (
            self.lower is None
            and self.upper is None
            or self.lower is not None
            and self.upper is not None
            and (
                self.lower > self.upper
                or (
                    self.lower == self.upper
                    and not (self.inclusive_lower and self.inclusive_upper)
                )
            )
        ):
            raise ValueError("invalid range bounds")
        return self


class DistributionBaseline(Model):
    kind: Literal["distribution_baseline"] = "distribution_baseline"
    metric: NonEmpty
    statistics: dict[NonEmpty, Measurement] = Field(min_length=1)
    sample_size: PositiveCount
    window: NonEmpty
    method: NonEmpty

    @field_validator("statistics", mode="before")
    @classmethod
    def reject_duplicate_normalised_statistics(cls, value):
        if isinstance(value, dict):
            keys = [key.strip() for key in value if isinstance(key, str)]
            if len(set(keys)) != len(keys):
                raise ValueError("duplicate normalised statistic name")
        return value


class SeasonalBaseline(Model):
    kind: Literal["seasonal_baseline"] = "seasonal_baseline"
    metric: NonEmpty
    statistic: NonEmpty
    value: Measurement
    sample_size: PositiveCount
    window: NonEmpty


class ExpectedFrequency(Model):
    kind: Literal["expected_frequency"] = "expected_frequency"
    frequency: NonEmpty
    source: Literal["declared", "observed"]


Assertion = Annotated[
    ColumnType
    | Uniqueness
    | Missingness
    | RangeConstraint
    | DistributionBaseline
    | SeasonalBaseline
    | ExpectedFrequency,
    Field(discriminator="kind"),
]


class Status(StrEnum):
    HYPOTHESISED = "hypothesised"
    OBSERVED = "observed"
    CONFIRMED = "confirmed"
    DISPUTED = "disputed"
    SUPERSEDED = "superseded"
    INVALIDATED = "invalidated"


class Confidence(Model):
    level: Literal["low", "moderate", "high"]
    policy_version: NonEmpty = "manual-v1"
    kind: Literal["rule_based_evidence_strength"] = "rule_based_evidence_strength"


class Observation(Model):
    subject: NonEmpty
    statistic: NonEmpty
    value: Measurement
    sample_size: Count
    method: NonEmpty
    effective_from: datetime
    effective_to: datetime | None = None

    @field_validator("effective_from", "effective_to", mode="before")
    @classmethod
    def normalise_time(cls, value):
        return None if value is None else utc_time(value)

    @model_validator(mode="after")
    def interval(self):
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("observation interval must be nonempty")
        return self


class EvidenceInput(Model):
    kind: Literal["user_statement", "authoritative_metadata", "observation", "context"]
    source: NonEmpty
    description: NonEmpty
    stance: Literal["supports", "contradicts", "qualifies"] = "supports"
    actor: NonEmpty | None = None
    detector: NonEmpty | None = None
    detector_version: NonEmpty | None = None
    run_id: NonEmpty | None = None
    snapshot_ids: tuple[NonEmpty, ...] = ()
    sample_size: Count | None = None
    observation: Observation | None = None
    details: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def provenance(self):
        if (self.kind == "observation") != (self.observation is not None):
            raise ValueError(
                "observation evidence requires a typed observation, and other evidence kinds cannot embed one"
            )
        if (
            self.observation is not None
            and self.sample_size is not None
            and self.sample_size != self.observation.sample_size
        ):
            raise ValueError("evidence sample size differs from its observation")
        if (self.detector is None) != (self.detector_version is None):
            raise ValueError("detector and detector version must be provided together")
        if len(set(self.snapshot_ids)) != len(self.snapshot_ids):
            raise ValueError("duplicate snapshot IDs")
        return self


class Evidence(EvidenceInput):
    evidence_id: NonEmpty
    dataset_id: NonEmpty
    revision_id: NonEmpty
    recorded_at: datetime

    @field_validator("recorded_at", mode="before")
    @classmethod
    def normalise_time(cls, value):
        return utc_time(value)


class KnowledgeVersion(Model):
    knowledge_id: NonEmpty
    version_id: NonEmpty
    version: PositiveCount
    previous_version_id: NonEmpty | None = None
    dataset_id: NonEmpty
    revision_id: NonEmpty
    assertion: Assertion
    scope: KnowledgeScope
    status: Status
    confidence: Confidence
    effective_from: datetime
    effective_to: datetime | None = None
    recorded_at: datetime
    evidence_ids: tuple[NonEmpty, ...] = Field(min_length=1)
    actor: NonEmpty | None = None
    reason: NonEmpty | None = None

    @field_validator("effective_from", "recorded_at", mode="before")
    @classmethod
    def normalise_time(cls, value):
        return utc_time(value)

    @field_validator("effective_to", mode="before")
    @classmethod
    def normalise_end(cls, value):
        return None if value is None else utc_time(value)

    @model_validator(mode="after")
    def valid_interval(self):
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective interval must be nonempty")
        if (self.version == 1) != (
            self.previous_version_id is None
        ) or self.previous_version_id == self.version_id:
            raise ValueError("invalid previous version reference")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("duplicate evidence IDs")
        if self.status in {
            Status.CONFIRMED,
            Status.INVALIDATED,
            Status.SUPERSEDED,
        } and (self.actor is None or self.reason is None):
            raise ValueError("manual status requires actor and reason")
        return self


class KnowledgeView(Model):
    knowledge: KnowledgeVersion
    effective_from: datetime
    effective_to: datetime | None = None

    @field_validator("effective_from", mode="before")
    @classmethod
    def normalise_time(cls, value):
        return utc_time(value)

    @field_validator("effective_to", mode="before")
    @classmethod
    def normalise_end(cls, value):
        return None if value is None else utc_time(value)

    @model_validator(mode="after")
    def valid_segment(self):
        if (
            self.effective_from < self.knowledge.effective_from
            or (
                self.effective_to is not None
                and self.effective_to <= self.effective_from
            )
            or (
                self.knowledge.effective_to is not None
                and (
                    self.effective_to is None
                    or self.effective_to > self.knowledge.effective_to
                )
            )
        ):
            raise ValueError(
                "visible interval must be nonempty and within the original knowledge interval"
            )
        return self
