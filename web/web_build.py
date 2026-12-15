"""Fingerprint the exact UI sources and publish a complete staged build."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time

FRONTEND = 'web/frontend'
MODULES = ('expand/global/kemo_bridge/ui', 'expand/global/kemo_gateway_status/ui',
           'expand/global/kemo_graph/ui', 'template/sense-web/ui')
OUTPUTS = tuple(f'{name}/dist/' for name in (*MODULES, FRONTEND))
MANIFEST = 'web/frontend/dist/build-manifest.json'


def _git(root: Path, *args: str) -> str:
    if not (root / '.git').exists():
        return ''
    result = subprocess.run(['git', *args], cwd=root, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ''


def _hashes(root: Path, directories: tuple[str, ...]) -> dict[str, str]:
    files = {}
    for name in directories:
        folder = root / name
        if folder.is_symlink():
            raise ValueError(f'Linked UI directory: {name}')
        if not folder.exists():
            continue
        for current, subdirs, names in os.walk(folder, onerror=_raise_walk_error):
            subdirs[:] = [part for part in subdirs if part not in {'.git', 'node_modules'}]
            for part in (*subdirs, *names):
                path = Path(current) / part
                if path.is_symlink():
                    raise ValueError(f'Linked UI input or asset: {path}')
            for part in names:
                path = Path(current) / part
                key = path.relative_to(root).as_posix()
                if key != MANIFEST:
                    files[key] = sha256(path.read_bytes()).hexdigest()
    return dict(sorted(files.items()))


def _raise_walk_error(error: OSError) -> None:
    raise error


def build_identity(root: Path) -> dict[str, str]:
    branch = _git(root, 'branch', '--show-current')
    commit = _git(root, 'rev-parse', '--verify', 'HEAD')
    base = _git(root, 'merge-base', 'HEAD', 'origin/main')
    tag = ''
    if commit and not branch and (root / 'version.json').is_file():
        expected = 'v' + json.loads((root / 'version.json').read_bytes())['version']
        if expected in _git(root, 'tag', '--points-at', 'HEAD').splitlines():
            tag = expected
    stable = bool(commit and base == commit and (branch == 'main' or tag))
    return {'git_branch': branch or tag or 'detached', 'git_commit': commit, 'base_commit': base,
            'release_channel': 'stable' if stable else 'preview' if branch == 'kemo-preview' else 'dev'}


def require_official(root: Path, manifest: dict) -> None:
    identity = build_identity(root)
    if identity['release_channel'] != 'stable' or any(manifest.get(k) != v for k, v in identity.items()):
        raise ValueError('Official releases require main or the matching version tag on origin/main; rebuild from that checkout')
    status = subprocess.check_output(['git', 'status', '--porcelain', '--untracked-files=normal'], cwd=root)
    if status.strip():
        raise ValueError('Official releases require a clean checkout')


def inputs(root: Path) -> dict[str, str]:
    directories = [f'{FRONTEND}/{part}' for part in ('src', 'scripts', 'public')]
    for module in MODULES:
        directories.extend(f'{module}/{part}' for part in ('src', 'admin', 'public'))
    files = _hashes(root, tuple(directories))
    for folder in (FRONTEND, *MODULES):
        for path in (root / folder).iterdir():
            if path.is_file() and path.suffix in {'.html', '.js', '.ts', '.json', '.css', '.mjs'}:
                files[path.relative_to(root).as_posix()] = sha256(path.read_bytes()).hexdigest()
    for name in ('web/web_build.py', 'kemo-agent.ico'):
        if (root / name).is_file():
            files[name] = sha256((root / name).read_bytes()).hexdigest()
    return {'source_hash': sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(),
            'lock_hash': files[f'{FRONTEND}/package-lock.json']}


def outputs(root: Path) -> dict[str, str]:
    for folder in OUTPUTS:
        if not (root / folder / 'index.html').is_file():
            raise ValueError(f'Missing built entry: {folder}index.html')
    return _hashes(root, OUTPUTS)


def verify(root: Path, *, release: bool = False) -> dict:
    data = json.loads((root / MANIFEST).read_bytes())
    if not isinstance(data, dict) or data.get('schema_version') != 1:
        raise ValueError('Invalid Web build manifest')
    if any(data.get(key) != value for key, value in inputs(root).items()) or data.get('files') != outputs(root):
        raise ValueError('Web sources, lock or built assets changed; run npm ci && npm run build')
    if release:
        identity = build_identity(root)
        if not identity['git_commit'] or any(data.get(k) != v for k, v in identity.items()):
            raise ValueError('Build identity differs from the release checkout; rebuild the Web frontend')
    return data


def _rename(source: Path, target: Path) -> None:
    # Windows can hold a freshly emitted bundle briefly after Vite exits.
    deadline = time.monotonic() + 4
    while True:
        try:
            source.rename(target)
            return
        except PermissionError:
            if sys.platform != 'win32' or time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def publish(root: Path, stage: Path, node: str) -> None:
    source = inputs(root)
    if source != json.loads((stage / 'inputs.json').read_bytes()):
        raise ValueError('UI sources changed during build')
    data = {'schema_version': 1, **source, **build_identity(root), 'files': outputs(stage), 'node_version': node,
            'built_at': datetime.now(timezone.utc).isoformat()}
    (stage / MANIFEST).write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', 'utf-8')
    moved = []
    try:
        for name in OUTPUTS:
            target = root / name
            previous = stage / 'previous' / name
            previous.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                _rename(target, previous)
            moved.append((target, previous))
            _rename(stage / name, target)
        verify(root)
    except BaseException:
        for target, previous in reversed(moved):
            if target.exists():
                _rename(target, stage / target.relative_to(root))
            if previous.exists():
                _rename(previous, target)
        raise


if __name__ == '__main__':
    repo = Path(__file__).resolve().parents[1]
    staging = Path(sys.argv[1]).resolve(strict=True)
    if staging.parent != repo / 'tmp' or not staging.name.startswith('web-build-'):
        raise ValueError('Invalid build staging directory')
    if sys.argv[2] == 'start':
        (staging / 'inputs.json').write_text(json.dumps(inputs(repo)), 'utf-8')
    elif sys.argv[2] == 'publish':
        publish(repo, staging, sys.argv[3])
    else:
        raise ValueError('Unknown build step')
