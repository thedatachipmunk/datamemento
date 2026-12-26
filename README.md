# DataMemento

A Python library for discovering, remembering and evolving knowledge about analytical datasets.

## Development

Use Python 3.11 or later and `uv`. From a local clone:

```bash
uv sync --locked
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

The foundation supports explicit registration and evidence-backed knowledge. Automatic profiling and incremental analysis will follow in later phases.

```python
import datamemento as dm

with dm.DataMemento("./knowledge_store") as memory:
    memory.register_dataset(
        dm.DatasetConfig(
            dataset_id="daily_trips",
            source_id="public_taxi_data",
            grain="one row per day",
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
                description="Daily reporting",
            )
        ],
        effective_from="2024-01-01",
    )
    for view in memory.query(dataset_id="daily_trips"):
        print(view.knowledge.status, view.knowledge.assertion)
    print(memory.history(version.knowledge_id))
```

Queries return current knowledge: invalidated entries are omitted unless `include_invalidated=True`, and a newer registration revision's knowledge takes precedence over older revisions where both apply (`all_revisions=True` shows every revision).

See [Phase 1 design](docs/phase-1-design.md) for the storage and temporal contracts, and [security checklist](docs/security-pre-commit-checklist.md) for development checks.
