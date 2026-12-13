#!/usr/bin/env python3
"""Reproducibly vendor audited local VSIX files into a packaged Code Offline app.

No third-party binary is committed to the source repository. Download occurs
only on the CI build runner, before packaging. 'verify' is strictly offline.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import zipfile

ROOT = Path(__file__).resolve().parent
LOCK = ROOT / 'bundled-extensions.lock.json'
HELM_ID = 'helm-ls.helm-ls'
KUBE_ID = 'ms-kubernetes-tools.vscode-kubernetes-tools'
HELM_RELEASE = 'https://github.com/mrjosh/helm-ls/releases/download/'
PLATFORMS = {
    'linux-x64': 'helm_ls_linux_amd64',
    'darwin-x64': 'helm_ls_darwin_amd64',
    'darwin-arm64': 'helm_ls_darwin_arm64',
}
MAX_FILE = 200 * 1024 * 1024
MAX_TOTAL = 650 * 1024 * 1024
MAX_ENTRIES = 60000
SHA_RE = re.compile(r'^[0-9a-f]{64}$')
TOKEN_RE = re.compile(r'^[a-zA-Z0-9_.-]+$')


def required(cond, message):
    if not cond:
        raise RuntimeError(message)


def load_lock(platform):
    required(platform in PLATFORMS, 'Unsupported target platform: ' + platform)
    lock = json.loads(LOCK.read_text(encoding='utf-8'))
    required(lock['schema'] == 1 and lock['source'] == 'https://open-vsx.org/api', 'Invalid lock manifest')
    entries = lock['extensions']
    ids = [x['id'].lower() for x in entries]
    required(len(ids) == len(set(ids)) == 14 and {HELM_ID, KUBE_ID} <= set(ids), 'Duplicate or missing locked extensions')
    for entry in entries:
        ext_id, version = entry['id'], entry['version']
        required(re.fullmatch(r'[a-zA-Z0-9_.-]+\.[a-zA-Z0-9_.-]+', ext_id) is not None, 'Invalid extension id')
        required(TOKEN_RE.fullmatch(version) is not None, 'Invalid version')
        required(entry['license'] in ('MIT', 'EPL-2.0', 'MPL-2.0', 'Apache-2.0'), 'Unreviewed extension license')
        variant = platform if platform in entry['variants'] else 'universal'
        required(SHA_RE.fullmatch(entry['variants'].get(variant, '')) is not None, 'Missing pinned SHA256: ' + ext_id)
    server = lock['helmServer']
    required(re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', server['version']) is not None, 'Invalid Helm server version')
    required(server['license'] == 'MIT' and server['variants'].keys() == PLATFORMS.keys(), 'Invalid Helm server lock')
    for target, asset in PLATFORMS.items():
        pin = server['variants'][target]
        required(pin['asset'] == asset and SHA_RE.fullmatch(pin['sha256']), 'Invalid Helm asset pin: ' + target)
    return entries, {'version': server['version'], **server['variants'][platform]}


def archive_url(entry, variant):
    publisher, name = entry['id'].split('.', 1)
    version = entry['version']
    segment = '' if variant == 'universal' else variant + '/'
    suffix = '' if variant == 'universal' else '@' + variant
    filename = entry['id'] + '-' + version + suffix + '.vsix'
    return f'https://open-vsx.org/api/{publisher}/{name}/{segment}{version}/file/{filename}'


def fetch_file(url, expected_hash, output):
    if url.startswith(HELM_RELEASE):
        hosts = {'github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'}
    else:
        required(url.startswith('https://open-vsx.org/api/'), 'Download host is not allowlisted')
        hosts = {'open-vsx.org', 'openvsx.eclipsecontent.org'}
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'CodeOffline-Build/1.0'})
            with urllib.request.urlopen(request, timeout=75) as response, output.open('wb') as target:
                destination = urlsplit(response.geturl())
                required(destination.scheme == 'https' and destination.hostname in hosts, 'Unsafe redirect during bundled asset download')
                digest = hashlib.sha256()
                total = 0
                while True:
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    total += len(block)
                    required(total <= MAX_FILE, 'Bundled asset too large')
                    digest.update(block)
                    target.write(block)
            required(total > 0 and digest.hexdigest() == expected_hash, 'SHA256 mismatch: ' + url)
            return
        except (OSError, urllib.error.URLError) as exc:
            if attempt == 2:
                raise RuntimeError('Bundled asset download failed after 3 attempts: ' + url) from exc
            time.sleep(2 ** attempt)


def package_manifest(zf, entry):
    required('extension/package.json' in zf.namelist(), 'Missing extension/package.json')
    manifest = json.loads(zf.read('extension/package.json'))
    actual_id = str(manifest.get('publisher', '')) + '.' + str(manifest.get('name', ''))
    required(actual_id.lower() == entry['id'].lower(), 'Wrong publisher/name: ' + actual_id)
    required(manifest.get('version') == entry['version'], 'Wrong VSIX version')
    required('engines' in manifest and 'vscode' in manifest['engines'], 'VS Code engines missing')
    return manifest


def extract(zf, dest):
    archive_size = 0
    included = []
    for item in zf.infolist():
        posix = PurePosixPath(item.filename)
        required(not posix.is_absolute() and '..' not in posix.parts and '\\' not in item.filename, 'Unsafe VSIX ZIP path')
        if not posix.parts or posix.parts[0] != 'extension':
            continue
        if len(posix.parts) == 1:
            continue
        included.append((item, Path(*posix.parts[1:])))
        mode = (item.external_attr >> 16)
        required(stat.S_IFMT(mode) not in (stat.S_IFLNK, stat.S_IFCHR, stat.S_IFBLK), 'Symlink/device in VSIX')
        archive_size += item.file_size
        required(item.file_size <= MAX_FILE and archive_size <= MAX_TOTAL, 'Uncompressed VSIX too large')
    required(len(zf.infolist()) <= MAX_ENTRIES and included, 'Too many or no VSIX entries')
    for info, name in included:
        path = dest / name
        if info.is_dir():
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            required(not path.exists(), 'Duplicate VSIX file name: ' + str(name))
            with zf.open(info) as source, path.open('wb') as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
            mode = info.external_attr >> 16
            path.chmod(0o755 if mode & 0o111 else 0o644)


def helm_client_profile(target):
    # This boundary is tied to the SHA256-pinned extension. Fail the build
    # rather than silently accepting a new runtime download path on upgrade.
    client = target / 'dist/extension.js'
    js = client.read_text(encoding='utf-8')
    start = 'const n=await C("helm_ls");if(n)return n;try{return await y(e,function(){'
    end = '},t.isExecutableOnPath=C;'
    required(js.count(start) == 1 and js.count(end) == 1, 'Unrecognized Helm VSIX bootstrap')
    left = js.index(start)
    right = js.index(end, left)
    replacement = 'return c.default.join(e.extensionPath,"bin","helm_ls");'
    client.write_text(js[:left] + replacement + js[right:], encoding='utf-8')
    manifest = target / 'package.json'
    data = json.loads(manifest.read_text(encoding='utf-8'))
    # Kubernetes contributes the Helm language/grammar statically. The pinned
    # Helm client only uses VS Code APIs and does not call Kubernetes exports.
    # A hard activation dependency makes offline completion wait for tools
    # (or fail) even though grammar registration does not require activation.
    required(data.get('extensionDependencies') == [KUBE_ID], 'Unexpected upstream Helm dependencies')
    required(KUBE_ID not in js and 'extensions.getExtension' not in js, 'Helm client may need Kubernetes at runtime')
    del data['extensionDependencies']
    settings = data['contributes']['configuration']['properties']
    settings['helm-ls.path']['description'] = (
        'Optional path to a local helm_ls binary. Code Offline uses the bundled binary by default.'
    )
    yamlls = settings['helm-ls.yamlls']['default']['config']
    # The upstream Kubernetes shorthand and schema store resolve external URLs.
    # Users may still point the YAML server at local schemas.
    yamlls['schemas'] = {}
    yamlls['schemaStore'] = {'enable': False}
    manifest.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')


def install_helm_server(target, pin, work):
    server = target / 'bin/helm_ls'
    server.parent.mkdir(exist_ok=True)
    required(not server.exists(), 'Unexpected Helm executable in original VSIX')
    staged = work / 'helm_ls'
    fetch_file(HELM_RELEASE + pin['version'] + '/' + pin['asset'], pin['sha256'], staged)
    shutil.move(staged, server)
    server.chmod(0o755)
    shutil.copyfile(ROOT / 'helm-ls.LICENSE', target / 'bin/helm-ls.LICENSE')
    helm_client_profile(target)


def check_installation(app, platform, entries, helm):
    ext_dir = app / 'extensions'
    count = 0
    for entry in entries:
        path = ext_dir / entry['id'].lower() / 'package.json'
        required(path.is_file(), 'Bundled extension missing: ' + entry['id'])
        manifest = json.loads(path.read_text(encoding='utf-8'))
        actual = str(manifest.get('publisher', '')) + '.' + str(manifest.get('name', ''))
        required(actual.lower() == entry['id'].lower(), 'Unexpected bundled identity: ' + entry['id'])
        required(manifest.get('version') == entry['version'], 'Bundled version mismatch: ' + entry['id'])
        if entry['id'].lower() == HELM_ID:
            required(not manifest.get('extensionDependencies'), 'Helm activation must be independent of Kubernetes Tools')
        if entry['id'].lower() == KUBE_ID:
            required(manifest.get('extensionDependencies') == ['redhat.vscode-yaml'], 'Unexpected Kubernetes VSIX dependencies')
            contributes = manifest['contributes']
            expected = '**/templates/*.yaml'
            required(any(x.get('id') == 'helm' and expected in x.get('filenamePatterns', [])
                         for x in contributes.get('languages', [])), 'Missing static Helm language registration')
            required(any(x.get('language') == 'helm' and (path.parent / x['path']).is_file()
                         for x in contributes.get('grammars', [])), 'Missing static Helm grammar')
        count += 1
    target = ext_dir / HELM_ID
    server = target / 'bin/helm_ls'
    required(server.is_file() and os.access(server, os.X_OK), 'Bundled Helm server not executable')
    with server.open('rb') as binary:
        required(hashlib.file_digest(binary, 'sha256').hexdigest() == helm['sha256'], 'Bundled Helm server checksum mismatch')
    required((target / 'bin/helm-ls.LICENSE').is_file(), 'Missing Helm server license')
    client = (target / 'dist/extension.js').read_text(encoding='utf-8')
    required('return c.default.join(e.extensionPath,"bin","helm_ls");' in client, 'Missing offline Helm bootstrap')
    marker = ext_dir / 'code-offline-extensions.json'
    required(marker.is_file(), 'Missing bundled VSIX attestation')
    data = json.loads(marker.read_text(encoding='utf-8'))
    required(data['platform'] == platform and data.get('helmServer') == helm and data['extensions'] == [
        {'id': e['id'], 'version': e['version'], 'sha256': e['variants'].get(platform, e['variants'].get('universal'))}
        for e in entries
    ], 'VSIX build attestation mismatch')
    print(f'Verified {count} bundled extensions for {platform} in {app}')


def install(app, platform, entries, helm):
    ext_dir = app / 'extensions'
    required(ext_dir.is_dir(), 'No packaged built-in extensions directory: ' + str(ext_dir))
    with tempfile.TemporaryDirectory(prefix='code-offline-vsix-') as work:
        for entry in entries:
            variant = platform if platform in entry['variants'] else 'universal'
            sha = entry['variants'][variant]
            url = archive_url(entry, variant)
            archive = Path(work) / (entry['id'] + '.vsix')
            print(f'Downloading {entry["id"]} {entry["version"]} [{variant}]', flush=True)
            fetch_file(url, sha, archive)
            target = ext_dir / entry['id'].lower()
            required(not target.exists(), 'Duplicate bundled extension: ' + entry['id'])
            target.mkdir()
            with zipfile.ZipFile(archive) as zf:
                package_manifest(zf, entry)
                extract(zf, target)
            if entry['id'].lower() == HELM_ID:
                install_helm_server(target, helm, Path(work))
            archive.unlink()
            print('Installed ' + entry['id'] + ', pinned SHA256 ' + sha, flush=True)
    marker = {'platform': platform, 'helmServer': helm, 'extensions': [
        {'id': e['id'], 'version': e['version'], 'sha256': e['variants'].get(platform, e['variants'].get('universal'))}
        for e in entries
    ]}
    (ext_dir / 'code-offline-extensions.json').write_text(json.dumps(marker, indent=2) + '\n', encoding='utf-8')
    check_installation(app, platform, entries, helm)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['install', 'verify'])
    parser.add_argument('--app', required=True, type=Path)
    parser.add_argument('--platform', required=True)
    args = parser.parse_args()
    try:
        entries, helm = load_lock(args.platform)
        if args.action == 'install':
            install(args.app.resolve(), args.platform, entries, helm)
        else:
            check_installation(args.app.resolve(), args.platform, entries, helm)
    except Exception as exc:
        print('Code Offline VSIX error: ' + str(exc), file=sys.stderr)
        sys.exit(1)
