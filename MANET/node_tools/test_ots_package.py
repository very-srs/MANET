import contextlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import manet_ots_copy as copy
import manet_ots_package as package


ASSETS = Path(__file__).resolve().parents[1] / 'share/manet/ots'
SUMS, NEXT = 'a' * 64, 'b' * 64


class PackageTestCase(unittest.TestCase):
    """A radio's OTS state and shipped files below a temporary root."""

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.state = self.root / 'var/lib/manet-ots'
        self.assets = self.root / 'usr/local/share/manet/ots'
        self.pki = self.root / 'etc/manet/tak-pki'
        self.run_dir = self.root / 'run'
        for path in (self.state, self.assets, self.pki, self.run_dir):
            path.mkdir(parents=True)
        for name in package.CERTIFICATES:
            (self.pki / name).write_text('x\n')
        self.ship('1.8.4-p4')
        (self.root / 'version').write_text('0.591\n12/2026\n')
        self.commands, self.failing, self.units = [], set(), set()
        for module, names in ((package, {
                'STATE': self.state, 'ASSETS': self.assets, 'PKI': self.pki, 'PACKAGE': self.state / 'package',
                'ALWAYS': self.state / 'always-update', 'VERSION_FILE': self.root / 'version',
                'STATUS': self.run_dir / 'status', 'ERROR': self.run_dir / 'error', 'run_step': self.run_command}),
                (copy, {'HANDOVER': self.state / 'handover.json', 'REPLICA': self.state / 'replica.json',
                        'HANDOVER_LOCK': self.state / 'handover.lock'})):
            for name, value in names.items():
                patcher = patch.object(module, name, value)
                patcher.start()
                self.addCleanup(patcher.stop)

    def ship(self, version, proxy='gzip on;\n'):
        """Replace the shipped files, as a tools update does."""
        for name in package.FILES:
            (self.assets / name).write_text(proxy)
        (self.assets / 'compose.yml').write_text(
            f'services:\n  net:\n    image: manet-ots:{version}\n  db:\n    image: manet-ots-postgis:18-3.6\n'
            f'  ots:\n    image: manet-ots:{version}\n')

    def finish_install(self, digest=SUMS):
        package.adopt(digest)
        (self.state / 'compose.env').write_text('OTS_STATE=x\n')
        self.commands.clear()

    def run_command(self, *command, check=True, timeout=0):
        self.commands.append(' '.join(str(part) for part in command).replace(str(self.root), ''))
        failed = command[:2] in self.failing
        if command[1] == 'is-enabled':
            failed = command[-1] not in self.units
        if failed and check:
            raise package.PackageError(f'{command[0]} failed')
        return subprocess.CompletedProcess(command, int(failed), getattr(self, 'active', 'inactive') + '\n', '')


