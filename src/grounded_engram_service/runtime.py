"""In-memory Engram lifecycle operations; callers own storage and locking."""

from decimal import Decimal
from importlib.resources import files

from rdflib import Graph, Literal
from rdflib.namespace import PROV, RDF, XSD

from ._rdf import ENG, OA, RT, bind, decimal, instant, iri, key, node, strength, time_literal


def validate_shacl(graph: Graph):
    """Return (conforms, report_graph, report_text) using the packaged v0.2.0 shapes."""
    from pyshacl import validate

    shapes = files("grounded_engram_service._ontology").joinpath("engram.shacl.ttl")
    shapes_graph = Graph().parse(data=shapes.read_text(encoding="utf-8"), format="turtle")
    return validate(graph, shacl_graph=shapes_graph, inference="none", inplace=False)


def _state(graph, engram):
    if (engram, RDF.type, ENG.Engram) not in graph:
        raise ValueError(f"Unknown engram: {engram}")
    value = strength(graph.value(engram, ENG.strength, any=False))
    status = graph.value(engram, ENG.status, any=False)
    if status not in (ENG.candidate, ENG.active, ENG.archived):
        raise ValueError(f"Invalid engram status: {engram}")
    return value, status


def _event(graph, kind, target, activity_id, *parts):
    if not isinstance(activity_id, str) or not activity_id.strip():
        raise ValueError("activity_id must be a non-empty string")
    activity = node("activity", kind, target, activity_id)
    payload = Literal(key(*parts))
    if (activity, None, None) in graph:
        if set(graph.objects(activity, RT.request)) != {payload}:
            raise ValueError(f"Activity ID reused with different arguments: {activity_id}")
        return None, payload
    return activity, payload


def _snapshot(graph, engram, activity, timestamp):
    version = node("version", activity, engram)
    for predicate, value in (
        (RDF.type, ENG.EngramVersion), (ENG.versionOf, engram),
        (PROV.generatedAtTime, timestamp), (PROV.wasGeneratedBy, activity),
    ):
        graph.add((version, predicate, value))
    for predicate in (ENG.content, ENG.strength, ENG.status, ENG.tenant, ENG.trustLevel,
                      ENG.hasEvidenceSegment, PROV.wasDerivedFrom, RT.mergedInto):
        for obj in graph.objects(engram, predicate):
            graph.add((version, predicate, obj))
    graph.add((engram, RT.previousVersion, version))
    graph.add((activity, PROV.generated, version))
    return version


def _record(graph, target, activity, payload, kind, timestamp):
    bind(graph)
    for predicate, value in (
        (RDF.type, ENG.Reconsolidation), (RT.operation, RT[kind]), (RT.request, payload),
        (ENG.reconsolidatedEngram, target), (PROV.startedAtTime, timestamp),
    ):
        graph.add((activity, predicate, value))
    return _snapshot(graph, target, activity, timestamp)


def _last_activity(graph, engram):
    stamps = [value for predicate in (PROV.generatedAtTime, ENG.lastRetrieved, RT.lastDecayedAt)
              for value in graph.objects(engram, predicate)]
    for relation, predicate in ((ENG.reconsolidatedEngram, PROV.startedAtTime),
                                (ENG.retrievedEngram, PROV.startedAtTime),
                                (ENG.versionOf, PROV.generatedAtTime)):
        for event in graph.subjects(relation, engram):
            stamps.extend(graph.objects(event, predicate))
    stamps.extend(stamp for raw in graph.objects(engram, PROV.wasDerivedFrom)
                  for stamp in graph.objects(raw, PROV.generatedAtTime))
    return max(map(instant, stamps), default=None)


def update_strength(graph: Graph, engram_id: str, delta, *, timestamp: str,
                    activity_id: str, step_id: str | None = None):
    """Apply a signed delta and return its Reconsolidation IRI, or None on replay.

    A step starts at its parent engram's current strength; subsequent step
    updates change only that step. Neither update promotes/reactivates memory.
    """
    engram = iri(engram_id)
    old, _ = _state(graph, engram)
    when = time_literal(timestamp)
    delta = decimal(delta)
    if step_id is not None and (not isinstance(step_id, str) or not step_id.strip()):
        raise ValueError("step_id must be a non-empty string")
    activity, payload = _event(graph, "strength", engram, activity_id, str(when),
                               str(delta.normalize()), step_id)
    if activity is None:
        return None
    if step_id is not None:
        step = node("step", engram, step_id)
        prior = graph.value(step, ENG.strength, any=False)
        old = strength(prior) if prior is not None else old
    updated = Literal(max(Decimal(0), min(Decimal(1), old + delta)), datatype=XSD.decimal)
    version = _record(graph, engram, activity, payload, "strength", when)
    if step_id is None:
        graph.set((engram, ENG.strength, updated))
    else:
        graph.add((engram, RT.hasStep, step))
        graph.add((step, RT.stepId, Literal(step_id)))
        graph.add((activity, RT.targetStep, step))
        graph.add((version, RT.targetStep, step))
        graph.add((version, RT.previousStepStrength, Literal(old, datatype=XSD.decimal)))
        graph.set((step, ENG.strength, updated))
    graph.add((activity, RT.delta, Literal(delta, datatype=XSD.decimal)))
    return activity


