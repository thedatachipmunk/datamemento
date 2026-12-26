"""Public API for registering datasets and recording knowledge."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter

from .models import (
    Assertion,
    Confidence,
    DatasetConfig,
    DatasetRevision,
    DistributionBaseline,
    Evidence,
    EvidenceInput,
    ExpectedFrequency,
    KnowledgeScope,
    KnowledgeVersion,
    KnowledgeView,
    SeasonalBaseline,
    Status,
    Uniqueness,
    nfc,
    utc_time,
)
from .store import Store, StoreError


def _subject(assertion: Assertion):
    if isinstance(assertion, Uniqueness):
        subject = sorted(assertion.columns)
    elif isinstance(assertion, DistributionBaseline):
        subject = {
            "metric": assertion.metric,
            "window": assertion.window,
            "method": assertion.method,
        }
    elif isinstance(assertion, SeasonalBaseline):
        subject = {
            "metric": assertion.metric,
            "window": assertion.window,
            "statistic": assertion.statistic,
        }
    elif isinstance(assertion, ExpectedFrequency):
        subject = "dataset"
    else:
        subject = assertion.column
    return subject


def _signature(fields: dict) -> str:
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def identity(revision: DatasetRevision, assertion: Assertion, scope: KnowledgeScope):
    signature = _signature(
        {
            "dataset": revision.config.dataset_id,
            "revision": revision.revision_id,
            "kind": assertion.kind,
            "subject": _subject(assertion),
            "scope": scope.model_dump(mode="json"),
        }
    )
    return "K-" + hashlib.sha256(signature.encode()).hexdigest(), signature


def subject_key(version: KnowledgeVersion) -> str:
    return _signature(
        {
            "dataset": version.dataset_id,
            "kind": version.assertion.kind,
            "subject": _subject(version.assertion),
            "scope": version.scope.model_dump(mode="json"),
        }
    )


def _visible(
    versions: list[KnowledgeVersion],
    start: datetime | None,
    end: datetime | None,
    instant: datetime | None,
    group=lambda v: v.knowledge_id,
    rank=lambda v: v.version,
) -> list[KnowledgeView]:
    by_card = defaultdict(list)
    for version in versions:
        by_card[group(version)].append(version)
    output = []
    for card in by_card.values():
        card.sort(key=rank, reverse=True)
        if instant is not None:
            match = next(
                (
                    v
                    for v in card
                    if v.effective_from <= instant
                    and (v.effective_to is None or instant < v.effective_to)
                ),
                None,
            )
            if match:
                # Return the effective segment containing the requested instant.
                segments = _visible(card, None, None, None, group, rank)
                output.extend(
                    s
                    for s in segments
                    if s.effective_from <= instant
                    and (s.effective_to is None or instant < s.effective_to)
                )
            continue
        bounds = {v.effective_from for v in card} | {
            v.effective_to for v in card if v.effective_to is not None
        }
        if start is not None:
            bounds.add(start)
        if end is not None:
            bounds.add(end)
        ordered = sorted(bounds)
        segments = []
        for i, lower in enumerate(ordered):
            upper = ordered[i + 1] if i + 1 < len(ordered) else None
            if (start is not None and lower < start) or (
                end is not None and lower >= end
            ):
                continue
            match = next(
                (
                    v
                    for v in card
                    if v.effective_from <= lower
                    and (v.effective_to is None or lower < v.effective_to)
                ),
                None,
            )
            if match is None:
                continue
            if (
                segments
                and segments[-1].knowledge.version_id == match.version_id
                and segments[-1].effective_to == lower
            ):
                previous = segments.pop()
                lower = previous.effective_from
            segments.append(
                KnowledgeView(knowledge=match, effective_from=lower, effective_to=upper)
            )
        output.extend(segments)
    return sorted(output, key=lambda v: (group(v.knowledge), v.effective_from))


class DataMemento:
    """Local persistent knowledge ledger; suitable for one writer handle."""

    def __init__(self, directory: str | Path):
        self._store = Store(directory)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self._store.close()

    def register_dataset(self, config: DatasetConfig) -> DatasetRevision:
        return self._register(config, revise=False)

    def revise_dataset(self, config: DatasetConfig) -> DatasetRevision:
        return self._register(config, revise=True)

    def _register(self, config: DatasetConfig, revise: bool) -> DatasetRevision:
        config = DatasetConfig.model_validate(config.model_dump())
        with self._store.transaction() as db:
            row = db.execute(
                "SELECT payload FROM dataset_revisions WHERE dataset_id=? ORDER BY revision DESC LIMIT 1",
                [config.dataset_id],
            ).fetchone()
            old = DatasetRevision.model_validate_json(row[0]) if row else None
            if old and old.config == config:
                return old
            if old and not revise:
                raise ValueError("dataset already registered; use revise_dataset")
            if not old and revise:
                raise ValueError("dataset is not registered")
            if old and old.config.source_id != config.source_id:
                raise ValueError("a different source requires a new dataset identity")
            revision = DatasetRevision(
                revision_id=str(uuid4()),
                revision=old.revision + 1 if old else 1,
                config=config,
                recorded_at=Store.next_time(db),
            )
            db.execute(
                "INSERT INTO dataset_revisions VALUES (?, ?, ?, ?, ?)",
                [
                    revision.revision_id,
                    config.dataset_id,
                    revision.revision,
                    revision.recorded_at,
                    revision.model_dump_json(),
                ],
            )
            return revision

    def dataset(
        self, dataset_id: str, *, known_at: str | date | datetime | None = None
    ) -> DatasetRevision:
        dataset_id = nfc(dataset_id)
        cutoff = (
            utc_time(known_at)
            if known_at is not None
            else datetime.max.replace(tzinfo=UTC)
        )
        rows = self._store.all(
            "SELECT payload FROM dataset_revisions WHERE dataset_id=? AND recorded_at<=? ORDER BY revision DESC LIMIT 1",
            [dataset_id, cutoff],
        )
        if not rows:
            raise KeyError(dataset_id)
        return DatasetRevision.model_validate_json(rows[0][0])

    def record_knowledge(
        self,
        dataset_id: str,
        *,
        assertion: Assertion,
        evidence: list[EvidenceInput | str],
        effective_from: str | date | datetime,
        effective_to: str | date | datetime | None = None,
        revision_id: str | None = None,
        scope: KnowledgeScope | None = None,
        status: Status = Status.OBSERVED,
        confidence: Confidence | None = None,
        actor: str | None = None,
        reason: str | None = None,
    ) -> KnowledgeVersion:
        dataset_id = nfc(dataset_id)
        assertion = TypeAdapter(Assertion).validate_python(assertion)
        scope = (
            KnowledgeScope.model_validate(scope.model_dump())
            if scope
            else KnowledgeScope()
        )
        status = Status(status)
        if actor is not None:
            actor = actor.strip()
        if reason is not None:
            reason = reason.strip()
        start, end = (
            utc_time(effective_from),
            utc_time(effective_to) if effective_to is not None else None,
        )
        if end is not None and end <= start:
            raise ValueError("effective interval must be nonempty")
        if not evidence:
            raise ValueError("knowledge requires evidence")
        with self._store.transaction() as db:
            if revision_id is None:
                row = db.execute(
                    "SELECT payload FROM dataset_revisions WHERE dataset_id=? ORDER BY revision DESC LIMIT 1",
                    [dataset_id],
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT payload FROM dataset_revisions WHERE dataset_id=? AND revision_id=?",
                    [dataset_id, revision_id],
                ).fetchone()
            if not row:
                raise KeyError(dataset_id)
            revision = DatasetRevision.model_validate_json(row[0])
            if isinstance(
                assertion, (DistributionBaseline, SeasonalBaseline)
            ) and assertion.metric not in {m.name for m in revision.config.metrics}:
                raise ValueError("assertion metric is not registered")
            stamp = Store.next_time(db)
            records = []
            for item in evidence:
                if isinstance(item, str):
                    stored = db.execute(
                        "SELECT payload FROM evidence WHERE evidence_id=? AND revision_id=?",
                        [item, revision.revision_id],
                    ).fetchone()
                    if stored is None:
                        raise ValueError(
                            "unknown evidence or incompatible registration revision"
                        )
                    records.append(Evidence.model_validate_json(stored[0]))
                else:
                    item = EvidenceInput.model_validate(item.model_dump())
                    stored = Evidence(
                        **item.model_dump(),
                        evidence_id=str(uuid4()),
                        dataset_id=dataset_id,
                        revision_id=revision.revision_id,
                        recorded_at=stamp,
                    )
                    db.execute(
                        "INSERT INTO evidence VALUES (?, ?, ?, ?)",
                        [
                            stored.evidence_id,
                            revision.revision_id,
                            stamp,
                            stored.model_dump_json(),
                        ],
                    )
                    records.append(stored)
            if status in {Status.OBSERVED, Status.CONFIRMED} and not any(
                e.stance in {"supports", "qualifies"} for e in records
            ):
                raise ValueError(
                    "observed or confirmed knowledge requires supporting evidence"
                )
            if status == Status.DISPUTED and not any(
                e.stance == "contradicts" for e in records
            ):
                raise ValueError("disputed knowledge requires contradictory evidence")
            if status in {Status.CONFIRMED, Status.INVALIDATED, Status.SUPERSEDED} and (
                not actor
                or not reason
                or not any(
                    e.kind in {"authoritative_metadata", "user_statement"}
                    for e in records
                )
            ):
                raise ValueError(
                    "manual status requires actor, reason and authoritative or user evidence"
                )
            if status == Status.CONFIRMED and (
                not any(
                    e.kind in {"authoritative_metadata", "user_statement"}
                    and e.stance == "supports"
                    for e in records
                )
                or any(e.stance == "contradicts" for e in records)
            ):
                raise ValueError(
                    "confirmed knowledge requires supporting authority and no unresolved contradiction"
                )
            card_id, signature = identity(revision, assertion, scope)
            existing = db.execute(
                "SELECT signature FROM knowledge_cards WHERE knowledge_id=?", [card_id]
            ).fetchone()
            if existing and existing[0] != signature:
                raise StoreError("knowledge identity hash collision")
            if not existing:
                db.execute(
                    "INSERT INTO knowledge_cards VALUES (?, ?, ?)",
                    [card_id, signature, revision.revision_id],
                )
            latest = db.execute(
                "SELECT version_id, version FROM knowledge_versions WHERE knowledge_id=? ORDER BY version DESC LIMIT 1",
                [card_id],
            ).fetchone()
            if status in {Status.INVALIDATED, Status.SUPERSEDED}:
                overlap = db.execute(
                    "SELECT 1 FROM knowledge_versions WHERE knowledge_id=? AND (effective_to IS NULL OR effective_to>?) AND (? IS NULL OR effective_from<?) LIMIT 1",
                    [card_id, start, end, end],
                ).fetchone()
                if overlap is None:
                    raise ValueError(
                        "invalidating or superseding requires an overlapping prior assertion"
                    )
            version = KnowledgeVersion(
                knowledge_id=card_id,
                version_id=str(uuid4()),
                version=latest[1] + 1 if latest else 1,
                previous_version_id=latest[0] if latest else None,
                dataset_id=dataset_id,
                revision_id=revision.revision_id,
                assertion=assertion,
                scope=scope,
                status=status,
                confidence=confidence or Confidence(level="low"),
                effective_from=start,
                effective_to=end,
                recorded_at=stamp,
                evidence_ids=tuple(dict.fromkeys(e.evidence_id for e in records)),
                actor=actor,
                reason=reason,
            )
            db.execute(
                "INSERT INTO knowledge_versions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    version.version_id,
                    card_id,
                    version.version,
                    dataset_id,
                    revision.revision_id,
                    start,
                    end,
                    stamp,
                    version.model_dump_json(),
                ],
            )
            db.executemany(
                "INSERT INTO knowledge_evidence VALUES (?, ?)",
                [(version.version_id, e) for e in version.evidence_ids],
            )
            return version

    def evidence(self, evidence_id: str) -> Evidence:
        rows = self._store.all(
            "SELECT payload FROM evidence WHERE evidence_id=?", [evidence_id]
        )
        if not rows:
            raise KeyError(evidence_id)
        return Evidence.model_validate_json(rows[0][0])

    def history(
        self, knowledge_id: str, *, known_at: str | date | datetime | None = None
    ) -> list[KnowledgeVersion]:
        cutoff = (
            utc_time(known_at)
            if known_at is not None
            else datetime.max.replace(tzinfo=UTC)
        )
        return [
            KnowledgeVersion.model_validate_json(row[0])
            for row in self._store.all(
                "SELECT payload FROM knowledge_versions WHERE knowledge_id=? AND recorded_at<=? ORDER BY version",
                [knowledge_id, cutoff],
            )
        ]

    def query(
        self,
        *,
        dataset_id: str | None = None,
        metric: str | None = None,
        revision_id: str | None = None,
        effective_at: str | date | datetime | None = None,
        effective_start: str | date | datetime | None = None,
        effective_end: str | date | datetime | None = None,
        known_at: str | date | datetime | None = None,
        all_revisions: bool = False,
        include_invalidated: bool = False,
    ) -> list[KnowledgeView]:
        dataset_id, metric = nfc(dataset_id), nfc(metric)
        instant = utc_time(effective_at) if effective_at is not None else None
        start = utc_time(effective_start) if effective_start is not None else None
        end = utc_time(effective_end) if effective_end is not None else None
        if (
            instant is not None
            and (start is not None or end is not None)
            or start is not None
            and end is not None
            and start >= end
        ):
            raise ValueError("use one effective instant or a nonempty range")
        cutoff = (
            utc_time(known_at)
            if known_at is not None
            else datetime.max.replace(tzinfo=UTC)
        )
        sql = "SELECT payload FROM knowledge_versions WHERE recorded_at<=?"
        params = [cutoff]
        for field, value in (("dataset_id", dataset_id), ("revision_id", revision_id)):
            if value is not None:
                sql += f" AND {field}=?"
                params.append(value)
        versions = [
            KnowledgeVersion.model_validate_json(row[0])
            for row in self._store.all(sql, params)
        ]
        if metric is not None:
            versions = [
                v for v in versions if getattr(v.assertion, "metric", None) == metric
            ]
        if all_revisions or revision_id is not None:
            views = _visible(versions, start, end, instant)
        else:
            numbers = dict(
                self._store.all("SELECT revision_id, revision FROM dataset_revisions")
            )
            views = _visible(
                versions,
                start,
                end,
                instant,
                group=subject_key,
                rank=lambda v: (numbers[v.revision_id], v.version),
            )
        if not include_invalidated:
            views = [v for v in views if v.knowledge.status != Status.INVALIDATED]
        return views

    def as_of(self, *, known_at: str | date | datetime) -> HistoricalView:
        return HistoricalView(self, utc_time(known_at))


class HistoricalView:
    def __init__(self, deck: DataMemento, known_at: datetime):
        self._deck = deck
        self._known_at = known_at

    def query(self, **filters):
        return self._deck.query(known_at=self._known_at, **filters)

    def history(self, knowledge_id: str):
        return self._deck.history(knowledge_id, known_at=self._known_at)

    def dataset(self, dataset_id: str):
        return self._deck.dataset(dataset_id, known_at=self._known_at)
