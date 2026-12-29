"""Regression checks for literal writes, validation and failed AP activation."""

import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import manet_eud_ap as ap
import manet_supplicant as supplicant
import NodeInfo_pb2
from manet_config_io import load_kv_file, supplicant_string
from manet_registry_builder import decode
from manet_wifi_uplink import is_mesh_hotspot
from mesh_config import MESH_KEYS, validate_config, apply_local_to_conf

TOOLS = Path(__file__).resolve().parent


class ConfigSafetyTests(unittest.TestCase):
    def test_supplicant_encoding_preserves_exact_bytes(self):
        for value in ('abcdefgh', r'a\password', 'é' * 8, 'abc"defgh', 'abcd1234'):
            encoded = supplicant_string(value)
            # wpa_config_parse_string: ordinary quotes delimit literal bytes;
            # otherwise the field is decoded as hexadecimal, not escaped text.
            decoded = encoded[1:-1].encode() if encoded.startswith('"') else bytes.fromhex(encoded)
            self.assertEqual(decoded, value.encode())

    def test_full_apply_updates_standard_lobby_and_halow_configs(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            wpa = root / 'wpa'; wpa.mkdir()
            conf = root / 'mesh.conf'
            conf.write_text('mesh_ssid=old\nmesh_key=previous-password\n')
            fixtures = ['wpa_supplicant-wlan0.conf', 'wpa_supplicant-wlan0-lobby.conf',
                        'wpa_supplicant-wlan2-s1g.conf']
            for name in fixtures:
                (wpa / name).write_text('network={\n    ssid="old"\n    sae_password="previous-password"\n}\n')
            key = r'new\password'
            uplink = wpa / 'wpa_supplicant-wlan4-uplink.conf'
            uplink.write_text('network={\n    ssid="hotspot"\n    psk="uplink-password"\n}\n')
            uplink_before = uplink.read_bytes()
            (root / 'mesh_pending_config.json').write_text(json.dumps({
                'version': 'abcdef123456', 'config': {'mesh_ssid': 'new', 'mesh_key': key}}))
            helper = root / 'restart.py'; helper.write_text('pass\n')
            commands = root / 'bin'; commands.mkdir()
            cat = commands / 'systemd-cat'; cat.write_text('#!/bin/sh\ncat >/dev/null\n'); cat.chmod(0o755)
            env = dict(os.environ, MANET_CONFIG_WORKER="1",
                       MANET_RUN_DIR=scratch, MANET_MESH_CONF=str(conf),
                       MANET_WPA_DIR=str(wpa), MANET_APPLY_LOG=str(root / 'apply.log'),
                       MANET_CONFIG_WRITER=str(TOOLS / 'mesh-config-write.py'),
                       MANET_SUPPLICANT_HELPER=str(helper),
                       PATH=str(commands) + ':' + str(Path(sys.executable).parent) + ':' + os.environ['PATH'])
            from test_config_sandbox import isolate_config
            isolate_config(self, root, env)
            result = subprocess.run(['bash', str(TOOLS / 'mesh-config-apply.sh')], env=env,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(uplink.read_bytes(), uplink_before)
            for name in fixtures:
                text = (wpa / name).read_text()
                self.assertIn(f'sae_password="{key}"', text)
                self.assertIn('ssid="new"', text)
            self.assertNotIn(key, (root / 'apply.log').read_text())

    def test_invalid_settings_rejected_including_bytes_capacity_and_immutable_width(self):
        bad = [{'unknown': 'value'}, {'mesh_ssid': 'é' * 17}, {'lan_ap_ssid': 'a' * 28},
               {'lan_ap_key': 'short'}, {'lan_ap_ssid': 'ok\nadmin_password=bad'},
               {'ipv4_network': '10.30.2.0/30'}, {'ipv4_network': '10.30.2.1/24'},
               {'max_euds_per_node': '2'}, {'lan_ap_key': 'é' * 10}, {'mtx': True}]
        for config in bad:
            with self.subTest(config=config):
                self.assertFalse(validate_config(config, {'max_euds_per_node': '1'},
                                                 local=not MESH_KEYS.intersection(config))[0])
        self.assertFalse(validate_config({'ipv4_network': '10.30.2.0/28'}, {'max_euds_per_node': '12'})[0])
        self.assertTrue(validate_config({'lan_ap_key': r'a\password'}, local=True)[0])


class ApActivationTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(); self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.conf = self.root / 'mesh.conf'; self.conf.write_text('lan_ap_ssid=Old\nlan_ap_key=oldpassword\n')
        self.conf.chmod(0o600)
        self.hostapd = self.root / 'hostapd.conf'
        self.hostapd.write_text('ssid=Old-abcd\nwpa_passphrase=oldpassword\ninterface=wlan1\n')
        self.role = self.root / 'ap_interface'; self.role.write_text('wlan1\n')
        env = patch.dict(os.environ, MANET_RADIO_SETUP_LOCK=str(self.root / 'setup.lock'),
                         MANET_AP_ROLE_LOCK=str(self.root / 'role.lock'))
        env.start(); self.addCleanup(env.stop)
        p = patch.object(ap, 'ap_suffix', return_value='abcd'); p.start(); self.addCleanup(p.stop)

    def apply(self, changes):
        ap.apply_local(changes, self.conf, self.hostapd, self.role)

    def test_mode_and_password_changes_queue_one_policy_pass(self):
        for changes, queued in (({'eud': 'wired'}, True), ({'lan_ap_key': 'newpassword'}, True),
                                ({'device_name': 'Bench'}, False)):
            with self.subTest(changes=changes), patch.object(ap, 'restart_hostapd'), \
                    patch.object(ap, 'request_eud_reconcile') as request:
                self.apply(changes)
                self.assertEqual(request.called, queued)

    def test_policy_pass_runs_as_its_own_unit_and_only_where_installed(self):
        script = self.root / 'dispatch.sh'
        with patch.object(ap.subprocess, 'run') as run:
            self.assertFalse(ap.request_eud_reconcile(str(script)))
            run.assert_not_called()
            script.write_text('#!/bin/sh\n'); script.chmod(0o755)
            run.return_value.returncode = 0
            self.assertTrue(ap.request_eud_reconcile(str(script)))
        self.assertEqual(run.call_args.args[0][:1] + run.call_args.args[0][-3:],
                         ['systemd-run', '--unit=manet-eud-reconcile', str(script), 'reconcile'])

    def test_ap_name_refused_before_config_or_activation_changes(self):
        before = self.conf.read_bytes(), self.hostapd.read_bytes()
        for activate in (self.apply, lambda changes: apply_local_to_conf(changes, self.conf)):
            with self.subTest(activate=activate), patch.object(ap, 'restart_hostapd') as restart:
                with self.assertRaisesRegex(ValueError, 'through mesh configuration'):
                    activate({'lan_ap_ssid': 'New', 'lan_ap_key': 'newpassword'})
                self.assertEqual((self.conf.read_bytes(), self.hostapd.read_bytes()), before)
                restart.assert_not_called()

    def test_success_preserves_suffix_backslashes_and_permissions(self):
        with patch.object(ap, 'restart_hostapd') as restart:
            self.apply({'lan_ap_key': r'a\password'})
        self.assertIn('ssid=Old-abcd\n', self.hostapd.read_text())
        self.assertIn('wpa_passphrase=a\\password\n', self.hostapd.read_text())
        self.assertEqual(self.conf.stat().st_mode & 0o777, 0o600)
        restart.assert_called_once()

    def test_ap_password_preserves_printable_spaces_and_quotes(self):
        password = ' "room pass" '
        with patch.object(ap, 'restart_hostapd'):
            self.apply({'lan_ap_key': password})
        self.assertEqual(load_kv_file(self.conf)['lan_ap_key'], password)
        self.assertEqual(load_kv_file(self.hostapd)['wpa_passphrase'], password)

    def test_restart_failure_restores_both_files_and_restarts_old_ap(self):
        before = self.conf.read_bytes(), self.hostapd.read_bytes()
        with patch.object(ap, 'restart_hostapd', side_effect=[subprocess.CalledProcessError(1, ['systemctl']), None]) as restart:
            with self.assertRaisesRegex(RuntimeError, 'previous settings restored'):
                self.apply({'lan_ap_key': 'newpassword'})
        self.assertEqual((self.conf.read_bytes(), self.hostapd.read_bytes()), before)
        self.assertEqual(restart.call_count, 2)

    def test_invalid_request_has_no_effect(self):
        before = self.conf.read_bytes(), self.hostapd.read_bytes()
        with patch.object(ap, 'restart_hostapd') as restart:
            with self.assertRaises(ValueError):
                self.apply({'lan_ap_key': 'bad'})
        self.assertEqual((self.conf.read_bytes(), self.hostapd.read_bytes()), before)
        restart.assert_not_called()


class FixedApSetupTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(); self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.conf = self.root / 'mesh.conf'
        self.conf.write_text('eud=auto\nlan_ap_ssid=EUD\n')
        self.hostapd = self.root / 'hostapd.conf'
        self.identity = self.root / 'ap-ssid'
        self.done = self.root / 'radio-setup.done'
        suffix = patch.object(ap, 'ap_suffix', return_value='5cc2')
        suffix.start(); self.addCleanup(suffix.stop)

    def setup(self):
        return ap.setup_ssid(self.conf, self.hostapd, self.identity, self.done)

    def test_flash_name_persists_across_retries_and_completed_setup(self):
        self.assertEqual(self.setup(), 'EUD-5cc2')
        self.assertEqual(self.identity.read_text(), 'EUD-5cc2\n')
        for complete in (False, True):
            if complete:
                self.done.touch()
            self.assertEqual(self.setup(), 'EUD-5cc2')
            self.conf.write_text('eud=auto\nlan_ap_ssid=Changed\n')
            with self.assertRaisesRegex(ValueError, 'through mesh configuration'):
                self.setup()
            self.assertEqual(self.identity.read_text(), 'EUD-5cc2\n')
            self.conf.write_text('eud=auto\nlan_ap_ssid=EUD\n')

    def test_existing_hostapd_name_is_preserved_and_mismatch_refused(self):
        self.done.touch()
        self.hostapd.write_text('ssid=EUD-aa77\nwpa_passphrase=password\n')
        before = self.hostapd.read_bytes()
        self.assertEqual(self.setup(), 'EUD-aa77')
        self.identity.unlink()
        self.conf.write_text('lan_ap_ssid=Renamed\n')
        with self.assertRaisesRegex(ValueError, 'through mesh configuration'):
            self.setup()
        self.assertFalse(self.identity.exists())
        self.assertEqual(self.hostapd.read_bytes(), before)

    def test_completed_node_without_original_identity_cannot_choose_a_name(self):
        self.done.touch()
        with self.assertRaisesRegex(ValueError, 'saved AP identity is unavailable'):
            self.setup()
        self.assertFalse(self.identity.exists())

    def test_wired_flash_records_empty_initial_name_and_refuses_local_edit(self):
        self.conf.write_text('eud=wired\nlan_ap_ssid=\n')
        self.assertEqual(self.setup(), '')
        self.done.touch()
        self.assertEqual(self.setup(), '')
        self.conf.write_text('eud=wired\nlan_ap_ssid=New\n')
        with self.assertRaisesRegex(ValueError, 'through mesh configuration'):
            self.setup()

    def test_setup_guard_exits_before_any_other_setup_side_effect(self):
        # Run the actual shell entry point through its preflight, redirecting
        # the helper into this disposable node. No real setup commands run.
        helper = self.root / 'manet_eud_ap.py'
        helper.write_text('import sys\nsys.path.insert(0, ' + repr(str(TOOLS)) + ')\n'
                          'from manet_eud_ap import setup_ssid\nprint(setup_ssid(' +
                          ','.join(repr(str(p)) for p in
                                   (self.conf, self.hostapd, self.identity, self.done)) + '))\n')
        (self.root / 'manet-common.sh').write_text('')
        self.done.touch()
        self.hostapd.write_text('ssid=Original-5cc2\n')
        source = (TOOLS / 'radio-setup.sh').read_text().split('# Append setup output')[0]
        result = subprocess.run(['bash', '-c', source + '\necho unsafe-setup'],
                                env=dict(os.environ, MANET_RADIO_SETUP_LOCKED='1',
                                         MANET_TOOLS_DIR=str(self.root)),
                                text=True, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('through mesh configuration', result.stderr)
        self.assertNotIn('unsafe-setup', result.stdout)

    def test_direct_config_writer_refuses_name_without_writing(self):
        before = self.conf.read_bytes()
        result = subprocess.run([sys.executable, str(TOOLS / 'mesh-config-write.py'),
                                 str(self.conf), 'lan_ap_ssid', 'New'],
                                text=True, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('through mesh configuration', result.stderr)
        self.assertEqual(self.conf.read_bytes(), before)

    def test_direct_mesh_apply_refuses_name_before_other_changes(self):
        (self.root / 'mesh_pending_config.json').write_text(json.dumps({
            'version': 'abcdef123456', 'config': {'lan_ap_ssid': 'New', 'mtx': 'y'}}))
        cat = self.root / 'systemd-cat'
        cat.write_text('#!/bin/sh\ncat >/dev/null\n'); cat.chmod(0o755)
        before = self.conf.read_bytes()
        result = subprocess.run(['bash', str(TOOLS / 'mesh-config-apply.sh')],
                                env=dict(os.environ, MANET_CONFIG_WORKER='1',
                                         MANET_RUN_DIR=str(self.root), MANET_MESH_CONF=str(self.conf),
                                         MANET_CONFIG_PENDING=str(self.root / 'mesh_pending_config.json'),
                                         MANET_CONFIG_WRITER=str(TOOLS / 'mesh-config-write.py'),
                                         MANET_APPLY_LOG=str(self.root / 'apply.log'),
                                         PATH=str(self.root) + ':' + os.environ['PATH']),
                                text=True, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('through mesh configuration', (self.root / 'apply.log').read_text())
        self.assertEqual(self.conf.read_bytes(), before)


class MeshEudNameTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        from test_config_sandbox import isolate_config
        isolate_config(self, self.root)
        self.conf = Path(os.environ['MANET_MESH_CONF'])
        self.conf.write_text('lan_ap_ssid=Old\nlan_ap_key=private-ap-key\nadmin_password=test-mesh-admin\n')
        self.name = ap.EudSsid(self.conf)
        self.name.identity.write_text('Old-abcd\n')
        self.name.hostapd.write_text('interface=wlan1\nssid=Old-abcd\nwpa_passphrase=private-ap-key\n')
        suffix = patch.object(ap, 'ap_suffix', return_value='abcd')
        suffix.start()
        self.addCleanup(suffix.stop)

    def record(self, epoch, base, password='test-mesh-admin', salt=b'peer-salt-012345'):
        key = ap.derive_publisher_key(password, salt)
        tag = salt + ap.eud_ssid_tag(key, epoch, base)
        return {'EUD_SSID_EPOCH': str(epoch), 'EUD_SSID_BASE': base, 'EUD_SSID_TAG': tag.hex()}

    def test_authentication_binds_salt_epoch_name_and_admin_password(self):
        valid = self.record(7, 'New')
        wrong = self.record(16, 'Fraud', 'other-password')
        tampered_epoch = dict(valid, EUD_SSID_EPOCH='17')
        tampered_name = dict(valid, EUD_SSID_BASE='Other')
        tampered_salt = dict(valid, EUD_SSID_TAG='ab' * 16 + valid['EUD_SSID_TAG'][32:])
        legacy = dict(valid, EUD_SSID_TAG=valid['EUD_SSID_TAG'][32:])
        self.assertEqual(self.name.observe([wrong, tampered_epoch, tampered_name, tampered_salt, legacy]),
                         ((0, 'Old'), 0))
        self.assertEqual(self.name.observe([valid]), ((7, 'New'), 7))
        self.assertEqual(self.name.next_epoch([wrong]), 8)

    def test_finished_tags_and_results_are_shared_across_reader_instances(self):
        peer = self.record(1, 'New')
        bad = dict(peer, EUD_SSID_TAG='ab' * 32)
        same = self.record(0, 'Old')
        with patch.object(ap, 'derive_publisher_key', wraps=ap.derive_publisher_key) as derive:
            finished = self.name.announcement()
            self.assertEqual(self.name.observe([peer, peer, bad, same]), ((1, 'New'), 1))
            fresh = ap.EudSsid(self.conf)
            self.conf.write_text(self.conf.read_text() + 'eud=wired\n')
            self.assertEqual(fresh.announcement(), finished)
            self.assertEqual(fresh.observe([peer, bad, same]), ((1, 'New'), 1))
            self.assertEqual(derive.call_count, 3)
            auth = Path(os.environ['MANET_RUN_DIR']) / 'manet-eud-ssid' / 'auth.json'
            cache = json.loads(auth.read_text())
            self.assertNotIn('key', cache)
            self.assertEqual(cache['announcement']['tag'], finished[2].hex())
            self.assertEqual(set(cache['seen'].values()), {False, True})
            self.conf.write_text(self.conf.read_text().replace('test-mesh-admin', 'rotated'))
            self.assertEqual(fresh.observe([peer, bad]), ((0, 'Old'), 0))
            self.assertEqual(derive.call_count, 5)
            updated = fresh.announcement()
            self.assertEqual(updated[2][:16], finished[2][:16])
            self.assertNotEqual(updated[2][16:], finished[2][16:])

    def test_each_radio_and_new_applied_pair_have_their_own_salt(self):
        initial = self.name.announcement()[2][:16]
        peer = ap.EudSsid(self.conf, identity=self.root / 'peer-identity')
        peer.identity.write_text('Old-0001\n')
        self.assertNotEqual(peer.announcement()[2][:16], initial)
        self.assertEqual(self.name.announcement()[2][:16], initial)
        with patch.object(ap, 'restart_hostapd'):
            self.name.apply((1, 'New'))
        self.assertNotEqual(self.name.announcement()[2][:16], initial)

    def test_unsigned_legacy_cache_key_is_removed(self):
        cache = Path(os.environ['MANET_RUN_DIR']) / 'manet-eud-ssid' / 'auth.json'
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({'key': 'a' * 64, 'identity': 'old', 'seen': {}, 'highest': 5}))
        self.name.announcement()
        self.assertNotIn('key', json.loads(cache.read_text()))

    def test_clockless_catch_up_uses_epoch_and_lexical_tie_break(self):
        from manet_config_journal import ConfigJournal
        spec = importlib.util.spec_from_file_location('eud_config_sync', TOOLS / 'mesh-config-sync.py')
        sync = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync)
        nodes = [self.record(2, 'Zulu'), self.record(3, 'Alpha'),
                 self.record(3, 'Bravo'), self.record(9, 'Bad', 'wrong')]
        registry = Path(os.environ['MESH_REGISTRY_FILE'])
        registry.write_text(''.join(f"NODE_{index:012x}_{key}='{value}'\n"
                                    for index, node in enumerate(nodes)
                                    for key, value in node.items()))
        sync.ADMIN = unittest.mock.Mock()
        sync.ADMIN.messages.return_value = []
        with patch.object(ap, 'restart_hostapd'):
            self.assertEqual(sync.sync_once(''), 0)
            self.assertEqual(self.name.current(), (3, 'Bravo'))
            # A later contact at the same epoch converges on the larger name.
            registry.write_text(''.join(f"NODE_000000000001_{key}='{value}'\n"
                                        for key, value in self.record(3, 'Zulu').items()))
            sync.catch_up_eud_ssid(ConfigJournal())
        self.assertEqual(self.name.current(), (3, 'Zulu'))
        self.assertEqual(self.name.next_epoch([]), 4)
        self.assertTrue(is_mesh_hotspot('Zulu-abcd', load_kv_file(self.conf)))
        self.assertFalse(is_mesh_hotspot('Old-abcd', load_kv_file(self.conf)))

    def test_no_admin_password_publishes_and_adopts_nothing(self):
        peer = self.record(7, 'New')
        self.conf.write_text('lan_ap_ssid=Old\nlan_ap_key=private-ap-key\n')
        self.assertIsNone(self.name.announcement())
        self.assertEqual(self.name.observe([peer]), ((0, 'Old'), 0))
        self.assertFalse(self.name.epoch_file.exists())

    def test_name_apply_updates_all_files_and_only_restarts_a_running_ap(self):
        for active, epoch, base in ((True, 1, 'New'), (False, 2, 'Later')):
            with self.subTest(active=active), \
                    patch('manet_ap_mesh.Transition') as transition, \
                    patch.object(ap.subprocess, 'run') as run:
                transition.return_value.role_lock = self.root / 'role.lock'
                run.return_value.returncode = 0 if active else 3
                self.assertTrue(self.name.apply((epoch, base)))
                self.assertTrue(self.name.matches((epoch, base)))
                self.assertEqual(load_kv_file(self.conf)['lan_ap_ssid'], base)
                self.assertEqual(self.name.identity.read_text(), base + '-abcd\n')
                self.assertEqual(ap.configured_ssid(self.name.hostapd), base + '-abcd')
                self.assertEqual(load_kv_file(self.name.hostapd)['wpa_passphrase'], 'private-ap-key')
                self.assertEqual(load_kv_file(self.conf)['lan_ap_key'], 'private-ap-key')
                self.assertEqual([call.args[0][1] for call in run.call_args_list],
                                 ['is-active', 'try-restart', 'is-active'] if active else ['is-active'])
                self.assertFalse(self.name.apply((epoch, base)))
        self.assertEqual(ap.setup_ssid(self.conf, self.name.hostapd, self.name.identity), 'Later-abcd')

    def test_partial_name_write_is_recovered_from_durable_intent(self):
        real_write = ap.atomic_write

        def fail_identity(path, contents):
            if path == self.name.identity:
                raise OSError('interrupted AP identity write')
            real_write(path, contents)

        with patch.object(ap, 'atomic_write', side_effect=fail_identity):
            with self.assertRaises(OSError):
                self.name.apply((1, 'New'))
        self.assertIsNone(self.name.announcement())
        with patch.object(ap, 'restart_hostapd') as restart:
            self.assertTrue(ap.EudSsid(self.conf).apply())
        self.assertTrue(self.name.matches((1, 'New')))
        restart.assert_called_once()

    def test_protobuf_round_trip_carries_applied_name_epoch_and_raw_tag(self):
        import google.protobuf
        self.assertEqual(google.protobuf.__version__, '4.21.12')
        with patch.object(ap, 'restart_hostapd'):
            self.name.apply((4, 'Field Wi-Fi é'))
        payload = subprocess.check_output([
            sys.executable, '-B', str(TOOLS / 'encoder.py'), 'telemetry',
            '--mesh-config', str(self.conf), '--timestamp', '1'], text=True, timeout=5)
        telemetry = NodeInfo_pb2.NodeTelemetry.FromString(base64.b64decode(payload))
        expected = self.record(4, 'Field Wi-Fi é', salt=bytes.fromhex(self.name.state()['salt']))
        self.assertEqual(telemetry.eud_ssid_epoch, 4)
        self.assertEqual(telemetry.eud_ssid_base, 'Field Wi-Fi é')
        self.assertEqual(telemetry.eud_ssid_tag.hex(), expected['EUD_SSID_TAG'])
        decoded = decode('telemetry', payload, '00:11:22:33:44:55')
        self.assertEqual({key: decoded[key] for key in expected}, expected)
        self.conf.write_text('lan_ap_ssid=Field Wi-Fi é\n')
        payload = subprocess.check_output([
            sys.executable, '-B', str(TOOLS / 'encoder.py'), 'telemetry',
            '--mesh-config', str(self.conf), '--timestamp', '1'], text=True, timeout=5)
        self.assertNotIn('EUD_SSID_TAG', decode('telemetry', payload, '00:11:22:33:44:55'))


class SupplicantRestartTests(unittest.TestCase):
    def test_roles_disabled_radios_and_failed_service(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / 'mesh_if').write_text('wlan0\nwlan1\n')
            (root / 'halow_if').write_text('wlan2\n')
            (root / 'mesh_radio_state.json').write_text('{"desired":{"wlan1":"down"}}')
            with patch.object(supplicant.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'PONG\n')) as run:
                supplicant.restart_configured(root)
            args = [call.args[0] for call in run.call_args_list]
            self.assertIn(['systemctl', 'restart', 'wpa_supplicant-s1g-wlan2.service'], args)
            self.assertFalse(any('wpa_supplicant@wlan2.service' in a or 'wpa_supplicant@wlan1.service' in a for a in args))
            with patch.object(supplicant.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, ['systemctl'])):
                with self.assertRaises(RuntimeError):
                    supplicant.restart_configured(root)
