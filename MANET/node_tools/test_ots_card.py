"""The OTS partition an offline flash puts on the card, run with stand-in disk tools."""
import base64
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

PROVISIONING = Path(__file__).resolve().parents[1] / 'provisioning'
TEMPLATE = (PROVISIONING / 'firstrun.sh.template').read_text()
FLASHER = (PROVISIONING / 'linux-flasher.sh').read_text()
MIB = 2048
PWSH = os.environ.get('MANET_PWSH') or shutil.which('pwsh')
# Each stand-in tool logs its arguments, plus its input for sfdisk.
LOGGER = f'''#!{sys.executable}
import os, sys
name = os.path.basename(sys.argv[0])
line = ' '.join([name] + sys.argv[1:])
if name == 'sfdisk' and not sys.stdin.isatty():
    given = sys.stdin.read().strip()
    line += ' <<< ' + given if given else ''
with open(os.environ['TEST_EVENTS'], 'a') as log:
    log.write(line + '\\n')
'''


def between(text, start, end):
    return start + text.split(start, 1)[1].split(end, 1)[0] + end


class CardTestCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix='manet-ots-card-')
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)
        self.bin = self.work / 'bin'
        self.bin.mkdir()
        self.events = self.work / 'events'
        self.events.write_text('')
        self.env = dict(os.environ, PATH=f'{self.bin}{os.pathsep}{os.environ["PATH"]}',
                        TEST_EVENTS=str(self.events), TEST_SYS=str(self.work / 'sys'))

    def tool(self, name, body=''):
        path = self.bin / name
        path.write_text(LOGGER + body)
        path.chmod(0o755)

    def logged(self):
        return self.events.read_text().splitlines()

    def run_shell(self, script):
        return subprocess.run(['bash', '-c', script], env=self.env, text=True,
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=30)

    def make_bundle(self, bundle, version=b'1.8.4-p4:arm64\n', omitted=()):
        (bundle / 'debs').mkdir(parents=True, exist_ok=True)
        files = {'VERSION': version, 'images.tar.gz': b'x' * 1000, 'debs/Packages': b'package index',
                 'debs/libcap2_1%3a2.75-10+deb13u1+b3_arm64.deb': b'deb',
                 'debs/containerd_1.7.24~ds1-6+deb13u1_arm64.deb': b'deb2'}
        lines = []
        for name, data in files.items():
            (bundle / name).write_bytes(data)
            if name not in omitted:
                lines.append(f'{hashlib.sha256(data).hexdigest()}  {name}\n')
        manifest = bundle / 'SHA256SUMS'
        manifest.write_text(''.join(lines))
        return hashlib.sha256(manifest.read_bytes()).hexdigest()


