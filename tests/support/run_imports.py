"""Static imports into run packages. White-box tests are not production callers."""
from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from importlib.util import resolve_name
from pathlib import Path

from tests.support.source_tree import source_files


EXCLUDED = {".git", "node_modules", "__pycache__", ".test-work", "tests", ".pytest_cache"}
GENERATED = {".venv", "venv", "build", "dist", "output", "tmp", "users", "开发临时目录"}


def python_files(root: Path, *, external: bool = False) -> Iterator[Path]:
    skip = EXCLUDED if external else EXCLUDED | GENERATED
    for path in source_files(root, skip, at_root=GENERATED | {"run"} if external else None):
        if path.suffix.lower() == ".py":
            yield path


def domain_sources(root: Path) -> dict[str, list[Path]]:
    """Discover from source, not __init__ files: a missing entry must be visible."""
    packages: dict[str, list[Path]] = {}
    runtime = root / "run"
    for path in python_files(runtime):
        relative = path.relative_to(runtime)
        if len(relative.parts) > 1:
            packages.setdefault(relative.parts[0], []).append(path)
    missing = sorted(name for name in packages if not (runtime / name / "__init__.py").is_file())
    if missing:
        raise AssertionError(f"Missing run package entry (__init__.py): {missing}")
    return packages


@dataclass(frozen=True)
class RunImport:
    path: Path  # relative to the repository
    line: int
    module: str
    names: tuple[str, ...]
    kind: str

    @property
    def owner(self) -> str | None:
        return self.path.parts[1] if self.path.parts[0] == "run" and len(self.path.parts) > 2 else None

    @property
    def target(self) -> str:
        return self.module.split(".", 2)[1]

    def deep_crossing(self, domains: set[str]) -> bool:
        return self.module.count(".") >= 2 and self.target in domains and self.owner != self.target

    def possible_submodules(self, modules: set[str]) -> list[str]:
        """Review separately: a package attribute can shadow a file of the same name."""
        return [f"{self.module}.{name}" for name in self.names if f"{self.module}.{name}" in modules]

    def __str__(self) -> str:
        return (f"{self.owner or 'external'} {self.path.as_posix()}:{self.line} "
                f"{self.module} {', '.join(self.names)} [{self.kind}]")


def run_imports(tree: ast.AST, path: Path) -> Iterator[RunImport]:
    """One record per target module, not per symbol in a from-list."""
    package = ".".join(path.parent.parts)

    type_guards = {"TYPE_CHECKING"}
    for statement in ast.walk(tree):
        if isinstance(statement, ast.ImportFrom) and statement.module in {"typing", "typing_extensions"}:
            type_guards.update(alias.asname for alias in statement.names
                               if alias.name == "TYPE_CHECKING" and alias.asname)

    def visit(node: ast.AST, kind: str) -> Iterator[RunImport]:
        if isinstance(node, ast.If):
            test = node.test
            negative = False
            if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
                negative = True
                test = test.operand
            if ((isinstance(test, ast.Name) and test.id in type_guards)
                    or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")):
                for child in node.body:
                    yield from visit(child, kind if negative else "type")
                for child in node.orelse:
                    yield from visit(child, "type" if negative else kind)
                return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and kind != "type":
            kind = "local"
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("run."):
                    yield RunImport(path, node.lineno, alias.name, (), kind)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = resolve_name("." * node.level + module, package)
            if module == "run":
                for alias in node.names:
                    yield RunImport(path, node.lineno, "run." + alias.name, (), kind)
            elif module.startswith("run."):
                yield RunImport(path, node.lineno, module, tuple(a.name for a in node.names), kind)
        for child in ast.iter_child_nodes(node):
            yield from visit(child, kind)

    yield from visit(tree, "top")


def report(root: Path) -> None:
    """Print static evidence without importing production modules or guessing package attributes."""
    sources = domain_sources(root)
    domains = set(sources)
    modules = set()
    paths = [*python_files(root, external=True), *(root / "run").glob("*.py")]
    for files in sources.values():
        paths.extend(files)
        for file in files:
            parts = file.relative_to(root).with_suffix("").parts
            modules.add(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    print("domains:", ", ".join(sorted(domains)))
    for file in sorted(paths):
        tree = ast.parse(file.read_bytes(), filename=str(file))
        for ref in run_imports(tree, file.relative_to(root)):
            if ref.deep_crossing(domains):
                print("deep:", ref)
            elif ref.owner != ref.target:
                for name in ref.possible_submodules(modules):
                    print(f"review: {file.relative_to(root).as_posix()}:{ref.line} {name} [{ref.kind}]")


if __name__ == "__main__":
    report(Path(__file__).resolve().parents[2])
