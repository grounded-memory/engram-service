#!/usr/bin/env python3
"""Compare a warm in-process runtime to the real apply-gates subprocess."""

import argparse
import gc
import hashlib
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from datetime import timedelta
from importlib.metadata import version
from itertools import combinations
from pathlib import Path

from rdflib import Graph
from rdflib.namespace import RDF

from grounded_engram_service._rdf import ENG
from grounded_engram_service.runtime import (
    _last_activity, apply_time_decay, merge_engrams, update_strength, validate_shacl,
)

ROOT = Path(__file__).resolve().parents[1]
MINER = ROOT.parent / "process-miner"
EXP1 = ROOT.parent / "eval" / "runs" / "exp1"
PROBE = '''import atexit, os, tracemalloc
tracemalloc.start()
@atexit.register
def save_peak():
    peak = tracemalloc.get_traced_memory()[1]
    with open(os.environ["ENGRAM_BENCH_PEAK"], "w", encoding="utf-8") as stream:
        stream.write(str(peak))
'''


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, capture_output=True, **kwargs).stdout.strip()


def sample_plan(graph):
    subjects = sorted(set(graph.subjects(RDF.type, ENG.Engram)), key=str)
    eligible = [engram for engram in subjects if graph.value(engram, ENG.status) != ENG.archived]
    tokens = {engram: set(re.findall(r"\w+", str(graph.value(engram, ENG.content)).casefold())) for engram in eligible}
    tenants = {engram: set(graph.objects(engram, ENG.tenant)) for engram in eligible}
    pairs = [(a, b) for a, b in combinations(eligible, 2) if tenants[a] == tenants[b] and len(tenants[a]) == 1]
    if not pairs:
        raise ValueError("Sample needs two non-archived engrams in the same tenant")
    primary, duplicate = max(pairs, key=lambda p: len(tokens[p[0]] & tokens[p[1]]) /
                             max(1, len(tokens[p[0]] | tokens[p[1]])))
    latest = max(stamp for engram in subjects if (stamp := _last_activity(graph, engram)) is not None)
    return primary, duplicate, (latest + timedelta(seconds=1)).isoformat(), (latest + timedelta(days=30)).isoformat()


def describe(data):
    def stats(values):
        return {"median": round(statistics.median(values), 3), "max": round(max(values), 3),
                "samples": [round(value, 3) for value in values]}
    return {"latency_ms": stats(data["latency"]), "peak_python_memory_kb": stats(data["memory"])}


