from datetime import UTC, datetime, timedelta
from os import link
from random import Random

import duckdb
import pytest
from pydantic import ValidationError

import datamemento as dm


def config(dataset_id="daily", **changes):
    return dm.DatasetConfig(
        **(
            {
                "dataset_id": dataset_id,
                "source_id": "public_source",
                "grain": "one observation per day",
                "time_column": "day",
                "partition_columns": ("day",),
                "metrics": (dm.MetricConfig(name="count"),),
            }
            | changes
        )
    )


def evidence(stance="supports"):
    return dm.EvidenceInput(
        kind="user_statement",
        source="test fixture",
        description="synthetic evidence",
        stance=stance,
    )


def record(memory, value, *, start="2024-01-01", end=None, **kwargs):
    return memory.record_knowledge(
        "daily",
        assertion=dm.SeasonalBaseline(
            metric="count",
            statistic="median",
            value=value,
            sample_size=10,
            window="weekly",
        ),
        evidence=kwargs.pop("evidence", [evidence()]),
        effective_from=start,
        effective_to=end,
        **kwargs,
    )


def test_registration_and_revision(tmp_path):
    with dm.DataMemento(tmp_path) as memory:
        first = memory.register_dataset(config())
        assert memory.register_dataset(config()) == first
        with pytest.raises(ValueError):
            memory.register_dataset(config(frequency="weekly"))
        second = memory.revise_dataset(config(frequency="weekly"))
        assert second.revision == 2
        assert memory.dataset("daily", known_at=first.recorded_at) == first
        assert memory.dataset("daily") == second


def test_validation():
    with pytest.raises(ValidationError):
        config(timezone="Not/AZone")
    with pytest.raises(ValidationError):
        dm.Missingness(column="count", null_count=3, total_count=2)
    with pytest.raises(ValidationError):
        dm.RangeConstraint(column="count", lower=3, upper=1)
    with pytest.raises(ValidationError):
        dm.Observation(
            subject="count",
            statistic="mean",
            value=2,
            sample_size=1,
            method="mean",
            effective_from="2024-01-01",
            effective_to="2024-01-01",
        )


def test_version_identity_and_scope_normalisation(tmp_path):
    with dm.DataMemento(tmp_path) as memory:
        memory.register_dataset(config())
        a = record(
            memory,
            1,
            scope=dm.KnowledgeScope(
                dimensions=("zone", "day"), conditions={"weekday": ("Mon", "Fri")}
            ),
        )
        b = record(
            memory,
            2,
            scope=dm.KnowledgeScope(
                dimensions=("day", "zone"), conditions={"weekday": ("Fri", "Mon")}
            ),
        )
        assert a.knowledge_id == b.knowledge_id
        assert b.version == 2
        assert b.previous_version_id == a.version_id
        assert memory.history(a.knowledge_id) == [a, b]
        assert memory.evidence(a.evidence_ids[0]).dataset_id == "daily"
        changed_scope = record(
            memory, 2, scope=dm.KnowledgeScope(conditions={"weekday": ("Sat",)})
        )
        assert changed_scope.knowledge_id != a.knowledge_id


def test_effective_intervals_and_historical_cutoff(tmp_path):
    with dm.DataMemento(tmp_path) as memory:
        memory.register_dataset(config())
        a = record(memory, 1)
        b = record(memory, 2, start="2024-02-01", end="2024-03-01")
        views = memory.query(dataset_id="daily")
        assert [v.knowledge.version for v in views] == [1, 2, 1]
        assert views[0].effective_to == datetime(2024, 2, 1, tzinfo=UTC)
        assert views[-1].effective_to is None
        assert memory.query(effective_at="2024-02-01")[0].knowledge == b
        assert memory.query(effective_at="2024-03-01")[0].knowledge == a
        assert (
            memory.query(effective_at="2024-02-01", known_at=a.recorded_at)[0].knowledge
            == a
        )
        clipped = memory.query(effective_start="2024-02-15", effective_end="2024-03-15")
        assert [v.knowledge.version for v in clipped] == [2, 1]
        assert clipped[0].effective_from == datetime(2024, 2, 15, tzinfo=UTC)
        assert clipped[-1].effective_to == datetime(2024, 3, 15, tzinfo=UTC)
        assert memory.as_of(known_at=a.recorded_at).history(a.knowledge_id) == [a]
        assert memory.query(known_at="2020-01-01") == []


