#!/usr/bin/env python3
"""Hotspot roles and settings of radios that were set up before 0.589."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import manet_ap_mesh  # noqa: F401  (imported by the helper)
import manet_wifi_uplink

spec = importlib.util.spec_from_file_location(
    'manet_migrate_0589', Path(__file__).with_name('manet-migrate-0589.py'))
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        for name in ('var/lib', 'run', 'etc/systemd/network', 'etc/wpa_supplicant',
                     'sys/class/net/wlan0', 'sys/class/net/wlan1'):
            (self.root / name).mkdir(parents=True)
        for iface, mac in (('wlan0', '02:00:00:00:00:00'), ('wlan1', '02:00:00:00:00:01')):
            (self.root / 'sys/class/net' / iface / 'address').write_text(mac + '\n')
        self.migration = helper.Migration(self.root)
        self.migration.live = True
        self.migration.run = MagicMock(return_value='')
        self.uplink = MagicMock()
        (self.root / 'etc/mesh.conf').write_text('mesh_ssid=mesh\nmesh_key=long-enough-key\nacs=y\n')
        env = patch.dict(os.environ, MANET_ACS_LOCK_FILE=str(self.root / 'run/channel.lock'),
                         MANET_MESH_CONF=str(self.root / 'etc/mesh.conf'),
                         MANET_WPA_DIR=str(self.root / 'etc/wpa_supplicant'),
                         MANET_STATIC_CHANNELS=str(self.root / 'etc/manet/static-channels.json'),
                         MANET_ACS_RUN_DIR=str(self.root / 'run'))
        env.start()
        self.addCleanup(env.stop)
        self.uplink.rejoin_mesh.side_effect = lambda iface: self.assertEqual(self.read('ap_interface'), self.dedicated)
        patcher = patch.object(manet_wifi_uplink, 'WifiUplink', return_value=self.uplink)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.dedicated = ''

    def write(self, **roles):
        for name, value in roles.items():
            (self.root / 'var/lib' / name).write_text(value + '\n')

    def read(self, name):
        return (self.root / 'var/lib' / name).read_text().strip()

    def commands(self):
        return [call.args for call in self.migration.run.call_args_list]

    def rejoined(self):
        return [call.args[0] for call in self.uplink.rejoin_mesh.call_args_list]

    def test_radio_taken_by_the_hotspot_returns_to_the_mesh(self):
        self.write(ap_interface='wlan1', ap_mesh_band='5', mesh_if='wlan0', mesh_24_if='wlan0',
                   mesh_5_if='', no_mesh_if='', halow_if='wlan2')
        self.migration.roles_to_mesh()
        self.assertEqual(self.rejoined(), ['wlan1'])
        self.assertEqual(self.read('ap_interface'), '')
        self.assertEqual((self.read('mesh_if'), self.read('mesh_5_if')), ('wlan0\nwlan1', 'wlan1'))
        self.assertFalse((self.root / 'var/lib/ap_mesh_band').exists())
        network = (self.root / 'etc/systemd/network/30-wlan1.network').read_text()
        self.assertIn('MACAddress=02:00:00:00:00:01\n', network)
        self.assertNotIn('Unmanaged', network)
        self.assertIn(('systemctl', 'enable', 'wpa_supplicant@wlan1.service'), self.commands())

    def supplicant(self, suffix=''):
        return self.root / f'etc/wpa_supplicant/wpa_supplicant-wlan1{suffix}.conf'

    def test_mesh_settings_exist_before_the_hotspot_record_goes(self):
        """Setup left them out, and nothing else writes them after a power cut."""
        roles = dict(ap_interface='wlan1', ap_mesh_band='5', mesh_if='wlan0', no_mesh_if='', halow_if='')
        for live, owner in ((True, ''), (True, 'wlan1'), (False, '')):
            with self.subTest(live=live, uplink=owner):
                self.write(**roles, mesh_5_if='', wifi_uplink_if=owner)
                self.migration.live = live

                def cut(path, *args, **kwargs):
                    if path.name == 'ap_interface':
                        for suffix in ('', '-lobby'):
                            text = self.supplicant(suffix).read_text()
                            self.assertIn('    frequency=5180\n    beacon_int=100\n', text)
                            self.assertEqual(self.supplicant(suffix).stat().st_mode & 0o777, 0o600)
                        raise OSError('power cut')
                    return real(path, *args, **kwargs)
                real = manet_ap_mesh.atomic_write
                with patch.object(helper, 'atomic_write', cut), self.assertRaisesRegex(OSError, 'power cut'):
                    self.migration.roles_to_mesh()
                for suffix in ('', '-lobby'):
                    self.supplicant(suffix).unlink()

    def test_mesh_settings_follow_the_fixed_plan_and_keep_what_is_there(self):
        (self.root / 'etc/mesh.conf').write_text('mesh_ssid=mesh\nmesh_key=long-enough-key\nacs=n\n')
        (self.root / 'etc/manet').mkdir()
        (self.root / 'etc/manet/static-channels.json').write_text('{"2.4": 2412, "5": 5745}')
        self.supplicant().write_text('kept')
        self.write(ap_interface='wlan1', ap_mesh_band='5', mesh_if='wlan0', no_mesh_if='', halow_if='')
        self.migration.roles_to_mesh()
        self.assertEqual(self.supplicant().read_text(), 'kept')
        self.assertIn('frequency=5745\n', self.supplicant('-lobby').read_text())

    def test_the_moved_hotspots_network_file_goes_before_networkd_reads_it(self):
        old = self.root / 'etc/systemd/network/05-wlan1-hotspot.network'
        old.write_text('[Match]\nName=wlan1\n[Link]\nUnmanaged=yes\n')
        self.migration.run.side_effect = lambda *args: self.assertFalse(
            args == ('networkctl', 'reload') and old.exists())
        self.write(ap_interface='wlan1', ap_mesh_band='5', mesh_if='wlan0', no_mesh_if='', halow_if='')
        self.migration.roles_to_mesh()
        self.assertFalse(old.exists())

    def test_a_second_run_changes_nothing(self):
        self.write(ap_interface='wlan1', ap_mesh_band='5', mesh_if='wlan0', no_mesh_if='', halow_if='')
        self.migration.roles_to_mesh()
        (self.root / 'run/manet-eud-ap').mkdir()
        (self.root / 'run/manet-eud-ap/interface').write_text('manetap\n')
        self.migration.run.reset_mock()
        self.migration.roles_to_mesh()
        self.assertEqual((self.rejoined(), self.commands()), (['wlan1'], []))

    def test_dedicated_hotspot_radio_keeps_its_role(self):
        self.write(ap_interface='wlan3', ap_mesh_band='', mesh_if='wlan0\nwlan1', no_mesh_if='wlan3', halow_if='')
        self.migration.roles_to_mesh()
        self.assertEqual((self.read('ap_interface'), self.rejoined()), ('wlan3', []))
        # A hotspot started by the old release has not told ATAK about itself.
        self.assertIn(('systemctl', 'try-restart', 'hostapd.service'), self.commands())

    def test_active_uplink_returns_its_radio_later(self):
        self.write(ap_interface='manetap', ap_mesh_band='', mesh_if='wlan0', no_mesh_if='manetap',
                   halow_if='', wifi_uplink_if='wlan1')
        (self.root / 'var/lib/wifi-uplink-restore.json').write_text(json.dumps(
            {'iface': 'wlan1', 'ap_interface': 'wlan1', 'no_mesh_if': '', 'hotspot': 'vif'}))
        self.migration.roles_to_mesh()
        self.assertEqual((self.read('ap_interface'), self.rejoined()), ('', []))
        self.assertTrue((self.root / 'etc/systemd/network/30-wlan1.network').exists())

    def test_moved_hotspot_gives_the_mesh_radio_back(self):
        self.dedicated = 'wlan3'
        self.write(ap_interface='wlan1', ap_mesh_band='5', mesh_if='wlan0', no_mesh_if='',
                   halow_if='', wifi_uplink_if='wlan3')
        (self.root / 'var/lib/wifi-uplink-restore.json').write_text(json.dumps(
            {'iface': 'wlan3', 'ap_interface': 'wlan3', 'no_mesh_if': 'wlan3', 'hotspot': 'move'}))
        self.migration.roles_to_mesh()
        self.assertEqual((self.read('ap_interface'), self.rejoined()), ('wlan3', ['wlan1']))

    def test_failed_mesh_start_keeps_the_new_roles(self):
        self.write(ap_interface='wlan1', ap_mesh_band='5', mesh_if='wlan0', no_mesh_if='', halow_if='')
        self.uplink.rejoin_mesh.side_effect = RuntimeError('not ready')
        self.migration.roles_to_mesh()
        self.assertEqual(self.read('ap_interface'), '')

    def test_a_stop_after_any_write_is_repaired_by_the_next_run(self):
        """The recorded hotspot radio is cleared only once the mesh has it."""
        real = manet_ap_mesh.atomic_write
        for stop in range(1, 8):
            with self.subTest(stop=stop):
                self.write(ap_interface='wlan1', ap_mesh_band='5', mesh_if='wlan0', mesh_24_if='wlan0',
                           mesh_5_if='', no_mesh_if='', halow_if='')
                left = [stop]

                def write(*args, **kwargs):
                    left[0] -= 1
                    if left[0] < 0:
                        raise OSError('power cut')
                    return real(*args, **kwargs)
                with patch.object(manet_ap_mesh, 'atomic_write', write), \
                        patch.object(helper, 'atomic_write', write):
                    try:
                        self.migration.roles_to_mesh()
                    except OSError:
                        self.assertEqual(self.read('ap_interface'), 'wlan1')
                self.migration.roles_to_mesh()
                self.assertEqual((self.read('ap_interface'), self.read('mesh_if'), self.read('mesh_5_if')),
                                 ('', 'wlan0\nwlan1', 'wlan1'))

    def test_another_root_never_reaches_this_host(self):
        self.write(ap_interface='wlan1', ap_mesh_band='5', mesh_if='wlan0', mesh_5_if='',
                   no_mesh_if='', halow_if='')
        migration = helper.Migration(self.root)
        with patch.object(helper.subprocess, 'run') as run:
            migration.roles_to_mesh()
            migration.roles_to_mesh()
        self.assertTrue(run.call_args_list)
        for call in run.call_args_list:
            self.assertEqual(call.args[0][:3], ('systemctl', '--root', str(self.root)))
            self.assertIn(call.args[0][3], ('enable', 'disable'))
            self.assertNotIn('--now', call.args[0])
        self.assertEqual((self.read('ap_interface'), self.read('mesh_5_if'), self.rejoined()), ('', 'wlan1', []))

    def test_device_name_is_carried_over(self):
        conf = self.root / 'etc/mesh.conf'
        conf.write_text('acs=y\noperator_name=Truck 2\neud=auto\n')
        self.migration.device_name()
        self.assertEqual(conf.read_text(), 'acs=y\ndevice_name=Truck 2\neud=auto\n')
        self.assertEqual(conf.stat().st_mode & 0o777, 0o600)
        conf.write_text('operator_name=A\nmesh_key=abcoperator_name=12\n')
        self.migration.device_name()
        self.assertEqual(conf.read_text(), 'device_name=A\nmesh_key=abcoperator_name=12\n')
        conf.write_text('operator_name=Old\ndevice_name=New\n')
        self.migration.device_name()
        self.assertEqual(conf.read_text(), 'device_name=New\n')


if __name__ == '__main__':
    unittest.main()