class InstalledFilesTests(PackageTestCase):
    def test_everything_compose_mounts_from_beside_itself_is_kept(self):
        text = (ASSETS / 'compose.yml').read_text()
        self.assertEqual({'compose.yml', *re.findall(r'- \./([^:]+):', text)}, set(package.FILES))
        self.assertEqual(package.ots_version(ASSETS), '1.8.4-p5')
        self.assertEqual(len(package.images(ASSETS)), 4)
        installer = (ASSETS / 'install.sh').read_text()
        self.assertIn(f'= "{package.ots_version(ASSETS)}:$(dpkg', installer)

    def test_the_services_run_the_installed_files(self):
        units = ASSETS.parents[2] / 'systemd'
        for name in package.SERVICES:
            text = (units / name).read_text()
            self.assertIn('-f /var/lib/manet-ots/package/compose.yml', text)
            self.assertNotIn('/usr/local/share/manet/ots', text)
        self.assertIn('/var/lib/manet-ots/package/compose.yml', copy.COMPOSE)

    def test_a_tools_update_leaves_the_files_of_an_older_version(self):
        # A radio from before 0.591 has the files only among the shipped ones.
        (self.state / 'compose.env').write_text('x')
        (self.pki / 'ots-bundle.sha256').write_text(SUMS + '\n')
        package.keep()
        self.ship('1.8.5-p1', 'new proxy\n')
        package.keep()
        self.assertEqual(package.ots_version(), '1.8.4-p4')
        self.assertEqual((package.PACKAGE / 'nginx.conf').read_text(), 'gzip on;\n')
        self.assertEqual(package.read(package.PACKAGE / package.BUNDLE), SUMS)
        self.assertEqual(package.update_available(), '1.8.5-p1')

    def test_fixed_files_of_the_same_version_are_taken(self):
        self.finish_install()
        self.ship('1.8.4-p4', 'fixed proxy\n')
        package.keep()
        self.assertEqual((package.PACKAGE / 'nginx.conf').read_text(), 'fixed proxy\n')
        self.assertEqual(package.read(package.PACKAGE / package.BUNDLE), SUMS)
        self.assertEqual(package.update_available(), '')
        self.assertEqual(len(list(self.state.glob('package.*'))), 1)

    def test_a_radio_without_ots_keeps_nothing(self):
        package.keep()
        self.assertFalse(package.PACKAGE.exists())

    def test_the_updater_runs_it_below_its_own_root(self):
        (self.state / 'compose.env').write_text('x')
        subprocess.run([sys.executable, package.__file__, 'keep', '--root', str(self.root)], check=True)
        self.assertEqual(package.ots_version(), '1.8.4-p4')

    def test_versions_compare_by_number(self):
        for offered, current, expected in (('1.8.4-p10', '1.8.4-p4', True), ('1.10.0-p1', '1.8.4-p4', True),
                                           ('1.8.4-p4', '1.8.4-p4', False), ('1.8.4-p3', '1.8.4-p4', False)):
            with self.subTest(offered=offered):
                self.assertEqual(package.newer(offered, current), expected)


class SwitchTests(PackageTestCase):
    def update(self):
        self.finish_install()
        self.ship('1.8.5-p1')

    def test_a_host_stops_switches_starts_and_drops_the_old_image(self):
        self.update()
        self.units = {'manet-ots.service'}
        package.adopt(NEXT)
        self.assertEqual(self.commands, [
            'systemctl is-enabled --quiet manet-ots.service', 'systemctl is-enabled --quiet manet-ots-copy.service',
            'systemctl stop manet-ots.service manet-ots-copy.service',
            'docker compose --env-file /var/lib/manet-ots/compose.env -f /var/lib/manet-ots/package/compose.yml down',
            'systemctl start manet-ots.service', 'docker image rm manet-ots:1.8.4-p4'])
        self.assertEqual((package.ots_version(), package.read(package.PACKAGE / package.BUNDLE)), ('1.8.5-p1', NEXT))

    def test_a_stopped_radio_stays_stopped(self):
        self.update()
        package.adopt(NEXT)
        self.assertFalse([line for line in self.commands if line.startswith('systemctl start')])

    def test_the_same_bundle_again_changes_nothing(self):
        self.finish_install()
        package.adopt(SUMS)
        self.assertEqual(self.commands, [])

    def test_a_failed_switch_starts_the_old_version_again(self):
        self.update()
        self.units = {'manet-ots.service'}
        self.failing = {('docker', 'compose')}
        with self.assertRaises(package.PackageError):
            package.adopt(NEXT)
        self.assertEqual(package.ots_version(), '1.8.4-p4')
        self.assertEqual(self.commands[-1], 'systemctl start --no-block manet-ots.service')

    def test_a_new_version_that_does_not_start_keeps_the_old_image(self):
        self.update()
        self.units = {'manet-ots.service'}
        self.failing = {('systemctl', 'start')}
        with self.assertRaisesRegex(package.PackageError, '1.8.5-p1 is installed but did not start'):
            package.adopt(NEXT)
        self.assertNotIn('docker image rm manet-ots:1.8.4-p4', self.commands)

    def test_a_move_an_unfinished_copy_and_an_older_version_refuse_it(self):
        self.update()
        for path, record, message in ((copy.HANDOVER, {'phase': 'uncertain'}, 'move'),
                                      (copy.REPLICA, {'state': 'seeding'}, 'receiving')):
            path.write_text(json.dumps(record))
            with self.subTest(message=message), self.assertRaisesRegex(package.PackageError, message):
                package.check_allowed()
            path.unlink()
        package.check_allowed()
        self.ship('1.8.3-p1')
        with self.assertRaisesRegex(package.PackageError, 'older 1.8.3-p1'):
            package.check_allowed()

    def test_a_radio_without_certificates_is_told_to_flash(self):
        (self.pki / 'ots-server.key').unlink()
        with self.assertRaisesRegex(package.PackageError, 'Flash it again'):
            package.check_allowed()


