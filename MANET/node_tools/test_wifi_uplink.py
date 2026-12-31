"""Exercise built-in client ownership and channel following on a simulated PHY."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import time
import unittest
from unittest import mock

import manet_wifi_uplink as wifi
import manet_acs_agreement as agreement
from test_acs_agreement import status as acs_status
from test_ap_mesh_transitions import Harness, SimTransition

TOOLS = Path(__file__).parent
PROFILE = dict(enabled=True, iface='wlan1', ssid='house', password='local-secret',
               bssid='02:00:00:00:01:01', security='wpa2', freq=5180)
SCAN = '''BSS 02:00:00:00:01:01(on wlan1)
\tfreq: 5180
\tsignal: -39.00 dBm
\tcapability: ESS Privacy (0x0011)
\tSSID: house
\tRSN:
\t\t * Authentication suites: PSK
BSS 02:00:00:00:01:02(on wlan1)
\tfreq: 5260
\tsignal: -45.00 dBm
\tcapability: ESS Privacy (0x0011)
\tSSID: <img onerror=bad>
\tRSN:
\t\t * Authentication suites: SAE
BSS 02:00:00:00:01:03(on wlan1)
\tfreq: 5200
\tsignal: -50.00 dBm
\tcapability: ESS Privacy (0x0011)
\tSSID: enterprise
\tRSN:
\t\t * Authentication suites: IEEE 802.1X
'''


class ClientModel(SimTransition):
    def __init__(self, radio, wpa):
        super().__init__(radio, wpa)
        self.associated = None
        self.ap_freq = None
        self.ap_state = ''
        self.ap_follow = False
        self.csa_works = True
        self.sets_backup = True
        self.scan_fails = False
        self.unavailable = False
        self.dfs_available = False
        self.address = '192.0.2.10'
        self.client_enabled = True
        self.cac_at = None
        self.scan_busy = 0
        self.follower_supported = False
        self.moves_to_radar = False
        self.ap_start_fails = False
        self.unexpected_cac = False
        # None keeps the default SCAN capture. A string replaces it.
        self.scan_output = None
        # False models a client that associates but fails its key handshake.
        self.completes = True
        # Scans to refuse before scanning normally, and a failing iw link.
        self.scan_errors = 0
        self.link_fails = False

    def advance_dfs(self, seconds):
        """Model FCC scans blocked for the whole lifetime of a DFS AP."""
        if self.ap_state == 'DFS':
            if self.cac_at is None:
                self.cac_at = seconds
            if seconds - self.cac_at >= 60:
                self.ap_state = 'ENABLED'
        else:
            self.cac_at = None
        if self.associated is None and self.client_enabled:
            if self.ap_state and self.ap_freq == 5260 and not self.follower_supported:
                self.scan_busy += 1
            else:
                self.associated = 5260

    def radio_info(self, iface):
        info = super().radio_info(iface)
        if iface == 'wlan3':
            info = info.replace('wiphy 0', 'wiphy 3')
        return info

    def command(self, args, timeout=10):
        self.sim.calls.append(' '.join(args))
        if args[:2] == ['iw', 'phy'] and args[-1] == 'channels':
            state = ('unavailable' if self.unavailable else
                     'available' if self.dfs_available else 'usable')
            return '\n'.join(f'* {f} MHz [{wifi.frequency_channel(f)}]\n  Radar detection\n'
                             f'  DFS state: {state} (for 9 sec)' for f in (5260, 5280))
        if args[:2] == ['iw', 'phy'] and args[-1] == 'info':
            band = '2.4' if args[2] == 'phy0' else '5'
            frequencies = [2412, 2437, 2462] if band == '2.4' else [5180, 5200, 5260, 5280]
            if args[2] == 'phy3':
                # The onboard Broadcom radio covers both bands.
                frequencies = [2412, 2437, 2462, 5180, 5200, 5260, 5280]
            return '* mesh point\n' + '\n'.join(f'* {f}.0 MHz [{wifi.frequency_channel(f)}] (23 dBm)' +
                             (' (radar detection)' if f in (5260, 5280) else '')
                             for f in frequencies)
        if args[:2] == ['iw', 'phy'] and args[3:5] == ['interface', 'add']:
            vif = self.sysnet / wifi.AP_VIF
            (vif / 'phy80211').mkdir(parents=True, exist_ok=True)
            (vif / 'phy80211/name').write_text(args[2])
            address = (args[args.index('addr') + 1] if 'addr' in args
                       else (self.sysnet / 'wlan1/address').read_text())
            (vif / 'address').write_text(address)
            self.sim.kind[wifi.AP_VIF] = 'AP'
            return ''
        if args[:4] == ['ip', 'link', 'set', wifi.AP_VIF]:
            if args[4] == 'address':
                (self.sysnet / wifi.AP_VIF / 'address').write_text(args[5])
            return ''
        if args[:5] == ['ip', '-4', '-j', 'addr', 'show']:
            addresses = ([{'family': 'inet', 'local': self.address}]
                         if self.address else [])
            return json.dumps([{'addr_info': addresses}])
        if args == ['iw', 'dev', wifi.AP_VIF, 'del']:
            shutil.rmtree(self.sysnet / wifi.AP_VIF)
            return ''
        if args[:2] == ['iw', 'dev'] and args[3] == 'scan':
            if self.scan_fails:
                raise subprocess.CalledProcessError(1, args)
            if self.scan_errors:
                self.scan_errors -= 1
                raise subprocess.CalledProcessError(240, args, stderr='Device or resource busy')
            self.assert_no_ap = 'hostapd.service' not in self.sim.active
            if self.scan_output is not None:
                return self.scan_output
            if args[2] == 'wlan0':
                return (SCAN.replace('5180', '2412').replace('5260', '2437')
                        .replace('5200', '2462'))
            return SCAN
        if args[:2] == ['iw', 'dev'] and args[3] == 'link':
            if self.link_fails:
                raise subprocess.TimeoutExpired(args, timeout)
            return f'Connected to {PROFILE["bssid"]}\n\tfreq: {self.associated}\n' if self.associated else 'Not connected.\n'
        if args == ['/usr/sbin/hostapd', '-v']:
            version = 'hostapd v' + (wifi.DFS_FOLLOW_MARKER if self.follower_supported else '2.10')
            raise subprocess.CalledProcessError(1, args, stderr=version)
        if args[0] == 'hostapd_cli':
            if 'status' in args:
                return (f'state={self.ap_state}\nfreq={self.ap_freq or ""}\n'
                        f'dfs_follow_station={int(self.ap_follow)}\n'
                        + 'csa_dfs_available=1\n' * self.moves_to_radar)
            if 'chanlist' in args:
                return 'OK\n' if self.sets_backup else ''
            if 'chan_switch' in args:
                freq = int(args[args.index('chan_switch') + 2])
                if self.csa_works:
                    self.ap_freq = freq
                return 'OK\n'
        if args[0] == 'wpa_cli' and args[-1] in ('disconnect', 'reconnect'):
            self.client_enabled = args[-1] == 'reconnect'
            if args[-1] == 'disconnect':
                self.associated = None
            return 'OK\n'
        if args[0] == 'wpa_cli' and args[-1] == 'status':
            if self.associated is None:
                return 'wpa_state=SCANNING\n'
            if not self.completes:
                return 'wpa_state=4WAY_HANDSHAKE\n'
            profile = json.loads(Path(os.environ['MANET_WIFI_UPLINK_CONFIG']).read_text())
            return ('wpa_state=COMPLETED\nid_str=' + profile.get('save_id', '') +
                    '\nbssid=' + profile.get('bssid', '') + '\n')
        if args[:2] in (['systemctl', 'start'], ['systemctl', 'restart']) and args[2] == 'hostapd.service':
            if self.ap_start_fails:
                raise subprocess.CalledProcessError(1, args)
            self.ap_freq = 5000 + 5 * int(re.search(r'^channel=(\d+)', Path(os.environ['MANET_HOSTAPD_CONF']).read_text(), re.M)[1])
            follow = 'dfs_follow_station=1' in Path(os.environ['MANET_HOSTAPD_CONF']).read_text()
            self.ap_file.parent.mkdir(parents=True, exist_ok=True)
            self.ap_file.write_text(wifi.load_kv_file(Path(os.environ['MANET_HOSTAPD_CONF']))['interface'] + '\n')
            self.ap_follow = follow
            self.ap_state = ('DFS' if self.ap_freq in (5260, 5280) and
                             (not follow or self.unexpected_cac) else 'ENABLED')
        if args[:3] == ['systemctl', 'stop', 'hostapd.service']:
            self.ap_state = ''
        # Avoid duplicate recording in the base simulation.
        self.sim.calls.pop()
        return super().command(args, timeout)


class UplinkHarness(Harness):
    def setUp(self):
        super().setUp()
        self.env2 = mock.patch.dict(os.environ, {
            'MANET_WIFI_UPLINK_CONFIG': str(self.root / 'etc/wifi.json'),
            'MANET_NETWORKD_DIR': str(self.root / 'network'),
            'MANET_RADIO_SETUP_LOCK': str(self.root / 'setup.lock'),
            'MANET_HOSTAPD_CONF': str(self.root / 'hostapd.conf'),
            'MANET_AVAHI_ROOT': str(self.root)})
        self.env2.start()
        self.addCleanup(self.env2.stop)
        self.mode('wireless')
        self.write('halow_if', 'wlan2')
        self.write('no_mesh_if', '')
        self.radio.bat.add('wlan2')
        (self.root / 'hostapd.conf').write_text('interface=wlan1\nssid=EUD\nwpa_passphrase=eud-secret\nchannel=36\n')
        (self.root / 'drivers/mt7915e').mkdir(parents=True)
        for n in (0, 1):
            base = self.root / f'net/wlan{n}'
            (base / 'device').mkdir()
            (base / 'device/driver').symlink_to(self.root / 'drivers/mt7915e')
            (base / 'phy80211').mkdir()
            (base / 'phy80211/name').write_text(f'phy{n}')
            (base / 'phy80211/macaddress').write_text(
                f'00:0a:52:0d:d1:{22 + n:02x}\n')
            (base / 'address').write_text(f'00:0a:52:0d:d1:{22 + n:02x}\n')
            (base / 'flags').write_text('0x1')
            (self.wpa / f'wpa_supplicant-wlan{n}.conf').write_text(f'network={{\nfrequency={2412 if n == 0 else 5180}\n}}\n')
        wait = mock.patch.object(wifi, 'RECONNECT_WINDOW', 0)
        wait.start()
        self.addCleanup(wait.stop)
        self.model = ClientModel(self.radio, self.wpa)
        self.model.gateway = self.root / 'gateway.state'
        self.uplink = wifi.WifiUplink()
        self.uplink.radio = self.model
        self.cap = self.root / 'dfs_follow_ap_v1'
        self.cap_patch = mock.patch.object(wifi, 'DFS_FOLLOW_CAP', self.cap)
        self.cap_patch.start()
        self.addCleanup(self.cap_patch.stop)
        self.policy = mock.patch.object(self.uplink, 'refresh_policy')
        self.policy.start()
        self.addCleanup(self.policy.stop)

    def mode(self, eud):
        conf = self.root / 'mesh.conf'
        source = re.sub(r'^eud=.*\n', '', conf.read_text(), flags=re.M)
        conf.write_text(source + f'eud={eud}\n')

    def choose(self, profile=None):
        value = profile or PROFILE
        self.uplink.store(self.uplink.scan_path, {'iface': value['iface'], 'at': time.clock_gettime(time.CLOCK_BOOTTIME), 'networks': [dict(value, selectable=True)]})
        return self.uplink.set_profile(value)

    def enable_follower(self):
        self.cap.write_text('Y\n')
        self.model.follower_supported = True


class MeshHotspotTests(UplinkHarness):
    def setUp(self):
        super().setUp()
        self.model.borrow_file.unlink()
        self.model.ap_file.write_text('manetap\n')
        (self.model.sysnet / 'wlan1/device/device').write_text('0x7906')
        self.radio.kind['wlan1'] = 'mesh point'
        self.radio.freq['wlan1'] = 5180
        self.radio.active.add('wpa_supplicant@wlan1.service')
        self.model.prepare_ap()
        self.model.ap_state = 'ENABLED'
        self.model.ap_freq = 5180

    def test_mesh_csa_filters_parent_and_follows_before_completion(self):
        from manet_dfs import attr
        def notify(command, index):
            body = (bytes([command, 1, 0, 0])
                    + attr(3, struct.pack('I', index))
                    + attr(38, struct.pack('I', 5200))
                    + attr(183, struct.pack('I', 5)))
            return struct.pack('IHHII', len(body) + 16, 22, 0, 0, 0) + body
        events = wifi.UplinkEvents.__new__(wifi.UplinkEvents)
        events.family, events.mesh, events.uplink = 22, 'wlan1', self.uplink
        with mock.patch('socket.if_nametoindex', return_value=7):
            self.assertFalse(events.mesh_events(notify(110, 8)))
            self.assertEqual(self.model.ap_freq, 5180)
            events.mesh_events(notify(110, 7))
            self.assertEqual(self.model.ap_freq, 5200)
            self.assertIn('mesh-landed', events.mesh_events(notify(88, 7)))
        self.assertTrue(any(c.endswith('chan_switch 4 5200 center_freq1=5200 bandwidth=20 ht vht he cleared')
                            for c in self.radio.calls))

    def test_ap_announces_as_long_as_the_mesh_without_finishing_last(self):
        for count, beacons in ((10, '9'), (5, '4'), (3, '2'), (2, '2')):
            self.uplink.mesh_switching = False
            with mock.patch.object(self.model, 'command', return_value='OK') as command:
                self.uplink.mesh_switch('wlan1', 5200, count)
            args = command.call_args.args[0]
            self.assertEqual(args[args.index('chan_switch') + 1], beacons)

    def test_mesh_dropped_by_a_late_joint_switch_joins_again(self):
        restart = 'systemctl try-restart wpa_supplicant@wlan1.service'
        info = {'dropped': 'Interface wlan1\n\ttype mesh point\n',
                'landed': 'type mesh point\n\tchannel 40 (5200 MHz), width: 20 MHz'}
        conf = self.wpa / 'wpa_supplicant-wlan1.conf'
        self.radio.active.add('wpa_supplicant@wlan1.service')
        for state, freq, switched, busy, restarts in (
                ('dropped', 5180, True, False, 1), ('dropped', 5180, False, False, 0),
                ('landed', 5180, True, False, 0), ('dropped', 5260, True, False, 0),
                ('dropped', 5180, True, True, 0)):
            with self.subTest(state=state, freq=freq, switched=switched, busy=busy):
                conf.write_text(f'network={{\nfrequency={freq}\n}}\n')
                self.radio.calls.clear()
                self.uplink.mesh_missing = None
                self.uplink.mesh_switching = switched
                self.uplink.mesh_settle = 0
                with self.model.channel_lock.open('a') as lock, \
                        mock.patch.object(self.uplink, 'follow_mesh'), \
                        mock.patch.object(self.model, 'radio_info', return_value=info[state]):
                    if busy:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                    self.uplink.mesh_event({'change'})
                self.assertEqual(self.radio.calls.count(restart), restarts)
                # A busy channel lock keeps the check for the next pass.
                self.assertEqual(self.uplink.mesh_switching, busy)

    def test_missed_start_rechecks_once_under_locks_and_respects_dfs(self):
        restart = 'systemctl try-restart wpa_supplicant@wlan1.service'
        self.radio.freq.pop('wlan1')
        self.uplink.mesh_event({'change'})
        self.assertGreater(self.uplink.mesh_settle, time.monotonic())
        self.assertNotIn(restart, self.radio.calls)
        self.uplink.mesh_settle = 0
        self.uplink.mesh_event(set())
        self.uplink.mesh_event({'change'})
        self.assertEqual(self.radio.calls.count(restart), 1)
        self.radio.freq['wlan1'] = 5180
        self.uplink.mesh_event({'change'})
        self.radio.freq.pop('wlan1')
        self.uplink.store(self.model.run / 'manet-dfs-contract.json',
                          dict(iface='wlan1', operating={'channels': {'5': 5260}}))
        self.uplink.mesh_switching = True
        self.uplink.mesh_event({'change'})
        self.assertEqual(self.radio.calls.count(restart), 1)

    def test_unsafe_or_rejected_csa_releases_the_ap(self):
        stop = 'systemctl --no-block stop hostapd.service'
        self.model.dfs_available = True
        for freq, count in ((5260, 5), (5200, 1), (5785, 5)):
            self.radio.calls.clear()
            self.uplink.mesh_switching = False
            self.uplink.mesh_switch('wlan1', freq, count)
            self.assertEqual(self.radio.calls[-1], stop)
            self.assertFalse([c for c in self.radio.calls if 'chan_switch' in c])
        for reply in ('FAIL', '', 'OK'):
            self.uplink.mesh_switching = False
            with mock.patch.object(self.model, 'command',
                                   return_value=reply) as command:
                self.uplink.mesh_switch('wlan1', 5200, 5)
                self.assertLess(command.call_args_list[0].kwargs['timeout'], .1)
                if reply == 'OK':
                    command.assert_called_once()
                    self.uplink.mesh_switch('wlan1', 5180, 5)
                self.assertEqual(' '.join(command.call_args.args[0]), stop)

    def test_phones_are_told_about_radar_moves(self):
        self.model.moves_to_radar = True
        self.uplink.store(self.model.run / 'manet-dfs-contract.json', {'operating': {
            'channels': {'5': 5260}, 'dfs': {'fallback': {'5': 5200}}}})
        # Onto the cleared channel: hostapd learns the backup channel first.
        # The watcher has not read this radio's channels yet.
        self.model.csa_channels = self.model.radar_channels = set()
        self.uplink.mesh_switch('wlan1', 5260, 10)
        calls = [c for c in self.radio.calls if 'chanlist' in c or 'chan_switch' in c]
        self.assertTrue(calls[0].endswith('set chanlist 40'))
        self.assertIn('chan_switch 9 5260', calls[1])
        self.assertNotIn('blocktx', calls[1])
        # hostapd must refuse when the clearance is gone, not check by itself.
        self.assertTrue(calls[1].endswith(' cleared'))
        # Away from it: data stops at once and both requests are accepted.
        self.model.csa_channels = {5200}
        self.radio.calls.clear()
        self.uplink.mesh_switching = False
        for _ in range(2):
            self.uplink.mesh_switch('wlan1', 5200, 3, quiet=True)
        self.assertEqual(len(self.radio.calls), 2)
        for call in self.radio.calls:
            self.assertIn('chan_switch 2 5200', call)
            self.assertTrue(call.endswith('blocktx'))
        self.assertEqual(self.model.ap_state, 'ENABLED')

    def test_running_hotspot_gets_the_backup_in_use(self):
        contract = {'operating': {'channels': {'5': 5260}, 'dfs': {'fallback': {'5': 5200}}},
                    'pending': {'channels': {'5': 5260}, 'dfs': {'fallback': {'5': 5220}}}}
        path = self.model.run / 'manet-dfs-contract.json'
        self.uplink.store(path, contract)
        self.assertEqual(wifi.radar_backup(self.model.run, 5260), 5200)
        contract['operating'] = contract.pop('pending')
        self.uplink.store(path, contract)
        self.assertTrue(self.uplink.set_backup(5260))
        self.assertTrue(self.radio.calls[-1].endswith('set chanlist 44'))
        # Without the right backup the hotspot does not enter the channel.
        self.model.sets_backup = False
        self.radio.calls.clear()
        self.assertFalse(self.uplink.announce_move('wlan1', 5260, 9))
        self.assertFalse([c for c in self.radio.calls if 'chan_switch' in c])
        self.assertTrue(self.uplink.set_backup(5200))

    def test_a_failed_repetition_does_not_stop_a_hotspot_on_its_way(self):
        self.model.moves_to_radar = True
        self.uplink.store(self.model.run / 'manet-dfs-contract.json', {'operating': {
            'channels': {'5': 5260}, 'dfs': {'fallback': {'5': 5200}}}})
        stop = 'systemctl --no-block stop hostapd.service'
        for freq, quiet, later, stopped in ((5260, False, .5, False), (5260, False, 1.5, True),
                                            (5260, True, .5, True), (5280, False, .5, True)):
            self.model.sets_backup = self.model.moves_to_radar = True
            (self.model.run / 'manet-hotspot-move.json').unlink(missing_ok=True)
            self.uplink.mesh_switching = False
            with self.subTest(freq=freq, quiet=quiet, later=later), \
                    mock.patch.object(wifi.time, 'clock_gettime', return_value=100) as clock:
                self.assertTrue(self.uplink.announce_move('wlan1', 5260, 9))
                self.model.sets_backup = self.model.moves_to_radar = False
                self.radio.calls.clear()
                clock.return_value += later
                with mock.patch.object(wifi, 'radar_backup', return_value=5200):
                    self.uplink.mesh_switch('wlan1', freq, 5, quiet=quiet)
                self.assertEqual(stop in self.radio.calls, stopped)
        # Repeating a move does not keep its record alive.
        self.model.sets_backup = self.model.moves_to_radar = True
        with mock.patch.object(wifi.time, 'clock_gettime', return_value=200) as clock:
            for clock.return_value in (200, 200.8):
                self.assertTrue(self.uplink.announce_move('wlan1', 5260, 100))
            self.assertTrue(self.uplink.move_accepted(5260, False))
            clock.return_value = 201.1
            self.assertFalse(self.uplink.move_accepted(5260, False))

    def test_radar_report_leaves_time_for_the_announced_move(self):
        from manet_dfs import attr
        events = wifi.UplinkEvents.__new__(wifi.UplinkEvents)
        events.family, events.mesh, events.uplink = 22, 'wlan1', self.uplink
        for event, waits in ((1, False), (0, True)):  # CAC finished, radar
            body = bytes([94, 1, 0, 0]) + attr(168, struct.pack('I', event))
            self.uplink.mesh_settle = 0
            events.mesh_events(struct.pack('IHHII', len(body) + 16, 22, 0, 0, 0) + body)
            self.assertEqual(self.uplink.mesh_settle > time.monotonic(), waits)

    def test_mt7916_mesh_only_he_and_pinned_radar_recovery(self):
        device = self.model.sysnet / 'wlan1/device/device'
        for chip in ('0x7915', '0x7906'):
            device.write_text(chip)
            self.model.prepare_ap()
            values = wifi.load_kv_file(self.uplink.hostapd)
            self.assertEqual(values.get('ieee80211ax') == '1',
                             chip == '0x7906')
            self.assertEqual(values['beacon_int'], '100')
            self.assertEqual(values['chanlist'], values['channel'])
        self.write('wifi_uplink_if', 'wlan1')
        self.uplink.write_ap_channel(5200)
        values = wifi.load_kv_file(self.uplink.hostapd)
        self.assertNotIn('ieee80211ax', values)
        self.assertNotIn('chanlist', values)

    def test_radar_fence_beats_old_available_readback(self):
        self.model.dfs_available = True
        self.radio.freq['wlan1'] = 5260
        plan = {'channels': {'5': 5260}}
        self.uplink.store(self.model.run / 'manet-dfs-contract.json',
                          {'operating': plan})
        for name in ('manet-dfs-peer-csa.json', 'manet-dfs-csa.json'):
            path = self.model.run / name
            self.uplink.store(path, {'plan': agreement.digest(plan)})
            with self.assertRaisesRegex(ValueError, 'evacuating'):
                self.model.prepare_ap()
            self.uplink.follow_mesh()
            self.assertFalse(self.model.ap_state)
            path.unlink()
        self.model.prepare_ap()
        self.assertIn('chanlist=52', self.uplink.hostapd.read_text())
        plan['dfs'] = {'fallback': {'5': 5200}}
        self.uplink.store(self.model.run / 'manet-dfs-contract.json',
                          {'operating': plan})
        self.model.prepare_ap()
        self.assertIn('chanlist=40', self.uplink.hostapd.read_text())

    def test_mask_and_pending_job_do_not_spend_attempts(self):
        self.model.ap_state = ''
        realpath = os.path.realpath

        def masked(path):
            if str(path).endswith('/hostapd.service'):
                return '/dev/null'
            return realpath(path)

        with mock.patch.object(os.path, 'realpath', side_effect=masked):
            self.uplink.follow_mesh()
        command = self.model.command

        def starting(args, timeout):
            if args[:2] == ['systemctl', 'show']:
                return 'activating'
            return command(args, timeout)

        with mock.patch.object(self.model, 'command', side_effect=starting):
            self.uplink.follow_mesh()
        self.assertEqual(self.uplink.mesh_starts, 0)
        self.assertGreater(self.uplink.mesh_settle, time.monotonic())
        self.uplink.follow_mesh()
        self.assertEqual(self.model.ap_state, 'ENABLED')

    def test_policy_loss_stops_ap_and_keeps_mesh(self):
        self.mode('auto')
        port = self.model.sysnet / 'end0'
        port.mkdir()
        (port / 'master').symlink_to('../br0')
        (port / 'carrier').write_text('1')
        self.uplink.follow_mesh()
        self.assertFalse(self.model.ap_state)
        (port / 'carrier').write_text('0')
        self.uplink.follow_mesh()
        self.assertEqual(self.model.ap_state, 'ENABLED')
        self.uplink.store(self.model.radio_state, {'desired': {'wlan1': 'down'}})
        self.uplink.follow_mesh()
        self.assertFalse(self.model.ap_state)
        with self.assertRaisesRegex(ValueError, 'disabled'):
            self.model.prepare_ap()
        self.assertIn('wpa_supplicant@wlan1.service', self.radio.active)

    def test_repair_and_cac_latch(self):
        self.uplink.follow_mesh()
        restart = 'systemctl restart hostapd.service --no-block'
        self.assertNotIn(restart, self.radio.calls)
        self.model.ap_state = 'DISABLED'
        self.uplink.follow_mesh()
        self.model.ap_freq = 5200
        self.uplink.follow_mesh()
        self.assertEqual(self.radio.calls.count(restart), 2)
        self.radio.freq['wlan1'] = 5260
        self.model.dfs_available = True
        self.model.ap_state = 'DFS'
        self.uplink.follow_mesh()
        self.uplink.follow_mesh()
        self.assertNotIn('hostapd.service', self.radio.active)
        self.radio.freq['wlan1'] = 5200
        self.uplink.follow_mesh()
        self.assertIn('hostapd.service', self.radio.active)

    def test_channel_lock_defers_restart_but_allows_csa(self):
        self.model.ap_state = 'DISABLED'
        with wifi.locked(self.model.channel_lock):
            self.uplink.follow_mesh()
            self.assertNotIn('systemctl restart hostapd.service --no-block', self.radio.calls)
            self.assertGreater(self.uplink.mesh_settle, time.monotonic())
            self.uplink.mesh_switch('wlan1', 5200, 5)
            self.assertEqual(self.model.ap_freq, 5200)
        self.uplink.follow_mesh()
        self.assertIn('systemctl restart hostapd.service --no-block', self.radio.calls)

    def test_pause_only_for_mesh_parent(self):
        import manet_ap_mesh
        with mock.patch.object(manet_ap_mesh, 'Transition', return_value=self.model):
            manet_ap_mesh.pause_mesh_ap('wlan0')
            self.assertIn('hostapd.service', self.radio.active)
            manet_ap_mesh.pause_mesh_ap('wlan1')
            self.assertNotIn('hostapd.service', self.radio.active)

    def test_telemetry_keeps_both_roles(self):
        import manet_interfaces
        from manet_peer_radios import peer_status_panel
        raw = [{'ifname': name, 'operstate': 'UP'} for name in ('wlan1', 'manetap')]
        replies = {('ip', '-j', 'addr'): json.dumps(raw),
                   ('batctl', 'if'): 'wlan1: active',
                   ('iw', 'dev'): '  Interface wlan1\n    type mesh point\n  Interface manetap\n    type AP'}
        with mock.patch.object(manet_interfaces, 'command', side_effect=lambda *a: replies.get(a, '')):
            rows = manet_interfaces.collect(self.model.sysnet, self.lib / 'no_mesh_if')
        panel = peer_status_panel({'INTERFACES_JSON': json.dumps(rows)})
        roles = {row['name']: row['role'] for row in panel['interfaces']}
        self.assertEqual((roles['wlan1'], roles['manetap']), ('mesh', 'ap'))

    def test_remove_virtual_interface_on_wired_return(self):
        self.model.to_mesh()
        self.assertFalse((self.model.sysnet / wifi.AP_VIF).exists())
        self.assertFalse((self.uplink.network / '05-manetap.network').exists())
        self.assertIn('wpa_supplicant@wlan1.service', self.radio.active)


class BuiltinUplinkTests(UplinkHarness):

    def test_own_hotspots_removed_from_scan_storage_and_old_cache(self):
        conf = self.root / 'mesh.conf'
        conf.write_text(conf.read_text() + 'lan_ap_ssid=EUD\n')
        for iface in ('wlan0', 'wlan1'):
            with self.subTest(iface=iface), mock.patch(__name__ + '.SCAN',
                    SCAN.replace('house', 'EUD-5cc2')):
                result = self.uplink.discover(iface, allow_ap_stop=True)
                self.assertNotIn('EUD-5cc2', [r['ssid'] for r in result['networks']])
                stored = json.loads(self.uplink.scan_path.read_text())
                self.assertNotIn('EUD-5cc2', [r['ssid'] for r in stored['networks']])
        self.uplink.store(self.uplink.scan_path, {
            'iface': 'wlan1', 'at': time.clock_gettime(time.CLOCK_BOOTTIME),
            'networks': [dict(PROFILE, ssid='EUD-5cc2'), PROFILE]})
        self.assertEqual([r['ssid'] for r in self.uplink.saved_scan()['networks']], ['house'])

    def test_own_hotspot_connect_rejected_even_with_fresh_selection(self):
        conf = self.root / 'mesh.conf'
        conf.write_text(conf.read_text() + 'lan_ap_ssid=EUD\n')
        with self.assertRaisesRegex(ValueError, "one of this mesh's own hotspots"):
            self.choose(dict(PROFILE, ssid='EUD-5cc2'))
        self.assertFalse(self.uplink.config.exists())
        self.assertNotIn('manet-wifi-client@wlan1.service', self.radio.active)

    def test_existing_own_hotspot_is_disconnected_and_disabled(self):
        conf = self.root / 'mesh.conf'
        conf.write_text(conf.read_text().replace('lan_ap_ssid=EUD', 'lan_ap_ssid=Old'))
        self.choose(dict(PROFILE, ssid='EUD-5cc2'))
        conf = self.root / 'mesh.conf'
        conf.write_text(conf.read_text() + 'lan_ap_ssid=EUD\n')
        self.model.associated = 5180
        self.uplink.reconcile()
        result = self.uplink.read_status()
        self.assertFalse(result['enabled'])
        self.assertFalse(result['connected'])
        self.assertFalse(result['gateway'])
        self.assertIn("one of this mesh's own hotspots", result['error'])
        self.assertFalse(self.uplink.profile()['enabled'])
        self.assertFalse(self.uplink.saved.exists())
        self.assertNotIn('manet-wifi-client@wlan1.service', self.radio.active)
        self.assertIn('ip addr flush dev wlan1', self.radio.calls)
        self.uplink.refresh_policy.assert_called()
        self.uplink.reconcile()
        self.assertIn("one of this mesh's own hotspots", self.uplink.read_status()['error'])

    def test_cli_rejects_own_hotspot_without_a_scan_or_hardware_change(self):
        conf = self.root / 'mesh.conf'
        conf.write_text(conf.read_text() + 'lan_ap_ssid=EUD\n')
        import sys
        result = subprocess.run([sys.executable, str(TOOLS / 'manet_wifi_uplink.py'), 'set'],
                                input=json.dumps(dict(PROFILE, ssid='EUD-5cc2')),
                                capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("one of this mesh's own hotspots", json.loads(result.stdout)['error'])
        self.assertFalse(self.uplink.config.exists())

    def test_rejected_profile_stays_blocked_if_cleanup_needs_retry(self):
        conf = self.root / 'mesh.conf'
        conf.write_text(conf.read_text().replace('lan_ap_ssid=EUD', 'lan_ap_ssid=Old'))
        self.choose(dict(PROFILE, ssid='EUD-5cc2'))
        conf = self.root / 'mesh.conf'
        conf.write_text(conf.read_text() + 'lan_ap_ssid=EUD\n')
        with mock.patch.object(self.uplink, 'release', side_effect=RuntimeError('busy')):
            with self.assertRaises(RuntimeError):
                self.uplink.reconcile()
        self.assertFalse(self.uplink.profile()['enabled'])
        self.assertFalse(wifi.uplink_profile_allowed('wlan1'))
        self.uplink.reconcile()
        self.assertNotIn('manet-wifi-client@wlan1.service', self.radio.active)


    def test_shared_client_owns_phy_and_secrets_stay_private(self):
        result = self.choose()
        self.assertEqual(result['state'], 'connecting')
        self.assertEqual(self.read('wifi_uplink_if'), 'wlan1')
        self.assertEqual(self.read('ap_interface'), '')
        self.assertTrue(self.uplink.shared())
        self.assertNotIn('wlan1', self.read('mesh_if'))
        self.assertNotIn('wlan1', self.read('no_mesh_if'))
        self.assertNotIn('wlan1', self.radio.bat)
        self.assertIn('manet-wifi-client@wlan1.service', self.radio.active)
        for path in [self.uplink.config, self.wpa / 'wpa_supplicant-wlan1-uplink.conf', self.uplink.saved]:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(PROFILE['password'], json.dumps(result))
        self.assertNotIn(PROFILE['password'], '\n'.join(self.radio.calls))
        self.assertNotIn(PROFILE['password'], (self.wpa / 'wpa_supplicant-wlan1-uplink.conf').read_text())

    def test_shared_release_writes_ap_in_current_pmf_format(self):
        self.choose()
        self.assertNotIn('hostapd', json.loads(self.uplink.saved.read_text()))
        # Even if the live AP config still lacks PMF, restoring the AP must write
        # the current format (PMF-optional), not revert to a config without it.
        (self.root / 'hostapd.conf').write_text(
            'interface=wlan1\nssid=EUD\nwpa=2\nwpa_key_mgmt=WPA-PSK\nwpa_passphrase=eud-secret\n')
        self.uplink.set_profile({'enabled': False})  # release -> restore the AP
        self.assertIn('ieee80211w=1', (self.root / 'hostapd.conf').read_text())

    def test_wired_mode_either_band_and_restore_mesh(self):
        self.mode('wired')
        self.write('ap_interface', '')
        self.write('mesh_if', 'wlan0\nwlan1')
        self.write('mesh_5_if', 'wlan1')
        self.radio.bat.add('wlan1')
        for iface, freq in [('wlan0', 2412), ('wlan1', 5180)]:
            self.choose(dict(PROFILE, iface=iface, freq=freq))
            self.assertNotIn(iface, self.read('mesh_if'))
            self.assertFalse((self.root / 'net/manetap').exists())
            self.uplink.set_profile({'enabled': False})
            self.assertIn(iface, self.read('mesh_if'))
            self.assertIn(iface, self.radio.bat)

    def test_file_modes_are_correct_before_atomic_publication(self):
        public = [self.uplink.network / '05-wlan1-wifi-uplink.network',
                  self.uplink.network / '05-manetap.network',
                  self.lib / 'wifi_uplink_if']
        private = [self.uplink.config, self.uplink.saved,
                   self.wpa / 'wpa_supplicant-wlan1-uplink.conf']
        expected = {path: 0o644 for path in public}
        expected.update({path: 0o600 for path in private})
        observed = []
        replace = os.replace

        def record_mode(source, destination):
            """Inspect the inode networkd will see at the rename boundary."""
            path = Path(destination)
            if path in expected:
                observed.append((path, Path(source).stat().st_mode & 0o777))
            return replace(source, destination)

        with mock.patch.object(os, 'replace', side_effect=record_mode):
            self.choose()
            # Rewrites must also fix modes left by an earlier activation.
            for path in expected:
                path.chmod(0o600 if path in public else 0o644)
            self.uplink.store(self.uplink.config, PROFILE)
            self.uplink.store(self.uplink.saved,
                              json.loads(self.uplink.saved.read_text()))
            self.uplink.activate(PROFILE)
        self.assertEqual({path for path, _ in observed}, set(expected))
        for path, mode in observed:
            with self.subTest(path=path.name, published_mode=oct(mode)):
                self.assertEqual(mode, expected[path])
        for path, mode in expected.items():
            with self.subTest(final=path.name):
                self.assertEqual(path.stat().st_mode & 0o777, mode)

    def test_association_waits_for_address_in_status(self):
        for iface, freq in [('wlan0', 2412), ('wlan1', 5180)]:
            with self.subTest(iface=iface):
                self.choose(dict(PROFILE, iface=iface, freq=freq))
                self.model.associated = freq
                self.model.address = ''
                self.uplink.reconcile()
                self.uplink.reconcile()
                state = self.uplink.read_status()
                self.assertEqual(state['state'], 'waiting-address')
                self.assertTrue(state['connected'])
                self.assertEqual(state['ip'], '')
                if iface == 'wlan1':
                    self.uplink.prepare_shared_ap()
                    self.assertIn('hostapd.service', self.radio.active)
                self.model.address = '192.0.2.10'
                self.assertEqual(self.uplink.read_status()['state'],
                                 'connected')
                self.uplink.reconcile()
                self.assertEqual(self.uplink.read_status()['state'],
                                 'connected')
                self.model.address = ''
                self.assertEqual(self.uplink.read_status()['state'],
                                 'waiting-address')
                self.uplink.set_profile({'enabled': False})

    def test_disconnect_survives_a_failed_return_to_the_mesh(self):
        """A failure while the band is handed back must not reconnect."""
        self.choose()
        with mock.patch.object(self.uplink, 'rejoin_mesh',
                               side_effect=RuntimeError('mesh did not start')):
            with self.assertRaisesRegex(RuntimeError, 'Wi-Fi is disconnected'):
                self.uplink.set_profile({'enabled': False})
        self.assertFalse(self.uplink.profile()['enabled'])
        self.assertNotIn('password', self.uplink.config.read_text())
        self.assertNotIn('manet-wifi-client@wlan1.service', self.radio.active)
        # The watcher has work left and finishes it.
        self.assertTrue(self.uplink.client_pending())
        self.uplink.reconcile()
        self.assertFalse(self.uplink.client_pending())
        self.assertIsNone(self.read('wifi_uplink_if'))
        self.assertIn('wlan1', self.radio.bat)
        self.assertNotIn('manet-wifi-client@wlan1.service', self.radio.active)

    def test_forget_leaves_the_network_in_use(self):
        """Neither file keeps the password, and the band returns to the mesh."""
        self.choose()
        profile = self.uplink.profile()
        result = self.uplink.forget_network(profile['ssid'], profile['security'])
        self.assertEqual(result['saved_networks'], [])
        self.assertFalse(result['enabled'])
        self.assertNotIn('password', self.uplink.config.read_text())
        self.assertNotIn('manet-wifi-client@wlan1.service', self.radio.active)
        self.assertIn('wlan1', self.radio.bat)

    def test_forget_erases_the_password_when_the_release_fails(self):
        self.choose()
        profile = self.uplink.profile()
        with mock.patch.object(self.uplink, 'rejoin_mesh',
                               side_effect=RuntimeError('mesh did not start')):
            with self.assertRaisesRegex(RuntimeError, 'Wi-Fi is disconnected'):
                self.uplink.forget_network(profile['ssid'], profile['security'])
        self.assertEqual(self.uplink.read_status()['saved_networks'], [])
        self.assertNotIn('password', self.uplink.config.read_text())

    def test_forget_cut_off_halfway_leaves_the_network_listed_and_off(self):
        self.choose()
        profile = self.uplink.profile()
        with mock.patch('manet_wifi_uplink.SavedNetworks.forget', side_effect=OSError('killed')):
            with self.assertRaises(OSError):
                self.uplink.forget_network(profile['ssid'], profile['security'])
        self.assertFalse(self.uplink.profile()['enabled'])
        self.assertNotIn('password', self.uplink.config.read_text())

    def test_client_and_password_go_before_a_release_that_cannot_finish(self):
        """Disconnect and the watcher's recovery both start with the client."""
        import manet_wifi_uplink
        busy = self.uplink.radio.channel_lock

        def lock(path):
            if path == busy:
                raise RuntimeError('Radio transition busy; retry shortly')
            return real(path)

        real = manet_wifi_uplink.locked
        conf = self.wpa / 'wpa_supplicant-wlan1-uplink.conf'

        def disconnect():
            self.uplink.set_profile({'enabled': False})

        def recover():
            self.uplink.store(self.uplink.config, {'enabled': False})
            self.uplink.reconcile()

        for step in (disconnect, recover):
            with self.subTest(step=step.__name__):
                self.choose()
                self.assertTrue(conf.exists())
                with mock.patch.object(manet_wifi_uplink, 'locked', lock):
                    with self.assertRaises(RuntimeError):
                        step()
                self.assertNotIn('manet-wifi-client@wlan1.service', self.radio.active)
                self.assertFalse(conf.exists())
                self.uplink.reconcile()

    def test_forget_another_network_keeps_the_connection(self):
        self.choose()
        profile = self.uplink.profile()
        calls = list(self.radio.calls)
        other = 'sae' if profile['security'] == 'wpa2' else 'wpa2'
        for name, security in (('another', profile['security']),
                               (profile['ssid'], other)):
            self.assertTrue(self.uplink.forget_network(name, security)['enabled'])
        self.assertEqual(self.uplink.profile(), profile)
        self.assertEqual([c for c in self.radio.calls[len(calls):] if 'stop' in str(c)], [])

    def test_disconnect_is_stored_before_the_radio_changes(self):
        """A stopped helper or a restart in the middle stays disconnected."""
        self.choose()
        seen = []
        release = self.uplink.release
        with mock.patch.object(self.uplink, 'release', side_effect=lambda: (
                seen.append(self.uplink.profile()['enabled']), release())):
            self.uplink.set_profile({'enabled': False})
        self.assertEqual(seen, [False])

    def test_disconnect_during_busy_agreement_restores_mesh(self):
        self.conf(acs='y')
        self.mode('wireless')
        self.choose(dict(PROFILE, iface='wlan0', freq=2412))
        busy = self.root / 'run/manet-acs-busy'
        busy.write_text(f'{"ab" * 16} 160.5\n')
        with mock.patch.object(wifi.time, 'clock_gettime', return_value=100.5):
            result = self.uplink.set_profile({'enabled': False})
        self.assertEqual(result['state'], 'disabled')
        self.assertFalse(self.uplink.profile()['enabled'])
        self.assertIsNone(self.read('wifi_uplink_if'))
        self.assertEqual(self.read('mesh_24_if'), 'wlan0')
        self.assertIn('wlan0', self.radio.bat)
        self.assertEqual(self.radio.freq['wlan0'], 2412)
        self.assertIn('wpa_supplicant@wlan0.service', self.radio.active)
        self.assertNotIn('manet-wifi-client@wlan0.service', self.radio.active)
        self.assertFalse(self.uplink.saved.exists())
        self.assertFalse((self.wpa / 'wpa_supplicant-wlan0-uplink.conf')
                         .exists())
        self.assertFalse((self.uplink.network /
                          '05-wlan0-wifi-uplink.network').exists())
        self.assertTrue(busy.exists())
        self.assertIn('networkctl reconfigure wlan0', self.radio.calls)

    def test_busy_disconnect_uses_existing_commitment(self):
        self.conf(acs='y')
        self.mode('wired')
        self.write('ap_interface', '')
        (self.wpa / 'wpa_supplicant-wlan0.conf').write_text(
            'network={\nfrequency=2462\n}\n')
        (self.root / 'run/initial_time_synced').touch()
        created = (int(time.time()) // 180 - 1) * 180 + 45
        members = {'00:0a:52:0d:d1:16':
                   acs_status('a', current={'2.4': 2462})}
        plan = agreement.make_plan(members, {'2.4': 2462, '5': 5200},
                                   False, created, 'e' * 32)
        destination = {'plan': plan, 'commit': {
            'plan': agreement.digest(plan),
            'approvals': {m: st['boot'] for m, st in members.items()},
            'issued_at': plan['deadline']}}
        state = self.root / 'acs/agreement.json'
        state.write_text(json.dumps({'clock_boot': 'ab' * 16,
                                     'destination': destination}))
        before = state.read_bytes()
        self.choose()
        (self.root / 'run/manet-acs-busy').write_text(f'{"ab" * 16} 160.5\n')
        with mock.patch.object(wifi.time, 'clock_gettime', return_value=100.5):
            self.uplink.set_profile({'enabled': False})
        self.assertEqual(self.radio.freq['wlan1'], 5200)
        self.assertEqual(self.model.selection['source'], 'acs-agreement')
        self.assertEqual(state.read_bytes(), before)

    def test_shared_ap_mac_is_local_unique_and_stable_before_start(self):
        vif = self.model.sysnet / wifi.AP_VIF
        for first in ('00', '02'):
            with self.subTest(first=first):
                parent = self.model.sysnet / 'wlan1'
                source = first + ':0a:52:0d:d1:17'
                (parent / 'address').write_text(source)
                (parent / 'phy80211/macaddress').write_text(source)
                self.choose()
                address = (vif / 'address').read_text().strip()
                self.assertNotEqual(address, source)
                self.assertEqual(int(address[:2], 16) & 3, 2)
                command = 'iw phy phy1 interface add manetap type __ap addr '
                self.assertIn(command + address, self.radio.calls)
                self.uplink.set_profile({'enabled': False})
                self.choose()
                self.assertEqual((vif / 'address').read_text().strip(), address)
                self.uplink.set_profile({'enabled': False})

    def test_shared_ap_mac_uses_permanent_phy_address(self):
        (self.model.sysnet / 'wlan1/address').write_text('02:00:00:00:10:00')
        self.choose()
        vif = self.model.sysnet / wifi.AP_VIF
        self.assertEqual((vif / 'address').read_text(), '02:0a:52:0d:d1:17')

    def test_existing_shared_ap_mac_is_repaired_before_start(self):
        self.choose()
        vif = self.model.sysnet / wifi.AP_VIF
        (vif / 'address').write_text(
            (self.model.sysnet / 'wlan1/address').read_text())
        self.radio.calls.clear()
        self.uplink.activate(PROFILE)
        address = (vif / 'address').read_text().strip()
        self.assertNotEqual(address, '00:0a:52:0d:d1:17')
        self.assertLess(self.radio.calls.index('ip link set manetap down'),
                        self.radio.calls.index(
                            'ip link set manetap address ' + address))
        self.assertNotIn('ip link set manetap up', self.radio.calls)

    def test_shared_ap_mac_avoids_all_local_interfaces(self):
        occupied = ['02:0a:52:0d:d1:17', '02:0a:52:0d:d1:18',
                    '02:0a:52:0d:d1:19']
        for name, address in zip(('br0', 'bat0', 'dummy0'), occupied):
            path = self.model.sysnet / name
            path.mkdir()
            (path / 'address').write_text(address.upper() + '\n')
        self.choose()
        vif = self.model.sysnet / wifi.AP_VIF
        address = (vif / 'address').read_text().strip()
        others = {path.read_text().strip().lower()
                  for path in self.model.sysnet.glob('*/address')
                  if path.parent != vif}
        self.assertNotIn(address, others)
        self.assertEqual(int(address[:2], 16) & 3, 2)
        self.uplink.set_profile({'enabled': False})
        self.choose()
        self.assertEqual((vif / 'address').read_text().strip(), address)

    def test_wifi_eud_24_requires_surviving_halow(self):
        self.radio.bat.discard('wlan2')
        with self.assertRaises(RuntimeError):
            self.choose(dict(PROFILE, iface='wlan0', freq=2412))
        self.assertFalse(self.uplink.profile()['enabled'])
        self.assertIsNone(self.read('wifi_uplink_if'))

    def test_wifi_eud_24_keeps_5ghz_mesh_as_survivor(self):
        # The hotspot shares the 5 GHz mesh radio, so no HaLow is needed.
        self.write('mesh_5_if', 'wlan1')
        self.radio.bat = {'wlan0', 'wlan1'}
        self.choose(dict(PROFILE, iface='wlan0', freq=2412))
        self.assertEqual(self.read('wifi_uplink_if'), 'wlan0')
        self.assertIn('wlan1', self.radio.bat)

    def test_eud_mode_change_requires_disconnect_before_role_rebuild(self):
        import manet_eud_ap
        self.choose()
        before = (self.root / 'mesh.conf').read_bytes()
        with self.assertRaisesRegex(ValueError, 'Disconnect'):
            manet_eud_ap.apply_local({'eud': 'wired'}, self.root / 'mesh.conf',
                                    self.uplink.hostapd, self.lib / 'ap_interface')
        self.assertEqual((self.root / 'mesh.conf').read_bytes(), before)

    def test_disconnect_preserves_local_ap_credentials(self):
        self.choose()
        source = self.root / 'mesh.conf'
        source.write_text(source.read_text().replace('lan_ap_ssid=EUD', 'lan_ap_ssid=changed')
                          .replace('lan_ap_key=test-passphrase', 'lan_ap_key=changed-passphrase'))
        self.uplink.set_profile({'enabled': False})
        self.assertEqual(self.read('ap_interface'), '')
        self.assertEqual(self.model.ap_target()[0], 'manetap')
        self.assertFalse((self.root / 'net/manetap').exists())
        self.assertIn('ssid=changed-abcd\n', self.uplink.hostapd.read_text())
        self.assertIn('wpa_passphrase=changed-passphrase\n', self.uplink.hostapd.read_text())
        self.assertFalse((self.wpa / 'wpa_supplicant-wlan1-uplink.conf').exists())

    def test_scan_stops_ap_and_restores_after_success_or_error(self):
        self.model.ap_state, self.model.ap_freq = 'ENABLED', 5180
        rows = self.uplink.discover('wlan1')['networks']
        self.assertTrue(self.model.assert_no_ap)
        self.assertEqual([row['security'] for row in rows], ['wpa2', 'sae', 'unsupported'])
        self.assertTrue(rows[1]['dfs'])
        self.assertFalse(rows[2]['selectable'])
        self.assertIn('hostapd.service', self.radio.active)
        self.model.scan_fails = True
        with self.assertRaises(RuntimeError):
            self.uplink.discover('wlan1')
        self.assertIn('hostapd.service', self.radio.active)

    def test_shared_scan_keeps_associated_ap_and_live_status(self):
        for freq in (5180, 5260):
            with self.subTest(freq=freq):
                self.enable_follower()
                self.choose(dict(PROFILE, freq=freq))
                self.model.associated = freq
                self.uplink.reconcile()
                self.radio.calls.clear()
                result = self.uplink.discover('wlan1')
                self.assertTrue(result['networks'])
                self.assertFalse(self.model.assert_no_ap)
                self.assertNotIn('systemctl stop hostapd.service',
                                 self.radio.calls)
                self.assertEqual(self.uplink.read_status()['state'],
                                 'connected')

    def test_scan_keeps_results_when_ap_restore_fails(self):
        self.model.ap_start_fails = True
        result = self.uplink.discover('wlan1')
        self.assertTrue(result['networks'])
        self.assertIn('hotspot', result['warning'])
        self.assertEqual(self.uplink.read_status()['scan']['networks'],
                         result['networks'])

    def test_mesh_scan_restores_live_channel_and_retries_separately(self):
        self.radio.freq['wlan0'] = 2462
        with mock.patch.object(self.model, 'start_mesh',
                               side_effect=RuntimeError('restore lag')):
            result = self.uplink.discover('wlan0')
        self.assertTrue(result['networks'])
        self.assertEqual(result['networks'][0]['freq'], 2412)
        self.assertIn('restore lag', result['warning'])
        saved = json.loads(self.uplink.scan_path.read_text())['networks']
        self.assertEqual([row['bssid'] for row in saved],
                         [row['bssid'] for row in result['networks']])
        self.assertIn('frequency=2462',
                      (self.wpa / 'wpa_supplicant-wlan0.conf').read_text())
        self.uplink.reconcile()
        self.assertIn('wlan0', self.radio.bat)
        self.assertEqual(self.radio.freq['wlan0'], 2462)
        self.assertNotIn('warning', self.uplink.read_status()['scan'])

    def test_scan_disruption_requires_ack_and_rechecks_live_state(self):
        self.assertTrue(self.uplink.scan_plan('wlan1')['interrupts_ap'])
        self.radio.calls.clear()
        with self.assertRaisesRegex(ValueError, 'disconnect'):
            self.uplink.discover('wlan1', allow_ap_stop=False)
        self.assertNotIn('systemctl stop hostapd.service', self.radio.calls)

    def test_saved_scan_age_does_not_renew_on_status_reads(self):
        self.uplink.discover('wlan1')
        at = json.loads(self.uplink.scan_path.read_text())['at']
        with mock.patch.object(wifi.time, 'clock_gettime',
                               return_value=at + 301):
            scan = self.uplink.read_status()['scan']
        self.assertAlmostEqual(scan['age_seconds'], 301)
        self.assertFalse(scan['fresh'])
        self.assertTrue(scan['networks'])

    def test_watch_during_scan_keeps_connection_status(self):
        self.choose()
        self.model.associated = 5180
        self.uplink.reconcile()
        before = self.uplink.status_path.read_bytes()
        with mock.patch.dict(os.environ, {
                'MANET_RADIO_SETUP_LOCK': str(self.root / 'setup.lock')}), \
                mock.patch('manet_ap_mesh.LOCK_TIMEOUT', .01), \
                wifi.locked(self.uplink.lock):
            self.uplink.watch_once()
        self.assertEqual(self.uplink.status_path.read_bytes(), before)

    def test_scan_preflight_cannot_authorize_later_hotspot_drop(self):
        self.choose()
        self.model.associated = 5180
        self.uplink.reconcile()
        self.assertFalse(self.uplink.scan_plan('wlan1')['interrupts_ap'])
        self.model.associated = None
        self.radio.calls.clear()
        with self.assertRaisesRegex(ValueError, 'disconnect'):
            self.uplink.discover('wlan1', allow_ap_stop=False)
        self.assertNotIn('systemctl stop hostapd.service', self.radio.calls)

    def test_pending_ap_repair_is_checked_before_scan_interruption(self):
        self.radio.active.discard('hostapd.service')
        self.uplink.store(self.uplink.repair_path,
                          {'iface': 'wlan1', 'kind': 'ap'})
        with self.assertRaisesRegex(ValueError, 'disconnect'):
            self.uplink.discover('wlan1', allow_ap_stop=False)
        self.assertIn('hostapd.service', self.radio.active)
        self.assertNotIn('systemctl stop hostapd.service', self.radio.calls)

    def test_restore_warning_does_not_turn_working_client_into_error(self):
        self.choose()
        self.model.associated = 5180
        self.uplink.reconcile()
        with mock.patch.object(self.model, 'start_mesh',
                               side_effect=RuntimeError('restore lag')):
            self.uplink.discover('wlan0')
            self.uplink.reconcile()
        state = self.uplink.read_status()
        self.assertEqual(state['state'], 'connected')
        self.assertNotIn('error', state)
        self.assertIn('restore lag', state['scan']['warning'])

    def test_failed_scan_retains_driver_reason_and_prior_results(self):
        self.uplink.discover('wlan1')
        old = self.uplink.scan_path.read_bytes()
        original = self.model.command

        def fail_scan(args, timeout=10):
            """Inject the driver's busy diagnostic only at the scan call."""
            if args[:2] == ['iw', 'dev'] and 'scan' in args:
                raise subprocess.CalledProcessError(
                    1, args, stderr='command failed: Device busy (-16)')
            return original(args, timeout)

        with mock.patch.object(self.model, 'command', side_effect=fail_scan):
            with self.assertRaisesRegex(RuntimeError, 'Device busy'):
                self.uplink.discover('wlan1')
        self.assertEqual(self.uplink.scan_path.read_bytes(), old)
        self.assertIn('hostapd.service', self.radio.active)

    def test_scan_teardown_failure_restarts_prior_mesh_owner(self):
        self.radio.fail_on.add('batctl if del wlan0')
        with self.assertRaises(RuntimeError):
            self.uplink.discover('wlan0')
        self.assertIn('wpa_supplicant@wlan0.service', self.radio.active)
        self.assertIn('wlan0', self.radio.bat)

    def test_scan_restores_mesh_attachment_on_failure(self):
        self.model.scan_fails = True
        with self.assertRaises(RuntimeError):
            self.uplink.discover('wlan0')
        self.assertIn('wlan0', self.radio.bat)
        self.assertEqual(self.read('mesh_24_if'), 'wlan0')

    def test_channel_change_uses_csa_then_verifies(self):
        self.choose()
        self.model.associated = 5180
        self.uplink.reconcile()
        self.assertEqual(self.model.ap_freq, 5180)
        self.model.associated = 5200
        self.uplink.reconcile()
        self.assertEqual(self.model.ap_freq, 5200)
        self.assertTrue(any('chan_switch 5 5200' in c for c in self.radio.calls))
        self.radio.calls.clear()
        self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['state'], 'connected')
        self.assertFalse(any('systemctl stop' in c for c in self.radio.calls))

    def test_csa_accepted_without_effect_falls_back_to_restart(self):
        self.choose()
        self.model.associated = 5180
        self.uplink.reconcile()
        self.uplink.reconcile()
        self.model.csa_works = False
        self.model.associated = 5200
        self.uplink.reconcile()
        self.uplink.reconcile()
        self.assertEqual(self.model.ap_freq, 5200)
        self.assertIn('systemctl stop hostapd.service', self.radio.calls)

    def test_dfs_follower_starts_after_association_without_cac(self):
        self.enable_follower()
        self.choose(dict(PROFILE, freq=5260))
        self.radio.calls.clear()
        self.uplink.reconcile()
        self.assertFalse(self.model.ap_state)
        self.model.associated = 5260
        for _ in range(100):
            self.uplink.reconcile()
        self.assertEqual(self.model.ap_state, 'ENABLED')
        self.assertEqual(self.model.associated, 5260)
        self.assertTrue(self.uplink.read_status()['dfs_follow'])
        self.assertEqual(self.radio.calls.count('systemctl start hostapd.service'), 1)
        self.assertFalse(any(c.endswith(' disconnect') for c in self.radio.calls))
        self.assertIn('dfs_follow_station=1', self.uplink.hostapd.read_text())
        self.assertIn('ieee80211h=1', self.uplink.hostapd.read_text())

    def test_dfs_follower_loss_reconnect_cycle_releases_ap(self):
        self.enable_follower()
        self.choose(dict(PROFILE, freq=5260))
        for _ in range(3):
            self.model.associated = 5260
            self.uplink.reconcile()
            self.uplink.reconcile()
            self.assertEqual(self.model.ap_state, 'ENABLED')
            self.model.associated = None
            self.radio.calls.clear()
            self.uplink.reconcile()
            self.assertFalse(self.model.ap_state)
            calls = self.radio.calls
            self.assertLess(calls.index('systemctl stop hostapd.service'),
                            next(i for i, c in enumerate(calls) if c.endswith(' reconnect')))
            self.model.advance_dfs(3)
            self.assertEqual(self.model.scan_busy, 0)
        self.uplink.reconcile()
        self.assertEqual(self.model.ap_state, 'ENABLED')

    def test_dfs_follower_csa_and_radar_master_move_restart_on_new_channel(self):
        self.enable_follower()
        self.choose()
        for freq in (5180, 5260, 5280, 5200, 5260):
            self.model.associated = freq
            self.uplink.reconcile()
            self.uplink.reconcile()
            self.assertEqual(self.model.ap_freq, freq)
            self.assertEqual(self.model.ap_state, 'ENABLED')
            self.assertEqual('dfs_follow_station=1' in self.uplink.hostapd.read_text(),
                             freq in (5260, 5280))
        self.assertFalse(any(c.endswith(' disconnect') for c in self.radio.calls))
        self.model.unavailable = True
        self.uplink.reconcile()
        self.assertFalse(self.model.ap_state)
        self.assertEqual(self.uplink.read_status()['state'], 'ap-channel-unavailable')

    def test_dfs_follower_replaces_old_ap_using_running_mode_not_config(self):
        self.enable_follower()
        self.choose(dict(PROFILE, freq=5260))
        self.model.associated = 5260
        self.model.ap_state = 'ENABLED'
        self.model.ap_freq = 5260
        self.model.ap_follow = False
        self.radio.active.add('hostapd.service')
        # A config rewrite alone does not prove the running AP uses the mode.
        self.uplink.write_ap_channel(5260, dfs_follow=True)
        self.radio.calls.clear()
        self.uplink.reconcile()
        self.assertIn('systemctl stop hostapd.service', self.radio.calls)
        self.assertIn('systemctl start hostapd.service', self.radio.calls)
        self.assertTrue(self.model.ap_follow)

    def test_dfs_follower_requires_both_loaded_kernel_and_hostapd(self):
        self.choose(dict(PROFILE, freq=5260))
        self.model.associated = 5260
        for cap, host in ((None, True), ('N', True), ('Y', False), ('garbage', True)):
            with self.subTest(cap=cap, host=host):
                self.cap.unlink(missing_ok=True)
                if cap is not None:
                    self.cap.write_text(cap)
                self.model.follower_supported = host
                self.uplink.reconcile()
                self.assertFalse(self.model.ap_state)
                self.assertEqual(self.uplink.read_status()['ap_reason'], wifi.DFS_AP_REASON)
                with self.assertRaisesRegex(ValueError, 'EUD hotspot off'):
                    self.uplink.prepare_shared_ap()

    def test_dfs_follower_preparation_uses_live_state_and_restores_normal_config(self):
        self.enable_follower()
        self.choose()
        self.uplink.publish('connected', freq=5180)
        self.model.associated = 5260
        self.uplink.prepare_shared_ap()
        self.assertIn('channel=52', self.uplink.hostapd.read_text())
        self.assertIn('dfs_follow_station=1', self.uplink.hostapd.read_text())
        self.model.associated = None
        with self.assertRaisesRegex(ValueError, 'Waiting for upstream'):
            self.uplink.prepare_shared_ap()
        self.model.associated = 5200
        self.uplink.prepare_shared_ap()
        self.assertNotIn('dfs_follow_station', self.uplink.hostapd.read_text())
        self.assertIn('ieee80211h=1', self.uplink.hostapd.read_text())
        self.uplink.set_profile({'enabled': False})
        self.assertNotIn('dfs_follow_station', self.uplink.hostapd.read_text())

    def test_dfs_follower_failed_starts_and_unexpected_cac_are_bounded(self):
        self.enable_follower()
        self.choose(dict(PROFILE, freq=5260))
        self.model.associated = 5260
        self.model.ap_start_fails = True
        self.radio.calls.clear()
        for _ in range(20):
            try:
                self.uplink.reconcile()
            except RuntimeError:
                pass
        self.assertEqual(self.radio.calls.count('systemctl start hostapd.service'), 3)
        self.assertEqual(self.uplink.read_status()['ap_blocked'], 'dfs-start-failed')
        with self.assertRaisesRegex(ValueError, 'startup failed'):
            self.uplink.prepare_shared_ap()
        # Observed disassociation clears the latch; the next association retries.
        self.model.associated = None
        self.uplink.reconcile()
        self.model.associated = 5260
        self.model.ap_start_fails = False
        self.model.unexpected_cac = True
        self.uplink.reconcile()
        self.assertEqual(self.model.ap_state, 'DFS')
        self.uplink.reconcile()
        self.assertFalse(self.model.ap_state)
        self.assertEqual(self.uplink.read_status()['ap_blocked'], 'dfs-start-failed')
        for _ in range(20):
            self.uplink.reconcile()
        self.assertFalse(self.model.ap_state)

    def test_dfs_follower_scan_and_auto_policy_restore_after_live_check(self):
        self.enable_follower()
        self.mode('auto')
        self.model.gateway.touch()
        self.choose(dict(PROFILE, freq=5260))
        self.model.associated = 5260
        self.uplink.reconcile()
        self.uplink.discover('wlan1')
        self.assertEqual(self.model.ap_state, 'ENABLED')
        with mock.patch.object(self.uplink, 'ap_wanted', return_value=False):
            self.uplink.reconcile()
        self.assertFalse(self.model.ap_state)
        self.uplink.reconcile()
        self.assertEqual(self.model.ap_state, 'ENABLED')

    def test_dfs_upstream_does_not_loop_cac_and_reconnect(self):
        """Reproduce repeated 60 s CAC, 20 s blocked scan, reconnect cycles."""
        self.mode('auto')
        self.model.gateway.touch()
        self.choose(dict(PROFILE, freq=5260))
        self.radio.calls.clear()
        with mock.patch.object(wifi.time, 'monotonic') as clock:
            for seconds in range(3, 301, 3):
                clock.return_value = seconds
                self.model.advance_dfs(seconds)
                self.uplink.reconcile()
        starts = self.radio.calls.count('systemctl start hostapd.service')
        self.assertEqual(starts, 0,
                         f'{starts} CAC starts, {self.model.scan_busy} '
                         'reconnect scans blocked by the shared DFS AP')
        self.assertEqual(self.model.scan_busy, 0)
        self.assertEqual(self.model.associated, 5260)
        self.assertNotIn('hostapd.service', self.radio.active)
        status = self.uplink.read_status()
        self.assertEqual(status['state'], 'connected')
        self.assertTrue(status['connected'])
        self.assertEqual(status['ap_blocked'], 'dfs-upstream')
        self.assertIn('EUD hotspot off', status['ap_reason'])
        self.assertFalse(any(c.endswith('disconnect')
                             for c in self.radio.calls))

    def test_existing_dfs_ap_is_released_without_reconnect_grace(self):
        """A watcher restart releases CAC and post-CAC scan deadlocks."""
        self.choose(dict(PROFILE, freq=5260))
        for ap_state, prior in (('DFS', 'cac'),
                                ('ENABLED', 'ap-reconnect'),
                                ('ENABLED', 'connected')):
            with self.subTest(ap=ap_state, prior=prior):
                self.model.associated = None
                self.model.client_enabled = False
                self.model.ap_state = ap_state
                self.model.ap_freq = 5260
                self.radio.active.add('hostapd.service')
                self.uplink.publish(prior, freq=5260,
                                    reconnect_until=time.monotonic() + 20)
                self.radio.calls.clear()
                self.uplink.reconcile()
                self.assertNotIn('hostapd.service', self.radio.active)
                stop = self.radio.calls.index('systemctl stop hostapd.service')
                reconnect = next(i for i, c in enumerate(self.radio.calls)
                                 if c.endswith('reconnect'))
                self.assertLess(stop, reconnect)
                self.model.advance_dfs(3)
                self.uplink.reconcile()
                self.assertEqual(self.model.associated, 5260)
                self.assertEqual(self.uplink.read_status()['ap_blocked'],
                                 'dfs-upstream')
                self.assertNotIn('systemctl start hostapd.service',
                                 self.radio.calls)

    def test_dfs_preparation_rechecks_live_channel_and_association(self):
        """Policy starts cannot trust an earlier non-DFS watcher result."""
        self.choose()
        self.uplink.publish('connected', freq=5180)
        before = self.uplink.hostapd.read_bytes()
        self.model.associated = 5260
        with self.assertRaisesRegex(ValueError, 'EUD hotspot off'):
            self.uplink.prepare_shared_ap()
        self.model.associated = None
        with self.assertRaisesRegex(ValueError, 'Waiting for upstream'):
            self.uplink.prepare_shared_ap()
        self.assertEqual(self.uplink.hostapd.read_bytes(), before)

    def test_dfs_available_channel_still_blocks_shared_ap(self):
        """A completed CAC does not remove the FCC scanning restriction."""
        self.choose(dict(PROFILE, freq=5260))
        self.model.associated = 5260
        self.model.dfs_available = True
        self.radio.calls.clear()
        self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['ap_blocked'],
                         'dfs-upstream')
        with self.assertRaisesRegex(ValueError, 'EUD hotspot off'):
            self.uplink.prepare_shared_ap()
        self.assertNotIn('systemctl start hostapd.service', self.radio.calls)

    def test_dfs_uplink_keeps_address_and_gateway_status(self):
        """Hotspot suppression is separate from DHCP and gateway selection."""
        self.choose(dict(PROFILE, freq=5260))
        self.model.associated = 5260
        self.model.address = ''
        self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['state'], 'waiting-address')
        self.model.address = '192.0.2.10'
        self.model.gateway.touch()
        for upstream in ('wlan1', 'end0', 'enx1234', 'usb0'):
            with self.subTest(upstream=upstream):
                (self.model.run / 'upstream_iface').write_text(upstream + '\n')
                self.uplink.reconcile()
                status = self.uplink.read_status()
                self.assertEqual(status['state'], 'connected')
                self.assertEqual(status['gateway'], upstream == 'wlan1')
                self.assertIn('DFS', status['ap_reason'])
                self.assertEqual(self.model.associated, 5260)

    def test_dfs_channel_move_disables_ap_and_non_dfs_restores_it(self):
        """Keep the station across DFS moves and resume channel following."""
        self.choose()
        self.model.associated = 5180
        self.uplink.reconcile()
        self.assertIn('hostapd.service', self.radio.active)
        self.radio.calls.clear()
        self.model.associated = 5260
        self.uplink.reconcile()
        self.assertNotIn('hostapd.service', self.radio.active)
        self.assertEqual(self.model.associated, 5260)
        self.assertFalse(any('chan_switch' in c for c in self.radio.calls))
        self.model.associated = 5200
        self.uplink.reconcile()
        self.uplink.reconcile()
        self.assertEqual(self.model.ap_freq, 5200)
        self.assertEqual(self.uplink.read_status()['state'], 'connected')
        self.assertNotIn('ap_reason', self.uplink.read_status())

    def test_dfs_scan_does_not_restore_blocking_ap(self):
        """A scan can release an old DFS AP but must not restart its CAC."""
        self.choose(dict(PROFILE, freq=5260))
        self.model.associated = 5260
        for failure in (False, True):
            with self.subTest(scan_failure=failure):
                self.model.ap_state, self.model.ap_freq = 'DFS', 5260
                self.radio.active.add('hostapd.service')
                self.model.scan_fails = failure
                self.radio.calls.clear()
                if failure:
                    with self.assertRaises(RuntimeError):
                        self.uplink.discover('wlan1')
                else:
                    self.uplink.discover('wlan1')
                self.assertNotIn('hostapd.service', self.radio.active)
                self.assertNotIn('systemctl start hostapd.service',
                                 self.radio.calls)

    def test_dfs_wired_uplink_does_not_change_an_independent_ap(self):
        """DFS suppression only applies to an AP sharing the client PHY."""
        self.mode('wired')
        self.choose(dict(PROFILE, freq=5260))
        self.model.associated = 5260
        self.radio.calls.clear()
        self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['state'], 'connected')
        self.assertNotIn('ap_blocked', self.uplink.read_status())
        self.assertFalse(any('hostapd' in c for c in self.radio.calls))

    def test_auto_policy_does_not_restart_dfs_ap(self):
        """Wired-EUD policy changes cannot lift the DFS sharing restriction."""
        self.mode('auto')
        self.choose(dict(PROFILE, freq=5260))
        self.model.associated = 5260
        self.radio.calls.clear()
        for wanted in (True, False, True):
            with mock.patch.object(self.uplink, 'ap_wanted',
                                   return_value=wanted):
                self.uplink.reconcile()
            with self.assertRaisesRegex(ValueError, 'EUD hotspot off'):
                self.uplink.prepare_shared_ap()
        self.assertNotIn('systemctl start hostapd.service', self.radio.calls)
        self.assertEqual(self.model.associated, 5260)

    def test_existing_dfs_ap_with_connected_sta_is_stopped(self):
        """Even an already connected DFS pair must leave future scans free."""
        self.choose(dict(PROFILE, freq=5260))
        self.model.ap_state, self.model.ap_freq = 'ENABLED', 5260
        self.radio.active.add('hostapd.service')
        self.model.associated = 5260
        self.uplink.reconcile()
        self.assertEqual(self.model.associated, 5260)
        self.assertNotIn('hostapd.service', self.radio.active)

    def test_non_dfs_shared_scan_restores_ap(self):
        """Scanning retains the existing non-DFS AP restoration behavior."""
        self.choose()
        self.model.associated = 5180
        self.uplink.reconcile()
        for failure in (False, True):
            self.model.scan_fails = failure
            if failure:
                with self.assertRaises(RuntimeError):
                    self.uplink.discover('wlan1')
            else:
                self.uplink.discover('wlan1')
            self.assertIn('hostapd.service', self.radio.active)
            self.assertEqual(self.model.ap_freq, 5180)
            self.uplink.reconcile()

    def test_radar_unavailable_does_not_restart_ap_on_upstream_channel(self):
        self.choose()
        self.model.associated = 5260
        self.model.unavailable = True
        self.radio.calls.clear()
        self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['state'], 'ap-channel-unavailable')
        self.assertNotIn('systemctl start hostapd.service', self.radio.calls)

    def test_lost_client_releases_stale_ap_channel(self):
        self.choose()
        self.model.associated = 5180
        self.uplink.reconcile()
        self.model.associated = None
        self.uplink.reconcile()
        self.assertNotIn('hostapd.service', self.radio.active)
        self.assertEqual(self.uplink.read_status()['state'], 'connecting')

    def test_setup_reserves_client_before_surviving_mesh_is_ready(self):
        self.uplink.store(self.uplink.config, PROFILE)
        self.radio.bat.clear()
        self.uplink.reserve_profile()
        self.assertEqual(self.read('wifi_uplink_if'), 'wlan1')
        self.assertNotIn('wlan1', self.read('mesh_if'))
        self.assertNotIn('manet-wifi-client@wlan1.service', self.radio.active)
        self.radio.bat.add('wlan2')
        self.uplink.reconcile()
        self.assertIn('manet-wifi-client@wlan1.service', self.radio.active)

    def test_boot_recreates_virtual_ap_without_overwriting_restore_record(self):
        self.choose()
        original = self.uplink.saved.read_bytes()
        shutil.rmtree(self.root / 'net/manetap')
        self.radio.active.discard('manet-wifi-client@wlan1.service')
        self.uplink.reconcile()
        self.assertTrue((self.root / 'net/manetap').exists())
        self.assertEqual(self.uplink.saved.read_bytes(), original)

    def test_failed_dhcp_setup_restores_prior_mesh_ownership(self):
        self.radio.fail_on.add('networkctl reconfigure wlan0')
        with self.assertRaises(RuntimeError):
            self.choose(dict(PROFILE, iface='wlan0', freq=2412))
        self.assertIn('wlan0', self.read('mesh_if'))
        self.assertNotIn('manet-wifi-client@wlan0.service', self.radio.active)

    def test_registry_reports_client_without_upstream_ssid(self):
        import manet_interfaces
        self.choose()
        raw = json.dumps([{'ifname': 'wlan1', 'operstate': 'UP', 'addr_info': []}])
        def query(*args):
            if args == ('ip', '-j', 'addr'):
                return raw
            if args == ('iw', 'dev'):
                return '\tInterface wlan1\n\t\ttype managed\n\t\tssid house\n\t\tchannel 36 (5180 MHz)\n'
            return ''
        with mock.patch.object(manet_interfaces, 'command', side_effect=query):
            result = manet_interfaces.collect(self.model.sysnet, self.lib / 'no_mesh_if')
        self.assertEqual(result[0]['role'], 'uplink')
        self.assertNotIn('house', json.dumps(result))
        self.assertNotIn(PROFILE['password'], json.dumps(result))

    def test_mesh_roles_stay_excluded_if_stale_files_reappear(self):
        self.choose()
        self.write('mesh_5_if', 'wlan1')
        command = f'. "{TOOLS}/mesh-acs-common.sh"; load_mesh_roles; printf "%s" "$WPA_IFACE_5_0"'
        result = subprocess.run(['bash', '-c', command], capture_output=True, text=True)
        self.assertEqual(result.stdout, '')
        self.uplink.reconcile()
        self.assertEqual(self.read('mesh_5_if'), '')

    def test_stale_scan_and_wrong_band_fail_before_mutation(self):
        self.uplink.store(self.uplink.scan_path, {'iface': 'wlan1', 'at': time.clock_gettime(time.CLOCK_BOOTTIME)-301, 'networks': [PROFILE]})
        with self.assertRaises(ValueError):
            self.uplink.set_profile(PROFILE)
        self.assertFalse(self.uplink.saved.exists())
        with self.assertRaises(ValueError):
            wifi.validate_profile(dict(PROFILE, freq=2412))
        self.assertFalse(self.uplink.config.exists())

    def test_disabled_scan_selection_is_rejected_before_changing_roles(self):
        self.uplink.store(self.uplink.scan_path, {
            'iface': 'wlan1', 'at': time.clock_gettime(time.CLOCK_BOOTTIME),
            'networks': [dict(PROFILE, selectable=False)]})
        self.radio.calls.clear()
        with self.assertRaisesRegex(ValueError, 'fresh list'):
            self.uplink.set_profile(PROFILE)
        self.assertFalse(self.uplink.config.exists())
        self.assertFalse(self.radio.calls)

    def test_mesh_guard_and_power_policy_cannot_take_client(self):
        self.choose()
        self.assertFalse(self.model.ap_power()['changed'])
        result = subprocess.run(['bash', str(TOOLS / 'manet-ap-guard.sh'), 'wlan1'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.model.to_mesh()['changed'])
        self.assertEqual(self.read('wifi_uplink_if'), 'wlan1')


class ProfileTests(unittest.TestCase):
    def test_literal_credentials_and_following_frequency_list(self):
        profile = wifi.validate_profile(dict(PROFILE, ssid='name"\\test', password='$(touch /tmp/not-created)'))
        output = wifi.client_config(profile, [5180, 5200, 5260, 5280], 'US')
        self.assertIn('freq_list=5180 5200 5260', output)
        self.assertIn('ssid=' + profile['ssid'].encode().hex(), output)
        self.assertNotIn(profile['password'], output)
        # WPA2 Personal uplinks negotiate PMF when the AP offers it.
        self.assertIn('ieee80211w=1', output)
        with self.assertRaises(ValueError):
            wifi.validate_profile(dict(PROFILE, ssid='a\nnetwork={'))

    def test_api_uses_stdin_and_never_coordinates_credentials(self):
        import manet_manage as manage
        response = subprocess.CompletedProcess([], 0, '{"state":"connecting"}', '')
        with mock.patch.object(manage.subprocess, 'run', return_value=response) as run:
            manage.builtin_wifi_request('set', PROFILE)
            args, kwargs = run.call_args
            self.assertNotIn(PROFILE['password'], ' '.join(args[0]))
            self.assertEqual(json.loads(kwargs['input']), PROFILE)
        with mock.patch.object(manage, 'send_alfred_object') as publish:
            result = manage.coordinate_radio_change({'uplink_wifi': PROFILE})
            self.assertFalse(result['ok'])
            publish.assert_not_called()

    def test_receiver_rejects_credentials_before_ack(self):
        spec = importlib.util.spec_from_file_location('radio_state_wifi_test', TOOLS / 'mesh-radio-state.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        ok, why = module.validate_pkg({'kind': 'radio_state', 'version': 'a', 'uplink_wifi': PROFILE})
        self.assertFalse(ok)
        self.assertIn('node-local', why)



class WatcherRewakeTests(unittest.TestCase):
    """A watcher that exits as new work arrives is started once more."""

    class Uplink:
        def __init__(self, pending):
            self.pending = pending

        def watch_pending(self):
            return self.pending

    def rewake(self, pending, **environ):
        with mock.patch.object(wifi.subprocess, 'run') as run:
            restarted = wifi.rewake(self.Uplink(pending), environ)
        return restarted, run.call_args_list

    def test_clean_exit_with_pending_work_queues_a_start(self):
        restarted, calls = self.rewake(True, EXIT_CODE='exited', EXIT_STATUS='0')
        self.assertTrue(restarted)
        self.assertEqual(calls[0].args[0],
                         ['systemctl', '--no-block', 'start', 'manet-wifi-uplink.service'])

    def test_idle_exit_stop_request_or_crash_does_not_restart(self):
        for pending, environ in ((False, dict(EXIT_CODE='exited', EXIT_STATUS='0')),
                                 (True, dict(EXIT_CODE='killed', EXIT_STATUS='TERM')),
                                 (True, dict(EXIT_CODE='exited', EXIT_STATUS='1')),
                                 (True, {})):
            with self.subTest(pending=pending, environ=environ):
                self.assertEqual(self.rewake(pending, **environ), (False, []))

    def test_unit_rewakes_after_the_watcher_exits(self):
        unit = (Path(__file__).parents[1] / 'systemd/manet-wifi-uplink.service').read_text()
        self.assertIn('ExecStopPost=/usr/local/bin/manet_wifi_uplink.py rewake\n', unit)


class PresenceTests(UplinkHarness):
    """Start the client only for a saved network that is beaconing nearby."""

    def joined(self, profile=None):
        """Connect, associate and complete the join window."""
        self.choose(profile)
        self.model.associated = (profile or PROFILE)['freq']
        self.uplink.reconcile()
        self.assertFalse(self.uplink.presence_path.exists())

    def boot(self, scan=None):
        """Power-cycle: /run is cleared and no client or hotspot is running."""
        for path in (self.uplink.status_path, self.uplink.presence_path,
                     self.uplink.scan_path):
            path.unlink(missing_ok=True)
        for unit in ('manet-wifi-client@wlan0.service', 'manet-wifi-client@wlan1.service',
                     'hostapd.service'):
            self.radio.active.discard(unit)
        if (self.root / 'net/manetap').exists():
            shutil.rmtree(self.root / 'net/manetap')
        self.model.associated = None
        self.model.ap_state = ''
        self.model.scan_output = scan

    def scans(self):
        return [c for c in self.radio.calls if re.match(r'iw dev wlan\d scan', c)]

    def test_boot_listens_passively_with_long_dwell_before_client_starts(self):
        self.joined()
        self.boot()
        calls = len(self.radio.calls)
        self.uplink.reconcile()
        new = self.radio.calls[calls:]
        scan = next(i for i, c in enumerate(new) if c.startswith('iw dev wlan1 scan'))
        start = new.index('systemctl restart manet-wifi-client@wlan1.service')
        self.assertLess(scan, start)
        self.assertEqual(new[scan], 'iw dev wlan1 scan freq 5180 5200 5260 5280 '
                                    'duration 250 passive')
        self.assertIn('manet-wifi-client@wlan1.service', self.radio.active)
        self.assertTrue(self.uplink.joining(self.uplink.profile()))
        # The check doubles as a fresh scan list for the menu.
        self.assertEqual(self.uplink.read_status()['scan']['networks'][0]['ssid'], 'house')

    def test_absent_network_at_boot_restores_hotspot_and_stops_watching(self):
        self.joined()
        self.boot(scan='')
        self.uplink.reconcile()
        status = self.uplink.read_status()
        self.assertEqual(status['state'], 'not-found')
        self.assertTrue(status['enabled'])
        self.assertFalse(status['connected'])
        self.assertIsNone(self.read('wifi_uplink_if'))
        self.assertEqual(self.read('ap_interface'), '')
        self.assertEqual(self.model.ap_target()[0], 'manetap')
        self.assertFalse(self.uplink.saved.exists())
        self.assertIn('interface=manetap', (self.root / 'hostapd.conf').read_text())
        self.assertNotIn('manet-wifi-client@wlan1.service', self.radio.active)
        self.assertFalse((self.root / 'net/manetap').exists())
        self.uplink.refresh_policy.assert_called()
        self.assertFalse(self.uplink.client_pending())
        self.assertTrue(self.uplink.watch_pending())
        # No retry this boot: later passes and setup leave the band alone.
        scans = len(self.scans())
        self.uplink.reconcile()
        self.uplink.reserve_profile()
        self.assertEqual(len(self.scans()), scans)
        self.assertIsNone(self.read('wifi_uplink_if'))
        self.assertEqual(self.uplink.profile()['ssid'], 'house')

    def test_absent_24_uplink_returns_radio_to_mesh(self):
        self.joined(dict(PROFILE, iface='wlan0', freq=2412))
        self.assertNotIn('wlan0', self.read('mesh_if').split())
        self.boot(scan='')
        self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['state'], 'not-found')
        self.assertIn('wlan0', self.read('mesh_if').split())
        self.assertIn('wlan0', self.radio.bat)

    def test_boot_client_restart_failures_return_radio_to_mesh_at_deadline(self):
        self.joined(dict(PROFILE, iface='wlan0', freq=2412))
        self.boot()
        restart = 'systemctl restart manet-wifi-client@wlan0.service'
        self.radio.fail_on.add(restart)
        self.radio.calls.clear()
        with mock.patch.dict(os.environ, {'MANET_RADIO_SETUP_LOCK': str(self.root / 'setup.lock')}), \
                mock.patch.object(self.uplink, 'now', return_value=100) as now:
            self.assertFalse(self.uplink.watch_once())
            now.return_value += wifi.JOIN_WINDOW - 1
            self.assertFalse(self.uplink.watch_once())
            self.assertEqual(self.radio.calls.count(restart), 2)
            self.assertNotIn('wlan0', self.radio.bat)
            now.return_value += 1
            self.uplink.watch_once()
        self.assertEqual(self.radio.kind['wlan0'], 'mesh point')
        self.assertIn('wlan0', self.radio.bat)
        self.assertEqual(self.uplink.read_status()['state'], 'join-failed')
        self.assertFalse(self.uplink.client_pending())

    def test_failed_connect_on_other_radio_preserves_not_found(self):
        self.joined(dict(PROFILE, iface='wlan0', freq=2412))
        self.boot(scan='')
        self.uplink.reconcile()
        prior = self.uplink.presence()
        self.assertEqual(prior['result'], 'not-found')
        self.radio.fail_on.add('systemctl restart manet-wifi-client@wlan1.service')
        with self.assertRaisesRegex(RuntimeError, 'previous profile restored'):
            self.choose()
        self.assertIn('wlan0', self.radio.bat)
        self.assertEqual(self.uplink.presence(), prior)
        self.assertEqual(self.uplink.read_status()['state'], 'not-found')
        self.uplink.reserve_profile()
        self.assertIsNone(self.read('wifi_uplink_if'))
        self.assertFalse(self.uplink.client_pending())

    def test_changed_access_point_waits_for_approval(self):
        self.joined()
        self.boot(scan=SCAN.replace('02:00:00:00:01:01', '02:00:00:00:01:09'))
        self.uplink.reconcile()
        status = self.uplink.read_status()
        self.assertEqual(status['state'], 'ap-changed')
        self.assertEqual(status['bssid'], '02:00:00:00:01:01')
        self.assertEqual(status['candidate'], {'bssid': '02:00:00:00:01:09', 'freq': 5180,
                                               'channel': 36, 'signal': -39.0})
        self.assertNotIn(PROFILE['password'], json.dumps(status))
        self.assertNotIn('manet-wifi-client@wlan1.service', self.radio.active)
        self.assertEqual(self.read('ap_interface'), '')
        self.assertEqual(self.model.ap_target()[0], 'manetap')
        old_attempt = self.uplink.profile()['save_id']
        result = self.uplink.accept_access_point()
        self.assertEqual(result['state'], 'connecting')
        profile = self.uplink.profile()
        self.assertEqual(profile['bssid'], '02:00:00:00:01:09')
        self.assertEqual(profile['password'], PROFILE['password'])
        self.assertNotEqual(profile['save_id'], old_attempt)
        self.assertIn('bssid=02:00:00:00:01:09',
                      (self.wpa / 'wpa_supplicant-wlan1-uplink.conf').read_text())
        self.assertIn('manet-wifi-client@wlan1.service', self.radio.active)
        self.assertTrue(self.uplink.joining(profile))

    def test_accept_requires_a_pending_change(self):
        self.joined()
        with self.assertRaises(ValueError):
            self.uplink.accept_access_point()
        self.boot(scan='')
        self.uplink.reconcile()
        with self.assertRaises(ValueError):
            self.uplink.accept_access_point()
        self.assertEqual(self.uplink.profile()['bssid'], PROFILE['bssid'])

    def test_same_name_with_other_security_counts_as_absent(self):
        self.joined()
        other = SCAN.replace('02:00:00:00:01:01', '02:00:00:00:01:09').replace(
            'Authentication suites: PSK', 'Authentication suites: SAE')
        self.boot(scan=other)
        self.uplink.reconcile()
        status = self.uplink.read_status()
        self.assertEqual(status['state'], 'not-found')
        self.assertNotIn('candidate', status)

    def test_lost_connection_listens_and_gives_up_when_gone(self):
        self.joined()
        self.model.associated = None
        self.model.scan_output = ''
        self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['state'], 'not-found')
        self.assertIsNone(self.read('wifi_uplink_if'))
        self.assertNotIn('manet-wifi-client@wlan1.service', self.radio.active)

    def test_client_that_returns_by_itself_is_left_alone(self):
        self.joined()
        restart = 'systemctl restart manet-wifi-client@wlan1.service'
        restarts = self.radio.calls.count(restart)
        with mock.patch.object(wifi, 'RECONNECT_WINDOW', 15):
            self.model.associated = None
            self.uplink.reconcile()
            self.assertAlmostEqual(self.uplink.return_left(), 15, delta=5)
            self.model.associated = 5180
            self.uplink.reconcile()
            self.assertIsNone(self.uplink.return_left())
        self.assertEqual(self.scans(), [])
        self.assertEqual(self.radio.calls.count(restart), restarts)
        self.assertIn('manet-wifi-client@wlan1.service', self.radio.active)
        self.assertEqual(self.read('wifi_uplink_if'), 'wlan1')

    def test_client_that_stays_away_is_judged_after_the_wait(self):
        self.joined()
        self.model.associated = None
        self.model.scan_output = ''
        with mock.patch.object(wifi, 'RECONNECT_WINDOW', 15):
            self.uplink.reconcile()
            self.assertEqual(self.scans(), [])
            self.uplink.lost_at -= 16
            self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['state'], 'not-found')
        self.assertIsNone(self.uplink.return_left())

    def test_failed_link_query_at_deadline_waits_for_confirmed_loss(self):
        self.joined()
        self.model.associated = None
        self.model.scan_output = ''
        with (mock.patch.object(wifi, 'RECONNECT_WINDOW', 15),
              mock.patch.object(wifi.time, 'monotonic', return_value=100) as clock):
            self.uplink.reconcile()
            clock.return_value = 115
            self.model.link_fails = True
            self.uplink.reconcile()
            self.assertEqual(self.scans(), [])
            self.assertEqual(self.uplink.return_left(), 0)
            self.model.link_fails = False
            self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['state'], 'not-found')

    def test_return_during_pass_gives_next_loss_a_full_window(self):
        self.joined()
        with (mock.patch.object(wifi, 'RECONNECT_WINDOW', 15),
              mock.patch.object(wifi.time, 'monotonic', return_value=100) as clock):
            with mock.patch.object(self.uplink, 'associated', return_value=False):
                self.uplink.reconcile()
            self.assertTrue(self.uplink.read_status()['connected'])
            clock.return_value = 116
            self.model.associated = None
            self.uplink.reconcile()
            self.assertEqual(self.scans(), [])
            self.assertEqual(self.uplink.return_left(), 15)

    def test_shared_hotspot_is_off_while_the_client_is_away(self):
        self.joined()
        self.model.associated = None
        self.radio.active.add('hostapd.service')
        with (mock.patch.object(wifi, 'RECONNECT_WINDOW', 15),
              mock.patch.object(self.uplink, 'shared', return_value=True)):
            self.uplink.reconcile()
        self.assertNotIn('hostapd.service', self.radio.active)
        self.assertEqual(self.scans(), [])

    def test_lost_connection_reconnects_while_network_is_heard(self):
        self.joined()
        self.model.associated = None
        restarts = self.radio.calls.count('systemctl restart manet-wifi-client@wlan1.service')
        self.uplink.reconcile()
        self.assertEqual(self.radio.calls.count('systemctl restart manet-wifi-client@wlan1.service'),
                         restarts + 1)
        self.assertEqual(self.read('wifi_uplink_if'), 'wlan1')
        self.assertTrue(self.uplink.joining(self.uplink.profile()))
        # Further passes inside the join window do not scan again.
        scans = len(self.scans())
        self.uplink.reconcile()
        self.assertEqual(len(self.scans()), scans)

    def test_heard_network_that_never_joins_gives_up_after_window(self):
        self.choose()
        start = self.uplink.now()
        self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['state'], 'connecting')
        self.assertAlmostEqual(self.uplink.join_left(), wifi.JOIN_WINDOW, delta=5)
        with mock.patch.object(self.uplink, 'now', return_value=start + wifi.JOIN_WINDOW + 1):
            self.uplink.reconcile()
            status = self.uplink.read_status()
        self.assertEqual(status['state'], 'join-failed')
        self.assertIsNone(self.read('wifi_uplink_if'))
        self.assertEqual(self.read('ap_interface'), '')
        self.assertEqual(self.model.ap_target()[0], 'manetap')

    def test_failed_handshake_flapping_does_not_extend_the_window(self):
        self.model.completes = False
        self.choose()
        start = self.uplink.now()
        for associated in (5180, None, 5180, None):
            self.model.associated = associated
            self.uplink.reconcile()
        self.assertEqual(self.scans(), [])
        self.assertTrue(self.uplink.joining(self.uplink.profile()))
        with mock.patch.object(self.uplink, 'now', return_value=start + wifi.JOIN_WINDOW + 1):
            self.uplink.reconcile()
            self.assertEqual(self.uplink.read_status()['state'], 'join-failed')

    def test_connect_after_giving_up_tries_again(self):
        self.joined()
        self.boot(scan='')
        self.uplink.reconcile()
        self.model.scan_output = None
        result = self.choose()
        self.assertEqual(result['state'], 'connecting')
        self.assertEqual(self.read('wifi_uplink_if'), 'wlan1')
        self.assertTrue(self.uplink.watch_pending())
        self.assertTrue(self.uplink.joining(self.uplink.profile()))

    def test_transient_scan_refusal_is_retried_once(self):
        self.joined()
        self.boot()
        self.model.scan_errors = 1
        with mock.patch.object(wifi.time, 'sleep') as pause:
            self.uplink.reconcile()
        pause.assert_called_once_with(1)
        self.assertEqual(len(self.scans()), 2)
        self.assertIn('manet-wifi-client@wlan1.service', self.radio.active)

    def test_radio_that_cannot_scan_releases_the_band(self):
        self.joined()
        self.boot()
        self.model.scan_errors = 5
        with mock.patch.object(wifi.time, 'sleep'):
            self.uplink.reconcile()
        self.assertEqual(len(self.scans()), 2)
        self.assertEqual(self.uplink.read_status()['state'], 'not-found')
        self.assertEqual(self.read('ap_interface'), '')
        self.assertEqual(self.model.ap_target()[0], 'manetap')
        self.assertIsNone(self.read('wifi_uplink_if'))
        self.assertFalse(self.uplink.client_pending())
        self.assertTrue(self.uplink.watch_pending())

    def test_failed_link_query_is_not_a_lost_connection(self):
        self.joined()
        self.model.link_fails = True
        restarts = self.radio.calls.count('systemctl restart manet-wifi-client@wlan1.service')
        self.uplink.reconcile()
        self.assertEqual(self.scans(), [])
        self.assertEqual(self.radio.calls.count('systemctl restart manet-wifi-client@wlan1.service'),
                         restarts)
        self.assertIn('manet-wifi-client@wlan1.service', self.radio.active)

    def test_accept_does_not_resave_a_forgotten_password(self):
        from manet_wifi_saved import SavedNetworks
        self.joined()
        store = SavedNetworks()
        self.assertEqual(store.public(), [{'ssid': 'house', 'security': 'wpa2'}])
        store.forget('house', 'wpa2')
        self.boot(scan=SCAN.replace('02:00:00:00:01:01', '02:00:00:00:01:09'))
        self.uplink.reconcile()
        self.uplink.accept_access_point()
        self.model.associated = 5180
        self.uplink.reconcile()
        self.assertFalse(self.uplink.joining(self.uplink.profile()))
        self.assertEqual(store.public(), [])

    def test_accept_keeps_a_saved_password_saved(self):
        from manet_wifi_saved import SavedNetworks
        self.joined()
        self.boot(scan=SCAN.replace('02:00:00:00:01:01', '02:00:00:00:01:09'))
        self.uplink.reconcile()
        self.uplink.accept_access_point()
        self.model.associated = 5180
        self.uplink.reconcile()
        self.assertEqual(SavedNetworks().public(), [{'ssid': 'house', 'security': 'wpa2'}])

    def test_accept_saves_a_password_that_never_completed_before(self):
        from manet_wifi_saved import SavedNetworks
        self.choose()
        self.assertEqual(SavedNetworks().public(), [])
        self.boot(scan=SCAN.replace('02:00:00:00:01:01', '02:00:00:00:01:09'))
        self.uplink.reconcile()
        self.uplink.accept_access_point()
        self.model.associated = 5180
        self.uplink.reconcile()
        self.assertEqual(SavedNetworks().public(), [{'ssid': 'house', 'security': 'wpa2'}])

    def test_running_client_from_before_this_check_is_listened_for(self):
        # A client left connecting by an older watcher has no join record.
        self.choose()
        self.uplink.presence_path.unlink()
        self.model.scan_output = ''
        self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['state'], 'not-found')


