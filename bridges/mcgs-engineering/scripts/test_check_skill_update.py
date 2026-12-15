"""Check GitHub update detection with real local manifests and offline API fixtures."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import URLError

from check_repository import MANIFEST, file_manifest, package_files
from check_skill_update import RELEASE_TAG, check_update


HEAD = 'a' * 40
RELEASE = 'b' * 40
HISTORICAL = 'c' * 40


def blob_sha(content):
    header = f'blob {len(content)}\0'.encode('ascii')
    return hashlib.sha1(header + content).hexdigest()


def revision(sha, message):
    return {'sha': sha, 'commit': {'message': message}}


class UpdateCheckTests(unittest.TestCase):
    def setUp(self):
        temporary_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_dir.cleanup)
        self.root = Path(temporary_dir.name)
        self.skill = self.root / 'SKILL.md'
        self.skill.write_bytes(b'# Example engineering skill\n')
        (self.root / MANIFEST).parent.mkdir()
        manifest = file_manifest(self.root, package_files(self.root))
        raw = (json.dumps(manifest, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        (self.root / MANIFEST).write_bytes(raw)
        self.installed = blob_sha(raw)
        self.responses = {
            '/commits/main': revision(HEAD, 'Improve PLC tag import'),
            f'/commits/{RELEASE_TAG}': revision(RELEASE, 'Publish engineering release'),
            self.manifest_url(HEAD): {'sha': blob_sha(b'a newer source manifest')},
            self.manifest_url(RELEASE): {'sha': self.installed},
            self.history_url(): [],
        }

    def manifest_url(self, commit):
        return f'/contents/{MANIFEST}?ref={commit}'

    def history_url(self):
        return f'/commits?sha={HEAD}&path={MANIFEST}&per_page=10'

    def compare(self, local, status):
        commits = [revision(HEAD, 'Improve PLC tag import\n\nDetails for maintainers.')]
        if status == 'behind':
            commits = []
        self.responses[f'/compare/{local}...{HEAD}'] = {
            'status': status,
            'base_commit': revision(local, 'Installed revision'),
            'ahead_by': len(commits),
            'behind_by': int(status in ('behind', 'diverged')),
            'total_commits': len(commits),
            'commits': commits,
        }

    def fetch(self, path):
        self.assertIn(path, self.responses, f'Unexpected GitHub API call: {path}')
        return self.responses[path]

    def test_manifest_matches_main(self):
        self.responses[self.manifest_url(HEAD)] = {'sha': self.installed}
        self.assertEqual(check_update(self.root, self.fetch)['status'], 'current')

    def test_release_snapshot_behind_main_has_change_descriptions(self):
        self.compare(RELEASE, 'ahead')
        result = check_update(self.root, self.fetch)
        self.assertEqual(result['status'], 'updated')
        self.assertIsInstance(result['changes'], list)
        self.assertTrue(all(isinstance(change, str) for change in result['changes']))
        self.assertTrue(any('Improve PLC tag import' in change for change in result['changes']))

    def test_unrecognized_source_snapshot(self):
        self.responses[self.manifest_url(RELEASE)] = {'sha': blob_sha(b'other release')}
        self.assertEqual(check_update(self.root, self.fetch)['status'], 'unknown')

    def test_checked_history_can_identify_an_older_snapshot(self):
        self.responses[self.manifest_url(RELEASE)] = {'sha': blob_sha(b'other release')}
        self.responses[self.history_url()] = [revision(HISTORICAL, 'Older verified manifest')]
        self.responses[self.manifest_url(HISTORICAL)] = {'sha': self.installed}
        self.compare(HISTORICAL, 'ahead')
        self.assertEqual(check_update(self.root, self.fetch)['status'], 'updated')

    def test_diverged_history(self):
        self.compare(RELEASE, 'diverged')
        self.assertEqual(check_update(self.root, self.fetch)['status'], 'diverged')

    def test_release_snapshot_ahead_of_main(self):
        self.compare(RELEASE, 'behind')
        self.assertEqual(check_update(self.root, self.fetch)['status'], 'local_newer')

    def test_network_unavailable(self):
        def offline(path):
            raise URLError('offline test')

        self.assertEqual(check_update(self.root, offline)['status'], 'unavailable')

    def test_modified_local_file_cannot_be_identified_by_its_old_manifest(self):
        self.skill.write_bytes(b'# Local changes after install\n')
        self.compare(RELEASE, 'ahead')
        for remote_blob in (self.installed, blob_sha(b'a newer source manifest')):
            with self.subTest(remote_blob=remote_blob):
                self.responses[self.manifest_url(HEAD)] = {'sha': remote_blob}
                status = check_update(self.root, self.fetch)['status']
                self.assertNotIn(status, ('current', 'updated'))


if __name__ == '__main__':
    unittest.main()
