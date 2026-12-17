"""Enforce cyclic dependency budgets by direction, including edges inside existing cycles."""
from pathlib import Path

import pytest

from tests.support.run_dependencies import analyze, check, load_budget, render


ROOT = Path(__file__).resolve().parents[3]


def graph(tmp_path, **domains):
    for name, program in domains.items():
        directory = tmp_path / "run" / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "__init__.py").write_text(program, "utf-8")
    return analyze(tmp_path)


def test_production_cycles_have_reviewed_directions():
    result = analyze(ROOT)
    issues = check(result, load_budget(Path(__file__).with_name("run_cycles.yaml")))
    assert not issues, "\n".join(issues)


def test_added_chord_and_reverse_edge_in_unchanged_component(tmp_path):
    old = graph(tmp_path, a="from run import b", b="import run.c", c="from .. import a")
    assert old.components("top") == [("a", "b", "c")]
    new = graph(tmp_path, a="from run import b, c", b="import run.c", c="from .. import a")
    assert new.components("top") == old.components("top")
    assert new.pairs("top") == [("a", "c")]
    issues = check(new, old.cycles())
    assert len(issues) == 1 and "a -> c -> a" in issues[0] and "run/a/__init__.py:1" in issues[0]


def test_new_domain_expansion_and_one_way_dependency(tmp_path):
    old = graph(tmp_path, a="import run.b", b="import run.a", resource="")
    new = graph(tmp_path, a="import run.b, run.future", future="import run.resource")
    assert not check(new, old.cycles())
    expanded = graph(tmp_path, future="import run.b")
    assert expanded.components("top") == [("a", "b", "future")]
    assert len(check(expanded, old.cycles())) == 2
    broken = graph(tmp_path, b="")
    assert not broken.cycles()
    assert all("stale" in msg for msg in check(broken, old.cycles()))
    assert len(check(broken, old.cycles())) == 2


def test_local_and_type_imports_cannot_hide_or_promote_cycles(tmp_path):
    result = graph(tmp_path, a="import run.b", b="def late():\n    from .. import a\nif TYPE_CHECKING:\n    import run.c",
                   c="from run import b")
    assert result.pairs("top") == []
    assert result.pairs("local") == [("a", "b")]
    assert result.pairs("type") == [("a", "b"), ("b", "c")]
    assert result.cycles()[("b", "a")] == "local"
    assert result.cycles()[("b", "c")] == "type"
    promoted = graph(tmp_path, b="from .. import a, c")
    errors = check(promoted, result.cycles())
    assert len(errors) == 2 and all("top" in msg for msg in errors)
    assert not check(result, result.cycles())


def test_dynamic_evidence_is_not_a_static_edge(tmp_path):
    result = graph(tmp_path, a="""from importlib import import_module as take
import importlib as lib
take(name)
lib.import_module('run.b')
__import__('run.b')
from run.a import same
import run.external
""", b="from run import a")
    assert not result.cycles()
    report = render(result)
    assert "run/a/__init__.py:3" in report and "take(name)" in report
    assert "lib.import_module('run.b')" in report and "__import__('run.b')" in report
    assert set(result.edges) == {("b", "a")}


@pytest.mark.parametrize("text", ["- [a, b, top, reason, '']", "- [a, b, typo, why, when]",
                                  "- [a, b, top, why, when]\n- [a, b, top, why, when]"])
def test_budget_requires_unique_review_and_exit(tmp_path, text):
    file = tmp_path / "cycles.yaml"
    file.write_text(text, "utf-8")
    with pytest.raises(ValueError):
        load_budget(file)
