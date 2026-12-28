from __future__ import annotations

from tests.type_assertions import require_present

import yaml
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from plugins.manifest import parse_plugin_manifest
from plugins.sense_creater.tool import run
from run.config import load_prompt_source_registry
from web.services.module_panels import load_module_panel


PROJECT_ROOT = Path(__file__).resolve().parents[2]
REGISTER_SOURCE = (
    "from pathlib import Path\n\n"
    "def register(registry):\n"
    "    registry.add_perception(Path(__file__).resolve().parent)\n"
)


class SenseCreaterPluginTests(unittest.TestCase):
    @staticmethod
    def context(root: Path) -> dict[str, str]:
        return {"root": str(root), "user": "alice", "source": "test"}

    @staticmethod
    def prepare_root(root: Path) -> None:
        (root / "users" / "alice").mkdir(parents=True)
        sense = root / "sense"
        sense.mkdir()
        (sense / "register.py").write_text(REGISTER_SOURCE, "utf-8")

    def test_create_default_module_runs_and_matches_prompt_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.prepare_root(root)
            context = self.context(root)
            sense_content = (
                "# 系统资源感知\n\n"
                "> 最后更新: 待采集\n"
                "> 状态: 正常\n\n"
                "## CPU\n- 使用率: 待采集\n"
            )
            created = run(
                "create",
                name="system_monitor",
                explain="只读采集系统资源并注入提示词。",
                sense_content=sense_content,
                context=context,
            )
            self.assertTrue(created["valid"])
            self.assertEqual(created["path"], "sense/system_monitor")
            self.assertEqual(
                created["files"],
                [
                    "module.yaml", "sense.md", "data_update.py",
                    "module/panel.json", "module/panel.values.json", "module/status.json", "module/README.md",
                ],
            )
            module = root / created["path"]
            self.assertTrue(all((module / name).is_file() for name in created["files"]))
            manifest = yaml.safe_load((module / "module.yaml").read_text("utf-8"))
            self.assertEqual(
                set(manifest),
                {"kind", "name", "explain", "input_file", "input_open", "control_open",
                 "recent_update", "health", "update_script"},
            )
            self.assertEqual(manifest["name"], "system_monitor")
            self.assertEqual(manifest["input_file"], "sense.md")
            self.assertEqual(manifest["update_script"], "data_update.py")
            self.assertEqual(manifest["explain"], "只读采集系统资源并注入提示词。")
            self.assertEqual((module / "sense.md").read_text("utf-8"), sense_content)

            validation = run("validate", name="system_monitor", context=context)
            self.assertTrue(validation["valid"], validation["errors"])
            self.assertTrue(validation["panel_enabled"])
            panel, panel_error = load_module_panel(module, "sense")
            self.assertEqual(panel_error, "")
            self.assertEqual(require_present(panel)["title"], "system_monitor · 用户配置")
            listing = run("list", context=context)
            self.assertEqual(len(listing["modules"]), 1)
            self.assertEqual(listing["modules"][0]["name"], "system_monitor")
            self.assertTrue(listing["modules"][0]["valid"])
            self.assertTrue(listing["modules"][0]["panel_enabled"])

            selection = load_prompt_source_registry(root, "alice").select_perception(max_chars=10_000)
            self.assertIn("[system_monitor]", selection.text)
            self.assertIn("系统资源感知", selection.text)

            process = subprocess.run(
                [sys.executable, str(module / "data_update.py")],
                cwd=module,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
                check=False,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(json.loads(process.stdout)["status"], "ok")
            self.assertIn("暂无数据", (module / "sense.md").read_text("utf-8"))
            panel_status = json.loads((module / "module" / "status.json").read_text("utf-8"))
            self.assertEqual(panel_status["health"], "正常")
            self.assertTrue(panel_status["last_run"])

            panel_source = json.loads((module / "module" / "panel.json").read_text("utf-8"))
            panel_source["title"] = "热加载后的感知面板"
            (module / "module" / "panel.json").write_text(
                json.dumps(panel_source, ensure_ascii=False),
                "utf-8",
            )
            reloaded, panel_error = load_module_panel(module, "sense")
            self.assertEqual(panel_error, "")
            self.assertEqual(require_present(reloaded)["title"], "热加载后的感知面板")
            self.assertTrue(run("validate", name="system_monitor", context=context)["valid"])

            with self.assertRaises(FileExistsError):
                run(
                    "create",
                    name="system_monitor",
                    explain="不能覆盖已有模块。",
                    sense_content="# duplicate",
                    context=context,
                )

    def test_custom_update_code_allows_environment_credentials_and_rejects_literals(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.prepare_root(root)
            context = self.context(root)
            environment_code = (
                "import os\n"
                "api_key = os.environ.get('SENSE_API_KEY', '')\n"
                "def collect_data():\n"
                "    return {'configured': bool(api_key)}\n"
            )
            created = run(
                "create",
                name="environment_sensor",
                explain="验证环境变量凭据读取。",
                sense_content="# 环境变量感知\n\n- configured: 待采集",
                data_update=environment_code,
                context=context,
            )
            self.assertTrue(run("validate", name=created["name"], context=context)["valid"])

            with self.assertRaisesRegex(ValueError, "硬编码敏感凭据"):
                run(
                    "create",
                    name="hardcoded_sensor",
                    explain="不应创建。",
                    sense_content="# 测试",
                    data_update="api_key = 'abcd123456'\ndef collect_data():\n    return {}\n",
                    context=context,
                )
            self.assertFalse((root / "sense" / "hardcoded_sensor").exists())

    def test_invalid_inputs_and_post_publish_failure_leave_no_partial_module(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.prepare_root(root)
            context = self.context(root)
            with self.assertRaisesRegex(ValueError, "感知模块名无效"):
                run(
                    "create",
                    name="../escape",
                    explain="测试",
                    sense_content="# test",
                    context=context,
                )
            with self.assertRaisesRegex(ValueError, "非空 explain"):
                run("create", name="missing_explain", sense_content="# test", context=context)
            with self.assertRaisesRegex(ValueError, "非空 sense_content"):
                run("create", name="missing_content", explain="测试", context=context)
            with self.assertRaisesRegex(ValueError, "Python 代码无效"):
                run(
                    "create",
                    name="broken_python",
                    explain="测试",
                    sense_content="# test",
                    data_update="def broken(:\n",
                    context=context,
                )
            self.assertFalse((root / "sense" / "broken_python").exists())

            invalid_result = {
                "valid": False,
                "errors": ["模拟发布后运行时校验失败"],
            }
            with patch("plugins.sense_creater.tool._run_validate", return_value=invalid_result):
                with self.assertRaisesRegex(ValueError, "发布后运行时校验失败"):
                    run(
                        "create",
                        name="rollback_sensor",
                        explain="测试回滚",
                        sense_content="# rollback",
                        context=context,
                    )
            self.assertFalse((root / "sense" / "rollback_sensor").exists())
            self.assertEqual(
                [path.name for path in (root / "sense").iterdir() if path.name.startswith(".")],
                [],
            )

    def test_validate_reports_manifest_files_time_health_and_python_damage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.prepare_root(root)
            context = self.context(root)
            base = root / "sense"

            missing = base / "missing_manifest"
            missing.mkdir()

            damaged = base / "damaged"
            damaged.mkdir()
            (damaged / "sense.md").write_text("# damaged\n", "utf-8")
            (damaged / "data_update.py").write_text("def broken(:\n", "utf-8")
            (damaged / "module.yaml").write_text(
                json.dumps(
                    {
                        'name': 'damaged',
                        'input_file': 'sense.md',
                        'recent_update': 'not-a-time',
                        'health': '未知',
                        'update_script': 'data_update.py',
                        'extra': True,
                        'kind': 'sense',
                        'explain': 'fixture perception',
                        'input_open': True,
                        'control_open': False,
                    },
                    ensure_ascii=False,
                ),
                "utf-8",
            )

            traversal = base / "traversal"
            traversal.mkdir()
            (traversal / "data_update.py").write_text("pass\n", "utf-8")
            (traversal / "module.yaml").write_text(
                json.dumps(
                    {
                        'name': 'traversal',
                        'input_file': '../outside.md',
                        'recent_update': '2026-07-21 12:00:00',
                        'health': '正常',
                        'update_script': 'data_update.py',
                        'kind': 'sense',
                        'explain': 'fixture perception',
                        'input_open': True,
                        'control_open': False,
                    },
                    ensure_ascii=False,
                ),
                "utf-8",
            )

            missing_result = run("validate", name="missing_manifest", context=context)
            self.assertFalse(missing_result["valid"])
            self.assertIn("missing_manifest:-:module.yaml 缺失", missing_result["errors"])
            damaged_result = run("validate", name="damaged", context=context)
            self.assertFalse(damaged_result["valid"])
            self.assertTrue(any("未知字段" in error for error in damaged_result["errors"]))
            manifest_path = damaged / "module.yaml"
            manifest = yaml.safe_load(manifest_path.read_text("utf-8"))
            for field, expected in (
                ("extra", "bad_enum:health"),
                ("health", "bad_type:recent_update"),
                ("recent_update", "Python 代码无效"),
            ):
                if field == "extra":
                    del manifest[field]
                elif field == "health":
                    manifest[field] = "正常"
                else:
                    manifest[field] = "2026-07-21 12:00:00"
                manifest_path.write_text(yaml.safe_dump(manifest, allow_unicode=True), "utf-8")
                result = run("validate", name="damaged", context=context)
                self.assertFalse(result["valid"])
                self.assertTrue(any(expected in error for error in result["errors"]), result)
            traversal_result = run("validate", name="traversal", context=context)
            self.assertFalse(traversal_result["valid"])
            self.assertTrue(any("path_escape:input_file" in error for error in traversal_result["errors"]))

            listing = {item["name"]: item for item in run("list", context=context)["modules"]}
            self.assertEqual(set(listing), {"damaged", "missing_manifest", "traversal"})
            self.assertTrue(all(not item["valid"] for item in listing.values()))

    def test_context_symlink_and_manifest_contract(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "缺少 root"):
                run("list", context={})
            with self.assertRaisesRegex(ValueError, "未知 sense_creater action"):
                run("unknown", context={"root": str(root)})

            if hasattr(os, "symlink"):
                outside = root / "outside"
                outside.mkdir()
                try:
                    os.symlink(outside, root / "sense", target_is_directory=True)
                except OSError:
                    pass
                else:
                    with self.assertRaisesRegex(ValueError, "符号链接|目录联接"):
                        run("list", context=self.context(root))

        manifest = parse_plugin_manifest(
            PROJECT_ROOT / "plugins" / "sense_creater" / "SKILL.md",
            root=PROJECT_ROOT,
        )
        self.assertEqual(manifest.tool["version"], "1.1.0")
        tools = {item["name"]: item["input_schema"] for item in manifest.tools}
        self.assertEqual(set(tools), {"sense_list", "sense_create", "sense_validate"})
        for schema in tools.values():
            self.assertNotIn("action", schema["properties"])
        self.assertEqual(tools["sense_create"]["required"], ["name", "explain", "sense_content"])
        self.assertTrue(all("scope" not in schema["properties"] for schema in tools.values()))
        self.assertIn(
            "创建感知模块四步流程",
            (PROJECT_ROOT / "plugins" / "sense_creater" / "SKILL.md").read_text("utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