def apply_time_decay(graph: Graph, now_iso: str, half_life_days=30.0, archive_threshold=0.2):
    """Decay non-archived engrams since their latest timestamp; return activity IRIs.

    Undated engrams are skipped. The cursor prevents double-counting elapsed
    time on subsequent calls. All candidates are checked before graph writes.
    """
    now = instant(now_iso)
    when = time_literal(now)
    half_life = decimal(half_life_days)
    threshold = strength(archive_threshold)
    if half_life <= 0:
        raise ValueError("half_life_days must be positive")
    planned = []
    for engram in sorted(set(graph.subjects(RDF.type, ENG.Engram)), key=str):
        value, status = _state(graph, engram)
        if status == ENG.archived:
            continue
        previous = _last_activity(graph, engram)
        if previous is None or previous >= now:
            continue
        seconds = decimal((now - previous).total_seconds())
        updated = value * (Decimal(2) ** (-seconds / (Decimal(86400) * half_life)))
        new_status = ENG.archived if updated < threshold else status
        activity, payload = _event(graph, "decay", engram, str(when), str(when),
                                   str(half_life.normalize()), str(threshold.normalize()))
        if activity is not None:
            planned.append((engram, activity, payload, updated, new_status))
    for engram, activity, payload, updated, status in planned:
        _record(graph, engram, activity, payload, "decay", when)
        graph.set((engram, ENG.strength, Literal(updated, datatype=XSD.decimal)))
        graph.set((engram, ENG.status, status))
        graph.set((engram, RT.lastDecayedAt, when))
    return tuple(activity for _, activity, _, _, _ in planned)


def merge_engrams(graph: Graph, primary_id: str, duplicate_ids, *, timestamp: str, activity_id: str):
    """Union evidence and history into a same-tenant primary, retaining originals.

    Old versions keep their original versionOf owner. The primary indexes every
    version and the merge version/activity carry PROV lineage to the duplicates.
    """
    primary = iri(primary_id)
    if isinstance(duplicate_ids, str):
        raise ValueError("duplicate_ids must be an iterable of IDs, not a string")
    duplicates = tuple(sorted({iri(value) for value in duplicate_ids}))
    if not duplicates or primary in duplicates:
        raise ValueError("Provide at least one duplicate other than the primary")
    when = time_literal(timestamp)
    activity, payload = _event(graph, "merge", primary, activity_id, str(when), *duplicates)
    if activity is None:
        return None
    _state(graph, primary)
    tenant = set(graph.objects(primary, ENG.tenant))
    if len(tenant) != 1 or (primary, RT.mergedInto, None) in graph:
        raise ValueError("Primary must be unmerged and have exactly one tenant")
    inherited_versions, evidence, sources, pending = set(), set(), set(), []
    for duplicate in duplicates:
        _state(graph, duplicate)
        if set(graph.objects(duplicate, ENG.tenant)) != tenant:
            raise ValueError("Cannot merge across tenants")
        merged = set(graph.objects(duplicate, RT.mergedInto))
        if merged:
            if merged != {primary}:
                raise ValueError(f"Duplicate already merged into another primary: {duplicate}")
            continue
        pending.append(duplicate)
        evidence.update(graph.objects(duplicate, ENG.hasEvidenceSegment))
        sources.update(graph.objects(duplicate, PROV.wasDerivedFrom))
        inherited_versions.update(graph.subjects(ENG.versionOf, duplicate))
        inherited_versions.update(graph.objects(duplicate, RT.previousVersion))
    if not pending:
        return None
    for segment in evidence:
        sources.update(graph.objects(segment, OA.hasSource))
        sources.update(graph.objects(segment, PROV.wasQuotedFrom))
    if any((raw, RDF.type, ENG.RawEvent) not in graph or set(graph.objects(raw, ENG.tenant)) != tenant
           for raw in sources):
        raise ValueError("Duplicate lineage must consist of same-tenant raw events")

    primary_version = _record(graph, primary, activity, payload, "merge", when)
    inherited_versions.update(graph.subjects(ENG.versionOf, primary))
    for duplicate in pending:
        inherited_versions.add(_snapshot(graph, duplicate, activity, when))
        graph.add((activity, ENG.reconsolidatedEngram, duplicate))
        graph.add((activity, PROV.used, duplicate))
        graph.add((primary_version, PROV.wasDerivedFrom, duplicate))
        graph.add((primary, RT.mergedFrom, duplicate))
        graph.set((duplicate, RT.mergedInto, primary))
        graph.set((duplicate, ENG.status, ENG.archived))
    for predicate, values in ((ENG.hasEvidenceSegment, evidence), (PROV.wasDerivedFrom, sources),
                              (RT.previousVersion, inherited_versions)):
        for value in values:
            graph.add((primary, predicate, value))
    return activity
