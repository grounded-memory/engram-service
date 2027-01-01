import json
import subprocess
import sys

import pytest
from rdflib import Literal, URIRef
from rdflib.namespace import PROV, RDF

from grounded_engram_service._rdf import ENG, OA, RT
from grounded_engram_service.obsidian import export_vault, import_vault
from grounded_engram_service.runtime import merge_engrams, update_strength
from test_input_gate import SOURCE, START, TENANT, assert_valid, memory  # noqa: F401 (pytest fixture)


def test_obsidian_roundtrip_edits_and_merged_history(memory, tmp_path):
    graph, add = memory
    primary = add(content="Café: \"today\"\n---\nMore text\n")
    duplicate = add("duplicate", source="urn:test:different-source", quote="opens at nine")
    gate, evaluation = URIRef("urn:test:gate"), URIRef("urn:test:evaluation")
    graph.set((primary, ENG.status, ENG.active))
    for triple in (
        (primary, ENG.promotedBy, gate), (gate, RDF.type, ENG.EvalGate),
        (gate, ENG.gateSubject, primary), (gate, ENG.gateDecision, ENG.promoted),
        (gate, ENG.usedEvaluation, evaluation), (evaluation, RDF.type, ENG.Evaluation),
        (evaluation, ENG.evaluationOf, primary), (evaluation, ENG.evaluationPassed, Literal(True)),
    ):
        graph.add(triple)
    update_strength(graph, duplicate, "0.13", timestamp=START, activity_id="history")
    merge_engrams(graph, primary, [duplicate], timestamp=START, activity_id="merge")
    notes = export_vault(graph, tmp_path)
    assert len(notes) == 2
    (tmp_path / "unrelated.md").write_text("# Skip this", encoding="utf-8")
    restored = import_vault(tmp_path)
    assert_valid(restored)
    for engram in (primary, duplicate):
        for prop in (ENG.status, ENG.strength, ENG.tenant, ENG.trustLevel, ENG.content, ENG.hasEvidenceSegment,
                     PROV.wasDerivedFrom, RT.mergedInto):
            assert set(graph.objects(engram, prop)) == set(restored.objects(engram, prop))
    assert set(graph.objects(primary, RT.previousVersion)) == set(restored.objects(primary, RT.previousVersion))
    for version in graph.subjects(RDF.type, ENG.EngramVersion):
        for prop in (ENG.versionOf, ENG.strength, ENG.content, ENG.status):
            assert set(graph.objects(version, prop)) == set(restored.objects(version, prop))
    for segment in graph.subjects(RDF.type, ENG.EvidenceSegment):
        assert graph.value(segment, OA.hasSource) == restored.value(segment, OA.hasSource)
        assert graph.value(segment, ENG.verificationStatus) == restored.value(segment, ENG.verificationStatus)
        assert graph.value(graph.value(segment, OA.hasSelector), OA.exact) == restored.value(restored.value(segment, OA.hasSelector), OA.exact)
    note = next(path for path in notes if f'id: "{primary}"' in path.read_text())
    note.write_text(note.read_text().replace('strength: "0.5"', 'strength: "0.75"', 1)
                    .replace('Café: "today"', 'Edited in Obsidian'), encoding="utf-8")
    edited = import_vault(tmp_path)
    assert str(edited.value(primary, ENG.strength)) == "0.75"
    assert str(edited.value(primary, ENG.content)).startswith("Edited in Obsidian")
    assert_valid(edited)


def test_vault_rejects_malformed_frontmatter(memory, tmp_path):
    graph, add = memory
    add()
    note, = export_vault(graph, tmp_path)
    note.write_text(note.read_text().replace("status:", "id:", 1), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate field"):
        import_vault(tmp_path)


def test_cli_writes_accepted_graph_and_rejection_audit(tmp_path):
    memory_file, claim_file, raw_file, output, rejected = [tmp_path / name for name in
        ("input.ttl", "claim.json", "raw.txt", "accepted.ttl", "rejected.ttl")]
    memory_file.write_text("", encoding="utf-8")
    raw_file.write_text("A clear source quote.", encoding="utf-8")
    claim = dict(id="record", tenant=TENANT, source=SOURCE, content="A claim.", quote="source quote")

    def cli(*args):
        return subprocess.run([sys.executable, "-m", "grounded_engram_service", *map(str, args)],
                              capture_output=True, text=True, check=False)

    options = ("--graph", memory_file, "--claim", claim_file, "--source-text", raw_file,
               "--tenant", TENANT, "--trust-level", "operatorData", "--timestamp", START)
    claim_file.write_text(json.dumps(claim), encoding="utf-8")
    result = cli("ingest", *options, "--out", output)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["accepted"] is True
    assert cli("validate", "--graph", output).returncode == 0
    claim_file.write_text(json.dumps({**claim, "quote": "not present"}), encoding="utf-8")
    result = cli("ingest", *options, "--out", rejected)
    assert result.returncode == 2, result.stderr
    assert json.loads(result.stdout)["reason"] == str(ENG.evidenceNotFound)
    assert rejected.is_file()
    assert cli("validate", "--graph", rejected).returncode == 0
