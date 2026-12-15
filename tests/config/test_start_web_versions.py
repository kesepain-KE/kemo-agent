from __future__ import annotations

import json
from unittest.mock import patch

import pytest

import start_web


def manifest(version="1.5.0", web="1.5.0"):
    components = {name: {"version": "1.5.0"} for name in ("core", "agents", "plugins")}
    components["web"] = {"version": web}
    return {"version": version, "components": components}


@pytest.mark.parametrize(("remote", "expected", "unexpected"), [
    (manifest("1.6.0"), "1.5.0 → 1.6.0", "更新板块"),
    (manifest(web="1.5.1"), "web (1.5.0→1.5.1)", "1.5.0 → 1.5.0"),
    (manifest("1.4.0"), "本地版本较新", "已是最新"),
    (manifest("1.6.0", "1.4.0"), "--check", "运行 python update.py 更新"),
    (manifest("1.5"), "已是最新", "发现更新"),
])
def test_startup_compares_root_and_component_versions(tmp_path, remote, expected, unexpected):
    (tmp_path / "version.json").write_text(json.dumps(manifest()), "utf-8")
    with patch.object(start_web, "_fetch_remote", return_value=remote) as fetch:
        hint = start_web._check_version(tmp_path)
        assert hint and expected in hint and unexpected not in hint
        assert start_web._check_version(tmp_path) == hint
        fetch.assert_called_once()


def test_managed_install_never_suggests_source_update_even_for_mixed_versions(tmp_path):
    (tmp_path / "version.json").write_text(json.dumps(manifest()), "utf-8")
    (tmp_path / ".kemo-install.json").write_text('{"install_kind":"docker"}', "utf-8")
    start_web._write_cache(tmp_path, manifest("1.6.0", "1.4.0"))
    hint = start_web._check_version(tmp_path)
    assert hint and "原安装渠道" in hint and "update.py" not in hint


def test_invalid_cache_and_mirror_cannot_report_success_or_poison_next_check(tmp_path):
    (tmp_path / "version.json").write_text(json.dumps(manifest()), "utf-8")
    start_web._write_cache(tmp_path, {})
    with patch.object(start_web, "_build_opener") as factory:
        response = factory.return_value.open.return_value.__enter__.return_value
        response.read.side_effect = [b'{}', json.dumps(manifest("1.6.0")).encode()]
        assert "1.6.0" in (start_web._check_version(tmp_path) or "")
        assert factory.return_value.open.call_count == 2
    assert start_web._read_cache(tmp_path) == manifest("1.6.0")


@pytest.mark.parametrize("bad", [b'[]', b'{"version":"1.5.0","components":null}', bytes([255])])
def test_invalid_local_manifest_does_not_block_startup_or_fetch_updates(tmp_path, bad, capsys):
    (tmp_path / "version.json").write_bytes(bad)
    with patch.object(start_web, "_fetch_remote") as fetch:
        start_web._print_banner(tmp_path)
        assert "缺失或损坏" in capsys.readouterr().out
        assert start_web._check_version(tmp_path) is None
        fetch.assert_not_called()
