# grounded-engram-service

In-process, tenant-scoped ingestion and Engram lifecycle operations for RDF graphs.
Python 3.10+, RDFLib and pySHACL; no server, database, or Obsidian dependency.
Service code is Apache-2.0. The vendored v0.2.0 SHACL shapes retain their CC BY 4.0 license.

## Install and test

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e . pytest
.venv/bin/python -m pytest -v
.venv/bin/engram-service --help
```

## Ingest through the single gate

```python
from rdflib import Graph
from grounded_engram_service.input_gate import Claim, Source, ingest_claim
from grounded_engram_service.runtime import validate_shacl

memory = Graph()
tenant = "urn:tenant:editorial"
locator = "urn:document:office-hours:rev-1"
source_store = {(tenant, locator): Source(tenant, "The office opens at nine.")}
result = ingest_claim(
    memory,
    Claim("office-hours", tenant, locator, "Office opens at nine.",
          "Office opens at nine", "reviewedData"),
    tenant=tenant,
    read_source=lambda owner, source: source_store.get((str(owner), str(source))),
    timestamp="2027-01-01T09:00:00Z",
)
assert result.accepted and validate_shacl(memory)[0]
```

Pass the authenticated tenant and the trust level assigned by the operator or
reviewer, not trust supplied by a client. The source reader is called at the
point of ingestion with tenant and source IRIs; it must enforce tenant access
and return the current text for the immutable source revision. The gate matches
quotes verbatim or with Unicode NFC, case folding, and whitespace normalization.
Matching a quote verifies that it occurs in the source, not that it entails the
claim. Acceptance records a candidate engram, immutable raw event and evidence
segment; activation still requires a separate evaluation gate. Denials produce a
separate audit node and do not write memory; tenant mismatches redact text.

## Run the lifecycle

`update_strength` takes a signed delta and optionally `step_id` to update a
step's independent score. `apply_time_decay` defaults to a 30-day half-life and
archives scores strictly below 0.2; it skips undated and archived engrams.
`merge_engrams` accepts caller-selected same-tenant duplicates, archives them,
and retains original version owners and merges evidence and raw-event provenance.
Merge lineage is also recorded on the merge activity and version; the ontology
restricts an Engram's direct `prov:wasDerivedFrom` links to raw events.

Updates and merges use a caller-supplied `activity_id`; replay returns `None`.
Decay records its processing cursor and does not reapply elapsed time. Pass
ISO timestamps with a time zone. The RDF graph is the state store; callers are
responsible for serializing access, persisting it, and authorizing lifecycle
operations. The CLI validates before replacing an output Turtle file.

```sh
.venv/bin/engram-service strength urn:example:engram 0.1 --graph input.ttl \
  --out updated.ttl --timestamp 2027-01-01T09:00:00Z --activity-id review-1
.venv/bin/engram-service validate --graph updated.ttl
```

## Obsidian exchange

```sh
.venv/bin/engram-service export-vault --graph updated.ttl ./engram-vault
.venv/bin/engram-service import-vault ./engram-vault --out imported.ttl
```

Point an existing Obsidian MCP server at that directory to serve the Markdown
notes. No MCP server is started by this package. Use a dedicated trusted vault:
notes contain raw source text, and re-export overwrites matching notes without
removing stale files. Edit note bodies in Obsidian. To edit complex frontmatter
fields, use source mode and keep the adapter's `key: <JSON value>` YAML subset,
one field per line. It is not a general YAML parser or a lossless graph backup:
it preserves the note, evidence, and version projection, not every RDF triple
or runtime replay receipt. Imports are trusted edits, not new claims verified
by the input gate.

## Benchmark

```sh
.venv/bin/python scripts/benchmark.py
```

Defaults use the exp1 post-apply memory graph and evaluation records in the
sibling `eval` checkout, and the sibling `process-miner/.venv/bin/python`.
Override paths with `--memory`, `--records`, `--miner-dir` and `--miner-python`.
See [benchmarks/latest.md](benchmarks/latest.md) and [latest.json](benchmarks/latest.json)
for samples and measurement boundaries. This compares two workloads, not a
matched-work throughput or memory claim.
