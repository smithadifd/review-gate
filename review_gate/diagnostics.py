"""Immutable observations, not a verdict. Dependencies name actual observations."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal, NamedTuple

from .refusal import Refusal

CheckId = tuple[str, str, str]
UNKNOWN = object()  # None is a successful JSON read of null.


class Failure(NamedTuple):
    name: str
    detail: str


class CheckResult(NamedTuple):
    id: CheckId
    path: str
    locator: str
    status: Literal['passed', 'failed', 'cannot_assess']
    refusal: Failure | None
    blocked_by: tuple[CheckId, ...]


class DiagnosticReport(NamedTuple):
    schema_version: Literal[1]
    coverage: Literal['complete', 'partial']
    checks: tuple[CheckResult, ...]


class Graph:
    def __init__(self, translate):
        self.translate = translate
        self.results = {}

    def record(self, key, failure=None, blockers=()):
        status = 'cannot_assess' if blockers else 'failed' if failure else 'passed'
        self.results.setdefault(key, CheckResult(key, key[0], key[2], status, failure,
                                                 tuple(sorted(set(blockers)))))

    def report(self):
        checks = tuple(self.results[key] for key in sorted(self.results))
        return DiagnosticReport(1, 'partial' if any(c.blocked_by for c in checks) else 'complete', checks)


@dataclass(frozen=True)
class Scope:
    """Without a graph the very same checks raise immediately, without translation."""
    graph: Graph | None = None
    path: str = '.'
    locator: str = ''

    def at(self, field):
        return replace(self, locator=f'{self.locator}.{field}' if self.locator else field)

    def key(self, kind):
        return self.path, kind, self.locator

    def run(self, kind, call, blockers=()):
        if self.graph is None:
            return call()
        key = self.key(kind)
        if blockers:
            self.graph.record(key, blockers=blockers)
            return UNKNOWN
        try:
            value = self.graph.translate(call)
        except Refusal as exc:
            self.graph.record(key, Failure(exc.name, exc.detail))
            return UNKNOWN
        self.graph.record(key)
        return value

    def block(self, kinds, blockers):
        for kind in kinds:
            self.graph.record(self.key(kind), blockers=blockers)