def test_evidence_atomicity_and_foreign_revision(tmp_path):
    with dm.DataMemento(tmp_path) as memory:
        memory.register_dataset(config())
        first = record(memory, 1)
        with pytest.raises(ValueError):
            record(memory, 2, evidence=[evidence(), "nonexistent"])
        assert memory.history(first.knowledge_id) == [first]
        assert memory._store.all("SELECT count(*) FROM evidence")[0][0] == 1
        reused = record(memory, 3, evidence=[first.evidence_ids[0]])
        assert reused.evidence_ids == first.evidence_ids
        memory.revise_dataset(config(frequency="weekly"))
        with pytest.raises(ValueError):
            record(memory, 3, evidence=[first.evidence_ids[0]])


def test_reopening_and_validation(tmp_path):
    with dm.DataMemento(tmp_path) as memory:
        memory.register_dataset(config())
        first = record(memory, 1)
        with pytest.raises(ValueError):
            record(memory, 2, start="2024-01-01", end="2024-01-01")
        with pytest.raises(ValueError):
            record(memory, 2, start="2024-01-01T12:00:00")
        with pytest.raises(ValueError):
            record(memory, 2, status=dm.Status.CONFIRMED)
        second = record(
            memory,
            2,
            status=dm.Status.INVALIDATED,
            actor="reviewer",
            reason="invalid source",
        )
    with dm.DataMemento(tmp_path) as reopened:
        assert reopened.history(first.knowledge_id) == [first, second]
        assert reopened.query() == []
        tombstone = reopened.query(include_invalidated=True)[0].knowledge
        assert tombstone.status == dm.Status.INVALIDATED


@pytest.mark.parametrize("unsupported_schema", [1, 99])
def test_unsupported_schema_rejected(tmp_path, unsupported_schema):
    with dm.DataMemento(tmp_path):
        pass
    with duckdb.connect(str(tmp_path / "knowledge.duckdb")) as db:
        db.execute("UPDATE store_metadata SET schema_version=?", [unsupported_schema])
    with pytest.raises(dm.StoreError):
        dm.DataMemento(tmp_path)
    with duckdb.connect(str(tmp_path / "knowledge.duckdb")) as db:
        assert db.execute("SELECT schema_version FROM store_metadata").fetchone() == (
            unsupported_schema,
        )


def test_distinct_statistical_definitions_do_not_overwrite(tmp_path):
    with dm.DataMemento(tmp_path) as memory:
        memory.register_dataset(config())
        first = record(memory, 1)
        second = memory.record_knowledge(
            "daily",
            assertion=dm.SeasonalBaseline(
                metric="count",
                statistic="mean",
                value=2,
                sample_size=10,
                window="monthly",
            ),
            evidence=[evidence()],
            effective_from="2024-01-01",
        )
        third = memory.record_knowledge(
            "daily",
            assertion=dm.SeasonalBaseline(
                metric="count",
                statistic="median",
                value=3,
                sample_size=10,
                window="monthly",
            ),
            evidence=[evidence()],
            effective_from="2024-01-01",
        )
        assert len({first.knowledge_id, second.knowledge_id, third.knowledge_id}) == 3
        distributions = [
            memory.record_knowledge(
                "daily",
                assertion=dm.DistributionBaseline(
                    metric="count",
                    statistics={"mean": 2},
                    sample_size=10,
                    window="weekly",
                    method=method,
                ),
                evidence=[evidence()],
                effective_from="2024-01-01",
            )
            for method in ("exact", "estimate")
        ]
        assert distributions[0].knowledge_id != distributions[1].knowledge_id
        assert len(memory.query(metric="count")) == 5