ONBOARD = dict(PROFILE, iface='wlan3', hotspot='off')


class OnboardUplinkTests(UplinkHarness):
    """A CM4 layout: MT7916 meshing on both bands, the hotspot on the onboard radio."""

    def setUp(self):
        super().setUp()
        (self.root / 'drivers/brcmfmac').mkdir()
        base = self.root / 'net/wlan3'
        (base / 'device').mkdir(parents=True)
        (base / 'device/driver').symlink_to(self.root / 'drivers/brcmfmac')
        (base / 'phy80211').mkdir()
        (base / 'phy80211/name').write_text('phy3')
        (base / 'phy80211/macaddress').write_text('dc:a6:32:00:00:03\n')
        (base / 'address').write_text('dc:a6:32:00:00:03\n')
        (base / 'flags').write_text('0x1')
        self.write('ap_interface', 'wlan3')
        self.model.borrow_file.unlink(missing_ok=True)
        self.model.ap_file.parent.mkdir(parents=True, exist_ok=True)
        self.model.ap_file.write_text('wlan3\n')
        self.write('mesh_if', 'wlan0\nwlan1')
        self.write('mesh_24_if', 'wlan0')
        self.write('mesh_5_if', 'wlan1')
        self.write('no_mesh_if', 'wlan3')
        self.radio.bat.update({'wlan0', 'wlan1'})
        self.radio.active.add('wpa_supplicant@wlan1.service')
        self.radio.kind['wlan1'], self.radio.freq['wlan1'] = 'mesh point', 5180
        self.hostapd = self.root / 'hostapd.conf'
        self.hostapd.write_text('interface=wlan3\nbridge=br0\nssid=EUD\n'
                                'wpa_passphrase=eud-secret\nhw_mode=a\nchannel=36\n'
                                'ieee80211w=1\n')
        self.original = self.hostapd.read_text()

    def choice(self):
        return next(row for row in self.uplink.choices() if row['iface'] == 'wlan3')

    def remove_mediatek(self):
        for n in (0, 1):
            (self.root / f'net/wlan{n}/device/driver').unlink()
        self.write('mesh_if', '')
        self.write('mesh_24_if', '')
        self.write('mesh_5_if', '')
        self.radio.bat.difference_update({'wlan0', 'wlan1'})

    def test_onboard_offered_with_hotspot_choices(self):
        rows = {row['iface']: row for row in self.uplink.choices()}
        # The 5 GHz MT7916 shares only a hotspot provisioned on it.
        self.assertEqual(sorted(rows), ['wlan0', 'wlan3'])
        self.assertEqual(rows['wlan3']['band'], 'onboard')
        self.assertEqual(rows['wlan3']['hotspot'], ['move', 'off'])
        self.assertTrue(wifi.uplink_profile_allowed('wlan3'))
        self.write('wifi_uplink_if', 'wlan3')
        self.assertEqual(wifi.uplink_owner(self.lib), 'wlan3')

    def test_without_mediatek_only_off_is_offered(self):
        self.remove_mediatek()
        self.assertEqual([row['iface'] for row in self.uplink.choices()], ['wlan3'])
        self.assertEqual(self.choice()['hotspot'], ['off'])
        with self.assertRaisesRegex(RuntimeError, 'phone hotspot does'):
            self.choose(dict(ONBOARD, hotspot='move'))
        self.choose(ONBOARD)
        self.assertEqual(self.read('wifi_uplink_if'), 'wlan3')
        self.assertEqual(self.radio.bat, {'wlan2'})
        self.assertIn('manet-wifi-client@wlan3.service', self.radio.active)

    def test_hotspot_choice_required_and_validated(self):
        with self.assertRaisesRegex(RuntimeError, 'phone hotspot does'):
            self.choose(dict(ONBOARD, hotspot=''))
        with self.assertRaisesRegex(RuntimeError, 'phone hotspot does'):
            self.choose(dict(ONBOARD, hotspot='share'))
        with self.assertRaisesRegex(ValueError, 'phone hotspot choice'):
            wifi.validate_profile(dict(PROFILE, hotspot='off'))
        with self.assertRaisesRegex(ValueError, 'phone hotspot choice'):
            wifi.validate_profile(dict(ONBOARD, hotspot='sometimes'))
        self.assertFalse(self.uplink.profile()['enabled'])
        self.assertEqual(self.read('ap_interface'), 'wlan3')
        self.assertIsNone(self.read('wifi_uplink_if'))

    def test_hotspot_off_leaves_mesh_alone_and_restores(self):
        self.choose(ONBOARD)
        self.assertEqual(self.read('wifi_uplink_if'), 'wlan3')
        self.assertEqual(self.read('ap_interface'), 'wlan3')
        # Avahi serves the first no_mesh_if entry: not the house network.
        self.assertEqual(self.read('no_mesh_if'), '')
        self.assertNotIn('hostapd.service', self.radio.active)
        self.assertEqual(self.radio.bat, {'wlan0', 'wlan1', 'wlan2'})
        self.assertFalse(any(call.startswith('batctl if del') for call in self.radio.calls))
        self.assertEqual(self.read('mesh_if').split(), ['wlan0', 'wlan1'])
        self.assertEqual(self.hostapd.read_text(), self.original)
        self.assertEqual(self.uplink.read_status()['hotspot_now'], 'off')
        self.uplink.set_profile({'enabled': False})
        self.assertEqual(self.read('ap_interface'), 'wlan3')
        self.assertEqual(self.read('no_mesh_if'), 'wlan3')
        self.assertIsNone(self.read('wifi_uplink_if'))
        self.assertNotIn('wlan3', self.read('mesh_if').split())
        self.assertEqual(self.radio.bat, {'wlan0', 'wlan1', 'wlan2'})

    def test_avahi_leaves_onboard_radio_before_client_starts(self):
        avahi = self.root / 'etc/avahi/avahi-daemon.conf'
        avahi.parent.mkdir(parents=True)
        pending = self.root / 'run/manet-avahi-restart-needed'
        # The isolation pass did not run, did not restart Avahi, or the file
        # has no interface list: the client must not start.
        for config, restart_pending in [('[server]\nallow-interfaces=wlan3,br0\n', False),
                                        ('[server]\nallow-interfaces=br0\n', True),
                                        ('[server]\n', False), ('\n', False)]:
            with self.subTest(config=config, pending=restart_pending):
                avahi.write_text(config)
                if restart_pending:
                    pending.touch()
                with self.assertRaisesRegex(RuntimeError, 'previous profile restored'):
                    self.choose(ONBOARD)
                pending.unlink(missing_ok=True)
                self.assertNotIn('manet-wifi-client@wlan3.service', self.radio.active)
                self.assertEqual(self.read('ap_interface'), 'wlan3')
        avahi.write_text('[server]\nallow-interfaces=br0\n')
        self.radio.calls.clear()
        self.choose(ONBOARD)
        self.assertIn('manet-wifi-client@wlan3.service', self.radio.active)
        calls = self.radio.calls
        ensure = calls.index('/usr/local/bin/manet-dhcp-isolation.py ensure')
        self.assertLess(ensure, calls.index('systemctl restart manet-wifi-client@wlan3.service'))
        self.assertLess(calls.index('systemctl stop hostapd.service'), ensure)

    def test_hotspot_password_changed_while_off_reaches_restored_hotspot(self):
        self.choose(ONBOARD)
        conf = self.root / 'mesh.conf'
        conf.write_text(conf.read_text() + 'lan_ap_key=new-hotspot-key\n')
        self.uplink.set_profile({'enabled': False})
        values = wifi.load_kv_file(self.hostapd)
        self.assertEqual((values['interface'], values['wpa_passphrase']),
                         ('wlan3', 'new-hotspot-key'))

    def test_failed_activation_still_requests_hotspot_policy(self):
        self.radio.fail_on.add('systemctl restart manet-wifi-client@wlan3.service')
        with self.assertRaisesRegex(RuntimeError, 'previous profile restored'):
            self.choose(ONBOARD)
        self.uplink.refresh_policy.assert_called()
        self.assertEqual(self.read('ap_interface'), 'wlan3')
        self.assertEqual(self.read('no_mesh_if'), 'wlan3')
        self.assertIsNone(self.read('wifi_uplink_if'))

    def test_hotspot_moves_to_5ghz_radio_and_back(self):
        self.choose(dict(ONBOARD, hotspot='move'))
        self.assertEqual(self.read('ap_interface'), 'wlan3')
        self.assertEqual(self.model.ap_target(), ('manetap', False, '5'))
        self.assertFalse(self.model.borrow_file.exists())
        conf = wifi.load_kv_file(self.hostapd)
        self.assertEqual((conf['interface'], conf['hw_mode'], conf['channel']),
                         ('manetap', 'a', '36'))
        self.assertEqual(conf['ieee80211w'], '1')
        hotspot_net = self.uplink.network / '05-manetap.network'
        self.assertFalse(hotspot_net.exists())
        self.model.prepare_ap()
        self.model.command(['systemctl', 'start', 'hostapd.service'])
        self.assertIn('Unmanaged=yes', hotspot_net.read_text())
        self.assertIn('wlan1', self.read('mesh_if').split())
        self.assertIn('wlan1', self.radio.bat)
        self.assertEqual(self.uplink.read_status()['hotspot_now'], 'move')
        config = self.root / 'mesh.conf'
        config.write_text(config.read_text().replace('lan_ap_ssid=EUD', 'lan_ap_ssid=changed'))
        self.uplink.set_profile({'enabled': False})
        conf = wifi.load_kv_file(self.hostapd)
        self.assertEqual((conf['interface'], conf['ssid']), ('wlan3', 'changed-abcd'))
        self.assertEqual(self.read('ap_interface'), 'wlan3')
        self.assertEqual(self.read('mesh_5_if'), 'wlan1')
        self.assertIn('wlan1', self.read('mesh_if').split())
        self.assertIn('wlan1', self.radio.bat)
        self.assertFalse(hotspot_net.exists())

    def test_move_keeps_last_mesh_radio(self):
        self.radio.bat.intersection_update({'wlan1'})
        self.choose(dict(ONBOARD, hotspot='move'))
        self.model.prepare_ap()
        self.assertEqual(self.radio.bat, {'wlan1'})

    def test_wired_mode_asks_nothing_and_restores_roles(self):
        self.mode('wired')
        self.radio.active.discard('hostapd.service')
        self.model.ap_file.unlink()
        self.assertEqual(self.choice()['hotspot'], [])
        self.choose(dict(ONBOARD, hotspot=''))
        self.assertEqual(self.read('no_mesh_if'), '')
        self.assertFalse(any('hostapd' in call for call in self.radio.calls))
        self.uplink.set_profile({'enabled': False})
        self.assertEqual(self.read('no_mesh_if'), 'wlan3')
        self.assertEqual(self.radio.bat, {'wlan0', 'wlan1', 'wlan2'})

    def test_presence_listens_twice_on_saved_band_without_dwell(self):
        self.choose(ONBOARD)
        self.model.associated = 5180
        self.radio.active.discard('manet-wifi-client@wlan3.service')
        self.radio.calls.clear()
        self.uplink.reconcile()
        scans = [call for call in self.radio.calls if call.startswith('iw dev wlan3 scan')]
        self.assertEqual(scans, ['iw dev wlan3 scan freq 5180 5200 5260 5280 passive'] * 2)
        self.assertIn('manet-wifi-client@wlan3.service', self.radio.active)
        networks = json.loads(self.uplink.scan_path.read_text())['networks']
        self.assertEqual(len(networks), len({row['bssid'] for row in networks}))

    def test_moved_hotspot_keeps_serving_through_presence_check(self):
        self.choose(dict(ONBOARD, hotspot='move'))
        self.model.prepare_ap()
        self.model.command(['systemctl', 'start', 'hostapd.service'])
        self.radio.active.discard('manet-wifi-client@wlan3.service')
        self.radio.calls.clear()
        self.uplink.reconcile()
        self.assertNotIn('systemctl stop hostapd.service', self.radio.calls)
        self.assertIn('hostapd.service', self.radio.active)
        self.assertIn('manet-wifi-client@wlan3.service', self.radio.active)

    def test_absent_network_gives_hotspot_back(self):
        self.choose(ONBOARD)
        self.radio.active.discard('manet-wifi-client@wlan3.service')
        self.model.scan_output = ''
        self.uplink.reconcile()
        self.assertEqual(self.uplink.read_status()['state'], 'not-found')
        self.assertEqual(self.read('ap_interface'), 'wlan3')
        self.assertEqual(self.read('no_mesh_if'), 'wlan3')
        self.assertIsNone(self.read('wifi_uplink_if'))
        self.uplink.refresh_policy.assert_called()

    def test_scan_stops_and_restores_onboard_hotspot(self):
        self.radio.active.add('hostapd.service')
        self.assertTrue(self.uplink.scan_plan('wlan3')['interrupts_ap'])
        self.uplink.discover('wlan3')
        self.assertTrue(self.model.assert_no_ap)
        self.assertIn('hostapd.service', self.radio.active)
        self.assertIn('iw dev wlan3 scan freq 2412 2437 2462 5180 5200 5260 5280 passive',
                      self.radio.calls)

    def test_sharing_stays_hidden_until_enabled(self):
        # radio-setup's file for a dual-band onboard hotspot.
        self.hostapd.write_text(self.original + 'ieee80211ac=1\n')
        self.assertNotIn('share', self.choice()['hotspot'])
        with mock.patch.object(wifi, 'ONBOARD_SHARE', True):
            self.assertIn('share', self.choice()['hotspot'])
            self.choose(dict(ONBOARD, hotspot='share', freq=2412))
            self.assertEqual(self.read('ap_interface'), 'wlan3')
            self.assertTrue(self.uplink.shared())
            self.assertEqual(self.read('no_mesh_if'), wifi.AP_VIF)
            self.assertEqual((self.root / 'net/manetap/phy80211/name').read_text(), 'phy3')
            self.model.associated = 2412
            self.uplink.prepare_shared_ap()
            conf = wifi.load_kv_file(self.hostapd)
            self.assertEqual((conf['interface'], conf['hw_mode'], conf['channel'],
                              conf['ieee80211h'], conf['ieee80211ac']),
                             (wifi.AP_VIF, 'g', '1', '0', '0'))
            self.uplink.reconcile()
            self.assertFalse(any('chan_switch' in call for call in self.radio.calls))
            self.uplink.set_profile({'enabled': False})
            self.assertFalse((self.root / 'net/manetap').exists())
            self.assertEqual(self.read('ap_interface'), 'wlan3')
            self.assertEqual(wifi.load_kv_file(self.hostapd)['interface'], 'wlan3')


if __name__ == '__main__':
    unittest.main()
