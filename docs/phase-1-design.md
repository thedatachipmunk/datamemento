# Phase 1 — Foundation and persistent knowledge

## Objective and boundary

Deliver an installable Python 3.11+ library with an auditable, persistent dataset registry and typed knowledge ledger. Users can register a dataset, record an assertion with evidence, revise it, and retrieve its state at past system and effective times. This establishes the contracts used by later discovery and ingestion engines. No automatic profiling, partition ingestion, statistical baselines, anomaly detection or automated reconciliation is implemented in this phase.

## Implementation sequence

1. Initialise the `src/datamemento` package with a narrow dependency set (DuckDB and Pydantic), Ruff and pytest. Preserve the existing security hooks and CI. Commit a reproducible `uv.lock` when tooling is available.
2. Define Pydantic models for dataset contracts, typed assertions, evidence and knowledge versions. Reject incomplete or invalid contracts and validate timestamps, intervals and evidence relationships.
3. Implement a local DuckDB store, schema version checks, transactions, and explicit versioned tables for dataset registrations, cards, versions and evidence. The store enforces one writer handle per resolved database path within a process, serialises operations within that handle, rejects symlinked or hard-linked database and WAL files, refuses existing database files that are not DataMemento stores, and relies on DuckDB's file locking across processes, reporting a held lock as `StoreError`. New store directories are created with owner-only permissions and the database file is restricted to its owner. Close the handle before reopening the same database. A newer unsupported schema fails clearly. Future schema revisions will use ordered transactional migrations.
4. Implement registration, explicit registration revision, assertion identity, and recording of evidence-backed versions. Persist a canonical signature and its SHA-256 identity. Transactions roll back all writes if validation or persistence fails.
5. Implement independent effective-time and system-time retrieval, history, and a read-only historical view. Document the temporal contracts and provide an end-to-end example.
6. Verify the package with model, storage, atomicity, identity, reopening, migration compatibility and temporal tests alongside the existing pre-commit regression suite.

## Data contracts

| Model | Responsibility |
|---|---|
| DatasetConfig | Stable dataset/source identity, grain, time and partition keys, row key, timezone, frequency, metrics, metadata and retention opt-in |
| DatasetRevision | Immutable registration revision with system timestamp and revision number |
| Assertion | Typed discriminated union covering column type, uniqueness, missingness, range, distribution, weekday baseline and expected frequency |
| KnowledgeScope | Explicit dimensions and categorical conditions, canonicalised independently of input ordering |
| EvidenceInput | User statement, authoritative metadata, observation or context, including provenance, stance and optional method metadata |
| Observation | Typed measured statistic, subject, sample size, method and effective interval, required for observation evidence in Phase 1 |
| Evidence | Immutable stored evidence with ID, dataset and revision references, and recorded system time |
| KnowledgeVersion | Stable card ID, immutable version ID, assertion, scope, effective interval, system time, status, confidence and evidence IDs |
| KnowledgeView | A visible version paired with its effective interval after historical selection and optional range clipping |

Assertions identify their own subject (column, key columns, metric or dataset frequency). All model text, including dictionary keys, is normalised to Unicode NFC, so visually identical names share one identity; keys that collide after normalisation are rejected. Canonical identity uses the dataset identity, registration revision, assertion type, subject, dimensions and conditions. For baseline assertions, the stable window policy and statistic (seasonal) or method (distribution) also distinguish definitions, so distinct measurements can coexist. Treat the window as a stable policy label, such as `weekly`, and use effective intervals for changing time bounds. Measured values, status, confidence and temporal bounds do not influence identity. For Phase 1, all registration revisions conservatively create separate identity namespaces; later phases may recognise compatible revisions explicitly. Exact signatures are kept alongside their hashes.

## Persistence and time semantics

