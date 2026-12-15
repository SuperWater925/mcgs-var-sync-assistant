"""Read-only check of the installed source against the public main branch."""
import hashlib
import os
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from check_repository import MANIFEST, file_manifest, package_files


REPOSITORY = os.environ.get('MCGS_RELEASE_REPOSITORY', '').strip()
if REPOSITORY and not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+', REPOSITORY):
    raise ValueError('MCGS_RELEASE_REPOSITORY must be owner/repository')
RELEASE_TAG = 'v2026.12.12-engineering-update'
WEB = 'https://github.com/' + REPOSITORY
API = 'https://api.github.com/repos/' + REPOSITORY


def github(path):
    if not REPOSITORY:
        raise ValueError('No release repository configured. Set MCGS_RELEASE_REPOSITORY to opt in.')
    request = Request(API + path, headers={'Accept': 'application/vnd.github+json',
                                          'User-Agent': 'mcgs-engineering-update-check'})
    with urlopen(request, timeout=5) as response:
        return json.load(response)


def git_blob(data):
    return hashlib.sha1(b'blob ' + str(len(data)).encode('ascii') + b'\0' + data).hexdigest()


def sha(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40}', value):
        raise ValueError('Invalid Git object ID')
    return value


def git(root, *args):
    try:
        result = subprocess.run(['git', '-C', str(root), *args], capture_output=True,
                                encoding='utf-8', errors='replace', timeout=4)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def archive_base(root, head, local_blob, fetch):
    # Source ZIPs have no .git. A release label or bundle pointer alone does
    # not prove which files the user has, so verify its published manifest.
    pointer = root / 'turnkey-location.json'
    hints = [RELEASE_TAG]
    if pointer.is_file():
        try:
            location = json.loads(pointer.read_bytes())
            from turnkey_bundle import pointer_root
            metadata = json.loads((pointer_root(pointer, location['bundle_root']) / 'bundle.json').read_bytes())
            if metadata.get('source_commit'):
                hints.insert(0, sha(metadata['source_commit']))
        except (OSError, ValueError, KeyError, TypeError):
            pass

    checked = {head}

    def matches(commit):
        if commit in checked:
            return False
        checked.add(commit)
        return sha(fetch(f'/contents/{MANIFEST}?ref={commit}')['sha']) == local_blob

    for ref in hints:
        try:
            commit = sha(fetch('/commits/' + ref)['sha'])
            if matches(commit):
                return commit
        except HTTPError as error:
            if error.code not in (404, 422):
                raise

    history = fetch(f'/commits?sha={head}&path={MANIFEST}&per_page=10')
    for entry in history[:10]:
        commit = sha(entry['sha'])
        if matches(commit):
            return commit
    return None


def check_update(root, fetch=github):
    root = Path(root).resolve()
    try:
        head = sha(fetch('/commits/main')['sha'])
    except (OSError, URLError, ValueError, KeyError, TypeError) as error:
        return {'status': 'unavailable', 'reason': str(error)}
    result = {'remote_commit': head, 'remote_url': WEB + '/commit/' + head}
    try:
        raw = (root / MANIFEST).read_bytes()
        if json.loads(raw) != file_manifest(root, package_files(root)):
            return {**result, 'status': 'unknown', 'reason': 'Local files differ from the package manifest'}
    except (OSError, ValueError, TypeError) as error:
        return {**result, 'status': 'unknown', 'reason': str(error)}

    try:
        local_blob = git_blob(raw)
        local = None
        if (root / '.git').exists() and git(root, 'rev-parse', 'HEAD:' + MANIFEST) == local_blob:
            local = git(root, 'rev-parse', 'HEAD')
        if local == head or sha(fetch(f'/contents/{MANIFEST}?ref={head}')['sha']) == local_blob:
            return {**result, 'status': 'current'}
        if local:
            if git(root, 'merge-base', '--is-ancestor', head, local) is not None:
                return {**result, 'status': 'local_newer', 'local_commit': local}
        else:
            local = archive_base(root, head, local_blob, fetch)
        if not local:
            return {**result, 'status': 'unknown', 'reason': 'No matching published baseline found'}
        local = sha(local)
        compare = f'{local}...{head}'
        result.update(local_commit=local, compare_url=WEB + '/compare/' + compare)
        comparison = fetch('/compare/' + compare)
        status = {'ahead': 'updated', 'behind': 'local_newer', 'diverged': 'diverged',
                  'identical': 'current'}[comparison['status']]
        if status == 'updated':
            result['changes'] = [entry['commit']['message'].splitlines()[0]
                                 for entry in comparison['commits'] if entry['commit']['message'].strip()]
            result['total_commits'] = comparison.get('total_commits', len(result['changes']))
        return {**result, 'status': status}
    except HTTPError as error:
        return {**result, 'status': 'unknown' if error.code in (404, 422) else 'unavailable',
                'reason': str(error)}
    except (OSError, URLError, ValueError, KeyError, TypeError) as error:
        return {**result, 'status': 'unavailable', 'reason': str(error)}


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    print(json.dumps(check_update(Path(__file__).resolve().parents[1]), ensure_ascii=False, indent=2))