class CardGrowthTests(CardTestCase):
    """grow_root and remove_ots_partition from the first-boot template."""

    def setUp(self):
        super().setUp()
        self.tool('sfdisk')
        self.tool('resize2fs')
        self.tool('sync')
        # Like the kernel, partx -d forgets the partition.
        self.tool('partx', 'import shutil\nif sys.argv[1] == "-d":\n'
                           '    shutil.rmtree(os.path.join(os.environ["TEST_SYS"], "block/mmcblk0/mmcblk0p" + sys.argv[3]))\n')
        (self.bin / 'findmnt').write_text('#!/bin/sh\necho /dev/mmcblk0p2\n')
        (self.bin / 'lsblk').write_text('#!/bin/sh\ncase "$3" in /dev/sd*) echo sda ;; *) echo mmcblk0 ;; esac\n')
        (self.bin / 'blkid').write_text('#!/bin/sh\n[ -n "$TEST_MEDIA" ] && echo "$TEST_MEDIA"\n')
        for name in ('findmnt', 'lsblk', 'blkid'):
            (self.bin / name).chmod(0o755)
        source = between(TEMPLATE, '# BEGIN card root growth', '# END card root growth')
        self.source = source.replace('/sys/', str(self.work / 'sys') + '/')

    def card(self, root_sectors, media=None, disk=16 * 1024 * MIB):
        """A card with boot, root and perhaps MANET_OTS, as sysfs shows it."""
        partitions = {1: (8 * MIB, 512 * MIB), 2: (520 * MIB, root_sectors)}
        if media:
            partitions[3] = (disk - media, media)
        sysfs = self.work / 'sys'
        (sysfs / 'block/mmcblk0').mkdir(parents=True)
        (sysfs / 'block/mmcblk0/size').write_text(f'{disk}\n')
        (sysfs / 'class/block').mkdir(parents=True)
        for number, (start, size) in partitions.items():
            part = sysfs / f'block/mmcblk0/mmcblk0p{number}'
            part.mkdir()
            for key, value in (('partition', number), ('start', start), ('size', size)):
                (part / key).write_text(f'{value}\n')
            (sysfs / f'class/block/mmcblk0p{number}').symlink_to(part)

    def run_function(self, call, media=''):
        result = subprocess.run(['bash', '-c', self.source + '\n' + call], env=dict(self.env, TEST_MEDIA=media),
                                text=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.logged()

    def test_root_grows_up_to_the_ots_partition(self):
        self.card(2200 * MIB, media=622 * MIB)
        self.assertEqual(self.run_function('grow_root'), [
            'sfdisk --no-reread --no-tell-kernel -N 2 /dev/mmcblk0 <<< ,+',
            'partx -u --nr 2 /dev/mmcblk0',
            'resize2fs /dev/mmcblk0p2'])

    def test_a_root_that_fills_its_space_only_rechecks_the_filesystem(self):
        for label, layout in (('up to MANET_OTS', dict(root_sectors=16 * 1024 * MIB - 520 * MIB - 622 * MIB,
                                                       media=622 * MIB)),
                              ('to the end', dict(root_sectors=16 * 1024 * MIB - 520 * MIB)),
                              ('alignment slack', dict(root_sectors=16 * 1024 * MIB - 521 * MIB))):
            with self.subTest(label):
                self.setUp()
                self.card(**layout)
                self.assertEqual(self.run_function('grow_root'), ['resize2fs /dev/mmcblk0p2'])

    def test_the_ots_partition_gives_its_space_to_root(self):
        self.card(16 * 1024 * MIB - 520 * MIB - 622 * MIB, media=622 * MIB)
        self.assertEqual(self.run_function('remove_ots_partition', '/dev/mmcblk0p3'), [
            'sync',
            'sfdisk --no-reread --no-tell-kernel --delete /dev/mmcblk0 3',
            'partx -d --nr 3 /dev/mmcblk0',
            'sfdisk --no-reread --no-tell-kernel -N 2 /dev/mmcblk0 <<< ,+',
            'partx -u --nr 2 /dev/mmcblk0',
            'resize2fs /dev/mmcblk0p2'])

    def test_a_usb_drive_and_a_card_without_one_are_left_alone(self):
        self.card(16 * 1024 * MIB - 520 * MIB)
        for media in ('/dev/sda1', ''):
            with self.subTest(media or 'none'):
                self.assertEqual(self.run_function('remove_ots_partition', media), [])

    def test_the_card_partition_goes_even_beside_a_usb_drive(self):
        # blkid -L can name the USB drive. The card's own partition still goes.
        self.card(16 * 1024 * MIB - 520 * MIB - 622 * MIB, media=622 * MIB)
        logged = self.run_function('remove_ots_partition', '/dev/sda1\n/dev/mmcblk0p3')
        self.assertIn('sfdisk --no-reread --no-tell-kernel --delete /dev/mmcblk0 3', logged)

    def test_a_failed_step_stops_the_growth(self):
        self.card(2200 * MIB, media=622 * MIB)
        self.tool('sfdisk', 'sys.exit(1)\n')
        result = subprocess.run(['bash', '-c', self.source + '\ngrow_root'], env=self.env,
                                text=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertEqual([line.split()[0] for line in self.logged()], ['sfdisk'])


class OtsInstallStepTests(CardTestCase):
    """The provisioning step that installs OTS and then removes the partition."""

    def setUp(self):
        super().setUp()
        start = '# The optional OTS bundle comes from a MANET_OTS partition'
        step = between(TEMPLATE, start, '\nfi\n')
        self.pki = self.work / 'pki'
        self.pki.mkdir()
        (self.pki / 'ots-bundle.sha256').write_text('a' * 64 + '\n')
        self.state = self.work / 'state'
        self.state.mkdir()
        self.installer = self.work / 'install.sh'
        step = (step.replace('/etc/manet/tak-pki', str(self.pki))
                    .replace('/var/lib/manet-ots', str(self.state))
                    .replace('/usr/local/share/manet/ots/install.sh', str(self.installer)))
        self.step = ('remove_ots_partition() { echo "remove" >> "$TEST_EVENTS"; }\n'
                     'blkid() { [ -n "$TEST_MEDIA" ] && echo "$TEST_MEDIA"; }\n' + step)

    def run_step(self, media, installs, installed=False):
        self.installer.write_text(f'#!/bin/sh\necho "install $*" >> "$TEST_EVENTS"\nexit {0 if installs else 1}\n')
        self.installer.chmod(0o755)
        if installed:
            (self.state / 'compose.env').write_text('')
        result = subprocess.run(['bash', '-c', self.step], env=dict(self.env, TEST_MEDIA=media),
                                text=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.logged(), result.stdout

    def test_the_partition_goes_only_after_a_successful_install(self):
        self.assertEqual(self.run_step('/dev/mmcblk0p3', installs=True)[0], ['install ', 'remove'])
        self.events.write_text('')
        events, output = self.run_step('/dev/mmcblk0p3', installs=False)
        self.assertEqual(events, ['install '])
        self.assertIn('installation pending', output)

    def test_the_installer_is_told_where_the_release_bundle_is(self):
        self.run_step('', installs=True)
        self.assertEqual((self.state / 'bundle-source').read_text(), '__OTS_URL__ __OTS_SHA256__\n')
        rock = (PROVISIONING / 'rock3a-provision.sh.template').read_text()
        self.assertIn("echo '__OTS_URL__ __OTS_SHA256__' > /var/lib/manet-ots/bundle-source", rock)

    def test_a_mesh_without_ots_installs_nothing(self):
        (self.pki / 'ots-bundle.sha256').unlink()
        (self.pki / 'ots-host').write_text('tak.mesh.local\n')
        self.assertEqual(self.run_step('', installs=True), ([], ''))
        rock = (PROVISIONING / 'rock3a-provision.sh.template').read_text()
        self.assertIn('if [ -s /etc/manet/tak-pki/ots-bundle.sha256 ]; then', rock)

    def test_a_rerun_after_the_partition_went_keeps_the_install(self):
        events, output = self.run_step('', installs=False, installed=True)
        self.assertEqual(events, [])
        self.assertIn('already installed', output)

    def test_radio_setup_is_scheduled_only_after_the_install(self):
        # A power cut during the install must rerun setup alone, never setup
        # and radio setup together. The enable comes just before the disable,
        # so a cut cannot leave neither enabled.
        for name in ('firstrun.sh.template', 'rock3a-provision.sh.template'):
            with self.subTest(template=name):
                text = (PROVISIONING / name).read_text()
                enable = 'systemctl enable radio-setup-run-once.service'
                self.assertEqual(text.count(enable), 1)
                install = text.index('/usr/local/share/manet/ots/install.sh;')
                scheduled = text.index(enable)
                disable = text.index('systemctl disable mesh-provision')
                self.assertLess(install, scheduled)
                self.assertLess(scheduled, disable)
                unit = between(text, 'Description=Run radio setup script once after reboot', '\n[Service]')
                self.assertRegex(unit, r'(?m)^After=.*\bmesh-provision\.service\b')
                self.assertNotRegex(text[scheduled:disable], r'(?m)^\s*(apt|apt-get|/usr/local/\S+\.(sh|py)) ')

    def test_pi_boot_settings_are_flushed_before_handoff_and_card_files_go_after(self):
        spi = TEMPLATE.index('for _cfg in /boot/firmware/config.txt')
        uart = TEMPLATE.index('for _cmdline in /boot/firmware/cmdline.txt')
        enable = TEMPLATE.index('systemctl enable radio-setup-run-once.service')
        disable = TEMPLATE.index('systemctl disable mesh-provision', enable)
        self.assertLess(spi, uart)
        self.assertLess(uart, TEMPLATE.index('\nsync ', uart))
        self.assertLess(TEMPLATE.index('\nsync ', uart), enable)
        self.assertLess(TEMPLATE.index('\nsync ', disable), TEMPLATE.index('\nrm -f "/boot/firmware/', disable))

    def test_dpkg_recovery_precedes_apt_and_failure_stops_provisioning(self):
        provision = between(TEMPLATE, "<< 'PROVISIONEOF'", '\nPROVISIONEOF\n')
        rock = (PROVISIONING / 'rock3a-provision.sh.template').read_text()
        for text in (provision, rock):
            line = next(line for line in text.splitlines() if 'dpkg --configure -a' in line)
            self.assertLess(text.index(line), text.index('\napt update'))
            for status in (0, 1):
                with self.subTest(status=status):
                    result = self.run_shell(
                        'dpkg() { echo "$DEBIAN_FRONTEND $*"; return ' + str(status) + '; }\n'
                        + line + '\necho apt update')
                    self.assertEqual(result.returncode, status)
                    self.assertIn('noninteractive --configure -a', result.stdout)
                    self.assertEqual('apt update' in result.stdout, status == 0)

    def test_a_rerun_with_the_partition_still_there_installs_again(self):
        self.assertEqual(self.run_step('/dev/mmcblk0p3', installs=True, installed=True)[0],
                         ['install ', 'remove'])


class OtsMediaLookupTests(CardTestCase):
    """install.sh --usb takes the card's own partition over a USB drive."""

    def setUp(self):
        super().setUp()
        source = (PROVISIONING.parent / 'share/manet/ots/install.sh').read_text()
        self.lookup = 'set -euo pipefail\n' + between(source, '# BEGIN media lookup', '# END media lookup')
        (self.bin / 'findmnt').write_text('#!/bin/sh\necho /dev/mmcblk0p2\n')
        (self.bin / 'lsblk').write_text('#!/bin/sh\ncase "$3" in /dev/sd*) d=${3#/dev/}; echo "${d%%[0-9]*}" ;; '
                                        '*) echo mmcblk0 ;; esac\n')
        (self.bin / 'blkid').write_text('#!/bin/sh\n[ -n "$TEST_MEDIA" ] || exit 2\nprintf "%s\\n" $TEST_MEDIA\n')
        for name in ('findmnt', 'lsblk', 'blkid'):
            (self.bin / name).chmod(0o755)

    def find(self, *media):
        return subprocess.run(['bash', '-c', self.lookup + '\nfind_media'],
                              env=dict(self.env, TEST_MEDIA=' '.join(media)), text=True,
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=30)

    def test_the_card_partition_comes_first(self):
        for order in (('/dev/sda1', '/dev/mmcblk0p3'), ('/dev/mmcblk0p3', '/dev/sda1', '/dev/sdb1')):
            with self.subTest(order=order):
                result = self.find(*order)
                self.assertEqual((result.returncode, result.stdout), (0, '/dev/mmcblk0p3\n'), result.stderr)

    def test_one_usb_drive_is_used_and_two_are_refused(self):
        result = self.find('/dev/sda1')
        self.assertEqual((result.returncode, result.stdout), (0, '/dev/sda1\n'))
        result = self.find('/dev/sda1', '/dev/sdb1')
        self.assertEqual((result.returncode, result.stdout), (1, ''))
        self.assertIn('More than one MANET_OTS drive', result.stderr)

    def test_no_media_says_so(self):
        result = self.find()
        self.assertEqual((result.returncode, result.stdout), (1, ''))
        self.assertIn('OTS media is missing', result.stderr)


class OtsTrustBundleTests(CardTestCase):
    def test_installer_writes_only_the_mesh_root_to_ca_pem(self):
        source = (PROVISIONING.parent / 'share/manet/ots/install.sh').read_text()
        install = between(source, 'leaf_dir=$state/identity/', '# Staging stays outside app/')
        pki = self.work / 'pki'
        pki.mkdir()
        for name in ('root.pem', 'ots-server.pem', 'ots-server.key'):
            (pki / name).write_text(f'{name}\n')
        state = self.work / 'state'
        script = f'set -eu\numask 077\npki={pki}\nstate={state}\n' + install
        bundle = state / 'identity/ca.pem'
        result = self.run_shell(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(bundle.read_text(), 'root.pem\n')
        self.assertEqual(stat.S_IMODE(bundle.stat().st_mode), 0o600)
        self.assertEqual(list(bundle.parent.glob('.ca.*')), [])


class OtsDownloadTests(CardTestCase):
    """install.sh without media: the release bundle the flasher named."""

    URL = 'https://github.com/very-srs/MANET/releases/download/v9.9/manet-ots-arm64.tar'

    def setUp(self):
        super().setUp()
        source = (PROVISIONING.parent / 'share/manet/ots/install.sh').read_text()
        self.source = ('set -euo pipefail\nsleep() { :; }\nsay() { echo "$1"; }\n' +
                       between(source, '# BEGIN bundle download', '# END bundle download'))
        self.bundle = self.work / 'bundle'
        self.make_bundle(self.bundle)
        self.archive = self.work / 'release.tar'
        subprocess.run(['tar', '-cf', str(self.archive), '-C', str(self.bundle), '.'], check=True)
        self.digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.target = self.work / 'download'
        self.target.mkdir()

    def download(self, url, digest, cuts=0):
        """curl loses the connection halfway the first few times."""
        self.tool('curl', f'''
args = sys.argv
out = args[args.index('--output') + 1]
data = open({str(self.archive)!r}, 'rb').read()
have = os.path.getsize(out) if os.path.exists(out) else 0
calls = sum(line.startswith('curl') for line in open(os.environ['TEST_EVENTS']))
stop = calls <= {cuts}
with open(out, 'ab') as stream:
    stream.write(data[have:have + 700] if stop else data[have:])
sys.exit(18 if stop else 0)
''')
        return self.run_shell(self.source + f"\ndownload_bundle '{url}' '{digest}' {self.target}")

    def test_an_interrupted_download_goes_on_and_is_unpacked(self):
        result = self.download(self.URL, self.digest, cuts=3)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.logged()), 4)
        self.assertIn('--continue-at -', self.logged()[0])
        self.assertEqual((self.target / 'bundle/SHA256SUMS').read_bytes(), (self.bundle / 'SHA256SUMS').read_bytes())
        self.assertFalse((self.target / 'bundle.tar').exists())

    def test_a_download_that_keeps_failing_or_differs_is_refused(self):
        result = self.download(self.URL, self.digest, cuts=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Could not download OpenTAKServer', result.stderr)
        result = self.download(self.URL, '0' * 64)
        self.assertEqual(result.returncode, 1)
        self.assertIn('does not match the release checksum', result.stderr)
        self.assertFalse((self.target / 'bundle').exists())

    def test_only_a_release_file_is_downloaded(self):
        for url, digest in (('https://example.com/manet-ots-arm64.tar', self.digest), (self.URL, 'short')):
            result = self.download(url, digest)
            self.assertEqual(result.returncode, 1)
            self.assertIn('is not valid', result.stderr)
        self.assertEqual(self.logged(), [])


class FlasherTests(CardTestCase):
    """The Linux flasher's side: where the partition goes and when."""

    def setUp(self):
        super().setUp()
        self.source = between(FLASHER, '# --- OpenTAKServer on an offline card', '# --- Dependencies')
        self.bundle = self.work / 'bundle'
        self.digest = self.make_bundle(self.bundle)
        for name in ('mkfs.vfat', 'mount', 'umount', 'install', 'udevadm', 'partx', 'sfdisk'):
            self.tool(name)
        (self.bin / 'sudo').write_text('#!/bin/sh\nexec "$@"\n')
        (self.bin / 'sudo').chmod(0o755)

    def place(self, card_sectors, extra_partition=False):
        self.tool('blockdev', f'print({card_sectors})\n')
        extra = '    print("/dev/sdx3 : start=6000000, size=4096, type=c")\n' if extra_partition else ''
        self.tool('sfdisk', 'if sys.argv[1] == "-d":\n'
                            '    print("/dev/sdx1 : start=16384, size=1048576, type=c")\n'
                            '    print("/dev/sdx2 : start=1064960, size=4653056, type=83")\n'
                            + extra + 'elif "--append" in sys.argv:\n    sys.exit(1)\n')
        result = self.run_shell(self.source + f'\nOTS_BUNDLE_DIR={self.bundle}\nadd_ots_partition /dev/sdx')
        self.assertEqual(result.returncode, 1)
        return [line for line in self.logged() if line.startswith('sfdisk --append')], result.stderr

    def test_the_partition_fills_the_end_of_the_card_on_a_mebibyte_boundary(self):
        card = 16 * 1024 * MIB + 1234
        appended, _ = self.place(card)
        self.assertEqual(len(appended), 1)
        fields = dict(item.strip().split('=') for item in appended[0].split('<<< ', 1)[1].split(','))
        start, size = int(fields['start']), int(fields['size'])
        self.assertEqual((start % MIB, size % MIB, fields['type']), (0, 0, 'c'))
        self.assertLessEqual(start + size, card)
        self.assertGreater(start + size, card - MIB)
        self.assertGreaterEqual(size * 512, 1000 + 32 * 1024 * 1024)

    def test_a_card_too_small_for_ots_is_refused_before_it_changes(self):
        appended, error = self.place(8 * 1024 * MIB)
        self.assertEqual(appended, [])
        self.assertIn('too small for OpenTAKServer', error)

    def test_the_flasher_leaves_a_third_partition_alone(self):
        appended, error = self.place(16 * 1024 * MIB, extra_partition=True)
        self.assertEqual(appended, [])
        self.assertIn('exactly two partitions', error)
        self.assertEqual(self.logged(), ['sfdisk -d /dev/sdx'])

    def test_pre_imaging_capacity_includes_the_boot_area_and_ots(self):
        minimum = (520 + 8 * 1024 + 33) * MIB
        for sectors, expected in ((minimum - 1, 1), (minimum, 0)):
            with self.subTest(sectors=sectors):
                self.tool('blockdev', f'print({sectors})\n')
                result = self.run_shell(self.source + f'\nOTS_BUNDLE_DIR={self.bundle}\ncheck_ots_card_size /dev/sdx')
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual('too small for OpenTAKServer' in result.stderr, expected == 1)

    def test_bundle_checks_require_the_index_and_arm64_version(self):
        for record in ('VERSION', 'images.tar.gz', 'debs/Packages', 'empty', 'architecture', 'line ending'):
            with self.subTest(record=record):
                version = {'architecture': b'1.8.4-p4:amd64\n', 'line ending': b'1.8.4-p4:arm64\r\n'}.get(
                    record, b'1.8.4-p4:arm64\n')
                self.make_bundle(self.bundle, version, omitted=(record,))
                if record == 'empty':
                    (self.bundle / 'SHA256SUMS').write_text('')
                result = self.run_shell(self.source + f'\nOTS_BUNDLE_DIR={self.bundle}\ncheck_ots_bundle')
                self.assertEqual(result.returncode, 1)
                expected = '<version>:arm64' if record in ('architecture', 'line ending') else record
                self.assertIn(expected, result.stderr)

    def test_a_bundle_the_installer_would_refuse_never_reaches_a_card(self):
        for version, needed, good in (('p3', '1.8.4-p4', False), ('p4', '1.8.4-p4', True), ('p3', '', True)):
            with self.subTest(version=version, needed=needed):
                self.make_bundle(self.bundle, f'1.8.4-{version}:arm64\n'.encode())
                result = self.run_shell(self.source + f'\nOTS_BUNDLE_DIR={self.bundle}\nRELEASE_VERSION=0.589\n'
                                        f'OTS_VERSION={needed}\ncheck_ots_bundle')
                self.assertEqual(result.returncode == 0, good, result.stderr)
                self.assertEqual('is version 1.8.4-p3. MANET 0.589 needs 1.8.4-p4.' in result.stderr, not good)

    def test_answering_yes_is_all_a_profile_needs(self):
        ask = between(FLASHER, 'ask_mesh_ots() {', '\n}\n')
        script = self.source + '\n' + ask + '\nask_mesh_ots <<< ANSWER && echo "HOST=$OTS_HOST"'
        for answer, host in (('y', 'tak.mesh.local'), ('n', '')):
            result = self.run_shell(script.replace('ANSWER', answer))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f'HOST={host}\n', result.stdout)

    def test_the_digest_comes_from_the_release_or_the_bundle_on_the_card(self):
        prepare = ('\nOTS_HOST=tak.mesh.local\nprepare_ots_bundle && echo "HASH=$OTS_BUNDLE_HASH"')
        release = f'\nOTS_URL=https://x/manet-ots-arm64.tar\nOTS_SHA256=1\nOTS_SUMS_SHA256={"b" * 64}'
        custom = f'\nOTS_BUNDLE_DIR={self.bundle}'
        for settings, expected in (('\nOFFLINE=0' + release, 'b' * 64),
                                   ('\nOFFLINE=0' + release + custom, 'b' * 64),
                                   ('\nOFFLINE=1' + release + custom, self.digest)):
            with self.subTest(settings=settings):
                result = self.run_shell(self.source + settings + prepare)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'HASH={expected}', result.stdout)
        result = self.run_shell(self.source + '\nOFFLINE=0\nRELEASE_VERSION=0.588' + prepare)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Release 0.588 does not include OpenTAKServer', result.stderr)

    def test_an_offline_flash_downloads_the_release_bundle_once(self):
        subprocess.run(['tar', '-cf', str(self.work / 'release.tar'), '-C', str(self.bundle), '.'], check=True)
        fetch = ('\nfetch_release_file() { echo fetched >> "$TEST_EVENTS"; mkdir -p packages; '
                 f'cp {self.work}/release.tar packages/manet-ots-arm64.tar; '
                 'RELEASE_FILE="$PWD/packages/manet-ots-arm64.tar"; }\nOFFLINE_FILE_DIR=packages')
        script = (f'cd {self.work}\n' + self.source + fetch + f'\nOFFLINE=1\nOTS_URL=x\nOTS_SUMS_SHA256={self.digest}'
                  '\nOTS_HOST=tak.mesh.local\nprepare_ots_bundle && echo "HASH=$OTS_BUNDLE_HASH DIR=$OTS_BUNDLE_DIR"')
        folder = self.work / 'packages/ots-bundle'
        for damaged, fetched in ((False, 1), (False, 1), (True, 2)):
            if damaged:
                (folder / 'images.tar.gz').write_bytes(b'damaged')
            result = self.run_shell(script)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f'HASH={self.digest} DIR={folder}', result.stdout)
            self.assertEqual(self.logged().count('fetched'), fetched)
            self.assertEqual(sorted(p.name for p in (self.work / 'packages').iterdir()), ['ots-bundle'])
        kit_dir = self.work / 'kit'
        kit_dir.mkdir()
        (kit_dir / 'ots-bundle').symlink_to(self.bundle)
        kit = script.replace('\nOFFLINE=1', f'\nKIT_DIR={kit_dir}\nOFFLINE=1')
        result = self.run_shell(kit)
        self.assertIn(f'HASH={self.digest} DIR={kit_dir}/ots-bundle', result.stdout, result.stderr)
        # A kit made for one release and used again for another.
        for sums in ('b' * 64, ''):
            result = self.run_shell(kit.replace(f'OTS_SUMS_SHA256={self.digest}', f'OTS_SUMS_SHA256={sums}'))
            self.assertEqual(result.returncode, 1)
            self.assertIn('Make the kit again' if sums else 'does not include OpenTAKServer', result.stderr)

    def test_only_the_release_bundle_can_be_downloaded_instead(self):
        script = self.source + '\nOTS_URL=url\nOTS_SUMS_SHA256=a\nOTS_BUNDLE_HASH=HASH\necho "[$(ots_download "$OTS_URL")]"'
        for digest, expected in (('a', '[url]'), ('b', '[]'), ('', '[]')):
            self.assertIn(expected, self.run_shell(script.replace('HASH=HASH', 'HASH=' + digest)).stdout)

    def test_order_in_a_flash(self):
        flash = between(FLASHER, 'flash_rpi() {', '\nask_mesh_ots() {')
        # The certificates name the digest of the bundle the card carries.
        self.assertLess(flash.index('prepare_ots_bundle || return 1'), flash.index('mesh-pki.py" issue'))
        self.assertLess(flash.index('check_ots_card_size "$target"'), flash.index('prepare_flash_target "$target"'))
        self.assertLess(flash.index('copy_files_to_card "$target"'), flash.index('add_ots_partition "$target"'))
        # Raspberry Pi OS keeps its own first-boot steps, including the new disk ID.
        self.assertNotIn('cmdline', self.source)