class ReleaseTests(PackageTestCase):
    def fetch(self, **changes):
        assets = {name: {'sha256': 'c' * 64, 'size': 10} for name in
                  (*package.manet_release.PACKAGES, package.manet_release.OTS_BUNDLE)}
        manifest = {'schema': 1, 'tag': 'v0.591', 'version': '0.591', 'commit': 'd' * 40, 'assets': assets,
                    'ots_bundle': {'sums_sha256': SUMS, 'version': '1.8.4-p4'}, **changes}
        self.fetched = []

        def fetch(url, target, limit):
            self.fetched.append(url)
            Path(target).write_text(json.dumps(manifest))
        return fetch

    def test_the_bundle_comes_from_the_release_of_the_installed_version(self):
        base = 'https://github.com/very-srs/MANET/releases/download/v0.591/'
        self.assertEqual(package.release_bundle(self.fetch()),
                         (base + 'manet-ots-arm64.tar', 'c' * 64, SUMS, '10'))
        self.assertEqual(self.fetched, [base + 'manet-release.json'])

    def test_a_release_without_or_with_another_ots_version_is_refused(self):
        assets = {name: {'sha256': 'c' * 64, 'size': 10} for name in package.manet_release.PACKAGES}
        with self.assertRaisesRegex(package.PackageError, 'without OpenTAKServer'):
            package.release_bundle(self.fetch(assets=assets, ots_bundle=None))
        with self.assertRaisesRegex(package.PackageError, 'expects 1.8.4-p4'):
            package.release_bundle(self.fetch(ots_bundle={'sums_sha256': SUMS, 'version': '1.8.5-p1'}))

    def test_a_removed_release_and_a_missing_connection_read_differently(self):
        for error, message in (('The requested URL returned error: 404', 'no longer available'),
                               ('Could not resolve host', 'Connect this radio to the internet')):
            def fetch(*_):
                raise package.manet_release.ReleaseError(error)
            with self.subTest(error=error), self.assertRaisesRegex(package.PackageError, message):
                package.release_bundle(fetch)


class BackgroundTests(PackageTestCase):
    def test_only_a_radio_that_always_updates_starts_it(self):
        self.finish_install()
        self.ship('1.8.5-p1')
        start = f'systemctl start --no-block {package.UNIT}'
        with contextlib.redirect_stdout(None):
            package.auto()
            self.assertEqual(self.commands, [])
            package.set_always(True)
            package.auto()
            self.assertEqual(self.commands, [start])
            self.ship('1.8.4-p4')
            package.auto()
        self.assertEqual(self.commands, [start])
        package.set_always(False)
        self.assertFalse(package.ALWAYS.exists())

    def test_progress_and_the_reason_of_a_failure_reach_the_page(self):
        installer = self.assets / 'install.sh'
        installer.write_text('#!/bin/sh\necho "Downloading..."\n[ -n "$MANET_OTS_STATUS" ] && echo "No space left" >&2\nexit 1\n')
        installer.chmod(0o755)
        with contextlib.redirect_stdout(None):
            self.assertEqual(package.run_installer(), 1)
        self.assertEqual(package.progress(), {'running': False, 'error': 'No space left'})
        self.active = 'activating'
        package.STATUS.write_text('Downloading\n1000\n')
        (self.state / 'download.x').mkdir()
        (self.state / 'download.x' / 'bundle.tar').write_bytes(b'x' * 250)
        self.assertEqual(package.progress(), {'running': True, 'step': 'Downloading', 'percent': 25})


