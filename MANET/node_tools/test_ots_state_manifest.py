"""Exercise the installed OTS file checkpoint interface with two state trees."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'share/manet/ots/state-manifest.py'


class OtsStateManifestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.active = root / 'active'
        self.standby = root / 'standby'
        self.manifest = root / 'manifest.json'
        for path, contents in {
            'app/config.yml': 'SECRET_KEY: disposable-secret\n',
            'app/missions/brief.zip': 'mission package fixture',
            'app/missions/notes.txt': 'notes fixture',
            'app/logs/ots.log': 'active log',
            'identity/host.key': 'active radio key',
            'compose.env': 'OTS_DB_PASSWORD=local-password',
        }.items():
            target = self.active / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents)
        shutil.copytree(self.active, self.standby)

    def command(self, state, action, *args):
        return subprocess.run(
            [sys.executable, SCRIPT, '--state', state, action, self.manifest, *args],
            capture_output=True, text=True,
        )

    def capture(self):
        result = self.command(self.active, 'capture')
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_matches_application_files_despite_local_runtime_differences(self):
        digest = self.capture()
        (self.standby / 'app/logs/ots.log').write_text('standby log')
        (self.standby / 'identity/host.key').write_text('standby radio key')
        (self.standby / 'compose.env').write_text('standby environment')
        result = self.command(self.standby, 'verify', '--sha256', digest)
        self.assertEqual(result.returncode, 0, result.stderr)
        content = self.manifest.read_text()
        self.assertNotIn('disposable-secret', content)
        self.assertEqual(set(json.loads(content)['files']), {
            'app/config.yml', 'app/missions/brief.zip', 'app/missions/notes.txt',
        })
        self.assertEqual(self.capture(), digest)

    def test_rejects_missing_modified_and_stale_extra_files(self):
        digest = self.capture()
        (self.standby / 'app/missions/brief.zip').unlink()
        (self.standby / 'app/missions/deleted.zip').touch()
        (self.standby / 'app/missions/notes.txt').write_text('changed notes')
        result = self.command(self.standby, 'verify', '--sha256', digest)
        self.assertEqual(result.returncode, 1)
        for message in ("missing: 'app/missions/brief.zip'",
                        "unexpected: 'app/missions/deleted.zip'",
                        "changed: 'app/missions/notes.txt'"):
            self.assertIn(message, result.stderr)

    def test_rejects_a_stale_manifest_even_when_the_standby_matches_it(self):
        old_manifest = self.capture()
        (self.active / 'app/config.yml').write_text('new configuration')
        expected_digest = self.capture()
        self.assertNotEqual(expected_digest, old_manifest)
        self.assertEqual(self.command(self.standby, 'capture').stdout.strip(), old_manifest)
        result = self.command(self.standby, 'verify', '--sha256', expected_digest)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Manifest does not match the expected SHA-256', result.stderr)

    def test_does_not_replace_valid_manifest_when_capture_incomplete(self):
        self.capture()
        original = self.manifest.read_bytes()
        (self.active / 'app/config.yml').unlink()
        result = self.command(self.active, 'capture')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Required files missing: app/config.yml', result.stderr)
        self.assertEqual(self.manifest.read_bytes(), original)

    def test_rejects_symlink_even_if_target_matches(self):
        digest = self.capture()
        config = self.standby / 'app/config.yml'
        config.unlink()
        config.symlink_to(self.active / 'app/config.yml')
        result = self.command(self.standby, 'verify', '--sha256', digest)
        self.assertEqual(result.returncode, 1)
        self.assertIn('config.yml', result.stderr)
