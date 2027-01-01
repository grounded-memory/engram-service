from decimal import Decimal

import pytest
from rdflib import Literal, URIRef
from rdflib.namespace import PROV, RDF

from grounded_engram_service._rdf import ENG, RT, node, time_literal
from grounded_engram_service.runtime import apply_time_decay, merge_engrams, update_strength, validate_shacl
from test_input_gate import START, assert_valid, memory  # noqa: F401 (pytest fixture)

FEB = "2026-01-31T00:00:00Z"
MAR = "2026-03-02T00:00:00Z"


def value(graph, engram):
    return graph.value(engram, ENG.strength).toPython()


def test_strength_clamps_and_keeps_old_state(memory):
    graph, add = memory
    engram = add()
    activity = update_strength(graph, engram, 0.8, timestamp=FEB, activity_id="reinforce")
    version = graph.value(activity, PROV.generated)
    assert (activity, RDF.type, ENG.Reconsolidation) in graph
    assert (version, RDF.type, ENG.EngramVersion) in graph
    assert (version, ENG.versionOf, engram) in graph
    assert value(graph, version) == Decimal("0.5")
    assert value(graph, engram) == 1
    before = set(graph)
    assert update_strength(graph, engram, "0.80", timestamp="2026-01-30T19:00:00-05:00", activity_id="reinforce") is None
    with pytest.raises(ValueError, match="reused"):
        update_strength(graph, engram, 0.4, timestamp=FEB, activity_id="reinforce")
    assert set(graph) == before
    negative = update_strength(graph, engram, -2, timestamp=MAR, activity_id="contradict")
    assert value(graph, graph.value(negative, PROV.generated)) == 1
    assert value(graph, engram) == 0
    assert_valid(graph)


def test_step_strength_is_independent(memory):
    graph, add = memory
    engram = add()
    first = update_strength(graph, engram, -0.1, timestamp=FEB, activity_id="a", step_id="step/1")
    step = graph.value(first, RT.targetStep)
    assert (engram, RT.hasStep, step) in graph
    assert value(graph, step) == Decimal("0.4")
    second = update_strength(graph, engram, 0.2, timestamp=MAR, activity_id="b", step_id="step/1")
    assert graph.value(graph.value(second, PROV.generated), RT.previousStepStrength).toPython() == Decimal("0.4")
    assert value(graph, step) == Decimal("0.6")
    assert value(graph, engram) == Decimal("0.5")
    assert_valid(graph)


def test_decay_intervals_threshold_and_replay(memory):
    graph, add = memory
    engram = add(strength=0.8)
    low = add("low", strength=0.1)
    first = apply_time_decay(graph, FEB, archive_threshold=0.2)
    assert len(first) == 2
    assert value(graph, engram) == Decimal("0.4")
    assert value(graph, low) == Decimal("0.05")
    assert graph.value(low, ENG.status) == ENG.archived
    before = set(graph)
    assert apply_time_decay(graph, "2026-01-31T01:00:00+01:00") == ()
    assert apply_time_decay(graph, START) == ()
    assert set(graph) == before
    assert len(apply_time_decay(graph, MAR)) == 1
    assert value(graph, engram) == Decimal("0.2")
    assert graph.value(engram, ENG.status) == ENG.candidate
    assert value(graph, low) == Decimal("0.05")
    assert len(set(graph.subjects(RDF.type, ENG.EngramVersion))) == 3
    assert_valid(graph)


def test_decay_uses_latest_activity_and_skips_undated(memory):
    graph, add = memory
    reinforced = add(strength=0.4)
    legacy = add("legacy", source="urn:test:legacy")
    graph.remove((legacy, PROV.generatedAtTime, None))
    graph.remove((graph.value(legacy, PROV.wasDerivedFrom), PROV.generatedAtTime, None))
    update_strength(graph, reinforced, 0.2, timestamp=FEB, activity_id="fresh")
    assert apply_time_decay(graph, FEB) == ()
    graph.set((reinforced, ENG.lastRetrieved, time_literal(MAR)))
    assert apply_time_decay(graph, MAR) == ()
    assert len(apply_time_decay(graph, "2026-04-01T00:00:00Z")) == 1
    assert value(graph, reinforced) == Decimal("0.3")
    assert value(graph, legacy) == Decimal("0.5")
    assert_valid(graph)


@pytest.mark.parametrize("half_life", [0, -30, float("inf"), "NaN"])
def test_invalid_decay_is_nonmutating(memory, half_life):
    graph, add = memory
    add()
    original = set(graph)
    with pytest.raises(ValueError):
        apply_time_decay(graph, FEB, half_life_days=half_life)
    assert set(graph) == original


def test_merge_keeps_provenance_and_all_original_history(memory):
    graph, add = memory
    primary = add()
    duplicate = add("second", source="urn:test:second-source", quote="opens at nine")
    third = add("third", source="urn:test:third-source")
    for engram in (primary, duplicate, third):
        update_strength(graph, engram, 0.2, timestamp=FEB, activity_id="same-id-per-engram")
    original = set(graph.subjects(RDF.type, ENG.EngramVersion))
    history = {statement for version in original for statement in graph.triples((version, None, None))}
    merge_engrams(graph, duplicate, [third], timestamp=FEB, activity_id="nested-merge")
    activity = merge_engrams(graph, primary, [duplicate, duplicate], timestamp=MAR, activity_id="merge")
    assert (activity, PROV.used, duplicate) in graph
    snapshot = node("version", activity, primary)
    assert (snapshot, PROV.wasDerivedFrom, duplicate) in graph
    assert (duplicate, RT.mergedInto, primary) in graph
    assert (third, RT.mergedInto, duplicate) in graph
    assert graph.value(duplicate, ENG.status) == ENG.archived
    assert history <= set(graph)
    assert set(graph.subjects(RDF.type, ENG.EngramVersion)) == set(graph.objects(primary, RT.previousVersion))
    assert len(set(graph.objects(primary, ENG.hasEvidenceSegment))) == 3
    assert len(set(graph.objects(primary, PROV.wasDerivedFrom))) == 3
    prior = set(graph)
    assert merge_engrams(graph, primary, [duplicate], timestamp=MAR, activity_id="merge") is None
    assert merge_engrams(graph, primary, [duplicate], timestamp=MAR, activity_id="new-retry") is None
    assert set(graph) == prior
    assert_valid(graph)


def test_merge_rejects_cross_tenant_and_unknown_atomically(memory):
    graph, add = memory
    primary, valid = add(), add("valid")
    foreign = add("foreign", tenant="urn:test:foreign")
    original = set(graph)
    for invalid in (foreign, URIRef("urn:test:missing"), primary):
        with pytest.raises(ValueError):
            merge_engrams(graph, primary, [valid, invalid], timestamp=FEB, activity_id="merge")
        assert set(graph) == original


def test_shacl_uses_packaged_shapes(memory):
    graph, add = memory
    engram = add()
    graph.set((engram, ENG.strength, Literal(2)))
    assert not validate_shacl(graph)[0]
    assert graph.value(engram, ENG.strength) == Literal(2)
