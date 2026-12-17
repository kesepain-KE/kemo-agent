"""Read-only run dependency report. No production imports, no baseline regeneration."""
from __future__ import annotations

import ast
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from tests.support.run_imports import RunImport, domain_sources, run_imports

KINDS = ("top", "local", "type")
Edge = tuple[str, str]


@dataclass
class Graph:
    edges: dict[Edge, list[RunImport]] = field(default_factory=dict)
    dynamic: list[str] = field(default_factory=list)

    def kind(self, edge: Edge) -> str:
        return min((ref.kind for ref in self.edges[edge]), key=KINDS.index)

    def paths(self, kind: str) -> dict[Edge, tuple[str, ...]]:
        """Shortest witnesses; mutual reachability gives the SCCs of this small graph."""
        adjacent: dict[str, list[str]] = {}
        for edge in sorted(self.edges):
            if KINDS.index(self.kind(edge)) <= KINDS.index(kind):
                adjacent.setdefault(edge[0], []).append(edge[1])
        paths = {}
        for start in adjacent:
            queue = deque([(start,)])
            while queue:
                path = queue.popleft()
                for end in adjacent.get(path[-1], ()):
                    if end != start and (start, end) not in paths:
                        paths[start, end] = path + (end,)
                        queue.append(paths[start, end])
        return paths

    def components(self, kind: str) -> list[tuple[str, ...]]:
        paths = self.paths(kind)
        groups: dict[str, set[str]] = {}
        for a, b in paths:
            if (b, a) in paths:
                groups.setdefault(a, {a}).add(b)
        return sorted({tuple(sorted(group)) for group in groups.values()})

    def pairs(self, kind: str) -> list[Edge]:
        edges = {edge for edge in self.edges if KINDS.index(self.kind(edge)) <= KINDS.index(kind)}
        return sorted((a, b) for a, b in edges if a < b and (b, a) in edges)

    def cycles(self) -> dict[Edge, str]:
        paths = self.paths("type")
        return {edge: self.kind(edge) for edge in self.edges if (edge[1], edge[0]) in paths}


def _dynamic(tree: ast.Module, path: Path) -> list[str]:
    names = {"__import__"}
    modules = {"importlib"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "importlib":
            names.update(a.asname or a.name for a in node.names if a.name == "import_module")
        if isinstance(node, ast.Import):
            modules.update(a.asname or a.name for a in node.names if a.name == "importlib")
    names.update(f"{module}.import_module" for module in modules)
    return [f"{path.as_posix()}:{node.lineno} {ast.unparse(node)}" for node in ast.walk(tree)
            if isinstance(node, ast.Call) and ast.unparse(node.func) in names]


def analyze(root: Path) -> Graph:
    graph = Graph()
    domains = domain_sources(root)
    for owner, files in sorted(domains.items()):
        for file in sorted(files):
            path = file.relative_to(root)
            tree = ast.parse(file.read_bytes(), filename=str(path))
            for ref in run_imports(tree, path):
                if ref.target in domains and owner != ref.target:
                    graph.edges.setdefault((owner, ref.target), []).append(ref)
            graph.dynamic.extend(_dynamic(tree, path))
    return graph


def load_budget(path: Path) -> dict[Edge, str]:
    rows = yaml.safe_load(path.read_text("utf-8"))
    if not isinstance(rows, list):
        raise ValueError("Expected a list of reviewed cyclic dependencies")
    budget = {}
    for row in rows:
        if not (isinstance(row, list) and len(row) == 5 and all(isinstance(s, str) and s.strip() for s in row)):
            raise ValueError(f"Expected source, target, kind, rationale and exit condition: {row}")
        source, target, kind, _, _ = row
        if source == target or kind not in KINDS or (source, target) in budget:
            raise ValueError(f"Invalid or duplicate edge: {row}")
        budget[source, target] = kind
    return budget


def check(graph: Graph, budget: dict[Edge, str]) -> list[str]:
    issues = []
    actual = graph.cycles()
    for edge in sorted(budget.keys() - actual.keys()):
        issues.append(f"stale cycle entry: {edge[0]} -> {edge[1]} (remove it)")
    for edge, kind in sorted(actual.items()):
        if budget.get(edge) == kind:
            continue
        witness = (edge[0], *graph.paths("type")[edge[1], edge[0]])
        sites = "; ".join(str(ref) for ref in graph.edges[edge] if ref.kind == kind)
        issues.append(f"{budget.get(edge, 'new')} -> {kind} cycle: {' -> '.join(witness)}; {sites}")
    return issues


def render(graph: Graph) -> str:
    lines = []
    for kind in KINDS:
        count = sum(KINDS.index(graph.kind(edge)) <= KINDS.index(kind) for edge in graph.edges)
        pairs = graph.pairs(kind)
        lines.append(f"{kind}: {count} edges, {len(pairs)} pairs: {pairs}; cyclic SCCs: {graph.components(kind)}")
    for (a, b), sites in sorted(graph.edges.items()):
        lines.append(f"{a} -> {b}")
        lines.extend(f"  {site}" for site in sites)
    lines.append("Dynamic evidence only (targets may be unknown):")
    return "\n".join(lines + graph.dynamic)


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    graph = analyze(root)
    print(render(graph))
    errors = check(graph, load_budget(root / "tests/core/contracts/run_cycles.yaml"))
    if errors:
        raise SystemExit("\n".join(errors))
