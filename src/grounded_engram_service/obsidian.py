"""Markdown exchange for a trusted local Obsidian vault; no YAML dependency."""

import json
import re
from pathlib import Path

from rdflib import Graph, Literal
from rdflib.namespace import PROV, RDF, XSD

from ._rdf import ENG, OA, RT, bind, iri, key, node, strength, time_literal, typed

_FORMAT = "grounded-engram/v1"
_STATES = {str(term) for term in (ENG.candidate, ENG.active, ENG.archived)}
_VERIFIED = {str(ENG.verbatim), str(ENG.normalizedMatch)}


def _ids(graph, subject, predicate):
    return sorted(map(str, graph.objects(subject, predicate)))


def _text(graph, subject, predicate):
    value = graph.value(subject, predicate, any=False)
    return str(value) if value is not None else None


def _version(graph, version):
    return dict(id=str(version), owners=_ids(graph, version, ENG.versionOf),
                strength=_text(graph, version, ENG.strength), status=_text(graph, version, ENG.status),
                content=_text(graph, version, ENG.content), created=_text(graph, version, PROV.generatedAtTime))


def _source(graph, raw):
    return dict(id=str(raw), tenant=_ids(graph, raw, ENG.tenant), text=_text(graph, raw, ENG.content),
                created=_text(graph, raw, PROV.generatedAtTime), sourceId=_text(graph, raw, PROV.alternateOf))


def _evidence(graph, segment):
    sources = set(graph.objects(segment, OA.hasSource)) | set(graph.objects(segment, PROV.wasQuotedFrom))
    if len(sources) != 1:
        raise ValueError(f"Evidence segment must have one source: {segment}")
    status = _text(graph, segment, ENG.verificationStatus)
    quotes, positions = [], []
    for selector in sorted(graph.objects(segment, OA.hasSelector), key=str):
        if (selector, RDF.type, OA.TextQuoteSelector) in graph:
            quotes.append(_text(graph, selector, OA.exact))
        if (selector, RDF.type, OA.TextPositionSelector) in graph:
            positions.append([int(graph.value(selector, prop, any=False)) for prop in (OA.start, OA.end)])
    return dict(id=str(segment), source=str(next(iter(sources))), quote=quotes[0] if quotes else None,
                extraQuotes=quotes[1:], positions=positions, verified=status in _VERIFIED, verificationStatus=status)


def export_vault(graph: Graph, out_dir: str | Path) -> tuple[Path, ...]:
    """Write one note per Engram. Existing matching notes are replaced; others are untouched."""
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for engram in sorted(set(graph.subjects(RDF.type, ENG.Engram)), key=str):
        iri(engram)
        versions = (set(graph.subjects(ENG.versionOf, engram)) | set(graph.objects(engram, RT.previousVersion)))
        promotions = []
        for gate in sorted(graph.objects(engram, ENG.promotedBy), key=str):
            evaluations = [str(ev) for ev in sorted(graph.objects(gate, ENG.usedEvaluation), key=str)
                           if (ev, ENG.evaluationOf, engram) in graph and (ev, ENG.evaluationPassed, Literal(True)) in graph]
            promotions.append(dict(id=str(gate), decision=_text(graph, gate, ENG.gateDecision), evaluations=evaluations))
        fields = dict(
            format=_FORMAT, id=str(engram), status=_text(graph, engram, ENG.status),
            strength=_text(graph, engram, ENG.strength), tenant=_ids(graph, engram, ENG.tenant),
            trustLevel=_text(graph, engram, ENG.trustLevel), created=_text(graph, engram, PROV.generatedAtTime),
            lastRetrieved=_text(graph, engram, ENG.lastRetrieved),
            sources=[_source(graph, raw) for raw in sorted(graph.objects(engram, PROV.wasDerivedFrom), key=str)],
            evidence=[_evidence(graph, segment) for segment in sorted(graph.objects(engram, ENG.hasEvidenceSegment), key=str)],
            previousVersions=sorted(map(str, versions)), versionHistory=[_version(graph, v) for v in sorted(versions, key=str)],
            promotedBy=promotions, mergedInto=_text(graph, engram, RT.mergedInto),
            mergedFrom=_ids(graph, engram, RT.mergedFrom),
        )
        frontmatter = "\n".join(f"{field}: {json.dumps(value, ensure_ascii=False)}" for field, value in fields.items())
        path = directory / f"engram-{key(engram)}.md"
        if path.is_symlink():
            raise ValueError(f"Refusing to overwrite symlink: {path}")
        with path.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(f"---\n{frontmatter}\n---\n{_text(graph, engram, ENG.content) or ''}\n")
        paths.append(path)
    return tuple(paths)


def _parse(path):
    text = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    if not text.startswith("---\n"):
        raise ValueError("Missing frontmatter")
    header, end, body = text[4:].partition("\n---\n")
    if not end:
        raise ValueError("Unterminated frontmatter")
    fields = {}
    for line in header.splitlines():
        name, _, value = line.partition(":")
        if name in fields or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", name):
            raise ValueError(f"Invalid or duplicate field: {name}")
        fields[name] = json.loads(value)
    if fields.get("format") != _FORMAT:
        raise ValueError("Unknown Engram note format")
    return fields, body.removesuffix("\n")


def _add(graph, subject, values):
    for predicate, value in values:
        if value is not None:
            graph.add((subject, predicate, value))


def _optional(value, convert):
    return convert(value) if value is not None else None


