from dataclasses import replace
from decimal import Decimal

import pytest
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import PROV, RDF

from grounded_engram_service._rdf import ENG, OA, RT
from grounded_engram_service.input_gate import Claim, Source, ingest_claim
from grounded_engram_service.runtime import validate_shacl

TENANT = "urn:test:tenant"
SOURCE = "urn:test:document:revision-1"
START = "2026-01-01T00:00:00Z"
TEXT = "The Café\t opens at nine."
BASE = Claim("1", TENANT, SOURCE, "The café opens at nine.", "CAFÉ OPENS AT NINE", "reviewedData")


@pytest.fixture
def memory():
    graph = Graph()

    def add(id="1", *, timestamp=START, **changes):
        claim = replace(BASE, id=id, **changes)
        result = ingest_claim(graph, claim, tenant=claim.tenant,
                              read_source=lambda t, _: Source(t, TEXT), timestamp=timestamp)
        assert result.accepted
        return result.node

    return graph, add


def assert_valid(graph):
    conforms, _, report = validate_shacl(graph)
    assert conforms, report


def test_accepts_live_normalized_quote_and_preserves_raw(memory):
    graph, add = memory
    engram = add(quote="cafe\u0301 OPENS   AT NINE")
    segment = graph.value(engram, ENG.hasEvidenceSegment)
    raw = graph.value(segment, OA.hasSource)
    assert (engram, RDF.type, ENG.Engram) in graph
    assert (engram, PROV.wasDerivedFrom, raw) in graph
    assert (raw, RDF.type, ENG.RawEvent) in graph
    assert (raw, ENG.immutable, Literal(True)) in graph
    assert graph.value(raw, ENG.content) == Literal(TEXT)
    assert graph.value(engram, ENG.strength) == Literal(Decimal("0.5"))
    assert graph.value(engram, ENG.trustLevel) == ENG.reviewedData
    assert graph.value(segment, ENG.verificationStatus) == ENG.normalizedMatch
    assert graph.value(graph.value(segment, OA.hasSelector), OA.exact) == Literal("cafe\u0301 OPENS   AT NINE")
    exact = add("2", quote="opens at nine", trust_level=str(ENG.operatorData))
    assert graph.value(graph.value(exact, ENG.hasEvidenceSegment), ENG.verificationStatus) == ENG.verbatim
    assert set(graph.subjects(RDF.type, ENG.RawEvent)) == {raw}
    assert_valid(graph)


@pytest.mark.parametrize(("overrides", "source", "reason", "reads"), [
    ({"tenant": "urn:test:other"}, Source(TENANT, TEXT), RT.tenantMismatch, False),
    ({"trust_level": "untrustedData"}, Source(TENANT, TEXT), RT.trustLevelDenied, False),
    ({"trust_level": "urn:fake:reviewedData"}, Source(TENANT, TEXT), RT.trustLevelDenied, False),
    ({}, Source("urn:test:other", TEXT), RT.tenantMismatch, True),
    ({}, None, ENG.sourceMissing, True),
    ({"quote": "missing text"}, Source(TENANT, TEXT), ENG.evidenceNotFound, True),
    ({"quote": "  \t"}, Source(TENANT, TEXT), ENG.evidenceNotFound, True),
    ({"strength": float("nan")}, Source(TENANT, TEXT), ENG.schemaViolation, False),
])
def test_denials_are_tenant_scoped(overrides, source, reason, reads):
    graph, calls = Graph(), []

    def lookup(tenant, locator):
        calls.append((tenant, locator))
        return source

    result = ingest_claim(graph, replace(BASE, **overrides), tenant=TENANT, read_source=lookup, timestamp=START)
    assert not result.accepted
    assert result.reason == reason
    assert calls == ([(URIRef(TENANT), URIRef(SOURCE))] if reads else [])
    assert (result.node, RDF.type, ENG.RejectedClaim) in graph
    assert graph.value(result.node, ENG.tenant) == URIRef(TENANT)
    assert graph.value(result.node, ENG.rejectionReason) == reason
    if reason == RT.tenantMismatch:
        assert graph.value(result.node, ENG.content) == Literal("[redacted]")
    for kind in (ENG.Engram, ENG.RawEvent, ENG.EvidenceSegment):
        assert not list(graph.subjects(RDF.type, kind))
    assert_valid(graph)


def test_replay_rechecks_current_source_and_cannot_overwrite(memory):
    graph, add = memory
    engram = add()
    original = set(graph)
    assert add(timestamp="2026-02-01T00:00:00Z") == engram
    assert set(graph) == original
    changed = ingest_claim(graph, BASE, tenant=TENANT, timestamp=START,
                           read_source=lambda *_: Source(TENANT, "No match anymore"))
    assert changed.reason == ENG.evidenceNotFound
    changed = ingest_claim(graph, BASE, tenant=TENANT, timestamp=START,
                           read_source=lambda *_: Source(TENANT, TEXT + " Changed."))
    assert changed.reason == RT.sourceRevisionConflict
    changed = ingest_claim(graph, replace(BASE, content="Different claim"), tenant=TENANT, timestamp=START,
                           read_source=lambda *_: Source(TENANT, TEXT))
    assert changed.reason == RT.claimIdConflict
    assert original <= set(graph)
    assert_valid(graph)
