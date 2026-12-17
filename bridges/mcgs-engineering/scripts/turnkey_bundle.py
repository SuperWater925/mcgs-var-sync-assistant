"""Locate or fetch a complete release without compiling or installing software.

The source skill can live in any agent's skill directory. Complete releases
are cached outside that directory and shared through a small location pointer.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import sys
import time
import urllib.error
import urllib.request
import uuid
import zipfile

REPOSITORY = os.environ.get('MCGS_RELEASE_REPOSITORY', '').strip()
if REPOSITORY and not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+', REPOSITORY):
    raise ValueError('MCGS_RELEASE_REPOSITORY must be owner/repository')
RELEASES_URL = 'https://github.com/' + REPOSITORY + '/releases/latest'
API_RELEASE = 'https://api.github.com/repos/' + REPOSITORY + '/releases/latest'
SCHEMA = 'mcgs-turnkey-bundle/v1'
RESERVED = {'CON', 'PRN', 'AUX', 'NUL', 'CLOCK$'} | {
    prefix + str(number) for prefix in ('COM', 'LPT') for number in range(1, 10)}


class BundleUnavailable(ValueError):
    def __init__(self, reason, **details):
        self.report = {
            'status': 'complete_bundle_unavailable', 'reason': reason,
            'download_available': bool(REPOSITORY), 'manual_url': RELEASES_URL if REPOSITORY else None,
            'recovery_command': 'run.ps1 turnkey fetch-bundle',
            'software_reinstallation_required': False,
            'source_engine_rebuild_required': False,
            **details,
        }
        super().__init__(reason)


def _read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def _sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def default_cache():
    parent = Path(os.environ.get('LOCALAPPDATA') or (Path.home() / 'AppData/Local'))
    return parent / 'mcgs-engineering/bundles'


def _remember(root, metadata, cache, archive_sha256=None):
    pointer = {'schema': 1, 'bundle_root': str(root), 'release': metadata['release'],
               'receiver_compilation_required': False}
    if not archive_sha256 and (cache / 'current.json').is_file():
        try:
            previous = _read(cache / 'current.json')
            if Path(previous['bundle_root']).resolve() == root.resolve():
                pointer.update({key: previous[key] for key in ('archive_sha256', 'verified_at') if key in previous})
        except (OSError, ValueError, TypeError, KeyError):
            pass
    if archive_sha256:
        pointer['archive_sha256'] = archive_sha256
        pointer['verified_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    _write(cache / 'current.json', pointer)
    shared = default_cache().resolve()
    if shared != cache.resolve():
        # A short/custom body directory still has a normal per-user discovery
        # record, so subsequent run.ps1 commands find the same runtime.
        _write(shared / 'current.json', pointer)
    return pointer


def _relative(value):
    if not isinstance(value, str) or not value or '\\' in value or '\x00' in value:
        raise ValueError('Archive/manifest path must use nonempty relative slash components')
    windows = PureWindowsPath(value)
    parts = value.rstrip('/').split('/')
    if windows.drive or windows.root or PurePosixPath(value).is_absolute():
        raise ValueError('Archive/manifest path is absolute')
    for part in parts:
        if not part or part in ('.', '..') or part.endswith((' ', '.')) or ':' in part:
            raise ValueError('Archive/manifest path has a Windows alias or traversal component')
        if any(character in part for character in '<>"|?*') or any(ord(character) < 32 for character in part):
            raise ValueError('Archive/manifest path has an invalid Windows component')
        if part.split('.', 1)[0].upper() in RESERVED:
            raise ValueError('Archive/manifest path has a reserved Windows component')
    return parts


def _inside(root, relative):
    parts = _relative(relative)
    target = Path(root).joinpath(*parts).resolve()
    if not target.is_relative_to(Path(root).resolve()):
        raise ValueError('Archive/manifest path escapes its selected root')
    return target


# Paths describe the data layout; the publisher supplies the checksums for
# this particular build. No execution capability follows from a hash match.
_PRO_INPUTS = {
    'source_manifest_sha256': 'delivery/source/source-and-dependency-manifest.json',
    'source_catalog_sha256': 'abi-adapter/catalogs/source-addresses.json',
}


def is_portable(info):
    return info.get('portable') is True


def _plain(path, *, directory=False):
    path = Path(path).resolve(strict=True)
    if ':' in str(path)[len(path.drive):] or not (path.is_dir() if directory else path.is_file()):
        raise ValueError('Unexpected bundle component type')
    return path


def pointer_root(pointer_file, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Expected a non-empty bundle_root')
    if Path(value).is_absolute():
        return _plain(value, directory=True)
    # Unlike ZIP member names, pointer paths may include redundant dot
    # components. Normalize first and check the resolved containment below.
    normalized = os.path.normpath(value.replace('\\', '/')).replace('\\', '/')
    parts = _relative(normalized)
    skill = Path(pointer_file).parent.resolve(strict=True)
    _inside(skill, Path(pointer_file).name)
    root = _plain(skill.joinpath(*parts), directory=True)
    if root == skill or not root.is_relative_to(skill):
        raise ValueError('Portable bundle link or junction lies outside the pointer directory')
    return root


def skill_directory(root, info):
    if not is_portable(info):
        return _inside(root, info['skill_directory'])
    root = _plain(root, directory=True)
    for parent in root.parents:
        pointer = parent / 'turnkey-location.json'
        if os.path.lexists(pointer):
            if pointer_root(pointer, _read(_plain(pointer))['bundle_root']) == root:
                return parent
            break
    raise ValueError('Missing or mismatched portable skill pointer')


def python_executable(root, info):
    if not is_portable(info):
        return _inside(root, info['python'])
    # The launcher selects the outer embedded interpreter. Keep its isolated
    # module search path and never look up a different Python on PATH.
    return Path(sys.executable).resolve(strict=True)


def powershell_executable(root, info):
    if not is_portable(info):
        return _inside(root, info['powershell'])
    if os.environ.get('MCGS_PWSH'):
        return Path(os.environ['MCGS_PWSH'])
    for name in ('pwsh.exe', 'pwsh', 'powershell.exe'):
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    if os.environ.get('SystemRoot'):
        system = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        if system.is_file():
            return system
    raise ValueError('Windows PowerShell or PowerShell 7 is required for the ACE tools')


def _verified_pro_pack(stage):
    """Return authenticated member names only. Never load code from the selected bundle."""
    archive = stage / 'pro-source-pack.zip'
    if not os.path.lexists(archive):
        return None
    _inside(stage, archive.name)
    raw = _inside(stage, 'source-and-dependency-manifest.json').read_bytes()
    # The verifier belongs to this script tree. The pointer supplies data only.
    script = _plain(Path(__file__).absolute().parents[1] /
                    'assets/pro-native-bridge/portable-engine/portable_support.py')
    spec = importlib.util.spec_from_file_location('_mcgs_verified_pro_support', script)
    if not spec or not spec.loader:
        raise ValueError('Missing portable Pro source verifier')
    support = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(support)
    manifest = json.loads(raw)
    apply_public_proofs(stage, manifest)
    return frozenset(support.verified_source_files(stage, manifest))


def apply_public_proofs(stage, manifest):
    # Preserve the original manifest bound to the precompiled engine. Only
    # declared JSON evidence can have a sanitized public representation.
    index = _inside(stage, 'pro-source-public.json')
    if not index.exists():
        return
    mapping = _read(index)
    if (mapping.get('schema') != 'mcgs-public-proof/v1'
            or mapping.get('source_manifest_sha256') != _sha(_inside(stage, 'source-and-dependency-manifest.json'))):
        raise ValueError('Public evidence index belongs to another source manifest')
    evidence = {'artifacts/' + r['task_relative_file']: r for r in manifest['owned_artifacts']}
    seen = set()
    for entry in mapping['files']:
        name, origin, public = entry['path'], entry['origin_sha256'], entry['sha256']
        row = evidence.get(name)
        if (name in seen or not row or not name.lower().endswith('.json')
                or not all(re.fullmatch('[0-9a-f]{64}', d) for d in (origin, public))):
            raise ValueError('Invalid public evidence record')
        seen.add(name)
        if row['sha256'] == public and origin in row.get('origin_sha256_aliases', []):
            continue
        if row['sha256'] != origin:
            raise ValueError('Unexpected public evidence origin')
        row.setdefault('origin_sha256_aliases', []).append(origin)
        row['sha256'] = public


def _component_fields(record, required):
    """A case-folded key is not a substitute for the field used by the loader."""
    if (not isinstance(record, dict) or not set(required).issubset(record)
            or any(key != key.lower() and key.casefold() in required for key in record)):
        raise ValueError('Missing or noncanonical component manifest field')
    for key in required:
        if key.endswith('sha256') and (not isinstance(record[key], str)
                                        or not re.fullmatch('[0-9a-f]{64}', record[key])):
            raise ValueError('Expected lowercase SHA-256 for ' + key)


def _transport(root, info):
    folder = _inside(root, info['bridge_artifacts'])
    inventory = _read(_inside(folder, 'portable-bridge-manifest.json'))
    _component_fields(inventory, ('contract', 'identity', 'artifacts'))
    identity = inventory['identity']
    _component_fields(identity, ('release', 'client_file', 'bridge_file', 'hook_file'))
    if not isinstance(inventory['artifacts'], list):
        raise ValueError('Invalid transport inventory')
    if not inventory.get('contract') or identity['release'] != inventory['contract']:
        raise ValueError('Inconsistent transport contract')
    components = {}
    for row in inventory['artifacts']:
        _component_fields(row, ('file', 'sha256'))
        name = row['file']
        if not isinstance(name, str):
            raise ValueError('Invalid transport artifact name')
        # Legacy external descriptors omit schema and lengths. Every v1
        # artifact must pass the exact checks used by materialize().
        if 'schema' in inventory or any(key.casefold() == 'bytes' for key in row):
            _component_fields(row, ('bytes',))
            if type(row['bytes']) is not int or row['bytes'] != _inside(folder, name).stat().st_size:
                raise ValueError('Transport byte count mismatch: ' + name)
        if name.casefold() in components or _sha(_inside(folder, name)) != row['sha256']:
            raise ValueError('Duplicate or damaged bridge artifact: ' + name)
        components[name.casefold()] = name
    for role in ('client_file', 'bridge_file', 'hook_file'):
        if identity[role] not in components.values():
            raise ValueError('Missing transport role: ' + role)
    return components.values()


def _verify_portable(root, info, skill=None):
    skill = skill_directory(root, info) if skill is None else _plain(skill, directory=True)
    pointer = _inside(skill, 'turnkey-location.json')
    location = _read(pointer)
    _component_fields(location, ('bundle_root', 'release', 'packaged_engine_sha256', 'stu_engine_sha256',
                                 'stu_engine_source_sha256', 'source_contract'))
    _component_fields(location['source_contract'], _PRO_INPUTS)
    if (pointer_root(pointer, location['bundle_root']) != root
            or location.get('receiver_compilation_required', False) is not False
            or not info.get('release') or location['release'] != info['release']):
        raise ValueError('Portable delivery pointer does not match its release')
    _transport(root, info)
    pro = _inside(root, info['business_engine'])
    manifest = _read(_inside(pro.parent, 'portable-engine-manifest.json'))
    engine = _sha(pro)
    _component_fields(manifest, ('file', 'sha256', *_PRO_INPUTS))
    if (manifest['file'] != pro.name or manifest['sha256'] != engine
            or location['packaged_engine_sha256'] != engine):
        raise ValueError('Pro portable engine checksum mismatch')
    assets = _inside(skill, 'assets/pro-native-bridge')
    for key, relative in _PRO_INPUTS.items():
        digest = _sha(_inside(assets, relative))
        if location['source_contract'][key] != digest or manifest[key] != digest:
            raise ValueError('Pro source contract mismatch: ' + key)
    if not isinstance(location.get('stu_engine_source_sha256'), str):
        raise ValueError('Missing Stu source fingerprint')
    stu = verify_stu_engine(root, info, skill_root=skill,
                            source_sha256=location['stu_engine_source_sha256'])
    if not stu or _sha(stu) != location['stu_engine_sha256']:
        raise ValueError('Stu portable engine checksum mismatch')
    _verified_pro_pack(_inside(assets, 'delivery/source'))


def _bundle_metadata(root, *, skill_root=None):
    root = Path(root).expanduser()
    metadata = _read(_inside(root, 'bundle.json'))
    root = root.resolve()
    if metadata.get('schema') != SCHEMA:
        raise ValueError('Unknown complete bundle schema')
    if is_portable(metadata):
        _verify_portable(root, metadata, skill_root)
        return root, metadata
    for key in ('python', 'powershell', 'business_engine', 'choice_helper', 'bridge_artifacts', 'skill_directory'):
        path = _inside(root, metadata[key])
        expected = path.is_dir() if key in ('bridge_artifacts', 'skill_directory') else path.is_file()
        if not expected:
            raise ValueError('Complete bundle component is missing: ' + key)
    engines = metadata.get('business_engines', {})
    if not isinstance(engines, dict):
        raise ValueError('Unknown optional business-engine family')
    if 'stu' in engines:
        stu_path = _inside(root, engines['stu'])
        profile = _read(_inside(stu_path.parent, 'stu-engine-manifest.json'))
        if (not stu_path.is_file() or profile.get('family') != 'stu'
                or profile.get('file') != stu_path.name):
            raise ValueError('Complete bundle Stu engine or manifest is missing')
    if not _inside(root, 'bundle-files.json').is_file():
        raise ValueError('Complete bundle file manifest is missing')
    return root, metadata


def verify_stu_engine(root, metadata, *, skill_root=None, source_sha256=None):
    engines = metadata.get('business_engines', {})
    if not isinstance(engines, dict) or 'stu' not in engines:
        return None
    engine = _inside(root, engines['stu'])
    manifest = _read(_inside(engine.parent, 'stu-engine-manifest.json'))
    if is_portable(metadata):
        _component_fields(manifest, ('file', 'sha256', 'family', 'sources'))
        for entry in manifest['sources']:
            _component_fields(entry, ('file', 'sha256'))
    if (manifest.get('family') != 'stu' or manifest.get('file') != engine.name
            or _sha(engine) != str(manifest.get('sha256')).lower()):
        raise ValueError('Stu engine differs from its own publisher manifest')
    skill = Path(skill_root) if skill_root is not None else skill_directory(root, metadata)
    actual = verify_stu_sources(skill, manifest, allow_flat=not is_portable(metadata))
    if source_sha256 is not None and actual != source_sha256.lower():
        raise ValueError('Stu source manifest mismatch')
    return engine


# Mirror assets/stu-native/src/build-engine.py. The engine manifest must never
# select the files to hash. The repository index also catches a file and its
# engine row being dropped together during staging.
_STU_INPUT = re.compile(r'assets/stu-native/(?:src/(?:build-engine\.py|[^/]+\.cs)'
                        r'|profile/(?:reference\.json|[^/]+\.py))', re.I)
_PACKAGE_INDEX = 'references/package-files.sha256.json'


def _stu_records(rows, *, package=False):
    if not isinstance(rows, list) or not rows:
        raise ValueError('Stu engine source evidence is missing')
    result, seen = {}, set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('file'), str):
            raise ValueError('Invalid Stu source record')
        name = row['file']
        if package and not _STU_INPUT.fullmatch(name):
            continue
        if '/'.join(_relative(name)) != name or name.casefold() in seen:
            raise ValueError('Invalid or duplicate Stu source path: ' + name)
        seen.add(name.casefold())
        digest = row.get('sha256')
        if not isinstance(digest, str) or not re.fullmatch('[0-9a-fA-F]{64}', digest):
            raise ValueError('Invalid Stu source SHA-256: ' + name)
        result[name] = digest.lower()
    return result


def _stu_build_inputs(root, *, allow_flat=False):
    if allow_flat and not os.path.lexists(root / 'assets/stu-native'):
        # Older non-portable bundles can carry a flat C# source directory.
        names = [p.name for p in root.iterdir() if p.suffix.lower() == '.cs']
    else:
        names = []
        for folder in ('assets/stu-native/src', 'assets/stu-native/profile'):
            directory = _inside(root, folder)
            if not directory.is_dir() or directory != root / folder:
                raise ValueError('Missing or redirected Stu source directory: ' + folder)
            for path in directory.iterdir():
                name = path.relative_to(root).as_posix()
                if _STU_INPUT.fullmatch(name):
                    names.append(name)
        for required in ('assets/stu-native/src/build-engine.py', 'assets/stu-native/profile/reference.json'):
            if required not in names:
                raise ValueError('Missing Stu build input: ' + required)
    rows = []
    for name in names:
        path = _inside(root, name)
        if path != root / name or not path.is_file():
            raise ValueError('Missing or redirected Stu source file: ' + name)
        rows.append({'file': name, 'sha256': _sha(path)})
    return _stu_records(rows)


def _release_index(document):
    """Validate the descriptor independently of the list in the DLL manifest."""
    rows = document.get('files')
    if (document.get('schema') != 1 or document.get('self_excluded') is not True
            or not isinstance(rows, list) or not rows or document.get('file_count') != len(rows)):
        raise ValueError('Incomplete release package index')
    descriptor, result, seen = hashlib.sha256(), {}, set()
    for row in rows:
        name = row.get('file') if isinstance(row, dict) else None
        if (not isinstance(name, str) or '/'.join(_relative(name)) != name or name.casefold() in seen
                or type(row.get('bytes')) is not int or row['bytes'] < 0
                or not re.fullmatch('[0-9a-f]{64}', str(row.get('sha256')))):
            raise ValueError('Invalid release package index entry')
        seen.add(name.casefold())
        descriptor.update(f"{name}\0{row['sha256']}\n".encode('utf-8'))
        result[name] = row
    if document.get('descriptor_sha256') != descriptor.hexdigest():
        raise ValueError('Release package index descriptor mismatch')
    return result


def _stu_fingerprint(inputs):
    content = json.dumps(sorted(inputs.items()), ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(content).hexdigest()


def verify_stu_sources(skill_root, manifest, *, require_index=False, allow_flat=False):
    """Publishers require an indexed, nonempty build. External legacy readers can omit the index."""
    root = Path(skill_root).resolve(strict=True)
    recorded = _stu_records(manifest.get('sources'))
    actual = _stu_build_inputs(root, allow_flat=allow_flat)
    checks = [('engine manifest', recorded)]
    # A standalone source tree can be inspected without a packaged skill.
    # Publishers and the installed verifier's own tree always need its index.
    if require_index or root == Path(__file__).resolve().parents[1] or os.path.lexists(root / _PACKAGE_INDEX):
        index = _inside(root, _PACKAGE_INDEX)
        if index != root / _PACKAGE_INDEX or not index.is_file():
            raise ValueError('Missing or redirected Stu package index')
        document = _read(index)
        checks.append(('package index', _stu_records(document.get('files'), package=True)))
        if require_index:
            _release_index(document)
    if require_index and (allow_flat or not any(name.lower().endswith('.cs') for name in actual)):
        raise ValueError('Release requires indexed Stu C# sources')
    for label, expected in checks:
        missing = sorted(actual.keys() - expected.keys())
        extra = sorted(expected.keys() - actual.keys())
        if missing or extra:
            raise ValueError(f'Stu {label} differs from the complete current source contract: '
                             f'missing={missing}, extra={extra}')
        for name, digest in actual.items():
            if expected[name] != digest:
                raise ValueError(f'Stu {label} was built from different source: {name}')
    if require_index:
        lengths = {row['file']: row['bytes'] for row in document['files']}
        for name in actual:
            path = _inside(root, name)
            if lengths[name] != path.stat().st_size or (name.lower().endswith('.cs')
                                                        and not path.read_text('utf-8-sig').strip()):
                raise ValueError('Empty or inconsistent Stu release source: ' + name)
    return _stu_fingerprint(actual)


def stu_engine_source_sha256(skill_root):
    """Fingerprint the current source tree even when it has unpublished edits."""
    root = Path(skill_root).resolve()
    if not _inside(root, 'assets/stu-native/src/build-engine.py').is_file():
        return None
    return _stu_fingerprint(_stu_build_inputs(root))


def verify_portable_inventory(root, metadata):
    """Check the on-disk file set after the component and source digest checks."""
    bridge = metadata['bridge_artifacts'].rstrip('/')
    expected = {'bundle.json', bridge + '/portable-bridge-manifest.json',
                *(bridge + '/' + name for name in _transport(root, metadata))}
    for component, filename in ((metadata['business_engine'], 'portable-engine-manifest.json'),
                                (metadata['business_engines']['stu'], 'stu-engine-manifest.json')):
        expected.update((component, str(PurePosixPath(component).with_name(filename))))
    actual = set()
    for path in root.rglob('*'):
        directory = path.is_dir()
        _plain(_inside(root, path.relative_to(root).as_posix()), directory=directory)
        if not directory:
            actual.add(path.relative_to(root).as_posix())
    if len(actual) != len(expected) or {f.casefold() for f in actual} != {f.casefold() for f in expected}:
        raise ValueError('Portable bundle contains unexpected files')


def _release_sources(root, metadata):
    skill = skill_directory(root, metadata)
    engine = _inside(root, metadata['business_engines']['stu'])
    verify_stu_sources(skill, _read(_inside(engine.parent, 'stu-engine-manifest.json')), require_index=True)
    index = _release_index(_read(_inside(skill, _PACKAGE_INDEX)))
    for name in ('scripts/native/s7plus_aglink.py', 'scripts/native/s7plus_native_source.py',
                 'scripts/native/mcs_device_s7plus.py', 'scripts/native_tool.py',
                 'scripts/sync_plc_to_hmi_offline.py', 'scripts/sync_plc_to_hmi_online.py',
                 'scripts/sync_plc_to_hmi_pro_s7plus.py', 'scripts/turnkey_bundle.py'):
        record = index.get(name)
        path = _inside(skill, name)
        if (not record or not path.is_file() or not path.read_text('utf-8-sig').strip()
                or path.stat().st_size != record['bytes'] or _sha(path) != record['sha256']):
            raise ValueError('Missing, empty or unindexed release module: ' + name)
    if is_portable(metadata):
        assets = _inside(skill, 'assets/pro-native-bridge')
        packed = _verified_pro_pack(_inside(assets, 'delivery/source'))
        if not packed or not any(name.startswith('sources/') and name.lower().endswith('.cs') for name in packed):
            raise ValueError('Missing portable Pro C# release sources')
        bridge = _inside(root, metadata['bridge_artifacts'])
        transport = _read(_inside(bridge, 'portable-bridge-manifest.json'))
        _component_fields(transport, ('schema', 'contract', 'identity', 'artifacts'))
        for group in ('source_inputs', 'sources'):
            for item in transport.get(group, ()):
                _component_fields(item, ('file', 'sha256'))
        if (type(transport['schema']) is not int or transport['schema'] != 1 or
                transport['identity'] != _read(_inside(assets, 'portable-bridge/contract.json'))):
            raise ValueError('Transport identity differs from the release contract')
        for row in transport['artifacts']:
            if type(row.get('bytes')) is not int or row['bytes'] != _inside(bridge, row['file']).stat().st_size:
                raise ValueError('Transport byte count mismatch: ' + row['file'])


def verify_complete(root, *, strict_release=False):
    """Verify delivery without executing it. Explicit release certification requires the full source index."""
    root, metadata = _bundle_metadata(root)
    if strict_release:
        _release_sources(root, metadata)
    if is_portable(metadata):
        verify_portable_inventory(root, metadata)
        return root, metadata
    listing = _read(_inside(root, 'bundle-files.json'))
    seen = set()
    for row in listing['files']:
        relative = row['file']
        folded = '/'.join(_relative(relative)).casefold()
        if folded in seen:
            raise ValueError('Duplicate complete bundle manifest file: ' + relative)
        seen.add(folded)
        path = _inside(root, relative)
        if path.is_symlink() or not path.is_file() or path.stat().st_size != row['size'] or _sha(path) != row['sha256']:
            raise ValueError('Complete bundle file differs: ' + relative)
    actual = {path.relative_to(root).as_posix().casefold() for path in root.rglob('*') if path.is_file()}
    if actual != seen | {'bundle-files.json'}:
        raise ValueError('Complete bundle files and manifest disagree')
    verify_stu_engine(root, metadata)
    for product in metadata.get('products', []):
        index = _inside(root, product['media_manifest'])
        for relative in _read(index).get('directories', []):
            if not _inside(index.parent / 'media', relative).is_dir():
                raise ValueError('Complete vendor media directory is missing: ' + relative)
    return root, metadata


def _candidate_paths(skill_root, cache):
    skill = Path(skill_root).expanduser().resolve()
    values = []
    if os.environ.get('MCGS_BUNDLE_ROOT'):
        values.append(('environment', Path(os.environ['MCGS_BUNDLE_ROOT'])))
    pointer = skill / 'turnkey-location.json'
    if pointer.is_file():
        try:
            values.append(('skill_pointer', pointer_root(pointer, _read(_plain(pointer))['bundle_root'])))
        except (OSError, ValueError, KeyError, TypeError):
            pass
    values.extend([('skill_directory', skill), ('adjacent_directory', skill.parent)])
    pointer = cache / 'current.json'
    if pointer.is_file():
        try:
            values.append(('shared_cache', pointer_root(pointer, _read(_plain(pointer))['bundle_root'])))
        except (OSError, ValueError, KeyError, TypeError):
            pass
    seen = set()
    for origin, value in values:
        normalized = os.path.normcase(str(value.expanduser().resolve()))
        if normalized not in seen:
            seen.add(normalized)
            yield origin, value.expanduser().resolve()


def resolve(skill_root, explicit_root=None, allow_download=False, cache_dir=None):
    # A self-contained ZIP is authoritative, even when the host happens to
    # have a different global installation, environment hint or download cache.
    pointer = Path(skill_root).expanduser() / 'turnkey-location.json'
    if not os.path.lexists(pointer) and (pointer.parent / 'bundle/bundle.json').is_file():
        raise BundleUnavailable('The portable distribution has no location pointer')
    if os.path.lexists(pointer):
        try:
            value = _read(_plain(pointer))['bundle_root']
            if not isinstance(value, str) or not value:
                raise ValueError('Invalid bundle_root')
            if not Path(value).is_absolute():
                selected = pointer_root(pointer, value)
                if explicit_root is not None and _plain(explicit_root, directory=True) != selected:
                    raise ValueError('Explicit bundle differs from the local portable pointer')
                return _bundle_metadata(selected, skill_root=pointer.parent)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise BundleUnavailable('Invalid local bundle pointer or portable release', detail=str(error)) from error
    cache = Path(cache_dir).expanduser().resolve() if cache_dir else default_cache().resolve()
    if explicit_root is not None:
        try:
            result = _bundle_metadata(explicit_root)
            if allow_download and not is_portable(result[1]):
                _remember(*result, cache)
            return result
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise BundleUnavailable('The explicit complete bundle directory is invalid',
                explicit_root=str(Path(explicit_root).expanduser().resolve()), detail=str(error)) from error
    attempted = []
    for origin, root in _candidate_paths(skill_root, cache):
        try:
            result = _bundle_metadata(root)
            if allow_download and not is_portable(result[1]):
                _remember(*result, cache)
            return result
        except (OSError, ValueError, KeyError, TypeError) as error:
            attempted.append({'origin': origin, 'directory': str(root), 'detail': str(error)})
    if not allow_download:
        raise BundleUnavailable('The installed source skill has no complete runtime bundle yet',
            attempted_locations=attempted, cache_directory=str(cache))
    try:
        return _obtain(skill_root, cache)
    except BundleUnavailable:
        raise
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, urllib.error.URLError, http.client.HTTPException) as error:
        raise BundleUnavailable('Complete bundle acquisition did not finish', detail=str(error),
            cache_directory=str(cache), partial_work_preserved=True) from error


def available_bundle(skill_root, explicit_root=None, cache_dir=None):
    """Read-only discovery for inventory; callers can catch BundleUnavailable."""
    return resolve(skill_root, explicit_root, False, cache_dir)


def fetch(skill_root, explicit_root=None, cache_dir=None):
    return resolve(skill_root, explicit_root, True, cache_dir)


def _url(url, **headers):
    request = urllib.request.Request(url, headers={
        'User-Agent': 'mcgs-engineering-bundle-bootstrap', **headers})
    return urllib.request.urlopen(request, timeout=60)


def _release_info():
    if not REPOSITORY:
        raise BundleUnavailable('Source distribution: provide a local bundle or configure MCGS_RELEASE_REPOSITORY.')
    try:
        with _url(API_RELEASE, Accept='application/vnd.github+json') as response:
            release = json.load(response)
        matches = [row for row in release['assets'] if
            re.fullmatch(r'mcgs-engineering-turnkey-.+-win-x64\.zip', row['name']) and row.get('state') == 'uploaded']
        if len(matches) != 1:
            raise ValueError('Latest release has no unique complete Windows x64 bundle')
        asset = matches[0]
        raw_digest = asset.get('digest') or ''
        checksum = raw_digest[7:] if re.fullmatch(r'sha256:[a-fA-F0-9]{64}', raw_digest) else None
        if checksum is None:
            sums = next(row for row in release['assets'] if row['name'] == 'SHA256SUMS.txt')
            with _url(sums['browser_download_url']) as response:
                text = response.read().decode('utf-8-sig')
            checksum = next(match.group(1) for line in text.splitlines() if
                (match := re.fullmatch(r'([a-fA-F0-9]{64})\s+\*?' + re.escape(asset['name']), line.strip())))
        return {'tag': release['tag_name'], 'file': asset['name'], 'size': asset['size'],
                'sha256': checksum.lower(), 'url': asset['browser_download_url']}
    except (OSError, ValueError, KeyError, TypeError, StopIteration, urllib.error.URLError, http.client.HTTPException):
        raise BundleUnavailable('No verified full bundle in the configured repository.')


@contextmanager
def _fetch_lock(cache):
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / 'fetch.lock'
    with path.open('a+b') as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise BundleUnavailable('Another complete-bundle fetch is active',
                status='bundle_fetch_in_progress', state_file=str(cache / 'fetch-state.json')) from error
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_UN)


def _local_archives(skill_root, cache, spec):
    skill = Path(skill_root).expanduser().resolve()
    explicit = os.environ.get('MCGS_BUNDLE_ARCHIVE')
    candidates = ([Path(explicit).expanduser()] if explicit else []) + [
        cache / 'downloads' / (spec['sha256'][:16] + '-' + spec['file']),
        skill / spec['file'], skill.parent / spec['file'], Path.cwd() / spec['file'],
        Path.home() / 'Downloads' / spec['file'],
    ]
    seen = set()
    for candidate in candidates:
        candidate = candidate.resolve()
        key = os.path.normcase(str(candidate))
        if key not in seen:
            seen.add(key)
            if candidate.is_file() and candidate.stat().st_size == spec['size'] and _sha(candidate) == spec['sha256']:
                yield candidate


def _download(spec, cache):
    directory = cache / 'downloads'
    directory.mkdir(exist_ok=True)
    final = directory / (spec['sha256'][:16] + '-' + spec['file'])
    marker = final.with_suffix(final.suffix + '.download.json')
    partial = final.with_suffix(final.suffix + '.part')
    if marker.is_file():
        old = _read(marker)
        if old.get('sha256') != spec['sha256'] or old.get('url') != spec['url']:
            raise ValueError('Download journal belongs to another source; existing bytes were preserved')
        partial = Path(old['partial_file'])
        if partial.parent != directory:
            raise ValueError('Download journal partial path is outside its cache')
    if partial.exists() and partial.stat().st_size > spec['size']:
        raise ValueError('Partial archive is larger than its release metadata; existing bytes were preserved')
    if partial.is_symlink() or partial.exists() and not partial.is_file():
        raise ValueError('Download partial path is not a regular cache file')
    offset = partial.stat().st_size if partial.is_file() else 0
    if offset == spec['size'] and _sha(partial) == spec['sha256']:
        os.replace(partial, final)
        return final
    if offset == spec['size']:
        # A previous transfer completed with a bad digest. Preserve it, but let
        # this new invocation fetch clean bytes rather than issue bytes=N-.
        partial = directory / (final.name + '.' + uuid.uuid4().hex + '.part')
        offset = 0
    headers = {'Range': 'bytes=' + str(offset) + '-'} if offset else {}
    _write(marker, {**spec, 'partial_file': str(partial), 'phase': 'download_requested', 'bytes_present': offset})
    with _url(spec['url'], **headers) as response:
        response_status = getattr(response, 'status', 200) or 200
        if offset and response_status == 206:
            content_range = response.headers.get('Content-Range', '')
            if not content_range.startswith('bytes ' + str(offset) + '-'):
                raise ValueError('HTTP resume range does not match preserved partial bytes')
            mode = 'ab'
        elif response_status == 200:
            mode = 'xb'
            if partial.exists():
                # A server may ignore Range. Download to a new file and retain
                # previous partial bytes instead of appending a whole archive.
                partial = directory / (final.name + '.' + uuid.uuid4().hex + '.part')
                offset = 0
        else:
            raise ValueError('Unexpected bundle download status: ' + str(response_status))
        _write(marker, {**spec, 'partial_file': str(partial), 'phase': 'downloading', 'bytes_present': offset})
        with partial.open(mode) as stream:
            while data := response.read(1024 * 1024):
                stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    if partial.stat().st_size != spec['size'] or _sha(partial) != spec['sha256']:
        _write(marker, {**spec, 'partial_file': str(partial), 'phase': 'unverified_bytes_preserved',
                        'bytes_present': partial.stat().st_size})
        raise ValueError('Downloaded archive size/SHA differs; partial bytes remain for inspection')
    if final.exists():
        if not final.is_file() or final.is_symlink():
            raise ValueError('Cached archive destination is not a regular file')
        os.replace(final, final.with_name(final.name + '.invalid-' + uuid.uuid4().hex))
    os.replace(partial, final)
    _write(marker, {**spec, 'partial_file': str(partial), 'phase': 'archive_verified', 'archive_file': str(final)})
    return final


def _extract(archive_file, staging):
    with zipfile.ZipFile(archive_file) as archive:
        seen, prefixes = set(), {}
        for item in archive.infolist():
            _relative(item.orig_filename)  # ZipInfo normalizes backslashes on Windows.
            parts = _relative(item.filename)
            key = '/'.join(parts).casefold()
            if key in seen:
                raise ValueError('Duplicate archive path: ' + item.filename)
            seen.add(key)
            for count in range(1, len(parts) + 1):
                prefix = '/'.join(parts[:count])
                previous = prefixes.setdefault(prefix.casefold(), prefix)
                if previous != prefix:
                    raise ValueError('Case-alias archive path: ' + item.filename)
            mode = item.external_attr >> 16
            if stat.S_ISLNK(mode) or stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError('Archive link or special file is unsupported: ' + item.filename)
        for item in archive.infolist():
            path = _inside(staging, item.filename)
            if item.is_dir():
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as source, path.open('xb') as target:
                    while data := source.read(1024 * 1024):
                        target.write(data)
    candidates = [staging] if (staging / 'bundle.json').is_file() else [
        path for path in staging.iterdir() if path.is_dir() and (path / 'bundle.json').is_file()]
    if len(candidates) != 1:
        raise ValueError('Archive must contain one complete bundle root')
    return verify_complete(candidates[0])


def _obtain(skill_root, cache):
    with _fetch_lock(cache):
        # A concurrent caller may have finished while this process was waiting
        # for its nonblocking lock. Rediscovery never downloads or executes.
        try:
            return resolve(skill_root, allow_download=False, cache_dir=cache)
        except BundleUnavailable:
            pass
        spec = _release_info()
        if not re.fullmatch(r'[a-f0-9]{64}', spec['sha256']) or not isinstance(spec['size'], int) or spec['size'] <= 0:
            raise ValueError('Release archive metadata is incomplete')
        if len(_relative(spec['file'])) != 1:
            raise ValueError('Release archive name must be a single filename')
        slug = re.sub(r'[^A-Za-z0-9_.-]+', '_', spec['tag']) + '-' + spec['sha256'][:16]
        destination = cache / 'releases' / slug
        state = cache / 'fetch-state.json'
        if destination.exists():
            root, metadata = verify_complete(destination)
        else:
            _write(state, {'phase': 'locating_archive', **spec})
            archive_file = next(_local_archives(skill_root, cache, spec), None)
            if archive_file is None:
                _write(state, {'phase': 'downloading_archive', **spec})
                archive_file = _download(spec, cache)
            staging = cache / ('staging-' + uuid.uuid4().hex)
            staging.mkdir()
            _write(state, {'phase': 'extracting_and_verifying', **spec,
                           'archive_file': str(archive_file), 'staging_directory': str(staging)})
            root, metadata = _extract(archive_file, staging)
            destination.parent.mkdir(exist_ok=True)
            os.replace(root, destination)
            root = destination
        pointer = _remember(root, metadata, cache, spec['sha256'])
        _write(state, {'phase': 'ready', **pointer})
        return root, metadata
