from __future__ import annotations

import ast
import unittest
from pathlib import Path

import run.engine as engine
from tests.support.run_imports import domain_sources, run_imports


ROOT = Path(__file__).resolve().parents[3]
RUN_ROOT = ROOT / "run"
EXPECTED_DOMAINS = {
    "agents",
    "cards",
    "config",
    "context",
    "conversation",
    "extensions",
    "history",
    "infra",
    "memory",
    "modules",
    "retry",
    "scheduler",
    "tasks",
    "tools",
}
ENGINE_PUBLIC_API = {
    "ContextLengthExceededError",
    "EngineError",
    "compress_context",
    "context_status",
    "handle_request",
    "iter_request_events",
    "stream_request",
}


class RunPackageLayoutTests(unittest.TestCase):
    maxDiff = None

    def test_all_runtime_domains_have_one_package_entry(self) -> None:
        self.assertEqual(set(domain_sources(ROOT)), EXPECTED_DOMAINS)

    def test_engine_is_the_small_stable_total_facade(self) -> None:
        self.assertEqual(set(engine.__all__), ENGINE_PUBLIC_API)
        source = (RUN_ROOT / "engine.py").read_text("utf-8")
        self.assertLess(len(source.splitlines()), 40)
        self.assertNotIn("_sys.modules[__name__]", source)
        self.assertNotIn("def _iter_request_events_impl", source)

    def test_run_package_root_keeps_runtime_imports_lazy(self) -> None:
        path = RUN_ROOT / "__init__.py"
        tree = ast.parse(path.read_text("utf-8"), filename=str(path))
        eager_runtime_imports = []
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("run."):
                eager_runtime_imports.append((node.lineno, node.module))
            elif isinstance(node, ast.Import):
                eager_runtime_imports.extend(
                    (node.lineno, alias.name)
                    for alias in node.names
                    if alias.name.startswith("run.")
                )
        self.assertEqual(eager_runtime_imports, [])
        self.assertIn("def __getattr__", path.read_text("utf-8"))

    def test_domains_do_not_import_another_domain_private_module(self) -> None:
        sources = domain_sources(ROOT)
        domains = set(sources)
        violations = []
        for files in sources.values():
            for path in files:
                tree = ast.parse(path.read_bytes(), filename=str(path))
                for ref in run_imports(tree, path.relative_to(ROOT)):
                    if ref.deep_crossing(domains):
                        violations.append(str(ref))
        self.assertEqual(violations, [])

    def test_shared_helpers_do_not_restore_reverse_dependencies(self) -> None:
        sources = domain_sources(ROOT)
        for owner, forbidden in (("modules", "config"), ("memory", "conversation")):
            with self.subTest(owner=owner):
                violations = [
                    str(ref) for path in sources[owner]
                    for ref in run_imports(ast.parse(path.read_bytes(), filename=str(path)), path.relative_to(ROOT))
                    if ref.target == forbidden
                ]
                self.assertEqual(violations, [])


if __name__ == "__main__":
    unittest.main()
