"""One tenant-scoped gate for committing grounded memory to an RDF graph."""

from dataclasses import dataclass
from typing import Callable
import unicodedata

from rdflib import Graph, Literal, URIRef
from rdflib.namespace import PROV, RDF, XSD

from ._rdf import ENG, OA, RT, bind, iri, key, node, strength, time_literal, typed

ALLOWED_TRUST_LEVELS = frozenset({ENG.reviewedData, ENG.operatorData})


@dataclass(frozen=True)
class Claim:
    id: str
    tenant: str
    source: str
    content: str
    quote: str
    trust_level: str
    strength: float = 0.5


@dataclass(frozen=True)
class Source:
    """Current full text returned by the caller's authoritative source reader."""

    tenant: str
    text: str


@dataclass(frozen=True)
class GateResult:
    accepted: bool
    node: URIRef
    reason: URIRef | None = None


def _normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def ingest_claim(
    graph: Graph, claim: Claim, *, tenant: str,
    read_source: Callable[[URIRef, URIRef], Source | None], timestamp: str,
) -> GateResult:
    """Verify before writing. Tenant context, reader and claim trust are server-side inputs.

    The caller must set trust_level from authenticated review/operator metadata,
    not copy it from an untrusted client. Source IRIs name immutable revisions.
    Denials are separate audit nodes scoped to the authenticated tenant.
    """
    owner = iri(tenant)

    def reject(reason, *, redact=False):
        rejected = node("rejected", owner, claim.id, reason)
        bind(graph)
        typed(graph, owner, ENG.Tenant)
        typed(graph, rejected, ENG.RejectedClaim)
        typed(graph, reason, ENG.RejectionReason)
        for predicate, value in (
            (ENG.tenant, owner), (ENG.rejectionReason, reason),
            (ENG.content, Literal("[redacted]" if redact else claim.content)),
        ):
            graph.add((rejected, predicate, value))
        return GateResult(False, rejected, reason)

    if str(claim.tenant) != str(owner):
        return reject(RT.tenantMismatch, redact=True)
    trust = ENG[claim.trust_level] if claim.trust_level in ("reviewedData", "operatorData") else URIRef(claim.trust_level)
    if trust not in ALLOWED_TRUST_LEVELS:
        return reject(RT.trustLevelDenied)
    try:
        source = iri(claim.source)
        score = strength(claim.strength)
        created = time_literal(timestamp)
        if not claim.id.strip() or not claim.content.strip():
            raise ValueError("Missing claim ID or content")
    except ValueError:
        return reject(ENG.schemaViolation)
    current = read_source(owner, source)
    if current is None:
        return reject(ENG.sourceMissing)
    if str(current.tenant) != str(owner):
        return reject(RT.tenantMismatch, redact=True)
    quote = _normalized(claim.quote)
    if not quote or quote not in _normalized(current.text):
        return reject(ENG.evidenceNotFound)
    verification = ENG.verbatim if claim.quote in current.text else ENG.normalizedMatch
    raw = node("raw", owner, source)
    engram = node("engram", owner, claim.id)
    segment = node("evidence", engram, raw, claim.quote)
    selector = node("selector", segment)
    payload = Literal(key(source, claim.content, claim.quote, trust, str(score.normalize())))
    if (raw, None, None) in graph and (
        (raw, RDF.type, ENG.RawEvent) not in graph
        or set(graph.objects(raw, ENG.immutable)) != {Literal(True)}
        or set(graph.objects(raw, ENG.content)) != {Literal(current.text)}
        or set(graph.objects(raw, ENG.tenant)) != {owner}
    ):
        return reject(RT.sourceRevisionConflict)
    if (engram, None, None) in graph:
        if (engram, RDF.type, ENG.Engram) not in graph or set(graph.objects(engram, RT.ingestPayload)) != {payload}:
            return reject(RT.claimIdConflict)
        return GateResult(True, engram)

    bind(graph)
    typed(graph, owner, ENG.Tenant)
    if (raw, None, None) not in graph:
        for predicate, value in (
            (RDF.type, ENG.RawEvent), (ENG.tenant, owner), (ENG.immutable, Literal(True)),
            (ENG.content, Literal(current.text)), (PROV.alternateOf, source), (PROV.generatedAtTime, created),
        ):
            graph.add((raw, predicate, value))
    for subject, predicate, value in (
        (engram, RDF.type, ENG.Engram), (engram, ENG.tenant, owner),
        (engram, ENG.status, ENG.candidate), (engram, ENG.trustLevel, trust),
        (engram, ENG.content, Literal(claim.content)), (engram, ENG.strength, Literal(score, datatype=XSD.decimal)),
        (engram, PROV.generatedAtTime, created), (engram, PROV.wasDerivedFrom, raw),
        (engram, ENG.hasEvidenceSegment, segment), (engram, RT.ingestPayload, payload),
        (segment, RDF.type, ENG.EvidenceSegment), (segment, OA.hasSource, raw),
        (segment, OA.hasSelector, selector), (segment, ENG.verificationStatus, verification),
        (selector, RDF.type, OA.TextQuoteSelector), (selector, OA.exact, Literal(claim.quote)),
    ):
        graph.add((subject, predicate, value))
    return GateResult(True, engram)
