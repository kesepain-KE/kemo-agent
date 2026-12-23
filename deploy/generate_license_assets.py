#!/usr/bin/env python3
"""Generate the offline notice snapshot from npm ci, a pip report, and the built frontend."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
from importlib import metadata
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from urllib.parse import urlsplit
from zipfile import ZipFile

from core.common import DeployError, json_bytes, no_links, read_json
from license_assets import DIST, INPUTS, NOTICES_PATH, SOURCES, checksum, lf, validate_snapshot
import vendor_fd
import vendor_simple

ROOT = Path(__file__).resolve().parent.parent
EVIDENCE = Path(__file__).resolve().with_name('license_sources')
TEXT_NAME = re.compile(r'^(licen[cs]es?|copying|copyright|notice|unlicense|ofl)($|[._-])', re.I)
MISSING = '尚未核实适用于当前版本的许可声明或正文。'
DEEPSEEK_ARCHIVE = 'provider/assets/deepseek_v4_tokenizer.zip'
DEEPSEEK_SHA = '8f00112b1fe10cde2b5b04e117894853fc854134160b7196087a90e212257441'
DEEPSEEK_SOURCE = 'https://github.com/deepseek-ai/deepseek-recipe/blob/935817c66f5d6e64838f419692545f06787e485f/static/tokenizers'
CPPJIEBA = '194c144d8b5ed1baf3190d07c5226e804454ab47'
LIBERATION_SOURCE = 'deploy/license_sources/fonts-liberation_1.07.4.orig.tar.gz'
LIBERATION_SHA = 'ad98b7498dc2992f7f0868f79b65ce4a720a3acdb63ab3f1f1cb6881117a5406'


def normalized(name: str) -> str:
    return re.sub('[^a-z0-9]+', '-', name.lower()).strip('-')


def link(value) -> str | None:
    value = value.get('url') if isinstance(value, dict) else value
    if not isinstance(value, str):
        return None
    value = value.removeprefix('git+')
    if value.startswith(('github:', 'git://github.com/')):
        value = 'https://github.com/' + value.split(':', 1)[1].removeprefix('//github.com/')
    elif re.fullmatch(r'[\w.-]+/[\w.-]+', value):
        value = 'https://github.com/' + value
    parts = urlsplit(value)
    if parts.scheme in ('http', 'https') and parts.hostname and not parts.username and not parts.password:
        return 'https://' + parts.netloc + parts.path.removesuffix('.git')
    return None


def evidence(name: str) -> bytes:
    return lf((EVIDENCE / name).read_bytes())


def split_texts(paths) -> tuple[list, list]:
    licenses, notices = [], []
    for name, file in sorted(paths, key=lambda item: item[0].casefold()):
        data = lf(file.read_bytes())
        (notices if file.name.lower().startswith('notice') else licenses).append((name, data))
    return licenses, notices


def component(source, name, version, raw, texts=(), notices=(), *, license=None, choice=None,
              repository=None, homepage=None, authors=(), description=None, paths=(), reason=None,
              evidence_urls=(), modified=False):
    # pip may read LF index metadata or CRLF wheel metadata for the same wheel.
    if source == 'python' and isinstance(raw, str):
        raw = raw.replace('\r\n', '\n')
    license = license or raw
    if not license or not texts:
        reason = reason or MISSING
    return {
        'name': name, 'version': version, 'license': license, 'license_expression_raw': raw, 'license_choice': choice,
        'source': source, 'repository': repository, 'homepage': homepage, 'authors': list(authors),
        'description': description, 'modified': modified, 'bundled_paths': sorted(paths),
        'evidence_urls': list(evidence_urls), 'review_status': 'pending' if reason else 'verified', 'review_reason': reason,
    }, texts, notices


def npm_closure(packages: dict, direct) -> set[str]:
    remaining = [('', name) for name in direct]
    visited = set()
    while remaining:
        location, name = remaining.pop()
        parents = (PurePosixPath(location), *PurePosixPath(location).parents)
        path = next((candidate for parent in parents if parent.name != 'node_modules'
                     and (candidate := (parent / 'node_modules' / name).as_posix()) in packages), None)
        if path is None:
            raise DeployError(f'Missing required npm dependency {name} from {location or "root"}')
        if path in visited:
            continue
        visited.add(path)
        row = packages[path]
        peers = [peer for peer in row.get('peerDependencies', {})
                 if not row.get('peerDependenciesMeta', {}).get(peer, {}).get('optional')]
        remaining.extend((path, name) for name in (*row.get('dependencies', {}), *peers)
                         if name not in row.get('optionalDependencies', {}))
    return visited


def npm_inventory(installed: Path):
    lock = read_json(ROOT / 'web/frontend/package-lock.json')
    project = read_json(ROOT / 'web/frontend/package.json')
    packages = lock['packages']
    if packages[''].get('dependencies') != project.get('dependencies'):
        raise DeployError('Frontend package.json production dependencies do not match the lock')
    closure = npm_closure(packages, project['dependencies'])
    required = {
        path for path, row in packages.items()
        if path and not any(row.get(flag) for flag in ('dev', 'optional', 'devOptional'))
    }
    if closure != required:
        raise DeployError('npm production closure differs from the lock classification: ' + ', '.join(sorted(closure ^ required)))
    rows, audit = [], []
    for path in sorted(closure):
        file = installed / path
        locked = packages[path]
        info = read_json(file / 'package.json')
        name, version = info['name'], info['version']
        if version != locked['version'] or name != locked.get('name', path.split('node_modules/')[-1]):
            raise DeployError(f'Installed npm package differs from lock: {path}')
        raw = info.get('license')
        texts, notices = split_texts((p.name, p) for p in file.iterdir() if p.is_file() and TEXT_NAME.match(p.name))
        urls = []
        display = raw
        if (name, version) in {('fastdom', '1.0.12'), ('strictdom', '1.0.1')} and not texts:
            readme = lf((file / 'README.md').read_bytes())
            match = re.search(rb'^## License[^\S\n]*\n([\s\S]+?)(?=^## |\Z)', readme, re.M)
            if match:
                texts = [('README.md (License)', match[1].lstrip(b'\n'))]
        if (name, version) == ('khroma', '2.1.0') and any(b'The MIT License' in content or b'MIT License' in content for _, content in texts):
            display = 'MIT'
        for package, pinned, filename, url in NPM_EVIDENCE:
            if (name, version) == (package, pinned):
                if not texts:
                    texts.append(('Upstream LICENSE', evidence(filename)))
                    urls.append(url)
                if name == 'unicode-emoji-modifier-base':
                    display = 'MIT AND Unicode-DFS-2016'
                    texts.append(('Unicode data terms (Unicode-DFS-2016)', evidence('unicode-dfs-2016')))
                    urls.append('https://www.unicode.org/Public/emoji/3.0/emoji-data.txt')
        author = info.get('author')
        author = author.get('name') if isinstance(author, dict) else author
        rows.append(component('npm', name, version, raw, texts, notices, license=display,
                              repository=link(info.get('repository')), homepage=link(info.get('homepage')),
                              authors=[author] if author else [], description=info.get('description'), evidence_urls=urls))
        audit.append({'path': path, 'name': name, 'version': version, 'license': raw,
                      'resolved': locked.get('resolved'), 'integrity': locked.get('integrity')})
    return rows, audit, {'lock_records': len(packages) - 1, 'direct': len(project['dependencies']),
                         'direct_dev': len(project['devDependencies']), 'production_paths': len(closure)}


NPM_EVIDENCE = (
    ('rehype-katex', '7.0.1', 'rehype-katex-license',
     'https://github.com/remarkjs/remark-math/blob/88a9497e1ede93b958237c85edbf5651faeca7af/license'),
    ('remark-math', '6.0.0', 'remark-math-license',
     'https://github.com/remarkjs/remark-math/blob/d5d0660b150810a535bbb07eac6cc96a4510aa24/license'),
    ('unicode-emoji-modifier-base', '1.0.0', 'unicode-emoji-license',
     'https://github.com/mathiasbynens/unicode-emoji-modifier-base/blob/16333bdecc0e399f18bedd00b36995f3399ac5ec/LICENSE-MIT.txt'),
)
PYTHON_REVIEWED = {('colorama', '0.4.6'): 'BSD-3-Clause', ('itsdangerous', '2.2.0'): 'BSD-3-Clause',
                   ('tavily-python', '0.7.27'): 'MIT', ('tiktoken', '0.14.0'): 'MIT',
                   ('tokenizers', '0.23.3'): 'Apache-2.0'}


def python_inventory(report: dict):
    env = report['environment']
    if env['python_full_version'] != '.'.join(map(str, sys.version_info[:3])) or env['sys_platform'] != sys.platform:
        raise DeployError('Run the generator with the Python interpreter that produced the pip report')
    rows = []
    installed = {normalized(dist.name): dist.version for dist in metadata.distributions()}
    resolved = {normalized(item['metadata']['name']): item['metadata']['version'] for item in report['install']}
    if not resolved or {name: ver for name, ver in installed.items() if name != 'pip'} != resolved:
        raise DeployError('pip report does not describe a clean runtime-only environment; reinstall requirements in a new venv')
    for item in report['install']:
        info = item['metadata']
        name, version = info['name'], info['version']
        dist = metadata.distribution(name)
        paths = [(file.as_posix().split('.dist-info/', 1)[-1].removeprefix('licenses/'), Path(file.locate()))
                 for file in (dist.files or ()) if '.dist-info/licenses/' in file.as_posix() or TEXT_NAME.match(file.name)]
        texts, notices = split_texts(paths)
        raw = info.get('license_expression') or info.get('license')
        display = PYTHON_REVIEWED.get((normalized(name), version), raw)
        if raw and display == raw and not re.fullmatch(r'[A-Za-z0-9.()+ -]+', raw):
            display = None
        urls = []
        if (name, version) == ('tokenizers', '0.23.3') and not texts:
            texts = [('Upstream LICENSE', evidence('tokenizers-license'))]
            urls.append('https://github.com/huggingface/tokenizers/blob/v0.23.3/LICENSE')
        links = {key.strip().lower(): link(url.strip()) for item in info.get('project_url', [])
                 if ',' in item for key, url in [item.split(',', 1)]}
        repository = next((links[key] for key in ('source', 'source code', 'repository', 'github', 'code') if links.get(key)), None)
        rows.append(component('python', name, version, raw, texts, notices, license=display or raw,
                              repository=repository, homepage=link(info.get('home_page')) or links.get('homepage'),
                              authors=[info['author']] if info.get('author') else [], description=info.get('summary'),
                              evidence_urls=urls, reason=MISSING if not display else None))
    resolution = 'range-resolved'
    if (env['python_version'], env['platform_system'], env['platform_machine']) == ('3.13', 'Windows', 'AMD64'):
        from release_lock import LOCK_PATH, render
        if render(report, (ROOT / 'requirements.txt').read_bytes()) != (ROOT / LOCK_PATH).read_text('utf-8'):
            raise DeployError('Reviewed Windows wheel lock does not match the pip report')
        resolution = 'windows-amd64-cp313-lock'
    return rows, {'resolution': resolution, 'version': env['python_full_version'],
                  'platform': env['platform_system'] + ' ' + env['platform_machine']}


def vendored_inventory(installed: Path):
    def root_text(name):
        return (Path(name).name, lf((ROOT / name).read_bytes()))

    def add(name, version, license, repository, paths, texts=(), **extra):
        return component('vendored', name, version, license, texts, repository=repository, paths=paths, **extra)

    native = 'run/infra/sqlite_simple/'
    extensions = {'windows': 'dll', 'linux': 'so', 'darwin': 'dylib'}
    libraries = [native + f'{target}/libsimple.{extensions[target.split("-")[0]]}' for target in vendor_simple.ASSETS]
    dictionaries = [native + 'dict/' + name + '.utf8' for name in ('jieba.dict', 'hmm_model', 'user.dict', 'idf', 'stop_words')]
    fd = vendor_fd.PREFIX + '/'
    archive = ROOT / DEEPSEEK_ARCHIVE
    if checksum(archive.read_bytes()) != 'sha256:' + DEEPSEEK_SHA:
        raise DeployError('DeepSeek archive changed; review exact bytes before refreshing the notice')
    with ZipFile(archive) as tokenizer:
        tokenizer_license = lf(tokenizer.read('deepseek_v4_tokenizer/LICENSE'))
    if checksum((ROOT / LIBERATION_SOURCE).read_bytes()) != 'sha256:' + LIBERATION_SHA:
        raise DeployError('Liberation Sans source archive does not match the reviewed 1.07.4 source')
    yield add('fd', vendor_fd.VERSION, 'MIT OR Apache-2.0', 'https://github.com/sharkdp/fd',
              sorted(set(vendor_fd.REQUIRED) - {fd + 'README.md', *(fd + file for file in vendor_fd.LICENSES)}),
              [root_text(fd + file) for file in vendor_fd.LICENSES])
    yield add('simple', vendor_simple.VERSION, 'MIT OR GPL-3.0-or-later', 'https://github.com/wangfenjin/simple',
              libraries, [root_text(native + 'LICENSE.simple')], choice='MIT')
    yield add('cppjieba', CPPJIEBA, 'MIT', f'https://github.com/yanyiwu/cppjieba/tree/{CPPJIEBA}',
              libraries + dictionaries, [root_text(native + 'LICENSE.cppjieba')],
              description='Dictionary line endings were normalized to LF.', modified=True)
    yield add('DeepSeek V4 tokenizer', 'sha256:' + DEEPSEEK_SHA, 'MIT',
              f'{DEEPSEEK_SOURCE}/v4/tokenizer.json', [DEEPSEEK_ARCHIVE], [('LICENSE', tokenizer_license)],
              description='Eight added-token entries were adjusted to preserve existing Kemo token counts.',
              modified=True, evidence_urls=[f'{DEEPSEEK_SOURCE}/README.md', f'{DEEPSEEK_SOURCE}/LICENSE'])

    pdf = installed / 'node_modules/pdfjs-dist'
    pdf_version = read_json(pdf / 'package.json')['version']
    pdf_source = f'https://github.com/mozilla/pdf.js/tree/v{pdf_version}/external/'
    copied_pdf = set()
    for name, folder, match, license, files, version, extra_paths, urls in (
        ('PDF.js CMaps', 'cmaps', '*.bcmap', 'BSD-3-Clause', ['LICENSE'], pdf_version, [], []),
        ('PDF.js Foxit fonts', 'standard_fonts', '*.pfb', 'BSD-3-Clause', ['LICENSE_FOXIT'], pdf_version, [], []),
        ('PDF.js Liberation Sans', 'standard_fonts', 'LiberationSans-*.ttf', 'GPL-2.0-only with Liberation font exception',
         ['LICENSE_LIBERATION'], '1.07.4', [LIBERATION_SOURCE],
         ['https://archive.debian.org/debian/pool/main/f/fonts-liberation/fonts-liberation_1.07.4.orig.tar.gz']),
        ('PDF.js JBIG2', 'wasm', 'jbig2.wasm', 'Apache-2.0 AND BSD-3-Clause', ['LICENSE_JBIG2', 'LICENSE_PDFJS_JBIG2'], pdf_version, [], []),
        ('PDF.js OpenJPEG', 'wasm', 'openjpeg.wasm', 'BSD-2-Clause', ['LICENSE_OPENJPEG', 'LICENSE_PDFJS_OPENJPEG'], pdf_version, [], []),
        ('PDF.js QCMS', 'wasm', 'qcms_bg.wasm', 'MIT', ['LICENSE_QCMS', 'LICENSE_PDFJS_QCMS'], pdf_version, [], []),
        ('PDF.js QuickJS', 'wasm', 'quickjs-eval.wasm', 'MIT', [], pdf_version, [], []),
    ):
        upstream = {'cmaps': 'bcmaps', 'standard_fonts': folder}.get(folder, name.split()[-1].lower())
        paths = []
        for file in sorted((pdf / folder).glob(match)):
            path = f'{DIST}/pdfjs/{folder}/{file.name}'
            if file.read_bytes() != (ROOT / path).read_bytes():
                raise DeployError(f'Built PDF.js asset differs from installed package: {path}')
            paths.append(path)
        if not paths:
            raise DeployError(f'Cannot find installed {name} assets')
        copied_pdf.update(paths)
        texts = [(file, lf((pdf / folder / file).read_bytes())) for file in files]
        if name == 'PDF.js QuickJS':
            if pdf_version != '6.4.299':
                raise DeployError('Review QuickJS license evidence for this PDF.js version')
            texts = [(file, evidence(file)) for file in ('bellard-quickjs-license', 'mozilla-quickjs-license')]
        yield add(name, version, license, pdf_source + upstream, paths + extra_paths, texts, evidence_urls=urls)
    actual_pdf = {file.relative_to(ROOT).as_posix() for file in (ROOT / DIST / 'pdfjs').glob('*/*') if file.is_file()}
    if copied_pdf != actual_pdf:
        raise DeployError('Unreviewed PDF.js assets: ' + ', '.join(sorted(copied_pdf ^ actual_pdf)))

    katex = installed / 'node_modules/katex'
    katex_version = read_json(katex / 'package.json')['version']
    if katex_version != '0.19.1':
        raise DeployError('Review font license evidence for this KaTeX version')
    fonts = sorted(file for file in (ROOT / DIST / 'assets').glob('KaTeX*')
                   if file.suffix in ('.ttf', '.woff', '.woff2'))
    upstream = {checksum(file.read_bytes()) for file in (katex / 'dist/fonts').iterdir() if file.is_file()}
    if not fonts or any(checksum(file.read_bytes()) not in upstream for file in fonts):
        raise DeployError(f'KaTeX fonts in dist do not match the installed KaTeX release: {len(fonts)} built, {len(upstream)} upstream')
    yield add('KaTeX fonts', katex_version, 'OFL-1.1', f'https://github.com/KaTeX/KaTeX/tree/v{katex_version}/fonts',
              [file.relative_to(ROOT).as_posix() for file in fonts], [('Font metadata and OFL-1.1', evidence('katex-fonts-ofl'))],
              evidence_urls=['https://openfontlicense.org/documents/OFL.txt'])


def snapshot(entries, versions, npm_summary):
    documents = {}
    rows = []
    paths = set()
    names = Counter((row['source'], normalized(row['name'])) for row, _, _ in entries)
    for row, texts, notices in entries:
        source, name = row['source'], normalized(row['name'])
        key = f'{source}-{name}'
        if names[source, name] > 1:
            key += '-' + normalized(row['version'])
        row['id'] = key
        rows.append(row)
        paths.update(row['bundled_paths'])
        for kind, suffix, content in (('license', '', texts), ('notice', '-notice', notices)):
            path = f'texts/{key}{suffix}.txt' if content else None
            row[f'{kind}_text_file'] = path
            row[f'{kind}_text_sha256'] = None
            if path:
                if not all(text.strip() for _, text in content):
                    raise DeployError(f'Empty upstream document for {key}')
                upstream = row['repository'] or row['homepage']
                header = [f'Component: {row["name"]}', f'Version: {row["version"]}',
                          f'License: {row["license"] or "Pending review"}']
                if upstream:
                    header.append(f'Source: {upstream}')
                heading = 'NOTICE' if kind == 'notice' else 'COPYRIGHT AND LICENSE TEXT'
                body = ['\n'.join([*header, '', '=' * 64, heading, '=' * 64, '']).encode('utf-8')]
                body.extend(f'\n===== {name} =====\n'.encode('utf-8') + text + b'\n' for name, text in content)
                documents[path] = b''.join(body)
                row[f'{kind}_text_sha256'] = checksum(documents[path])
    rows.sort(key=lambda row: (SOURCES.index(row['source']), row['id']))
    pending = [row['id'] for row in rows if row['review_status'] == 'pending']
    documents.update({
        'components.json': json_bytes({'schema_version': 1, 'components': rows}),
        'project-license.txt': lf((ROOT / 'LICENSE').read_bytes()),
        'third-party-notices.txt': lf((ROOT / NOTICES_PATH).read_bytes()),
    })
    counts = Counter(row['source'] for row in rows)
    if pending:
        raise DeployError('Missing reviewed license evidence: ' + ', '.join(pending))
    manifest = {
        'schema_version': 1, 'project': 'kemo-agent', 'project_version': read_json(ROOT / 'version.json')['version'],
        'project_license': 'Apache-2.0', 'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        'source_head': subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip(),
        'generator': 'deploy/generate_license_assets.py',
        'inputs': {name: checksum(lf((ROOT / name).read_bytes())) for name in INPUTS},
        'npm_inventory': npm_summary, 'python_environment': versions,
        'counts': {**{source: counts[source] for source in SOURCES}, 'total': len(rows), 'pending_review': len(pending)},
        'pending_review': pending, 'files': {name: checksum(documents[name]) for name in
                                           ('components.json', 'project-license.txt', 'third-party-notices.txt')},
        'bundled_assets': {path: checksum((ROOT / path).read_bytes()) for path in sorted(paths)},
    }
    documents['manifest.json'] = json_bytes(manifest)
    validate_snapshot(documents)
    return documents, manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--npm-root', type=Path, required=True)
    parser.add_argument('--pip-report', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True, help='new output directory; an existing snapshot is not overwritten')
    parser.add_argument('--npm-report', type=Path, help='optional audit output, outside published files')
    args = parser.parse_args()
    try:
        no_links(args.out)
        npm, audit, npm_summary = npm_inventory(args.npm_root)
        python, versions = python_inventory(read_json(args.pip_report))
        documents, manifest = snapshot([*npm, *python, *vendored_inventory(args.npm_root)], versions, npm_summary)
        args.out.mkdir(parents=True, exist_ok=False)
        for name, data in documents.items():
            path = args.out / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        if args.npm_report:
            with args.npm_report.open('xb') as file:
                file.write(json_bytes(audit))
        print(json.dumps(manifest['counts'], ensure_ascii=False))
        print('npm production closure: ' + json.dumps(npm_summary))
        if manifest['pending_review']:
            print('Pending (not releasable): ' + ', '.join(manifest['pending_review']))
        return 0
    except (DeployError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f'License generation failed: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
