"""Destination preflight for a maintained OTS copy."""

import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

import manet_ots_peer as peer
import manet_ots_replica as replica


IMAGES = {name: 'sha256:' + format(index, '064x') for index, name in enumerate(
    replica.package.images(Path(__file__).resolve().parents[1] / 'share/manet/ots'), 1)}
SOURCE = {
    'host': 'tak.mesh.local', 'bundle': 'b' * 64, 'compose': 'c' * 64, 'images': IMAGES,
    'manet_version': '0.589', 'system_identifier': '7400000000000000001', 'copy_bytes': 2 << 30,
    'timeline': 2, 'checkpoint_lsn': 0x6000000, 'history': {'1': 0x3000000}, 'predecessors': [],
}
SYSTEM_ID = SOURCE['system_identifier']


def cluster(state=replica.SHUT_DOWN_IN_RECOVERY, timeline=2, position=0x5000000, base_backup=False,
            system_identifier=SYSTEM_ID, replayed=0):
    return {'state': 'initialized', 'system_identifier': system_identifier, 'cluster_state': state,
            'timeline': timeline, 'checkpoint_lsn': position, 'min_recovery_lsn': replayed,
            'base_backup': base_backup}
SOURCE_RADIO = 'a' * 32


class PreflightTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.state = Path(work.name) / 'state'
        (self.state / 'app' / 'logs').mkdir(parents=True)
        (self.state / 'compose.env').write_text('OTS_STATE=x\n')
        (self.state / 'app' / 'config.yml').write_text(json.dumps({
            'OTS_ENABLE_PLUGINS': False, 'OTS_NODE_ID': 'n', 'SECRET_KEY': 's', 'SECURITY_PASSWORD_SALT': 't'}))
        (self.state / 'app' / 'logs' / 'ots.log').write_text('noise\n')
        self.vip = Path(work.name) / 'vip'
        self.text = {replica.PKI / 'ots-host': 'tak.mesh.local',
                     replica.package.PACKAGE / 'bundle.sha256': 'b' * 64,
                     replica.VERSION_FILE: '0.589\n11/2026'}
        self.local = {'service': {'active': 'inactive', 'enabled': False}, 'images': dict(IMAGES),
                      'database': {'state': 'absent', 'system_identifier': ''}, 'free': 8 << 30,
                      'certificate': '', 'replica': ''}
        for target, value in {
            'STATE': self.state, 'VIP': self.vip,
            'service_state': lambda: self.local['service'],
            'image_ids': lambda: self.local['images'],
            'volume_mountpoint': lambda: '',
            'database': lambda mountpoint: self.local['database'],
            'free_bytes': lambda state: self.local['free'],
            'certificate_problem': lambda host: self.local['certificate'],
            'file_sha256': lambda path: 'c' * 64,
            'read_value': lambda path: self.text.get(path, ''),
        }.items():
            patcher = patch.object(replica, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def evaluate(self):
        result = replica.evaluate(SOURCE, SOURCE_RADIO)
        return result['ready'], {item['code']: (item['status'], item['message'])
                                 for item in result['checks']}

    def test_a_fresh_install_of_the_same_package_is_ready(self):
        ready, checks = self.evaluate()
        self.assertTrue(ready)
        self.assertEqual({status for status, _ in checks.values()}, {'ok'})
        self.assertEqual(set(checks), {'installed', 'idle', 'package', 'identity', 'storage',
                                       'data', 'replica', 'version'})

    def test_each_blocking_condition_fails_its_own_check(self):
        cases = {
            'installed': lambda: (self.state / 'compose.env').unlink(),
            'idle': lambda: self.local.update(service={'active': 'active', 'enabled': True}),
            'idle-at-boot': lambda: self.local.update(service={'active': 'inactive', 'enabled': True}),
            'package': lambda: self.local['images'].update({next(iter(IMAGES)): 'sha256:' + 'f' * 64}),
            'identity': lambda: self.local.update(certificate='No valid certificate.'),
            'storage': lambda: self.local.update(free=(2 << 30) + (1 << 29)),
            'data': lambda: self.local.update(database=cluster(system_identifier='42')),
            'replica': lambda: self.local.update(replica='e' * 32),
        }
        for code, change in cases.items():
            with self.subTest(code=code):
                self.setUp()
                change()
                with patch.object(replica, 'replica_source', lambda: self.local['replica']):
                    ready, checks = self.evaluate()
                self.assertFalse(ready)
                self.assertEqual([name for name, (status, _) in checks.items() if status == 'fail'],
                                 [code.split('-')[0]])

    def test_vip_docker_and_host_name_failures(self):
        self.vip.write_text('10.30.0.4\n')
        self.local['images'] = None
        self.text[replica.PKI / 'ots-host'] = 'tak.example.local'
        ready, checks = self.evaluate()
        self.assertFalse(ready)
        self.assertEqual(checks['idle'][0], 'fail')
        self.assertEqual(checks['package'], ('fail', 'Docker is not running on this radio.'))
        self.assertIn('tak.example.local, not tak.mesh.local', checks['identity'][1])

    def test_an_earlier_copy_of_the_same_cluster_is_not_separate_data(self):
        self.local['database'] = cluster()
        (self.state / 'app' / 'uploads').mkdir()
        (self.state / 'app' / 'uploads' / 'package.zip').write_bytes(b'z')
        ready, checks = self.evaluate()
        self.assertTrue(ready)
        self.assertIn('earlier copy', checks['data'][1])

    def test_uploads_settings_or_an_unreadable_cluster_count_as_separate_data(self):
        for change in (
            lambda: (self.state / 'app' / 'mission.kml').write_text('x'),
            lambda: self.local.update(database={'state': 'unreadable'}),
            lambda: (self.state / 'app' / 'uploads').symlink_to(self.state),
            lambda: (self.state / 'app' / 'config.yml').write_text('OTS_ENABLE_PLUGINS: false\nOTS_NODE_ID: n\n'),
            lambda: (self.state / 'app' / 'config.yml').write_text(json.dumps({
                'OTS_ENABLE_PLUGINS': False, 'OTS_NODE_ID': 'n', 'SECRET_KEY': 's', 'SECURITY_PASSWORD_SALT': 't',
                'OTS_ENABLE_FEDERATION': True})),
        ):
            with self.subTest(change=change):
                self.setUp()
                change()
                ready, checks = self.evaluate()
                self.assertFalse(ready)
                self.assertIn('would replace it', checks['data'][1])

    def test_only_clusters_inside_the_host_history_count_as_earlier_copies(self):
        cases = [
            ('stopped standby behind the host', cluster(), 'ok'),
            ('stopped standby ahead of the host', cluster(position=0x7000000), 'diverged'),
            ('unstarted base backup', cluster(state=6, base_backup=True, position=0x6000000), 'ok'),
            ('former primary stopped before the switch', cluster(state=1, timeline=1, position=0x2000000), 'ok'),
            ('former primary that kept writing', cluster(state=1, timeline=1, position=0x3000000), 'diverged'),
            ('primary on the host timeline', cluster(state=1, timeline=2, position=0x1000000), 'diverged'),
            ('crashed primary', cluster(state=6, timeline=1, position=0x1000000), 'diverged'),
            ('running standby', cluster(state=5), 'diverged'),
            ('unknown timeline', cluster(timeline=3), 'diverged'),
            ('standby replayed past the fork after its restartpoint',
             cluster(timeline=1, position=0x2000000, replayed=0x3000100), 'diverged'),
            ('standby replayed only up to the fork', cluster(timeline=1, position=0x2000000, replayed=0x2FFFF00), 'ok'),
            ('standby on the host timeline replayed past the host checkpoint',
             cluster(position=0x5000000, replayed=0x6100000), 'diverged'),
        ]
        for label, described, expected in cases:
            with self.subTest(label):
                self.local['database'] = described
                ready, checks = self.evaluate()
                self.assertEqual(ready, expected == 'ok')
                if expected == 'diverged':
                    self.assertIn('not stopped cleanly or has changes', checks['data'][1])
        self.local['database'] = {'state': 'unknown'}
        ready, checks = self.evaluate()
        self.assertFalse(ready)
        self.assertIn('Could not read', checks['data'][1])

    def test_a_running_standby_of_a_replaced_host_may_follow_the_new_host(self):
        predecessor = 'e' * 32
        record = {'source': predecessor, 'system_identifier': SYSTEM_ID, 'state': 'streaming', 'seeded': 1}
        running = cluster(state=replica.IN_ARCHIVE_RECOVERY, timeline=1, position=0x2000000)
        with patch.object(replica, 'replica_record', return_value=record), \
                patch.object(replica, 'replica_source', return_value=predecessor):
            self.local['database'] = running
            with patch.dict(SOURCE, predecessors=[predecessor]):
                self.assertTrue(self.evaluate()[0])
            # The same running standby following a host this one did not replace is refused.
            self.assertEqual(self.evaluate()[1]['data'][0], 'fail')
        # A running standby that follows the asking host may be copied again.
        record['source'] = SOURCE_RADIO
        with patch.object(replica, 'replica_record', return_value=record), \
                patch.object(replica, 'replica_source', return_value=SOURCE_RADIO):
            self.local['database'] = cluster(state=replica.IN_ARCHIVE_RECOVERY, timeline=2, position=0x5000000)
            self.assertTrue(self.evaluate()[0])

    def test_edited_installer_settings_count_as_separate_data(self):
        import hashlib
        config = self.state / 'app' / 'config.yml'
        digest = hashlib.sha256(config.read_bytes()).hexdigest()
        (self.state / 'installer-config.sha256').write_text(digest)
        self.text[self.state / 'installer-config.sha256'] = digest
        self.assertTrue(self.evaluate()[0])
        settings = json.loads(config.read_text())
        settings['OTS_NODE_ID'] = 'edited'
        config.write_text(json.dumps(settings))
        self.assertFalse(self.evaluate()[0])

    def test_a_copy_of_the_same_service_may_follow_a_new_host(self):
        record = {'source': 'e' * 32, 'system_identifier': SYSTEM_ID, 'state': 'streaming', 'seeded': 1}
        with patch.object(replica, 'replica_record', return_value=record), \
                patch.object(replica, 'replica_source', return_value='e' * 32):
            self.local['database'] = cluster(state=replica.SHUT_DOWN_IN_RECOVERY, timeline=1, position=0x2000000)
            ready, checks = self.evaluate()
            self.assertTrue(ready, checks)
            record['system_identifier'] = '42'
            self.assertEqual(self.evaluate()[1]['replica'][0], 'fail')

    def test_different_manet_version_warns_without_blocking(self):
        self.text[replica.VERSION_FILE] = '0.588'
        ready, checks = self.evaluate()
        self.assertTrue(ready)
        self.assertEqual(checks['version'][0], 'warn')

    def test_preflight_rejects_malformed_service_descriptions(self):
        source = peer.PeerRadio(SOURCE_RADIO, 'host', '02:00:00:00:00:01')
        self.assertTrue(replica.preflight({'service': SOURCE}, source)['ready'])
        for change in ({'copy_bytes': -1}, {'copy_bytes': True}, {'images': {}},
                       {'bundle': 'B' * 64}, {'system_identifier': '1e9'}, {'host': ''},
                       {'timeline': 0}, {'history': {'0': 1}}, {'history': {'1': '0/1'}},
                       {'checkpoint_lsn': 1 << 64}, {'predecessors': ['A' * 32]}, {'predecessors': 'x'}):
            with self.subTest(change=change), self.assertRaises(peer.PeerError):
                replica.preflight({'service': {**SOURCE, **change}}, source)


class DatabaseTests(unittest.TestCase):
    def control(self, data, state=1, timeline=3, checkpoint=0x60000B8, version=1800):
        (data / 'global').mkdir(exist_ok=True)
        raw = bytearray(160)
        struct.pack_into(replica.ENDIAN + 'QIIi', raw, 0, 7400000000000000001, version, 202506291, state)
        struct.pack_into(replica.ENDIAN + 'Q', raw, 32, checkpoint)
        struct.pack_into(replica.ENDIAN + 'I', raw, 48, timeline)
        struct.pack_into(replica.ENDIAN + 'Q', raw, 136, 0x60000F0)
        (data / 'global' / 'pg_control').write_bytes(bytes(raw))

    def test_pg_control_fields_and_volume_states(self):
        with tempfile.TemporaryDirectory() as scratch:
            volume = Path(scratch)
            data = volume / replica.PGDATA
            self.assertEqual(replica.database(None), {'state': 'unknown'})
            self.assertEqual(replica.database(''), {'state': 'absent'})
            self.assertEqual(replica.database(scratch), {'state': 'empty'})
            data.mkdir(parents=True)
            self.assertEqual(replica.database(scratch), {'state': 'empty'})
            (volume / '17').mkdir()
            (volume / '17' / 'PG_VERSION').write_text('17\n')
            self.assertEqual(replica.database(scratch), {'state': 'unreadable'})
            (data / 'PG_VERSION').write_text('18\n')
            self.assertEqual(replica.database(scratch), {'state': 'unreadable'})
            self.control(data, version=1700)
            self.assertEqual(replica.database(scratch), {'state': 'unreadable'})
            self.control(data)
            self.assertEqual(replica.database(scratch), {
                'state': 'initialized', 'system_identifier': '7400000000000000001', 'cluster_state': 1,
                'timeline': 3, 'checkpoint_lsn': 0x60000B8, 'min_recovery_lsn': 0x60000F0,
                'base_backup': False})
            (data / 'backup_label').write_text('START WAL LOCATION: 0/2000028\n')
            self.assertTrue(replica.database(scratch)['base_backup'])

    def test_timeline_history_lists_each_ancestor_switch(self):
        with tempfile.TemporaryDirectory() as scratch:
            wal = Path(scratch) / replica.PGDATA / 'pg_wal'
            wal.mkdir(parents=True)
            (wal / '00000003.history').write_text(
                '1\t0/3000158\tno recovery target specified\n\n'
                '2\t0/50000A0\tno recovery target specified\n')
            self.assertEqual(replica.timeline_history(scratch, 3), {'1': 0x3000158, '2': 0x50000A0})
            self.assertEqual(replica.timeline_history(scratch, 1), {})


if __name__ == '__main__':
    unittest.main()