def test_normalisation_and_strict_measurements():
    with pytest.raises(ValidationError):
        dm.KnowledgeScope(conditions={"week": ("Mon",), "week ": ("Tue",)})
    with pytest.raises(ValidationError):
        dm.Missingness(column="x", null_count=True, total_count=2)
    with pytest.raises(ValidationError):
        dm.RangeConstraint(column="x", lower=1, upper=1, inclusive_lower=False)
    with pytest.raises(ValidationError):
        dm.DistributionBaseline(
            metric="count",
            statistics={"mean": True},
            sample_size=1,
            window="weekly",
            method="exact",
        )


def test_observations_require_consistent_provenance():
    observed = dm.Observation(
        subject="count",
        statistic="mean",
        value=2,
        sample_size=2,
        method="mean",
        effective_from="2024-01-01",
    )
    base = {"source": "fixture", "description": "synthetic observation"}
    with pytest.raises(ValidationError):
        dm.EvidenceInput(kind="observation", **base)
    with pytest.raises(ValidationError):
        dm.EvidenceInput(
            kind="observation", observation=observed, sample_size=10, **base
        )
    with pytest.raises(ValidationError):
        dm.EvidenceInput(kind="user_statement", observation=observed, **base)
    with pytest.raises(ValidationError):
        dm.EvidenceInput(
            kind="observation", observation=observed, detector="test", **base
        )
    assert (
        dm.EvidenceInput(
            kind="observation", observation=observed, sample_size=2, **base
        ).observation
        == observed
    )


def test_manual_status_requires_explicit_authority_and_target(tmp_path):
    with dm.DataMemento(tmp_path) as memory:
        memory.register_dataset(config())
        for actor, reason in (("  ", "manual review"), ("reviewer", "  ")):
            with pytest.raises(ValueError):
                record(
                    memory, 1, status=dm.Status.CONFIRMED, actor=actor, reason=reason
                )
        context = dm.EvidenceInput(
            kind="context", source="fixture", description="synthetic context"
        )
        contradiction = dm.EvidenceInput(
            kind="authoritative_metadata",
            source="fixture",
            description="synthetic contradiction",
            stance="contradicts",
        )
        with pytest.raises(ValueError):
            record(
                memory,
                1,
                status=dm.Status.CONFIRMED,
                actor="reviewer",
                reason="manual review",
                evidence=[context, contradiction],
            )
        with pytest.raises(ValueError):
            record(
                memory,
                1,
                status=dm.Status.INVALIDATED,
                actor="reviewer",
                reason="manual review",
            )
        first = record(memory, 1, start="2024-01-01", end="2024-02-01")
        with pytest.raises(ValueError):
            record(
                memory,
                1,
                start="2024-03-01",
                status=dm.Status.SUPERSEDED,
                actor="reviewer",
                reason="manual review",
            )
        confirmed = record(
            memory,
            1,
            status=dm.Status.CONFIRMED,
            actor="reviewer",
            reason="manual review",
        )
        assert confirmed.knowledge_id == first.knowledge_id


def test_historical_registration_can_be_revised_explicitly(tmp_path):
    with dm.DataMemento(tmp_path) as memory:
        older = memory.register_dataset(config())
        first = record(memory, 1)
        latest = memory.revise_dataset(config(frequency="weekly"))
        corrected = record(
            memory, 2, revision_id=older.revision_id, evidence=[first.evidence_ids[0]]
        )
        assert corrected.knowledge_id == first.knowledge_id
        assert memory.query(revision_id=older.revision_id)[0].knowledge == corrected
        assert (
            memory.query(revision_id=older.revision_id, known_at=latest.recorded_at)[
                0
            ].knowledge
            == first
        )
        foreign = memory.register_dataset(config(dataset_id="other"))
        with pytest.raises(KeyError):
            record(memory, 3, revision_id=foreign.revision_id)