@unittest.skipUnless(PWSH, 'PowerShell is required for the Windows flasher tests')
class WindowsFlasherTests(CardTestCase):
    """The Windows flasher's side, with the Storage cmdlets stood in for."""

    FUNCTIONS = ('Get-OtsBundleDir', 'Get-ReleaseOtsBundle', 'Select-OtsBundle', 'Get-OtsBundleFiles', 'Assert-OtsBundle', 'Get-OtsPartitionSize',
                 'Assert-OtsCardSize', 'Add-OtsPartition', 'Invoke-RpiImagerFlash')
    PRELUDE = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($env:TEST_ENGINE, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }
foreach ($name in @(NAMES)) {
    $function = $ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name}, $true)
    Invoke-Expression $function.Extent.Text
}
$Script:OtsBundleChecked = ''
$Script:OtsBundleFetched = ''
$OTS_BUNDLE = 'manet-ots-arm64.tar'
$OTS_ROOT_MIN_BYTES = 8GB
$PI_OS_ROOT_START_BYTES = 520MB
function Write-Host { }
function Get-ReleaseInstallAsset { [pscustomobject]@{ Version = '0.589'; OtsVersion = '1.8.4-p4' } }
function Log($text) { Add-Content -LiteralPath $env:TEST_EVENTS -Value $text }
function Get-Disk {
    if ($env:TEST_DISK_FAIL) { throw 'disk unavailable' }
    [pscustomobject]@{ Size = [int64]$env:TEST_CARD }
}
function Get-Partition { param($DiskNumber, $PartitionNumber, $ErrorAction)
    if ($PartitionNumber -eq 3) {
        [pscustomobject]@{ DriveLetter = $Script:TestDriveLetter }
    } else {
        [pscustomobject]@{ PartitionNumber = 1; Offset = 8MB }
        [pscustomobject]@{ PartitionNumber = 2; Offset = 520MB }
        if ($env:TEST_EXTRA_PARTITION) { [pscustomobject]@{ PartitionNumber = 3; Offset = 4GB } }
    }
}
$Script:TestDriveLetter = if ($env:TEST_ASSIGN_LETTER) { [char]0 } else { 'Q' }
function New-Partition { param($DiskNumber, $Offset, $Size, $MbrType, $ErrorAction)
    Log "new-partition $Offset $Size $MbrType"; [pscustomobject]@{ PartitionNumber = 3 } }
