import re
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from xml.etree.ElementTree import Element, SubElement

import pytest


ROOT = Path(__file__).resolve().parents[2]
BRIDGE = ROOT / "expand/global/kemo_bridge/ui"
ASSETS = {"index.html", "main.js", "style.css", "admin.js", "admin.css"}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
             "meta", "param", "source", "track", "wbr"}


class _Markup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.root = Element("document")
        self.parents = [self.root]

    def handle_starttag(self, tag, attrs):
        node = SubElement(self.parents[-1], tag, {key: value or "" for key, value in attrs})
        if tag not in VOID_TAGS:
            self.parents.append(node)

    def handle_endtag(self, tag):
        if self.parents[-1].tag == tag:
            self.parents.pop()


def _selectors(source, call):
    return {selector for _, selector in re.findall(call + r"""\(\s*(['"])(.*?)\1""", source)}


def _matches(root, selector):
    if selector.startswith("#"):
        id_, _, tail = selector[1:].partition(" ")
        node = root.find(f".//*[@id={id_!r}]")
        return node is not None and (not tail or _matches(node, tail))
    if selector.startswith("."):
        return any(selector[1:] in node.get("class", "").split() for node in root.iter())
    assert selector.startswith("[") and selector.endswith("]"), f"Unsupported selector: {selector}"
    name, sep, value = selector[1:-1].partition("=")
    value = value.strip("'\"")
    attr = f"@{name}={value!r}" if sep else f"@{name}"
    return root.find(f".//*[{attr}]") is not None


def test_kemo_bridge_dist_contains_admin_workspace():
    dist = BRIDGE / "dist"
    assert {path.name for path in dist.iterdir() if path.is_file()} == ASSETS
    html = (dist / "index.html").read_bytes()
    assert b"<!-- bridge-admin -->" not in html
    assert len(html) > 5000


def test_kemo_bridge_dist_matches_admin_selectors():
    dom = _Markup()
    dom.feed((BRIDGE / "dist/index.html").read_text(encoding="utf-8"))
    dom.close()
    forms = list(dom.root.iter("form"))
    # Document queries do not enter template contents; cloned forms can query them.
    for template in dom.root.iter("template"):
        del template[:]
    source = (BRIDGE / "admin/admin.js").read_text(encoding="utf-8")
    selectors = _selectors(source, r"\$")
    assert len(selectors) >= 31
    selectors.update(_selectors(source, r"\b(?:document\.querySelector(?:All)?|text|rows)"))
    missing = sorted(selector for selector in selectors if not _matches(dom.root, selector))
    assert not missing, f"Admin selectors missing from document: {missing}"
    local = _selectors(source, r"\bform\.querySelector(?:All)?")
    missing = sorted(selector for selector in local if not any(_matches(form, selector) for form in forms))
    assert not missing, f"Admin selectors missing from forms: {missing}"


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_kemo_bridge_python_and_node_builds_match(tmp_path: Path, newline: str):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed to compare the Bridge UI build paths")
    python_ui = tmp_path / "python"
    node_root = tmp_path / "node"
    node_ui = node_root / BRIDGE.relative_to(ROOT)
    for name in ("build.py", "index.html", "admin/index.html", "src/main.js", "src/style.css",
                 "admin/admin.js", "admin/style.css"):
        src = BRIDGE / name
        for ui in (python_ui, node_ui):
            dest = ui / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if src.suffix == ".html":
                dest.write_text(src.read_text(encoding="utf-8"), encoding="utf-8", newline=newline)
            else:
                shutil.copyfile(src, dest)

    frontend = node_root / "web/frontend"
    script = frontend / "scripts/build-module-uis.mjs"
    script.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / script.relative_to(node_root), script)
    # Run the real entrypoint without building the three unrelated Vite workspaces.
    vite = frontend / "node_modules/vite"
    vite.mkdir(parents=True)
    (vite / "package.json").write_text('{"exports":"./index.mjs"}', encoding="utf-8")
    (vite / "index.mjs").write_text("export async function build() {}", encoding="utf-8")
    subprocess.run([sys.executable, python_ui / "build.py"], check=True, timeout=30)
    subprocess.run([node, script], cwd=frontend, check=True, timeout=30)
    for ui in (python_ui, node_ui):
        assert {path.name for path in (ui / "dist").iterdir()} == ASSETS, ui
    for name in sorted(ASSETS):
        assert (node_ui / "dist" / name).read_bytes() == (python_ui / "dist" / name).read_bytes(), name
