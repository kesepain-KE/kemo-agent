"""New file tool contracts and multi-file apply_patch behavior."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from run.tools import ToolValidationError, discover_tools, execute_tool, validate_arguments

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def tools(tmp_path):
    registry = discover_tools(ROOT, "alice")
    context = {"root": str(tmp_path), "user": "alice", "source": "cli", "session_id": "s"}

    def run(name: str, **arguments):
        tool = registry.get(name)
        validate_arguments(tool.input_schema, arguments)
        return execute_tool(tool, arguments, context=context, timeout=15)

    return run, tmp_path


def test_read_write_append_edit_and_version_fences(tools):
    run, root = tools
    written = run("write_file", path="notes/a.txt", content="one\ntwo\nthree\n")
    assert written["ok"] is True and written["created"] is True and written["operation"] == "write_file"
    sha = written["sha256"]
    refused = run("write_file", path="notes/a.txt", content="x")
    assert refused["ok"] is False and refused["error"]["code"] == "file_exists"
    assert (root / "notes/a.txt").read_text("utf-8") == "one\ntwo\nthree\n"
    overwritten = run("write_file", path="notes/a.txt", content="one\ntwo\nthree\n", overwrite=True, expected_sha256=sha)
    assert overwritten["ok"] is True and overwritten["overwritten"] is True
    appended = run("append_file", path="notes/a.txt", content="four\n", expected_sha256=sha)
    assert appended["ok"] is True
    assert (root / "notes/a.txt").read_text("utf-8") == "one\ntwo\nthree\nfour\n"
    stale = run("edit_file", path="notes/a.txt", old_text="two", new_text="TWO", expected_sha256=sha)
    assert stale["ok"] is False and stale["error"]["code"] == "stale_file"
    edited = run("edit_file", path="notes/a.txt", old_text="two", new_text="TWO")
    assert edited["ok"] is True and edited["replacements"] == 1
    no_match = run("edit_file", path="notes/a.txt", old_text="missing", new_text="x")
    assert no_match["ok"] is False and no_match["error"]["code"] == "no_match"
    same = run("edit_file", path="notes/a.txt", old_text="TWO", new_text="TWO")
    assert same["ok"] is False and same["error"]["code"] == "no_change"
    (root / "notes/a.txt").write_text("a b a\n", encoding="utf-8")
    ambiguous = run("edit_file", path="notes/a.txt", old_text="a", new_text="x")
    assert ambiguous["ok"] is False and ambiguous["error"]["code"] == "ambiguous_match"
    assert ambiguous["error"]["matches"] == 2
    all_replaced = run("edit_file", path="notes/a.txt", old_text="a", new_text="x", replace_all=True)
    assert all_replaced["ok"] is True and all_replaced["replacements"] == 2
    assert (root / "notes/a.txt").read_text("utf-8") == "x b x\n"


def test_read_ranges_search_list_tree_and_info(tools):
    run, root = tools
    (root / "docs").mkdir()
    (root / "docs/a.txt").write_bytes(b"alpha\nbeta\ngamma\ndelta\n")
    (root / ".hidden.txt").write_text("hidden", encoding="utf-8")
    full = run("read_file", path="docs/a.txt")
    assert full["ok"] is True and full["total_lines"] == 4
    assert full["encoding"] == "utf-8" and full["newline"] == "LF"
    ranged = run("read_file", path="docs/a.txt", start_line=2, max_lines=2)
    assert ranged["ok"] is True and [row["text"] for row in ranged["lines"]] == ["beta", "gamma"]
    assert ranged["next_start_line"] == 4 and ranged["truncated"] is True
    tail = run("read_file", path="docs/a.txt", tail=1)
    assert tail["ok"] is True and tail["lines"][-1]["text"] == "delta"
    found = run("search_files", pattern="beta")
    assert found["ok"] is True and found["count"] == 1 and found["pattern"] == "beta"
    names = run("find_files", pattern="*.txt")
    assert names["ok"] is True and names["count"] >= 1
    listing = run("list_dir", path="docs")
    assert listing["ok"] is True and [entry["name"] for entry in listing["entries"]] == ["a.txt"]
    hidden = run("list_dir", path=".", include_hidden=True)
    assert any(entry["name"] == ".hidden.txt" for entry in hidden["entries"])
    tree = run("tree_dir", path=".", max_depth=2)
    assert tree["ok"] is True and tree["total"] >= 1
    info = run("file_info", path="docs/a.txt")
    assert info["ok"] is True and info["exists"] is True
    assert info["hash"] == hashlib.sha256((root / "docs/a.txt").read_bytes()).hexdigest()
    missing = run("file_info", path="nope.txt")
    assert missing["ok"] is True and missing["exists"] is False and missing["hash"] is None


def test_copy_move_make_dir_delete_and_validation(tools):
    run, root = tools
    (root / "src.txt").write_text("data", encoding="utf-8")
    copied = run("copy_path", path="src.txt", dst_path="copy.txt")
    assert copied["ok"] is True and (root / "copy.txt").read_text("utf-8") == "data"
    refused = run("copy_path", path="src.txt", dst_path="copy.txt")
    assert refused["ok"] is False
    moved = run("move_path", path="copy.txt", dst_path="nested/moved.txt")
    assert moved["ok"] is True and (root / "nested/moved.txt").is_file()
    made = run("make_dir", path="a/b/c")
    assert made["ok"] is True and (root / "a/b/c").is_dir()
    deleted = run("delete_path", path="src.txt")
    assert deleted["ok"] is True and not (root / "src.txt").exists()
    with pytest.raises(ToolValidationError):
        validate_arguments(discover_tools(ROOT, "alice").get("move_path").input_schema, {"path": "x"})


def test_apply_patch_preflight_diff_and_non_atomic_failure(tools):
    run, root = tools
    (root / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    patch = """*** Begin Patch