function Format-Volume { param($Partition, $FileSystem, $NewFileSystemLabel, [switch]$Force, $Confirm, $ErrorAction)
    Log "format $FileSystem $NewFileSystemLabel" }
function Add-PartitionAccessPath { Log 'add-letter'; $Script:TestDriveLetter = 'Q' }
function Remove-PartitionAccessPath { Log 'remove-letter' }
function Write-VolumeCache { }
function Start-Sleep { }
function Remove-Partition { param($DiskNumber, $PartitionNumber, $Confirm, $ErrorAction) Log "remove-partition $PartitionNumber" }
""".replace('NAMES', ', '.join(f"'{name}'" for name in FUNCTIONS))

    def setUp(self):
        super().setUp()
        self.bundle = self.work / 'ots-bundle'
        self.digest = self.make_bundle(self.bundle)
        (self.work / 'card').mkdir()

    def run_pwsh(self, body, card=16 * 2**30, **env):
        path = self.work / 'test.ps1'
        path.write_text(self.PRELUDE + body)
        environment = dict(self.env, TEST_ENGINE=str(PROVISIONING / 'windows.ps1'), TEST_CARD=str(card),
                           TEST_CARD_DIR=str(self.work / 'card'), MANET_KIT_DIR=str(self.work), MANET_OTS_BUNDLE=str(self.bundle))
        environment.update(env)
        result = subprocess.run([PWSH, '-NoProfile', '-File', str(path)], text=True, capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=120, env=environment)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.strip()

    def test_the_bundle_is_checked_and_names_the_digest(self):
        out = self.run_pwsh('Assert-OtsBundle; Write-Output $Script:OTS_BUNDLE_HASH')
        self.assertEqual(out, self.digest)
        (self.bundle / 'images.tar.gz').write_bytes(b'damaged')
        out = self.run_pwsh('try { Assert-OtsBundle; "accepted" } catch { $_.Exception.Message }')
        self.assertIn('damaged: images.tar.gz', out)

    def test_bundle_checks_require_the_index_and_arm64_version(self):
        for record in ('VERSION', 'images.tar.gz', 'debs/Packages', 'empty', 'architecture', 'line ending'):
            with self.subTest(record=record):
                version = {'architecture': b'1.8.4-p4:amd64\n', 'line ending': b'1.8.4-p4:arm64\r\n'}.get(
                    record, b'1.8.4-p4:arm64\n')
                self.make_bundle(self.bundle, version, omitted=(record,))
                if record == 'empty':
                    (self.bundle / 'SHA256SUMS').write_text('')
                out = self.run_pwsh('try { Assert-OtsBundle; "accepted" } catch { $_.Exception.Message }')
                expected = '<version>:arm64' if record in ('architecture', 'line ending') else record
                self.assertIn(expected, out)

    def test_a_bundle_the_installer_would_refuse_never_reaches_a_card(self):
        self.make_bundle(self.bundle, b'1.8.4-p3:arm64\n')
        out = self.run_pwsh('try { Assert-OtsBundle; "accepted" } catch { $_.Exception.Message }')
        self.assertIn('is version 1.8.4-p3. MANET 0.589 needs 1.8.4-p4.', out)

    def test_the_partition_goes_at_the_end_and_is_removed_when_the_copy_fails(self):
        card = 16 * 2**30 + 1234
        out = self.run_pwsh('Assert-OtsBundle; Add-OtsPartition -DiskNumber 4', card)
        new, fmt, removed = self.logged()
        _, offset, size, kind = new.split()
        offset, size = int(offset), int(size)
        self.assertEqual((offset % 2**20, size % 2**20, kind), (0, 0, 'FAT32'))
        self.assertLessEqual(offset + size, card)
        self.assertGreater(offset + size, card - 2**20)
        self.assertEqual((fmt, removed), ('format FAT32 MANET_OTS', 'remove-partition 3'))
        # The stand-in drive Q: does not exist here, so the copy fails.
        self.assertTrue(out)

    def test_a_card_too_small_for_ots_is_refused_before_it_changes(self):
        out = self.run_pwsh('Assert-OtsBundle; Add-OtsPartition -DiskNumber 4', 8 * 2**30)
        self.assertIn('too small for OpenTAKServer', out)
        self.assertEqual(self.logged(), [])

    def test_the_flasher_leaves_a_third_partition_alone(self):
        out = self.run_pwsh('Assert-OtsBundle; Add-OtsPartition -DiskNumber 4', TEST_EXTRA_PARTITION='1')
        self.assertIn('exactly two partitions', out)
        self.assertEqual(self.logged(), [])

    def test_only_the_drive_letter_added_by_the_flasher_is_removed(self):
        for assign in ('', '1'):
            with self.subTest(assign=assign):
                self.events.write_text('')
                out = self.run_pwsh(r'''
$null = New-PSDrive -Name Q -PSProvider FileSystem -Root $env:TEST_CARD_DIR
Assert-OtsBundle
"[$(Add-OtsPartition -DiskNumber 4)]"
''', TEST_ASSIGN_LETTER=assign)
                self.assertEqual(out, '[]')
                self.assertEqual(self.logged()[2:], ['add-letter', 'remove-letter'] if assign else [])
                self.assertEqual((self.work / 'card' / 'SHA256SUMS').read_bytes(),
                                 (self.bundle / 'SHA256SUMS').read_bytes())

    def test_manifest_sizing_and_storage_errors_return_a_reason(self):
        for change, expected in (
            ("Set-Content -LiteralPath (Join-Path (Get-OtsBundleDir) 'SHA256SUMS') 'truncated'", 'SHA256SUMS is damaged'),
            ("Remove-Item -LiteralPath (Join-Path (Get-OtsBundleDir) 'VERSION')", 'VERSION'),
            ("$env:TEST_DISK_FAIL = '1'", 'disk unavailable'),
        ):
            with self.subTest(expected=expected):
                self.make_bundle(self.bundle)
                out = self.run_pwsh(f'Assert-OtsBundle\n{change}\nAdd-OtsPartition -DiskNumber 4')
                self.assertIn(expected, out)
                self.assertEqual(self.logged(), [])

    def test_pre_imaging_capacity_includes_the_boot_area_and_ots(self):
        script = r'''
function Get-RpiImagerExtraArgs { }
function Invoke-FakeImager { Log 'imaged'; $global:LASTEXITCODE = 0 }
$Script:OFFLINE = $env:MANET_OFFLINE -eq '1'
$Script:OTS_HOST = $env:TEST_OTS_HOST
$Script:RPI_IMAGER_PATH = 'Invoke-FakeImager'
Assert-OtsBundle
$result = Invoke-RpiImagerFlash -DiskNumber 4 -ScriptPath 'firstrun.sh'
"$($result.Ok) $($result.Error)"
'''
        minimum = (520 + 8 * 1024 + 33) * 2**20
        for card, offline, host, accepted in ((minimum - 1, '1', 'tak.mesh.local', False),
                                               (minimum, '1', 'tak.mesh.local', True),
                                               (minimum - 1, '0', 'tak.mesh.local', True),
                                               (minimum - 1, '1', '', True)):
            with self.subTest(card=card, offline=offline, host=host):
                self.events.write_text('')
                out = self.run_pwsh(script, card, MANET_OFFLINE=offline, TEST_OTS_HOST=host)
                self.assertIn('True' if accepted else 'False The card is too small for OpenTAKServer', out)
                self.assertEqual(self.logged(), ['imaged'] if accepted else [])

    def test_the_digest_comes_from_the_release_or_the_bundle_on_the_card(self):
        subprocess.run(['tar', '-cf', str(self.work / 'release.tar'), '-C', str(self.bundle), '.'], check=True)
        script = r'''
$OFFLINE_FILE_DIR = Join-Path $env:TEST_CARD_DIR 'packages'
function Get-ReleaseInstallAsset {
    [pscustomobject]@{ Version = '9.9'; OtsUrl = $env:TEST_OTS_URL; OtsSha256 = 'x'; OtsSumsSha256 = $env:TEST_SUMS }
}
function Get-ReleaseFile { param($Name, $Url, $Sha256)
    Log "fetched $Name"
    $null = New-Item -ItemType Directory -Force -Path $OFFLINE_FILE_DIR
    Copy-Item -LiteralPath $env:TEST_ARCHIVE -Destination (Join-Path $OFFLINE_FILE_DIR $Name)
    Join-Path $OFFLINE_FILE_DIR $Name
}
$Script:OFFLINE = $env:TEST_OFFLINE -eq '1'
$Script:OTS_HOST = 'tak.mesh.local'
try { Select-OtsBundle; "$Script:OTS_BUNDLE_HASH $(Get-OtsBundleDir)" } catch { $_.Exception.Message }
'''
        release = dict(TEST_OTS_URL='https://x', TEST_SUMS=self.digest, TEST_ARCHIVE=str(self.work / 'release.tar'), MANET_OTS_BUNDLE='')
        folder = self.work / 'card/packages/ots-bundle'
        out = self.run_pwsh(script, TEST_OFFLINE='0', MANET_KIT_DIR='', **release)
        self.assertEqual((out, self.logged()), (self.digest, []))
        out = self.run_pwsh(script, TEST_OFFLINE='0', MANET_KIT_DIR='', MANET_OTS_BUNDLE='')
        self.assertIn('Release 9.9 does not include OpenTAKServer', out)
        for _ in range(2):
            out = self.run_pwsh(script, TEST_OFFLINE='1', MANET_KIT_DIR='', **release)
            self.assertEqual(out, f'{self.digest} {folder}')
            self.assertEqual(self.logged(), ['fetched manet-ots-arm64.tar'])
        self.assertEqual([p.name for p in folder.parent.iterdir()], ['ots-bundle'])
        # A kit carries its own, and never downloads.
        out = self.run_pwsh(script, TEST_OFFLINE='1', **release)
        self.assertEqual(out, f'{self.digest} {self.bundle}')
        for wrong in (dict(release, MANET_KIT_DIR='/none'), dict(release, TEST_SUMS='b' * 64)):
            self.assertIn('Make the kit again', self.run_pwsh(script, TEST_OFFLINE='1', **wrong))

    def test_launcher_passes_the_bundle_path_as_an_encoded_uac_argument(self):
        launcher = (PROVISIONING / 'Flash a Radio.cmd').read_text()
        relaunch = between(launcher, '    if (-not $admin) {', '\n    }\n')
        script = r'''
function Start-Process { param($FilePath, $ArgumentList, $Verb, [switch]$Wait, [switch]$PassThru)
    Log ($ArgumentList -join "`n")
    [pscustomobject]@{ ExitCode = 0 }
}
$admin = $false
''' + relaunch
        self.assertIn('set "MANET_OTS_BUNDLE_B64=%~2"', launcher)
        decode = between(launcher, '    if ($env:MANET_OTS_BUNDLE_B64) {', '\n    }\n')
        # Paths whose encoding ends in no, one and two padding characters.
        for path in (r'C:\kits & radios (ü)!%name%\ots-bundle', r'C:\kits', r'C:\kits1', r'C:\kits12'):
            with self.subTest(path=path):
                self.run_pwsh(script, MANET_OTS_BUNDLE=path, MANET_ELEVATED='0', MANET_OFFLINE='1')
                self.assertEqual(self.logged()[-2], '--ots-bundle-b64')
                encoded = self.logged()[-1]
                # cmd.exe splits unquoted arguments at these characters.
                self.assertNotRegex(encoded, r'[=,;\s]')
                self.assertEqual(self.run_pwsh(decode + '$env:MANET_OTS_BUNDLE', MANET_OTS_BUNDLE_B64=encoded), path)

    def test_both_front_ends_add_it_after_the_offline_files(self):
        engine = (PROVISIONING / 'windows.ps1').read_text()
        gui = (PROVISIONING / 'manet-flasher.ps1').read_text()
        for text in (engine, gui):
            self.assertIn('Copy-OfflineToCard -DiskNumber $Script:TARGET_DEVICE', text)
            self.assertNotIn('Copy-FilesToCard -DiskNumber $Script:TARGET_DEVICE', text)
        offline = between(engine, 'function Get-OfflineFiles {', '\n}\n')
        self.assertIn('Select-OtsBundle', offline)
        start = between(gui, 'function Start-RpiFlash {', '\n}\n')
        self.assertLess(start.index('Assert-OtsCardSize'), start.index('Start-Process -FilePath'))


if __name__ == '__main__':
    unittest.main()
