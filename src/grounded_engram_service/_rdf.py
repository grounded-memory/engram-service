"""Shared RDF vocabulary and construction helpers."""

import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import RDF, XSD

ENG = Namespace("https://kairose-master.github.io/engram-ontology/ns#")
OA = Namespace("http://www.w3.org/ns/oa#")
RT = Namespace("urn:grounded-engram:runtime:")


def key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def node(kind, *parts):
    return URIRef(f"urn:grounded-engram:{kind}:{key(*parts)}")


def iri(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*:[^\s<>\"{}|\\^`\x00-\x20]+", value):
        raise ValueError(f"Expected an absolute IRI, got {value!r}")
    return URIRef(value)


def instant(value):
    if isinstance(value, Literal):
        value = value.toPython()
    if isinstance(value, str):
        if 'T' not in value:
            raise ValueError("Expected an ISO date-time")
        value = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Expected a timezone-aware ISO date-time")
    return value.astimezone(timezone.utc)


def time_literal(value):
    return Literal(instant(value), datatype=XSD.dateTime)


def decimal(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"Expected a finite number, got {value!r}") from exc
    if not result.is_finite():
        raise ValueError("Expected a finite number")
    return result


def strength(value):
    result = decimal(value)
    if not 0 <= result <= 1:
        raise ValueError("Strength must be between 0 and 1")
    return result


def bind(graph: Graph):
    graph.bind("eng", ENG)
    graph.bind("runtime", RT)


def typed(graph, subject, kind):
    graph.add((subject, RDF.type, kind))