def test_single_writer_handles_and_reopen(tmp_path):
    store = tmp_path / "store"
    alias = tmp_path / "alias"
    memory = dm.DataMemento(store)
    try:
        alias.symlink_to(store, target_is_directory=True)
        with pytest.raises(dm.StoreError, match="open writer"):
            dm.DataMemento(store)
        with pytest.raises(dm.StoreError, match="open writer"):
            dm.DataMemento(alias)
        memory.register_dataset(config())
    finally:
        memory.close()
    memory.close()
    with pytest.raises(dm.StoreError, match="closed"):
        memory.query()
    with dm.DataMemento(alias) as reopened:
        assert reopened.dataset("daily").config == config()


def test_hard_linked_database_rejected(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    with dm.DataMemento(first):
        pass
    second.mkdir()
    link(first / "knowledge.duckdb", second / "knowledge.duckdb")
    for path in (first, second):
        with pytest.raises(dm.StoreError, match="hard-linked"):
            dm.DataMemento(path)


def test_randomised_temporal_query_oracle(tmp_path):
    rng = Random(17)
    base = datetime(2024, 1, 1, tzinfo=UTC)
    with dm.DataMemento(tmp_path) as memory:
        memory.register_dataset(config())
        versions = []
        for i in range(15):
            start = rng.randrange(16)
            end = rng.randrange(start + 1, 22) if rng.random() < 0.7 else None
            versions.append(
                record(
                    memory,
                    i,
                    start=base + timedelta(days=start),
                    end=base + timedelta(days=end) if end is not None else None,
                )
            )
        for cutoff in versions:
            available = [v for v in versions if v.recorded_at <= cutoff.recorded_at]
            for day in range(22):
                instant = base + timedelta(days=day)
                applicable = [
                    v
                    for v in available
                    if v.effective_from <= instant
                    and (v.effective_to is None or instant < v.effective_to)
                ]
                expected = (
                    max(applicable, key=lambda v: v.version) if applicable else None
                )
                actual = memory.query(effective_at=instant, known_at=cutoff.recorded_at)
                assert [v.knowledge for v in actual] == ([expected] if expected else [])
            for _ in range(5):
                lower = rng.randrange(20)
                upper = rng.randrange(lower + 1, 22)
                views = memory.query(
                    effective_start=base + timedelta(days=lower),
                    effective_end=base + timedelta(days=upper),
                    known_at=cutoff.recorded_at,
                )
                for day in range(lower, upper):
                    instant = base + timedelta(days=day)
                    applicable = [
                        v
                        for v in available
                        if v.effective_from <= instant
                        and (v.effective_to is None or instant < v.effective_to)
                    ]
                    expected = (
                        max(applicable, key=lambda v: v.version) if applicable else None
                    )
                    actual = [
                        view.knowledge
                        for view in views
                        if view.effective_from <= instant
                        and view.effective_to is not None
                        and instant < view.effective_to
                    ]
                    assert actual == ([expected] if expected else [])


def column_type(memory, logical_type, start, column="amount", **kwargs):
    return memory.record_knowledge(
        "daily",
        assertion=dm.ColumnType(column=column, logical_type=logical_type),
        evidence=[evidence()],
        effective_from=start,
        **kwargs,
    )


def test_newer_revision_overrides_older_only_where_effective(tmp_path):
    with dm.DataMemento(tmp_path) as memory:
        first = memory.register_dataset(config())
        old = column_type(memory, "integer", "2024-01-01")
        memory.revise_dataset(config(frequency="daily"))
        new = column_type(memory, "decimal", "2024-06-01")

        def types(**filters):
            return [v.knowledge.assertion.logical_type for v in memory.query(**filters)]

        assert types(effective_at="2024-03-01") == ["integer"]
        assert types(effective_at="2024-07-01") == ["decimal"]
        assert sorted(types(effective_at="2024-07-01", all_revisions=True)) == [
            "decimal",
            "integer",
        ]
        assert types(effective_at="2024-07-01", revision_id=first.revision_id) == [
            "integer"
        ]
        assert types(effective_at="2024-07-01", known_at=old.recorded_at) == ["integer"]
        views = memory.query(effective_start="2024-01-01", effective_end="2025-01-01")
        assert [(v.knowledge, v.effective_to) for v in views] == [
            (old, new.effective_from),
            (new, datetime(2025, 1, 1, tzinfo=UTC)),
        ]


def test_invalidated_hidden_by_default_but_still_masks_older(tmp_path):
    with dm.DataMemento(tmp_path) as memory:
        memory.register_dataset(config())
        original = column_type(memory, "integer", "2024-01-01")
        tombstone = column_type(
            memory,
            "integer",
            "2024-03-01",
            status=dm.Status.INVALIDATED,
            actor="reviewer",
            reason="wrong source",
        )
        assert [v.knowledge for v in memory.query(effective_at="2024-02-01")] == [
            original
        ]
        assert memory.query(effective_at="2024-04-01") == []
        assert [
            v.knowledge
            for v in memory.query(effective_at="2024-04-01", include_invalidated=True)
        ] == [tombstone]
        views = memory.query(effective_start="2024-01-01", effective_end="2024-12-01")
        assert [(v.knowledge, v.effective_to) for v in views] == [
            (original, tombstone.effective_from)
        ]


def test_unicode_forms_share_identity(tmp_path):
    composed, decomposed = "caf\u00e9", "cafe\u0301"
    with dm.DataMemento(tmp_path) as memory:
        memory.register_dataset(config())
        first = column_type(memory, "text", "2024-01-01", column=composed)
        second = column_type(memory, "varchar", "2024-02-01", column=decomposed)
        assert first.knowledge_id == second.knowledge_id
        assert second.assertion.column == composed
    scope = dm.KnowledgeScope(dimensions=(decomposed,), conditions={"r": (decomposed,)})
    assert scope.dimensions == (composed,) and scope.conditions["r"] == (composed,)
    with pytest.raises(ValidationError):
        dm.KnowledgeScope(conditions={composed: ("a",), decomposed: ("b",)})


def test_store_files_are_private(tmp_path):
    root = tmp_path / "store"
    with dm.DataMemento(root):
        pass
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / "knowledge.duckdb").stat().st_mode & 0o777 == 0o600