class InstallerTests(unittest.TestCase):
    """install.sh up to the point where it has a checked bundle."""

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.pki, self.state = self.work / 'pki', self.work / 'state'
        self.pki.mkdir()
        self.state.mkdir()
        (self.pki / 'ots-host').write_text('tak.mesh.local\n')
        self.bundle = self.work / 'bundle'
        self.bundle.mkdir()
        (self.bundle / 'VERSION').write_text('1.8.4-p5:arm64\n')
        subprocess.run('sha256sum VERSION > SHA256SUMS', shell=True, check=True, cwd=self.bundle)
        self.sums = subprocess.check_output(['sha256sum', str(self.bundle / 'SHA256SUMS')], text=True).split()[0]

    def select(self, argument='', first_boot='', released=None, media=''):
        source = (ASSETS / 'install.sh').read_text()
        middle = source[source.index('package check\n'):source.index('openssl verify ')]
        script = f'''set -euo pipefail
pki={self.pki}; state={self.state}; source_file=$state/bundle-source; bundle={argument}
download=; mount_path=
say() {{ :; }}; udevadm() {{ :; }}; dpkg() {{ echo arm64; }}
blkid() {{ echo "$TEST_MEDIA"; }}; find_media() {{ echo media; }}; mount() {{ :; }}
mktemp() {{ if [[ $2 == */run/* ]]; then echo {self.bundle}; else command mktemp "$@"; fi; }}
package() {{ echo "package $*" >&2; [ "$1" != release ] || echo "url digest {released or 'e' * 64} 99"; }}
download_bundle() {{ echo "download $1 $2 $4" >&2; cp -r {self.bundle} "$3/bundle"; }}
''' + middle + '\necho "sums=$sums"\n'
        return subprocess.run(['bash', '-c', script], text=True, capture_output=True, timeout=30,
                              env=dict(os.environ, MANET_FIRST_BOOT=first_boot, TEST_MEDIA=media))

    def test_first_boot_uses_what_the_flasher_named_and_never_asks_github(self):
        (self.pki / 'ots-bundle.sha256').write_text(self.sums + '\n')
        (self.state / 'bundle-source').write_text('flashed-url flashed-digest\n')
        result = self.select(first_boot='1')
        self.assertIn(f'sums={self.sums}', result.stdout, result.stderr)
        self.assertIn('download flashed-url flashed-digest', result.stderr)
        self.assertNotIn('package release', result.stderr)
        (self.pki / 'ots-bundle.sha256').write_text('f' * 64 + '\n')
        result = self.select(first_boot='1')
        self.assertEqual(result.returncode, 1)
        self.assertNotIn('package release', result.stderr)

    def test_later_runs_take_the_installed_release_instead_of_the_flashed_one(self):
        (self.pki / 'ots-bundle.sha256').write_text('f' * 64 + '\n')
        (self.state / 'bundle-source').write_text('flashed-url flashed-digest\n')
        result = self.select(released=self.sums)
        self.assertIn(f'sums={self.sums}', result.stdout, result.stderr)
        self.assertIn('download url digest 99', result.stderr)

    def test_a_radio_flashed_without_ots_installs_from_its_release(self):
        self.assertIn(f'sums={self.sums}', self.select(released=self.sums).stdout)
        result = self.select()
        self.assertEqual(result.returncode, 1)
        self.assertIn('not the one for this radio', result.stderr)

    def test_a_folder_must_hold_the_flashed_or_the_released_bundle(self):
        self.assertEqual(self.select(argument=self.bundle).returncode, 1)
        self.assertEqual(self.select(argument=self.bundle, released=self.sums).returncode, 0)
        (self.pki / 'ots-bundle.sha256').write_text(self.sums + '\n')
        result = self.select(argument=self.bundle)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('package release', result.stderr)


if __name__ == '__main__':
    unittest.main()