Use versioned logical tables `store_metadata`, `dataset_revisions`, `knowledge_cards`, `knowledge_versions`, `evidence` and `knowledge_evidence`. Store model payloads as validated JSON plus indexed logical IDs and time fields. DuckDB constraints and application validation enforce stable references. Evidence is written atomically with its first knowledge version. Later versions may reuse same-dataset, same-revision evidence by ID. Each committed write receives a monotonically ordered UTC system timestamp, and every version remains immutable.

The hardened foundation uses schema version 2 because the unreleased prototype's version 1 identity rules could conflate distinct baseline definitions. Opening a prototype version 1 store raises an error and preserves its contents. No automatic migration is supplied for this pre-release development schema; a migration would need to reconstruct card identities and evidence lineage explicitly.

All effective intervals are half-open `[from, to)`. Accept date-only effective inputs as midnight UTC or timezone-aware datetimes; reject naive datetimes. Known-at cutoffs require an explicit offset or UTC date. A newer version of the same identity overrides older versions only over the newer version's effective interval. Querying a historical cutoff excludes revisions that had not yet been recorded. Range retrieval segments an older version where a later overlapping assertion takes precedence; disjoint older segments remain visible. Invalidated versions act as tombstones so older assertions do not reappear. Queries omit them by default; pass `include_invalidated=True` to see them. History always includes them. Historical views are read-only and use a fixed cutoff.

## Public API

```python
import datamemento as dm

with dm.DataMemento("./knowledge_store") as memory:
    registration = memory.register_dataset(
        dm.DatasetConfig(
            dataset_id="daily_trips",
            source_id="public_taxi_data",
            grain="one row per service day",
            time_column="service_date",
            partition_columns=("service_date",),
        )
    )
    version = memory.record_knowledge(
        "daily_trips",
        assertion=dm.ExpectedFrequency(frequency="daily", source="declared"),
        evidence=[
            dm.EvidenceInput(
                kind="authoritative_metadata",
                source="data dictionary",
                description="Daily reporting contract",
            )
        ],
        effective_from="2024-01-01",
    )
    current = memory.query(dataset_id="daily_trips")
    historical = memory.as_of(known_at=version.recorded_at).query(
        dataset_id="daily_trips"
    )
    versions = memory.history(version.knowledge_id)
```

User-recorded observed assertions require supportive or qualifying evidence. Confirmed assertions require a nonblank actor and reason, supporting authoritative or user evidence, and no contradictory evidence in the proposed version. Invalidations and supersessions require a nonblank actor and reason, authoritative or user evidence, and an overlapping prior assertion. Disputes require contradictory evidence. Observation evidence must include a typed observation; duplicated sample sizes must agree, and detector names and versions must be provided together. Automated status transitions, evidence aggregation, detector policies and backfill replay are deferred to later phases. The record operation is explicit manual authoring and is not a claim of automatic discovery.

Registration revisions have independent card identities. By default, a query treats knowledge about the same subject and scope across revisions as one line of history: a later revision's assertion takes precedence over an earlier revision's only within its own effective interval, and earlier knowledge stays visible elsewhere. Pass `all_revisions=True` to return every revision's knowledge separately, or `revision_id` to limit the result to a particular registration contract. Explicitly passing `revision_id` to `record_knowledge` lets a user author a correction against an earlier registration, and its evidence must belong to that revision. Registration changes do not infer an assertion's termination or invalidate past knowledge automatically.

## Acceptance criteria

- Clean editable installation and import of `datamemento`.
- Identical registration is a no-op; conflicting registration requires explicit revision.
- Typed assertion and invalid effective-interval validation.
- Canonical identity remains stable with changed measurements and reordered scope.
- Evidence and version writes are atomic with validated dataset references.
- Multiple versions survive closure and reopening, and history is immutable.
- Historical known-at cutoffs, effective boundaries and retroactive overlapping corrections return expected versions.
- Unknown future store schemas are rejected without overwriting data.
- Tests, Ruff and the existing pre-commit checks pass; the package has a minimal documented example.