def test_unsafe_store_files_rejected(tmp_path):
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "knowledge.duckdb").symlink_to(tmp_path / "elsewhere.duckdb")
    with pytest.raises(dm.StoreError):
        dm.DataMemento(linked)
    assert not (tmp_path / "elsewhere.duckdb").exists()

    foreign = tmp_path / "foreign"
    foreign.mkdir()
    duckdb.connect(str(foreign / "knowledge.duckdb")).close()
    with pytest.raises(dm.StoreError):
        dm.DataMemento(foreign)

    wal = tmp_path / "wal"
    wal.mkdir()
    (wal / "knowledge.duckdb.wal").write_bytes(b"")
    link(wal / "knowledge.duckdb.wal", tmp_path / "wal-copy")
    with pytest.raises(dm.StoreError):
        dm.DataMemento(wal)


def test_lock_held_by_another_process_raises_store_error(tmp_path):
    import subprocess
    import sys

    with dm.DataMemento(tmp_path):
        code = (
            "import sys, datamemento as dm\n"
            "try:\n"
            f"    dm.DataMemento({str(tmp_path)!r})\n"
            "except dm.StoreError:\n"
            "    sys.exit(3)\n"
        )
        result = subprocess.run([sys.executable, "-c", code], check=False)
    assert result.returncode == 3
