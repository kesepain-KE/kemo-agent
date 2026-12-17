"""Synthetic trees exercise the production scanner without editing the checkout."""
import ast
from pathlib import Path

import pytest

from tests.support.run_imports import domain_sources, python_files, run_imports


def write(root: Path, name: str, text: str = "") -> Path:
    file = root / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, "utf-8")
    return file


def test_new_domain_needs_entry_even_when_only_nested_source_exists(tmp_path):
    write(tmp_path, "run/future/nested/logic.py")
    with pytest.raises(AssertionError, match="future"):
        domain_sources(tmp_path)
    write(tmp_path, "run/future/__init__.py")
    for ignored in ("assets/theme/data.txt", "assets/build/generated.py", "__pycache__/bad.py", "dist/bad.py",
                    "future/tests/bad.py", "resources/node_modules/x.py", ".test-work/a.py"):
        write(tmp_path, "run/" + ignored)
    assert set(domain_sources(tmp_path)) == {"future"}


def test_new_packages_are_checked_as_both_source_and_target(tmp_path):
    write(tmp_path, "run/retry/__init__.py")
    write(tmp_path, "run/future/__init__.py")
    write(tmp_path, "run/retry/job.py", """
import run.future.detail as d
from run.retry.policy import local
from run import future as f
from run.future import public_name
from .. import future
if typing.TYPE_CHECKING:
    from ..future.detail import Foo as Bar
else:
    from .policy import Foo
""")
    write(tmp_path, "run/future/nested/worker.py", """
from typing import TYPE_CHECKING as checking
if not checking:
    from .. import ok
else:
    from run.retry import FailureView
async def work():
    if enabled:
        from ...retry.policy import first, second as other
    if TYPE_CHECKING:
        import run.retry.policy as policy
""")
    write(tmp_path, "web/action.py", "from run.future.detail import Thing as Alias")
    for folder in ("tests", "deploy/.test-work", "web/tests", "web/node_modules",
                   ".git", "tmp", "users", "开发临时目录"):
        write(tmp_path, folder + "/probe.py", "import run.future.detail")
    sources = domain_sources(tmp_path)
    assert set(sources) == {"future", "retry"}
    external = list(python_files(tmp_path, external=True))
    assert external == [tmp_path / "web/action.py"]
    files = [*sources["retry"], *sources["future"], *external]
    refs = [ref for file in files for ref in run_imports(ast.parse(file.read_bytes()), file.relative_to(tmp_path))]
    assert [(r.owner, r.module, r.names, r.kind) for r in refs if r.deep_crossing(set(sources))] == [
        ("retry", "run.future.detail", (), "top"),
        ("retry", "run.future.detail", ("Foo",), "type"),
        ("future", "run.retry.policy", ("first", "second"), "local"),
        ("future", "run.retry.policy", (), "type"),
        (None, "run.future.detail", ("Thing",), "top"),
    ]
    assert [(r.names, r.kind) for r in refs if r.module == "run.retry"] == [(("FailureView",), "type")]
    assert [r.names for r in refs if r.module == "run.future"] == [(), ("public_name",), (), ("ok",)]
    assert [(r.names, r.kind) for r in refs if r.owner == r.target] == [
        (("local",), "top"), (("Foo",), "top"), (("ok",), "top"),
    ]


def test_matching_filenames_are_review_candidates_not_deep_paths():
    tree = ast.parse("from run.modules import collect as c, ModuleKind\nfrom run.retry import policy")
    refs = list(run_imports(tree, Path("external.py")))
    assert not any(ref.deep_crossing({"modules", "retry"}) for ref in refs)
    modules = {"run.modules.collect", "run.retry.policy"}
    assert [name for ref in refs for name in ref.possible_submodules(modules)] == sorted(modules)
