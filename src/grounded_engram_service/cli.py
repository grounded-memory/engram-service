"""Local Turtle/Markdown command-line interface."""

import argparse
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from rdflib import Graph

from .input_gate import Claim, Source, ingest_claim
from .obsidian import export_vault, import_vault
from .runtime import apply_time_decay, merge_engrams, update_strength, validate_shacl


def _save(graph, path):
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
        temp = Path(stream.name)
    try:
        graph.serialize(destination=str(temp), format="turtle")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="engram-service")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, *, graph=True, out=False):
        cmd = commands.add_parser(name)
        if graph:
            cmd.add_argument("--graph", type=Path, required=True, help="Input Turtle")
        if out:
            cmd.add_argument("--out", type=Path, required=True, help="Output Turtle")
        return cmd

    ingest = command("ingest", out=True)
    ingest.add_argument("--claim", type=Path, required=True, help="Claim JSON without trust_level")
    ingest.add_argument("--tenant", required=True, help="Authenticated tenant IRI")
    ingest.add_argument("--trust-level", choices=("reviewedData", "operatorData"), required=True)
    ingest.add_argument("--source-text", type=Path, required=True, help="Trusted local text for this source revision")
    ingest.add_argument("--timestamp", required=True)
    update = command("strength", out=True)
    update.add_argument("engram_id")
    update.add_argument("delta")
    update.add_argument("--step-id")
    merge = command("merge", out=True)
    merge.add_argument("primary_id")
    merge.add_argument("duplicate_ids", nargs="+")
    for cmd in (update, merge):
        cmd.add_argument("--timestamp", required=True)
        cmd.add_argument("--activity-id", required=True)
    decay = command("decay", out=True)
    decay.add_argument("--now", required=True)
    decay.add_argument("--half-life-days", default="30")
    decay.add_argument("--archive-threshold", default="0.2")
    command("validate")
    command("export-vault").add_argument("vault", type=Path)
    command("import-vault", graph=False, out=True).add_argument("vault", type=Path)
    args = parser.parse_args(argv)

    try:
        name = args.command
        graph = Graph()
        if hasattr(args, "graph"):
            graph.parse(args.graph, format="turtle")
        result = None
        if name == "ingest":
            fields = json.loads(args.claim.read_text(encoding="utf-8"))
            claim = Claim(**fields, trust_level=args.trust_level)
            result = ingest_claim(graph, claim, tenant=args.tenant, timestamp=args.timestamp,
                                  read_source=lambda *_: Source(args.tenant, args.source_text.read_text(encoding="utf-8")))
        elif name == "strength":
            update_strength(graph, args.engram_id, args.delta, timestamp=args.timestamp,
                            activity_id=args.activity_id, step_id=args.step_id)
        elif name == "decay":
            apply_time_decay(graph, args.now, args.half_life_days, args.archive_threshold)
        elif name == "merge":
            merge_engrams(graph, args.primary_id, args.duplicate_ids, timestamp=args.timestamp, activity_id=args.activity_id)
        elif name == "import-vault":
            graph = import_vault(args.vault)
        conforms, _, report = validate_shacl(graph)
        if name == "validate" or not conforms:
            print(report, end="")
        if not conforms:
            return 1
        if name == "export-vault":
            print(f"Exported {len(export_vault(graph, args.vault))} notes")
        elif hasattr(args, "out"):
            _save(graph, args.out)
        if result is not None:
            print(json.dumps({"accepted": result.accepted, "node": str(result.node),
                              "reason": str(result.reason) if result.reason else None}))
            return 0 if result.accepted else 2
        return 0
    except (OSError, TypeError, ValueError, SyntaxError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
