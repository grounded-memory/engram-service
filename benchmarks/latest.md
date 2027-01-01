# Engram runtime benchmark

Input: `../eval/runs/exp1/loop/apply/memory-after.ttl` (3830 triples, 24 engrams).
Environment: Darwin 27.2.0 arm64; unified Python 3.10.22; process-miner Python 3.10.22.

| Pipeline | Median wall latency (ms) | Max wall latency (ms) | Median traced peak (KB) | Max traced peak (KB) |
| --- | ---: | ---: | ---: | ---: |
| Unified in-process | 1331.412 | 1828.712 | 7647.915 | 7713.728 |
| Process-miner subprocess | 2306.062 | 2712.563 | 43266.184 | 43397.467 |

5 untraced wall-time samples and 3 separately traced samples per path after one unmeasured warm-up each. KB = 1,024 bytes. All runs passed SHACL.

Unified performed a strength update, 22 decay updates, and one merge; the subprocess reported `{"already applied": 13, "held: no change": 7}`.

- Both paths parse the same Turtle input and write Turtle output. Unified runs in a warmed interpreter; subprocess wall time includes launching Python, imports, reading evaluation records, validation and writing the JSON report.
- Unified selects a same-tenant pair by content token overlap for the merge benchmark; it is not asserting a production deduplication decision.
- This is a comparison of different workflows, not an equivalent-work speedup. The exp1 default is already gated: apply-gates replays evaluation decisions and runs its additional verifier; it does not run decay or merge.
- tracemalloc measures Python allocations, not RSS. The unified window starts just before the operation in a warm process; the subprocess window starts in the real child via sitecustomize (before application imports), and excludes the driver process.
