# ADR 0007: Index policies in PostgreSQL with a local embedding model

**Status:** Accepted ([#15](https://github.com/jerbss/finops-copilot/issues/15))

## Problem

Policy sections must be searchable by meaning, while their versions and effective dates stay queryable as ordinary data. The index will be rebuilt often; the ledger next to it must not change when that happens.

## Decision

**Same database, separate table.** `policy_chunks` lives beside the ledger and uses [pgvector](https://github.com/pgvector/pgvector). Filtering by date and ranking by similarity can happen in one query. No ledger table references it.

**Local model.** `BAAI/bge-small-en-v1.5` (384 values, MIT license) runs on the CPU through FastEmbed. It downloads about 65 MB on first use, then works offline, with no API key or cost per call. `--model` accepts another 384-value model. A different size needs a migration.

**Index every version.** Old rules stay indexed because a question can concern a past date. The date filter belongs to retrieval ([#16](https://github.com/jerbss/finops-copilot/issues/16)).

**Repeatable ingestion.** A chunk is identified by section, version, position and model. A content hash skips unchanged text. Embedding runs before the write transaction, so a model failure leaves the previous index in place.

**Extensions in their own schema.** PostgreSQL extensions are database-wide. If a test created `vector` inside its temporary schema, dropping that schema would also drop the column type used everywhere else. The migration installs it in `extensions`, and every connection adds that schema to its search path.

There is no approximate index such as HNSW. Comparing a question with 15 chunks is already exact and fast. Revisit this when the corpus reaches thousands of chunks.

## Moving a v0.1.0 database

v0.1.0 used `postgres:17-alpine`. pgvector publishes Debian images. The two order text differently, and PostgreSQL text indexes depend on that order, including the unique keys that stop duplicate payments. Reusing the old volume would start without an error and could return wrong results.

`compose.yaml` therefore points to a new volume, `pgdata_vector`, and pins the Debian release. The old `pgdata` volume is left alone. To keep existing data, dump it **before** updating the code:

```sh
docker compose exec -T db pg_dump -U finops -d finops -Fc > finops.dump
docker compose stop db
# update the code, then:
docker compose up -d --wait db
docker compose exec -T db pg_restore -U finops -d finops --exit-on-error --no-owner < finops.dump
uv run --locked alembic upgrade head
```

In PowerShell, run the two commands that redirect a file through `cmd /c "..."`: PowerShell has no `<` redirection, and Windows PowerShell 5.1 alters binary output sent through `>`.

This was rehearsed on the development database: a hash of every row in the six ledger and inbox tables matched before the move, after the restore and after migration `0006`.

## Consequences

The database image is larger (647 MB). FastEmbed adds ONNX Runtime and NumPy to the installation. CI checks ingestion with a deterministic stand-in, so it neither downloads a model nor measures search quality.
