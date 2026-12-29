"""Verify radio wipe carrying and the executor using only disposable files."""

import base64
import builtins
from contextlib import ExitStack
import errno
import hmac
import io
import os
from pathlib import Path
import runpy
import stat
import subprocess
import struct
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

import NodeInfo_pb2
import decoder
import manet_radio_wipe as wipe
import manet_registry_builder as registry
from manet_config_io import atomic_write, secure_radio_configs


TOOLS = Path(__file__).resolve().parent
PASSWORD = 'test mesh admin'


def node(order='', receipt='', **fields):
    """Build the fields that an Alfred telemetry record contributes."""
    return dict(RADIO_WIPE=order, RADIO_WIPED=receipt, **fields)


class WipeTests(unittest.TestCase):
    def setUp(self):
        """Use only temporary order state and a synthetic issuer."""
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        work = contexts.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(work)
        self.issuer = self.root / 'issuer.pem'
        self.issuer.write_text('-----BEGIN CERTIFICATE-----\nYWJj\n-----END CERTIFICATE-----\n')
        self.conf = self.root / 'mesh.conf'
        self.conf.write_text(f'admin_password={PASSWORD}\ndevice_name=Local\n')
        self.state = wipe.WipeState(self.root / 'state', self.root / 'runtime', self.conf, self.issuer)
        self.boot, self.seconds = 'boot-a', 100
        contexts.enter_context(patch.object(self.state, 'clock', side_effect=lambda: (self.boot, self.seconds)))
        self.systemd = contexts.enter_context(patch.object(wipe.subprocess, 'run'))
        contexts.enter_context(patch.object(wipe, 'root_disk', return_value=(Path('/dev/mmcblk0'), None)))

    def order(self, fp, password=PASSWORD):
        return wipe.record(password, fp, wipe.ORDER, bytes(range(16))).hex()

    def test_wire_matches_hmac_and_malformed_records_are_dropped(self):
        fp = '02' * 16
        salt = bytes(range(16))
        key = Scrypt(salt=b'MANET admin v1\0' + salt, length=32, n=2**15, r=8, p=1).derive(PASSWORD.encode())
        expected = hmac.digest(key, b'MANET radio wipe v1\0' + bytes.fromhex(fp), 'sha256')[:16]
        self.assertEqual(bytes.fromhex(self.order(fp)), bytes.fromhex(fp) + salt + expected)
        correct = bytes.fromhex(self.order(fp))
        receipt = wipe.record(PASSWORD, fp, wipe.CONFIRMATION, salt)
        payload = NodeInfo_pb2.NodeTelemetry(radio_wipe=[b'bad', correct, bytes(49)],
                                           radio_wiped=[receipt, b'bad'])
        self.assertEqual(decoder.wipe_fields(payload),
                         {'RADIO_WIPE': correct.hex(), 'RADIO_WIPED': receipt.hex()})
        self.assertEqual(decoder.decode_wipe_receipt(payload.SerializeToString()),
                         decoder.wipe_fields(payload))
        self.assertEqual(decoder.decode_wipe_receipt(
            NodeInfo_pb2.NodeTelemetry(radio_wiped=[receipt]).SerializeToString()), {})

    def test_wrong_password_and_wrong_fingerprint_do_not_start_executor(self):
        former = wipe.fingerprint_of_issuer(self.issuer)
        original = self.order(former)
        # Provisioning a new certificate changes the radio's wipe identity.
        self.issuer.write_text('-----BEGIN CERTIFICATE-----\nYWJk\n-----END CERTIFICATE-----\n')
        own = wipe.fingerprint_of_issuer(self.issuer)
        wrong = self.order(own, 'wrong password')
        tampered = own + original[32:]
        self.state.observe([node(' '.join((wrong, tampered, original, 'invalid')))], [])
        self.systemd.assert_not_called()
        self.assertEqual(self.state.read()['revoked'], [former])
        # A valid order naming our current certificate starts only once.
        order = self.order(own)
        self.state.observe([node(order)], [])
        self.state.observe([node(order)], [])
        self.systemd.assert_called_once_with(
            ['systemctl', 'start', '--no-block', 'manet-radio-wipe@mmcblk0.service'], check=True, timeout=5)
        self.assertEqual(self.state.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.state.stat().st_mode & 0o777, 0o700)

    def test_thirty_running_days_across_boots_then_ignore_stale_order(self):
        fp = '11' * 16
        order = self.order(fp)
        self.state.observe([node(order)], [])
        previous = self.state.path.stat().st_mtime_ns
        self.seconds += 599
        self.state.observe([node(order)], [])
        self.assertEqual(self.state.path.stat().st_mtime_ns, previous)
        self.seconds += 1
        self.state.observe([node(order)], [])
        self.assertEqual(self.state.read()['at'], 700)
        self.boot, self.seconds = 'boot-b', wipe.CARRY_SECONDS - 601
        self.state.observe([node(order)], [])
        self.assertEqual(len(self.state.view()['orders']), 1)
        self.seconds += 1
        self.state.observe([node(order)], [])
        self.assertEqual(self.state.view()['orders'], [])
        self.state.observe([node(order)], [])
        self.assertEqual(self.state.view()['orders'], [])
        self.assertEqual(self.state.read()['revoked'], [fp])

    def test_ninth_drops_oldest_and_revocations_are_bounded(self):
        for index in range(65):
            self.state.observe([node(self.order(f'{index:032x}'))], [])
        saved = self.state.read()
        self.assertEqual([entry['wire'][:32] for entry in saved['orders']],
                         [f'{index:032x}' for index in range(57, 65)])
        self.assertEqual(saved['revoked'], [f'{index:032x}' for index in range(1, 65)])
        self.state.observe([node(self.order(f'{1:032x}'))], [])
        self.assertEqual(saved, self.state.read())

    def test_confirmation_is_bound_to_its_domain_and_carried_order(self):
        fp = '11' * 16
        order = self.order(fp)
        receipt = wipe.record(PASSWORD, fp, wipe.CONFIRMATION).hex()
        self.state.observe([node(receipt=receipt)], [])
        self.assertEqual(self.state.view()['orders'], [])
        self.state.observe([node(order, order)], [])
        self.assertIsNone(self.state.view()['orders'][0]['confirmed_at'])
        self.state.observe([], [node(order, receipt)])
        first = self.state.view()['orders'][0]['confirmed_at']
        self.assertIsInstance(first, int)
        with patch.object(wipe.time, 'time', return_value=first + 5):
            self.state.observe([node(order, receipt)], [])
        self.assertEqual(self.state.view()['orders'][0]['confirmed_at'], first)

    def test_offline_target_exact_name_and_capacity_confirmation(self):
        target = 'ab' * 16
        self.state.observe([node(RADIO_CERT_FP=target, DEVICE_NAME='Field radio',
                                 LAST_REGISTRY_UPDATE='243', OBSERVED_AGE_SECONDS='10')], [])
        self.state.roster_path.unlink(missing_ok=True)
        for index in range(wipe.ORDER_LIMIT):
            self.state.observe([node(self.order(f'{index:032x}'))], [])
        with self.assertRaisesRegex(ValueError, 'name exactly'):
            self.state.issue(target, 'Field Radio', '')
        with self.assertRaisesRegex(ValueError, 'oldest'):
            self.state.issue(target, 'Field radio', 'wrong old order')
        self.state.issue(target, 'Field radio', '00' * 16)
        self.assertEqual(self.state.view()['orders'][-1]['fingerprint'], target)
        self.assertEqual(self.state.read()['roster'][target]['last_seen'], 233)
        self.systemd.assert_not_called()

    def test_local_issue_can_publish_its_own_receipt_and_order(self):
        own = wipe.fingerprint_of_issuer(self.issuer)
        self.state.issue(own, 'Local', '')
        module = runpy.run_path(str(TOOLS / 'manet-radio-wipe.py'))
        data = base64.b64decode(module['confirmation_payload'](self.state))
        fields = decoder.decode_wipe_receipt(data)
        self.assertEqual(fields['RADIO_WIPE'], self.state.read()['orders'][0]['wire'])
        self.assertTrue(fields['RADIO_WIPED'].startswith(own))

    def test_registry_reads_receipt_without_replacing_regular_telemetry(self):
        fingerprint = 'ab' * 16
        order = self.order(fingerprint)
        receipt = wipe.record(PASSWORD, fingerprint, wipe.CONFIRMATION).hex()
        mac = '02:00:00:00:00:01'

        def frame(message):
            payload = base64.b64encode(message.SerializeToString()).decode()
            return f'{{ "{mac}", "{payload}" }},\n'

        frames = {
            '67': frame(NodeInfo_pb2.NodeIdentity(hostname='radio-one')),
            '68': frame(NodeInfo_pb2.NodeTelemetry(device_name='North', uptime_seconds=99)),
            '80': frame(NodeInfo_pb2.NodeTelemetry(
                radio_wipe=[bytes.fromhex(order)], radio_wiped=[bytes.fromhex(receipt)])),
        }
        self.systemd.side_effect = lambda args, **_: SimpleNamespace(stdout=frames[args[-1]])
        uptime = self.root / 'uptime'
        uptime.write_text('1000 0')
        registry_file = self.root / 'registry'
        with patch.dict(os.environ, MESH_UPTIME_FILE=str(uptime)), \
                patch.object(wipe, 'WipeState', return_value=self.state):
            registry._build(registry_file, self.root / 'claims', self.root / 'observed')
            telemetry = NodeInfo_pb2.NodeTelemetry()
            wipe.add_telemetry(telemetry)
        observed = registry.previous_fields(registry_file)[mac.replace(':', '')]
        self.assertEqual(observed['DEVICE_NAME'], 'North')
        self.assertEqual(observed['RADIO_WIPED'], receipt)
        self.assertEqual(decoder.wipe_fields(telemetry), {'RADIO_WIPE': order, 'RADIO_WIPED': receipt})
        self.assertEqual(self.state.read()['revoked'], [fingerprint])


class ExecutorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wiper = runpy.run_path(str(TOOLS / 'manet-radio-wipe.py'))

    def test_file_fallback_reads_back_zero_and_opens_nothing_after_confirmation(self):
        device_class = self.wiper['Device']
        size = self.wiper['CHUNK'] + 512
        events = []
        with tempfile.TemporaryFile() as backing:
            backing.write(b'\xde' * size)
            backing.flush()
            device = device_class(backing.fileno(), size)
            self.addCleanup(device.zeroes.close)

            def unsupported(fd, request, _):
                self.assertEqual(fd, backing.fileno())
                events.append(request)
                raise OSError(errno.ENOTTY, 'Regular file has no discard ioctl')

            def confirm():
                events.append('confirmation')

            with patch.object(builtins, 'open', side_effect=AssertionError('opened a file')), \
                    patch.object(io, 'open', side_effect=AssertionError('opened a file')), \
                    patch.object(os, 'open', side_effect=AssertionError('opened a file')), \
                    patch.object(builtins, '__import__', side_effect=AssertionError('imported a module')), \
                    patch.object(self.wiper['subprocess'], 'Popen', side_effect=AssertionError('executed a helper')), \
                    patch.object(self.wiper['fcntl'], 'ioctl', unsupported), \
                    patch.object(device, 'block_radios', side_effect=lambda: events.append('rfkill')), \
                    patch.object(device, 'power_off', side_effect=lambda: events.append('poweroff')):
                self.wiper['execute'](device, confirm)
            backing.seek(0)
            self.assertEqual(backing.read(), bytes(size))
        self.assertEqual(events, ['confirmation', self.wiper['BLKDISCARD'],
                                  self.wiper['BLKSECDISCARD'], self.wiper['BLKDISCARD'],
                                  'rfkill', 'poweroff'])

    def test_mmc_command_layout_and_sanitize_support(self):
        fields = self.wiper['MMC_COMMAND']
        command = self.wiper['sanitize_command']()
        self.assertEqual(len(command), 72)
        self.assertEqual(self.wiper['MMC_IOC_CMD'], 0xc048b300)
        self.assertEqual(struct.unpack_from('<IIII', command), (1, 0, 6, 0x03a50100))
        self.assertEqual(struct.unpack_from('<I', command, 32)[0], 0x1d)
        self.assertGreaterEqual(struct.unpack_from('<I', command, 56)[0], 180000)
        self.assertEqual(struct.unpack_from('<Q', command, 64)[0], 0)

        import ctypes
        for supported in (False, True):
            steps = []
            with self.subTest(supported=supported), tempfile.TemporaryFile() as backing:
                def ioctl(_, request, argument):
                    if request == self.wiper['MMC_IOC_CMD'] and fields.unpack(argument)[2] == 8:
                        values = fields.unpack(argument)
                        self.assertEqual(values[8:11], (0x35, 512, 1))
                        ctypes.memset(values[-1] + 231, 64 if supported else 1, 1)
                        steps.append('ext_csd')
                    elif request == self.wiper['MMC_IOC_CMD']:
                        self.assertEqual(argument, command)
                        steps.append('sanitize')
                    else:
                        steps.append(request)
                with patch.object(self.wiper['fcntl'], 'ioctl', ioctl):
                    device = self.wiper['Device'](backing.fileno(), 512, True)
                    self.addCleanup(device.zeroes.close)
                    with patch.object(device, 'block_radios', side_effect=lambda: steps.append('rfkill')), \
                            patch.object(device, 'power_off', side_effect=lambda: steps.append('poweroff')):
                        self.wiper['execute'](device, lambda: steps.append('confirmation'))
            choice = 'sanitize' if supported else self.wiper['BLKSECDISCARD']
            self.assertEqual(steps, ['ext_csd', 'confirmation', self.wiper['BLKDISCARD'],
                                     choice, 'rfkill', 'poweroff'])

    def test_sysrq_is_the_last_preopened_write(self):
        writes = []
        with tempfile.TemporaryFile() as radio, tempfile.TemporaryFile() as power:
            wiper = self.wiper
            reboot = lambda cmd: writes.append(('reboot', cmd))
            device = wiper['Device'](None, 512, rfkill=radio.fileno(), sysrq=power.fileno(), reboot=reboot)
            self.addCleanup(device.zeroes.close)
            write = os.write

            def capture(fd, data):
                writes.append((fd, data))
                return write(fd, data)

            with patch.object(os, 'write', side_effect=capture), patch.object(wiper['time'], 'sleep'):
                device.block_radios()
                device.power_off()
            self.assertEqual(writes, [(radio.fileno(), struct.pack('=IBBBB', 0, 0, 3, 1, 0)),
                                      (power.fileno(), b'o'), ('reboot', 0x4321fedc)])

    def test_failed_methods_fall_back_and_still_power_off(self):
        # Sanitize fails: secure discard is next, then the radio goes down.
        device = Mock(supports_sanitize=True)
        device.sanitize.side_effect = OSError(errno.EIO, 'MMC rejected sanitize')
        with patch.object(os, 'write') as log:
            self.assertEqual(self.wiper['execute'](device, Mock()), 1)
        log.assert_called_once_with(2, b'Radio erase step failed, errno 5\n')
        device.discard.assert_called_with(True)
        device.overwrite.assert_not_called()
        device.block_radios.assert_called_once()
        device.power_off.assert_called_once()
        # Nothing works without an overwrite: overwrite, discard, sanitize, power off.
        device = Mock(supports_sanitize=True)
        device.discard.side_effect = OSError(errno.EOPNOTSUPP, 'no discard')
        with patch.object(os, 'write'):
            self.wiper['execute'](device, Mock())
        self.assertEqual([name for name, *_ in device.mock_calls],
                         ['discard', 'discard', 'overwrite', 'discard', 'sanitize',
                          'block_radios', 'power_off'])

    def test_safeguard_failures_never_stop_the_erase(self):
        wiper = self.wiper
        steps = []
        with tempfile.TemporaryDirectory() as scratch:
            disk = Path(scratch) / 'disk'
            disk.write_bytes(bytes(512))
            rfkill = Path(scratch) / 'missing/rfkill'
            fake_stat = os.stat(disk)
            sysdisk = Path(scratch) / 'sys'
            sysdisk.mkdir()
            env = wiper['run_wipe_executor'].__globals__
            original_open = os.open

            def opener(path, flags, *args):
                if path in ('/proc/sysrq-trigger', '/dev/rfkill'):
                    raise PermissionError(errno.EACCES, 'denied', path)
                return original_open(disk if path == Path('/dev/sda') else path, flags & ~os.O_DIRECT, *args)

            with patch.dict(env, {
                    'root_disk': lambda: (Path('/dev/sda'), sysdisk),
                    'confirmation_payload': lambda state: b'receipt',
                    'WipeState': Mock,
                    'publish': Mock(side_effect=subprocess.CalledProcessError(1, 'alfred')),
                    'pause_reset_sources': Mock(side_effect=ValueError('A hardware watchdog is still armed')),
                    'prevent_writeback': Mock(side_effect=OSError(errno.EBUSY, 'freeze refused')),
                    'execute': lambda device, confirm, window: (confirm(), steps.append(device))[1] and 7}), \
                    patch.object(os, 'open', side_effect=opener), \
                    patch.object(os, 'fstat', return_value=Mock(st_mode=stat.S_IFBLK, st_rdev=os.makedev(8, 0))), \
                    patch.object(wiper['fcntl'], 'ioctl', return_value=struct.pack('=Q', 512)), \
                    patch.object(Path, 'read_text', return_value='8:0\n'), \
                    patch.object(wiper['ctypes'], 'CDLL', return_value=Mock(mlockall=Mock(return_value=-1))):
                wiper['run_wipe_executor']('sda')
        self.assertEqual(len(steps), 1)
        self.assertIsNone(steps[0].rfkill)
        self.assertIsNone(steps[0].sysrq)


class FileModeTests(unittest.TestCase):
    def test_live_modes_and_atomic_restore_of_old_metadata(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            conf, halow, other = (root / name for name in ('mesh.conf', 'wpa_supplicant-wlan2-s1g.conf',
                                                          'wpa_supplicant-wlan0.conf'))
            for path in (conf, halow, other):
                path.write_text('old content')
                path.chmod(0o644)
            old = conf.stat()
            secure_radio_configs(conf, root)
            for path in (conf, halow):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                atomic_write(path, 'updated', old)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.read_text(), 'updated')
            self.assertEqual(other.stat().st_mode & 0o777, 0o644)

    def test_positioning_service_gets_only_its_own_settings(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            conf, projection = root / 'mesh.conf', root / 'positioning.conf'
            conf.write_text('positioning=y\nadmin_password=secret\nmesh_key=secret\npositioning_interface=wlan2\n')
            conf.chmod(0o600)
            positioning = runpy.run_path(str(TOOLS / 'manet-positioning.py'))
            positioning['export_config'](conf, projection)
            self.assertEqual(projection.read_text(), 'positioning=y\npositioning_interface=wlan2\n')


if __name__ == '__main__':
    unittest.main()