*** Add File: new.txt
+hello
+world
*** Update File: a.txt
@@
-one
+ONE
*** Move to: renamed.txt
*** Delete File: new.txt
*** End Patch"""
    result = run("apply_patch", patch_text=patch)
    assert result["ok"] is True and result["preflight_ok"] is True
    assert result["atomic"] is False and result["applied_count"] == 3 and result["failed_count"] == 0
    assert (root / "renamed.txt").read_text("utf-8") == "ONE\ntwo\n"
    assert not (root / "a.txt").exists() and not (root / "new.txt").exists()
    assert "+ONE" in result["diff"]

    rejected = run("apply_patch", patch_text="""*** Begin Patch
*** Add File: should_not_exist.txt
+x
*** Delete File: missing.txt
*** End Patch""")
    assert rejected["ok"] is False and rejected["preflight_ok"] is False
    assert not (root / "should_not_exist.txt").exists()
    assert rejected["files"][0]["status"] == "rejected"

    stale = run("apply_patch", patch_text="""*** Begin Patch
*** Add File: stale.txt
+x
*** End Patch""", expected_files={"renamed.txt": "0" * 64})
    assert stale["ok"] is False and stale["error"]["code"] == "stale_file"
    assert not (root / "stale.txt").exists()

    # Second file fails at write time: earlier file stays applied (not transactional).
    (root / "blocker").write_text("file", encoding="utf-8")
    partial = run("apply_patch", patch_text="""*** Begin Patch
*** Add File: first.txt
+ok
*** Add File: blocker/child.txt
+bad
*** End Patch""")
    assert partial["ok"] is False and partial["atomic"] is False and partial["partial"] is True
    assert partial["applied_count"] == 1 and partial["failed_count"] == 1
    assert (root / "first.txt").read_text("utf-8") == "ok\n"
    statuses = [item["status"] for item in partial["files"]]
    assert statuses == ["applied", "failed"]