def import_vault(vault_dir: str | Path) -> Graph:
    """Import the adapter's JSON-valued YAML subset, not arbitrary Obsidian YAML.

    Only import a vault you trust: edited evidence/verification metadata is not
    independently verified. New claims must go through the input gate instead.
    """
    directory = Path(vault_dir)
    if not directory.is_dir():
        raise ValueError(f"Not a vault directory: {directory}")
    graph = Graph()
    bind(graph)
    shared = {}

    def once(kind, record):
        token = (kind, record["id"])
        if token in shared:
            if shared[token] != record:
                raise ValueError(f"Conflicting {kind} record: {record['id']}")
            return False
        shared[token] = record
        return True

    for path in sorted(directory.glob("engram-*.md")):
        try:
            if path.is_symlink():
                raise ValueError("Refusing to import a symlink")
            data, body = _parse(path)
            engram = iri(data["id"])
            if (engram, RDF.type, ENG.Engram) in graph:
                raise ValueError(f"Duplicate engram: {engram}")
            if data["status"] not in _STATES:
                raise ValueError(f"Invalid status: {data['status']}")
            _add(graph, engram, (
                (RDF.type, ENG.Engram), (ENG.status, iri(data["status"])), (ENG.content, Literal(body)),
                (ENG.strength, Literal(strength(data["strength"]), datatype=XSD.decimal)),
                (ENG.trustLevel, _optional(data["trustLevel"], iri)),
                (PROV.generatedAtTime, _optional(data["created"], time_literal)),
                (ENG.lastRetrieved, _optional(data["lastRetrieved"], time_literal)),
                (RT.mergedInto, _optional(data["mergedInto"], iri)),
            ))
            for tenant_id in data["tenant"]:
                tenant = iri(tenant_id)
                typed(graph, tenant, ENG.Tenant)
                graph.add((engram, ENG.tenant, tenant))
            for source in data["sources"]:
                raw = iri(source["id"])
                graph.add((engram, PROV.wasDerivedFrom, raw))
                if once("source", source):
                    _add(graph, raw, (
                        (RDF.type, ENG.RawEvent), (ENG.immutable, Literal(True)),
                        (ENG.content, _optional(source["text"], Literal)),
                        (PROV.generatedAtTime, _optional(source["created"], time_literal)),
                        (PROV.alternateOf, _optional(source["sourceId"], iri)),
                    ))
                    for tenant_id in source["tenant"]:
                        tenant = iri(tenant_id)
                        typed(graph, tenant, ENG.Tenant)
                        graph.add((raw, ENG.tenant, tenant))
            for evidence in data["evidence"]:
                segment = iri(evidence["id"])
                graph.add((engram, ENG.hasEvidenceSegment, segment))
                if not once("evidence", evidence):
                    continue
                if type(evidence["verified"]) is not bool:
                    raise ValueError("verified must be a boolean")
                status = evidence["verificationStatus"]
                if evidence["verified"] != (status in _VERIFIED):
                    status = str(ENG.normalizedMatch if evidence["verified"] else ENG.unchecked)
                _add(graph, segment, ((RDF.type, ENG.EvidenceSegment), (OA.hasSource, iri(evidence["source"])),
                                      (ENG.verificationStatus, _optional(status, iri))))
                for ordinal, quote in enumerate([evidence["quote"], *evidence["extraQuotes"]]):
                    if quote is not None:
                        selector = node("vault-quote", segment, ordinal)
                        graph.add((segment, OA.hasSelector, selector))
                        _add(graph, selector, ((RDF.type, OA.TextQuoteSelector), (OA.exact, Literal(quote))))
                for ordinal, (start, end) in enumerate(evidence["positions"]):
                    selector = node("vault-position", segment, ordinal)
                    graph.add((segment, OA.hasSelector, selector))
                    _add(graph, selector, ((RDF.type, OA.TextPositionSelector), (OA.start, Literal(start)), (OA.end, Literal(end))))
            for previous in data["previousVersions"]:
                graph.add((engram, RT.previousVersion, iri(previous)))
            for version in data["versionHistory"]:
                if not once("version", version):
                    continue
                old = iri(version["id"])
                _add(graph, old, ((RDF.type, ENG.EngramVersion), (ENG.content, _optional(version["content"], Literal)),
                                  (ENG.status, _optional(version["status"], iri)),
                                  (ENG.strength, _optional(version["strength"], lambda v: Literal(strength(v), datatype=XSD.decimal))),
                                  (PROV.generatedAtTime, _optional(version["created"], time_literal))))
                for owner in version["owners"]:
                    graph.add((old, ENG.versionOf, iri(owner)))
            for old in data["mergedFrom"]:
                graph.add((engram, RT.mergedFrom, iri(old)))
            for promotion in data["promotedBy"]:
                gate = iri(promotion["id"])
                graph.add((engram, ENG.promotedBy, gate))
                _add(graph, gate, ((RDF.type, ENG.EvalGate), (ENG.gateSubject, engram),
                                   (ENG.gateDecision, iri(promotion["decision"]))))
                for evaluation in promotion["evaluations"]:
                    ev = iri(evaluation)
                    graph.add((gate, ENG.usedEvaluation, ev))
                    _add(graph, ev, ((RDF.type, ENG.Evaluation), (ENG.evaluationOf, engram), (ENG.evaluationPassed, Literal(True))))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid Engram note {path.name}: {exc}") from exc
    return graph
