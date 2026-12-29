#!/usr/bin/env python3
"""Hotspot roles and settings of radios that were set up before 0.589."""
import importlib.util
import json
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

ENSLAVE = ('[Unit]\nAfter=network-online.target sys-subsystem-net-devices-wlan0.device  '
           'wpa_supplicant@wlan0.service \nWants=network-online.target wpa_supplicant@wlan0.service \n\n'
           '[Service]\nType=oneshot\n')


class MigrationTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        for name in ('var/lib', 'run', 'etc/systemd/network', 'etc/systemd/system',
                     'sys/class/net/wlan0', 'sys/class/net/wlan1'):
            (self.root / name).mkdir(parents=True)
        for iface, mac in (('wlan0', '02:00:00:00:00:00'), ('wlan1', '02:00:00:00:00:01')):
            (self.root / 'sys/class/net' / iface / 'address').write_text(mac + '\n')
        self.unit = self.root / 'etc/systemd/system/batman-enslave.service'
        self.unit.write_text(ENSLAVE)
        self.migration = helper.Migration(self.root)
        self.migration.run = MagicMock(return_value='')
        self.uplink = MagicMock()
        self.uplink.radio.channel_lock = self.root / 'run/channel.lock'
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
        self.assertFalse((self.root / 'var/lib/ap_mesh_band').exists())
        network = (self.root / 'etc/systemd/network/30-wlan1.network').read_text()
        self.assertIn('MACAddress=02:00:00:00:00:01\n', network)
        self.assertNotIn('Unmanaged', network)
        unit = self.unit.read_text()
        self.assertIn('sys-subsystem-net-devices-wlan1.device', unit)
        self.assertEqual(unit.count('wpa_supplicant@wlan1.service'), 2)
        self.assertEqual(unit.count('wpa_supplicant@wlan0.service'), 2)
        self.assertIn(('systemctl', 'enable', 'wpa_supplicant@wlan1.service'), self.commands())

    def test_a_second_run_changes_nothing(self):
        self.write(ap_interface='wlan1', ap_mesh_band='5', mesh_if='wlan0', no_mesh_if='', halow_if='')
        self.migration.roles_to_mesh()
        before = self.unit.read_text()
        (self.root / 'run/manet-eud-ap').mkdir()
        (self.root / 'run/manet-eud-ap/interface').write_text('manetap\n')
        self.migration.run.reset_mock()
        self.migration.roles_to_mesh()
        self.assertEqual((self.unit.read_text(), self.rejoined(), self.commands()), (before, ['wlan1'], []))

    def test_dedicated_hotspot_radio_keeps_its_role(self):
        self.write(ap_interface='wlan3', ap_mesh_band='', mesh_if='wlan0\nwlan1', no_mesh_if='wlan3', halow_if='')
        self.migration.roles_to_mesh()
        self.assertEqual((self.read('ap_interface'), self.rejoined()), ('wlan3', []))
        self.assertEqual(self.unit.read_text(), ENSLAVE)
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

    def test_device_name_is_carried_over(self):
        conf = self.root / 'etc/mesh.conf'
        conf.write_text('acs=y\noperator_name=Truck 2\neud=auto\n')
        self.migration.device_name()
        self.assertEqual(conf.read_text(), 'acs=y\ndevice_name=Truck 2\neud=auto\n')
        self.assertEqual(conf.stat().st_mode & 0o777, 0o600)
        conf.write_text('operator_name=Old\ndevice_name=New\n')
        self.migration.device_name()
        self.assertEqual(conf.read_text(), 'device_name=New\n')


if __name__ == '__main__':
    unittest.main()