def markdown(result):
    data = result["results"]
    lines = ["# Engram runtime benchmark", "", f"Input: `{result['input']['memory']}` "
             f"({result['input']['triples']} triples, {result['input']['engrams']} engrams).",
             f"Environment: {result['platform']}; unified Python {result['python']['unified']}; "
             f"process-miner Python {result['python']['subprocess']}.", "",
             "| Pipeline | Median wall latency (ms) | Max wall latency (ms) | Median traced peak (KB) | Max traced peak (KB) |",
             "| --- | ---: | ---: | ---: | ---: |"]
    for name, label in (("unified", "Unified in-process"), ("subprocess", "Process-miner subprocess")):
        latency, memory = data[name]["latency_ms"], data[name]["peak_python_memory_kb"]
        lines.append(f"| {label} | {latency['median']:.3f} | {latency['max']:.3f} | {memory['median']:.3f} | {memory['max']:.3f} |")
    baseline = result["observed"]["subprocess"]
    updated = result["observed"]["unified"]
    lines += ["", f"{result['latency_runs']} untraced wall-time samples and {result['memory_runs']} separately traced samples "
              "per path after one unmeasured warm-up each. KB = 1,024 bytes. All runs passed SHACL.", "",
              f"Unified performed a strength update, {updated['decay_updates']} decay updates, and one merge; "
              f"the subprocess reported `{json.dumps(baseline['outcomes'], sort_keys=True)}`.", ""]
    return "\n".join(lines + [f"- {item}" for item in result["method"]]) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--memory", type=Path, default=EXP1 / "loop/apply/memory-after.ttl")
    parser.add_argument("--records", type=Path, default=EXP1 / "evaluation-records.ttl")
    parser.add_argument("--miner-dir", type=Path, default=MINER)
    parser.add_argument("--miner-python", type=Path)
    parser.add_argument("--out-dir", type=Path, default=ROOT / "benchmarks")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--memory-runs", type=int, default=3)
    args = parser.parse_args(argv)
    if min(args.runs, args.memory_runs) < 1:
        parser.error("run counts must be positive")

    miner_python = (args.miner_python or args.miner_dir / ".venv/bin/python").absolute()
    memory, records = args.memory.resolve(strict=True), args.records.resolve(strict=True)
    miner = args.miner_dir.resolve(strict=True)
    sample = Graph().parse(memory, format="turtle")
    primary, duplicate, timestamp, decay_time = sample_plan(sample)
    observed, measurements = {}, {name: {"latency": [], "memory": []} for name in ("unified", "subprocess")}
    with tempfile.TemporaryDirectory(prefix="engram-benchmark-") as work:
        temp = Path(work)
        (temp / "sitecustomize.py").write_text(PROBE, encoding="utf-8")
        output, report, peak_file = (temp / name for name in ("output.ttl", "report.json", "peak.txt"))

        def unified():
            graph = Graph().parse(memory, format="turtle")
            updated = update_strength(graph, primary, "0.1", timestamp=timestamp, activity_id="benchmark-strength")
            decayed = apply_time_decay(graph, decay_time)
            merged = merge_engrams(graph, primary, [duplicate], timestamp=decay_time, activity_id="benchmark-merge")
            conforms, _, text = validate_shacl(graph)
            if not conforms or not (updated and decayed and merged):
                raise RuntimeError(f"Unified benchmark did not complete all operations: {text}")
            graph.serialize(output, format="turtle")
            return {"shacl_conforms": conforms, "decay_updates": len(decayed), "output_triples": len(graph)}

        def baseline(trace):
            env = os.environ.copy()
            if trace:
                env["PYTHONPATH"] = str(temp) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
                env["ENGRAM_BENCH_PEAK"] = str(peak_file)
            run(str(miner_python), "-m", "grounded_process_miner", "apply-gates", "--memory", str(memory),
                "--records", str(records), "--out", str(output), "--report", str(report), "--apply", cwd=miner, env=env)

        def measure(name, mode=None):
            for path in (output, report, peak_file):
                path.unlink(missing_ok=True)
            gc.collect()
            trace = mode == "memory"
            own_trace = trace and name == "unified"
            if own_trace:
                tracemalloc.start()
            start = time.perf_counter_ns()
            try:
                detail = unified() if name == "unified" else baseline(trace)
                elapsed = (time.perf_counter_ns() - start) / 1_000_000
                if own_trace:
                    peak = tracemalloc.get_traced_memory()[1]
            finally:
                if own_trace:
                    tracemalloc.stop()
            if name == "subprocess":
                data = json.loads(report.read_text(encoding="utf-8"))
                if not data["conforms"] or not data["shacl_conforms"] or data["dry_run"]:
                    raise RuntimeError("Process-miner report did not confirm a valid apply run")
                detail = {k: data[k] for k in ("shacl_conforms", "outcomes", "before", "after")}
                if trace:
                    peak = int(peak_file.read_text(encoding="utf-8"))
            if not output.is_file() or not output.stat().st_size:
                raise RuntimeError(f"{name} produced no Turtle output")
            if name in observed and observed[name] != detail:
                raise RuntimeError(f"{name} produced inconsistent operation outcomes")
            observed[name] = detail
            if mode:
                measurements[name][mode].append(peak / 1024 if trace else elapsed)

        for name in measurements:
            measure(name)
        for mode, count in (("latency", args.runs), ("memory", args.memory_runs)):
            for i in range(count):
                for name in (list(measurements) if i % 2 == 0 else list(reversed(measurements))):
                    measure(name, mode)

    def input_file(path):
        return os.path.relpath(path, ROOT)

    miner_versions = json.loads(run(str(miner_python), "-c", "import json, platform; from importlib.metadata import version; "
                                    "print(json.dumps([platform.python_version(), version('rdflib'), version('pyshacl')]))", cwd=miner))
    result = {
        "platform": f"{platform.system()} {platform.release()} {platform.machine()}",
        "python": {"unified": platform.python_version(), "subprocess": miner_versions[0]},
        "dependencies": {"unified": {pkg: version(pkg) for pkg in ("rdflib", "pyshacl")},
                         "subprocess": dict(zip(("rdflib", "pyshacl"), miner_versions[1:]))},
        "process_miner_revision": run("git", "rev-parse", "HEAD", cwd=miner),
        "process_miner_dirty": bool(run("git", "status", "--porcelain", cwd=miner)),
        "input": {"memory": input_file(memory), "records": input_file(records), "triples": len(sample),
                  "engrams": len(set(sample.subjects(RDF.type, ENG.Engram))),
                  "memory_sha256": hashlib.sha256(memory.read_bytes()).hexdigest(),
                  "records_sha256": hashlib.sha256(records.read_bytes()).hexdigest()},
        "plan": {"primary": str(primary), "duplicate": str(duplicate), "strength_delta": 0.1,
                 "strength_at": timestamp, "decay_and_merge_at": decay_time},
        "latency_runs": args.runs, "memory_runs": args.memory_runs,
        "results": {name: describe(samples) for name, samples in measurements.items()}, "observed": observed,
        "method": [
            "Both paths parse the same Turtle input and write Turtle output. Unified runs in a warmed interpreter; subprocess wall time includes launching Python, imports, reading evaluation records, validation and writing the JSON report.",
            "Unified selects a same-tenant pair by content token overlap for the merge benchmark; it is not asserting a production deduplication decision.",
            "This is a comparison of different workflows, not an equivalent-work speedup. The exp1 default is already gated: apply-gates replays evaluation decisions and runs its additional verifier; it does not run decay or merge.",
            "tracemalloc measures Python allocations, not RSS. The unified window starts just before the operation in a warm process; the subprocess window starts in the real child via sitecustomize (before application imports), and excludes the driver process.",
        ],
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "latest.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    summary = markdown(result)
    (args.out_dir / "latest.md").write_text(summary, encoding="utf-8")
    print(summary)


if __name__ == "__main__":
    main()
