from __future__ import annotations

import ast
import unittest
from pathlib import Path

from tests.support.run_imports import EXCLUDED, domain_sources, python_files, run_imports


ROOT = Path(__file__).resolve().parents[3]
RUN_ROOT = ROOT / "run"
LEGACY_MODULES = {
    "run.agent_queue",
    "run.agent_runner",
    "run.agent_service",
    "run.atomic_io",
    "run.attachments",
    "run.cli",
    "run.context_service",
    "run.context_summary",
    "run.conversation_runtime",
    "run.cron_log_aggregator",
    "run.cron_runtime_state",
    "run.cron_store",
    "run.errors",
    "run.execution_watchdog",
    "run.expand_runtime",
    "run.guidance",
    "run.guidance_runtime",
    "run.history_index",
    "run.history_store",
    "run.history_summary_scheduler",
    "run.knowledge",
    "run.log_store",
    "run.long_task_runtime",
    "run.maintenance",
    "run.media_outputs",
    "run.memory_analysis",
    "run.memory_pipeline",
    "run.memory_sqlite",
    "run.memory_store",
    "run.model_capabilities",
    "run.module_runtime",
    "run.multimodal",
    "run.process_execution",
    "run.process_utils",
    "run.prompt",
    "run.prompt_sources",
    "run.provider_events",
    "run.provider_tool_recovery",
    "run.request_input",
    "run.round_finalizer",
    "run.run_state",
    "run.runtime_host",
    "run.session_runtime",
    "run.source_policy",
    "run.subagent_invocation",
    "run.task_plan_boundary",
    "run.task_plan_executor",
    "run.task_plan_mutations",
    "run.task_plan_scheduler",
    "run.task_plan_service",
    "run.task_plan_store",
    "run.usage",
    "run.users",
}


def is_legacy_reference(value: str) -> bool:
    return value.startswith("run.") and ".".join(value.split(".", 2)[:2]) in LEGACY_MODULES


class RunImportBoundaryTests(unittest.TestCase):
    maxDiff = None

    def test_deployment_test_work_is_not_production_source(self) -> None:
        self.assertIn(".test-work", EXCLUDED)

    def test_run_root_contains_only_the_lazy_entry_and_total_facade(self) -> None:
        self.assertEqual(
            {path.name for path in RUN_ROOT.glob("*.py")},
            {"__init__.py", "engine.py"},
        )

    @classmethod
    def setUpClass(cls) -> None:
        cls.domain_violations: list[str] = []
        cls.private_imports: list[str] = []
        domains = set(domain_sources(ROOT))
        for path in [*python_files(ROOT, external=True), *RUN_ROOT.glob("*.py")]:
            tree = ast.parse(path.read_bytes(), filename=str(path))
            for ref in run_imports(tree, path.relative_to(ROOT)):
                if is_legacy_reference(ref.module) or ref.deep_crossing(domains):
                    cls.domain_violations.append(str(ref))
                if ref.module == "run.engine" and any(name.startswith("_") for name in ref.names):
                    cls.private_imports.append(str(ref))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and is_legacy_reference(node.value)
                ):
                    cls.domain_violations.append(
                        f"{path.relative_to(ROOT)}:{node.lineno} references {node.value}"
                    )

    def test_production_code_uses_domain_entries(self) -> None:
        self.assertEqual(self.domain_violations, [])

    def test_production_callers_do_not_import_engine_private_names(self) -> None:
        self.assertEqual(self.private_imports, [])


if __name__ == "__main__":
    unittest.main()
