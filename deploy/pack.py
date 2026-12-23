#!/usr/bin/env python3
"""Build release ZIP, npm staging and Docker build context. No publishing."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT))
from core.common import DeployError, digest, json_bytes, no_links, read_json, relative, version
from core.policy import preserved_seed, protected, user_plugin_directories
from core.yamllite import dumps
from core.source import parse_archive
from license_assets import check_release_files
from web.web_build import OUTPUTS, require_official, verify
from vendor_fd import EXECUTABLES as FD_EXECUTABLES, REQUIRED as FD_FILES

DIRECTORIES = {'run', 'provider', 'plugins', 'agents', 'config', 'cron', 'message', 'knowledge', 'expand', 'sense', 'skills', 'template', 'tests', 'update', 'web', 'deploy', 'store'}
ROOT_FILES = {'version.json', 'cli.py', 'events.py', 'setup.py', 'update.py', 'requirements.txt', 'requirements-dev.txt', 'agents.md', 'kemo.yaml.example', 'LICENSE', 'CONTRIBUTING.md', 'SECURITY.md', 'kemo-agent.ico', 'kemo-agent.jpg', 'readme.md', 'README.md', 'README_EN.md', 'restart.py', 'start_web.py', 'user_create.py'}


def publishable(name: str, *, user_plugins: tuple[str, ...] = ()) -> bool:
    if name.endswith(('/classify.sql', '/classify.sqlite3')):
        # 分类元数据已退役，不再携带。
        return False
    if preserved_seed(name):
        return True
    parts = Path(name).parts
    if parts[0] == 'store' and parts[:2] != ('store', 'runtime') and name != 'store/README.md':
        return False
    if parts[0] not in DIRECTORIES and name not in ROOT_FILES:
        return False
    if protected(name, user_plugins):
        return False
    if name.startswith(('deploy/artifacts/', 'deploy/out/', 'deploy/.test-work/')) or name == 'deploy/.baseline.json':
        return False
    if any(p in {'node_modules', '__pycache__', '.pytest_cache', '.git', 'output', '.playwright-cli'} for p in parts):
        return False
    if name.endswith(('.tsbuildinfo', '.bak', '.tmp', '.log', '.map')):
        return False
    return True


def clean_definition(name: str, data: bytes) -> bytes:
    # Tracked module manifests may contain local observations; do not ship these.
    if name.startswith(('expand/global/', 'expand/share/', 'sense/')) and name.endswith('/module.yaml'):
        import yaml

        doc = yaml.safe_load(data.decode('utf-8-sig'))
        doc.pop('recent_update', None)
        doc['health'] = '异常'
        if doc['kind'] == 'expand':
            doc['input_open'] = False
        return dumps(doc).encode('utf-8')
    if name.startswith('cron/task_cron_system/') and name.endswith('.json'):
        doc = json.loads(data)
        for key in ('next_run_at', 'latest_run_at', 'status'):
            doc.pop(key, None)
        return json_bytes(doc)
    return data


def write_bundle(files: dict[str, bytes], release_version: str, path: Path, *, provenance=None) -> None:
    files = dict(sorted(files.items()))
    manifest = {'schema_version': 1, 'name': 'kemo-agent', 'version': version(release_version), 'files': {name: digest(content) for name, content in files.items()}}
    if provenance is not None:
        manifest['provenance'] = provenance
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        header = zipfile.ZipInfo('release-manifest.json', date_time=(2020, 1, 1, 0, 0, 0))
        header.create_system = 3
        header.external_attr = 0o100644 << 16
        archive.writestr(header, json_bytes(manifest), compress_type=zipfile.ZIP_DEFLATED)
        for name, content in sorted(files.items()):
            info = zipfile.ZipInfo('tree/' + relative(name), date_time=(2020, 1, 1, 0, 0, 0))
            info.create_system = 3
            executable = name.endswith('.sh') or name == 'deploy/deploy' or name in FD_EXECUTABLES
            info.external_attr = (0o100755 if executable else 0o100644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)
    data = path.read_bytes()
    parse_archive(data, release_version)
    path.with_name(path.name + '.sha256').write_text(digest(data) + '  ' + path.name + '\n', encoding='utf-8')


def stage_runtime(destination: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        if name in ('deploy/deploy.py', 'deploy/deploy.yaml') or name.startswith('deploy/core/'):
            path = destination / name.removeprefix('deploy/')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--out', type=Path, default=ROOT / 'deploy/artifacts')
    parser.add_argument('--include-untracked', action='store_true', help='Explicit development-only inclusion; publish from a committed checkout by default')
    parser.add_argument('--official', action='store_true', help='Enforce clean main or a matching main tag also during dry-run')
    parser.add_argument('--check-release', action='store_true',
                        help='Validate the selected release tree and report pending license reviews without writing a bundle')
    args = parser.parse_args(argv)
    try:
        root = args.repo.resolve()
        release_version = version(read_json(root / 'version.json')['version'])
        command = ['git', '-C', str(root), 'ls-files', '-z', '--cached']
        if args.include_untracked:
            command += ['--others', '--exclude-standard']
        names = set(filter(None, subprocess.check_output(command).decode('utf-8').split('\0')))
        dist = root / 'web/frontend/dist'
        if not (dist / 'index.html').is_file():
            raise DeployError('Build Web first: npm ci && npm run build in web/frontend')
        manifest = verify(root, release=True)
        if args.official or not (args.check_release or args.include_untracked):
            if args.include_untracked:
                raise DeployError('Official packaging cannot include untracked files')
            require_official(root, manifest)
        for folder in OUTPUTS:
            names.update(p.relative_to(root).as_posix() for p in (root / folder).rglob('*') if p.is_file())
        user_plugins = user_plugin_directories(root)
        files = {}
        for name in sorted(names):
            if not publishable(name, user_plugins=user_plugins):
                continue
            path = root / name
            no_links(path)
            if path.is_file():
                files[relative(name)] = clean_definition(name, path.read_bytes())
        # Derived metadata is generated from version.json, never maintained separately.
        package = read_json(root / 'deploy/npm/package.json')
        package.pop('private', None)
        package['version'] = release_version
        files['deploy/npm/package.json'] = json_bytes(package)
        missing = [name for name in ('deploy/deploy.py', 'deploy/core/cli.py') if name not in files]
        if missing:
            raise DeployError('Deployment files are not tracked yet. Commit first, or use --include-untracked for a local test')
        from vendor_simple import ASSETS

        native = 'run/infra/sqlite_simple/'
        suffixes = {'windows': 'dll', 'linux': 'so', 'darwin': 'dylib'}
        required_native = {native + target + '/libsimple.' + suffixes[target.split('-')[0]] for target in ASSETS}
        required_native.update(native + 'dict/' + name + '.utf8'
                               for name in ('jieba.dict', 'hmm_model', 'user.dict', 'idf', 'stop_words'))
        required_native.update(native + name for name in ('LICENSE.simple', 'LICENSE.cppjieba', 'README.md'))
        if missing := sorted(required_native - files.keys()):
            raise DeployError('Missing simple dependency files in release: ' + ', '.join(missing)
                              + '. Run python deploy/vendor_simple.py --all and include the files in Git.')
        if missing := sorted(FD_FILES - files.keys()):
            raise DeployError('Missing fd dependency files in release: ' + ', '.join(missing)
                              + '. Run python deploy/vendor_fd.py and include the files in Git.')
        pending = check_release_files(files, release_version, verify_only=args.check_release and not args.official)
        if args.check_release:
            print('Release license inputs match the source snapshot and built frontend.')
            if pending:
                print('Formal packaging is blocked by pending review: ' + ', '.join(pending))
            return 0
        out = args.out.resolve() / release_version
        no_links(out)
        if out.exists():
            raise DeployError(f'Output already exists; choose a new --out directory: {out}')
        out.mkdir(parents=True)
        archive = out / f'kemo-agent-release-{release_version}.zip'
        commit = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
        provenance = {
            'source_commit': commit, 'web_source_hash': manifest.get('source_hash'),
            'development': args.include_untracked,
        }
        if os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('GITHUB_SHA') == commit:
            provenance.update(build_run_id=os.environ.get('GITHUB_RUN_ID'),
                              build_run_attempt=os.environ.get('GITHUB_RUN_ATTEMPT'))
        write_bundle(files, release_version, archive, provenance=provenance)
        npm = out / 'npm'
        stage_runtime(npm / 'runtime', files)
        (npm / 'bin').mkdir(parents=True)
        (npm / 'package.json').write_bytes(json_bytes(package))
        (npm / 'bin/kemo.cjs').write_bytes((root / 'deploy/npm/bin/kemo.cjs').read_bytes())
        (npm / 'README.md').write_bytes((root / 'deploy/npm/README.md').read_bytes())
        shutil.copyfile(root / 'LICENSE', npm / 'LICENSE')
        shutil.copyfile(archive, npm / 'release.zip')
        docker = out / 'docker'
        stage_runtime(docker / 'runtime', files)
        for name in ('Dockerfile', 'entrypoint.py', 'healthcheck.py', '.dockerignore'):
            shutil.copyfile(root / 'deploy/docker' / name, docker / name)
        shutil.copyfile(archive, docker / 'release.zip')
        # Image build installs requirements from the SAME verified release.
        (docker / 'requirements.txt').write_bytes(files['requirements.txt'])
        print(f'Release {release_version}: {archive}')
        print(f'npm staging: {npm}\nDocker context: {docker}')
        print('No upload/publish performed. Inspect the archive before publishing.')
        return 0
    except (DeployError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f'Packaging failed: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
