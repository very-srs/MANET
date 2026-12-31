"""Live OTS copies: host bookkeeping, copy requests, promotion order and airtime."""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import manet_ots_copy as copy
import manet_ots_peer as peer
import manet_ots_relay as relay
import manet_ots_replica as replica
from test_ots_peer import BUNDLE, PASSPHRASE, mesh_pki
from test_ots_replica import SOURCE


HOST = 'a' * 32
COPY = 'c' * 32
SOURCE_PEER = peer.PeerRadio(HOST, 'radio-a', '02:00:00:00:00:01', '', 'a' * 32)


class StateDirectory(unittest.TestCase):
    """Point every module at one temporary OTS state directory."""
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.state = Path(work.name)
        paths = {'STATE': self.state, 'REPLICAS': self.state / 'replicas.json',
                 'REPLICA': self.state / 'replica.json', 'CLIENT': self.state / 'replica',
                 'HANDOVER': self.state / 'handover.json', 'FENCE': self.state / 'fenced.json',
                 'PROMOTED': self.state / 'promoted.json', 'HANDOVER_LOCK': self.state / 'handover.lock',
                 'HISTORY': self.state / 'promotions.json'}
        for module, names in ((copy, ('STATE', 'REPLICAS', 'REPLICA', 'CLIENT', 'HANDOVER', 'FENCE',
                                      'PROMOTED', 'HANDOVER_LOCK', 'HISTORY')),
                              (relay, ('STATE', 'REPLICAS', 'REPLICA', 'CLIENT')),
                              (replica, ('STATE',))):
            for name in names:
                patcher = patch.object(module, name, paths[name])
                patcher.start()
                self.addCleanup(patcher.stop)

    def write(self, path, value):
        Path(path).write_text(json.dumps(value))


class HostStatusTests(StateDirectory):
    def test_revoked_copy_loses_its_pin_and_slot_without_peer_notification(self):
        self.write(copy.REPLICAS, {
            COPY: {'state': 'streaming', 'fingerprint': 'cd' * 16, 'client_sha256': '12' * 32},
            'a' * 32: {'state': 'streaming', 'fingerprint': 'ab' * 16},
        })
        with patch.object(relay, 'revoked_fingerprints', return_value=['cd' * 16]), \
                patch.object(copy, 'host_sql') as sql, patch.object(peer, 'call') as remote:
            self.assertIsNone(relay.authorized_copy('12' * 32))
            copy.remove_revoked_copies({'cd' * 16}, set())
            self.assertIn('pg_drop_replication_slot', sql.call_args.args[0])
            remote.assert_not_called()
        self.assertEqual(list(json.loads(copy.REPLICAS.read_text())), ['a' * 32])

    def status(self, live, copies):
        self.write(copy.REPLICAS, copies)
        with patch.object(copy, 'host_sql', return_value=json.dumps(live)):
            return {item['radio_id']: item for item in copy.copies_status()}

    def test_each_copy_state_comes_from_host_statistics(self):
        ids = {name: format(index, '032x') for index, name in enumerate(
            ('copying', 'current', 'behind', 'catching', 'waiting', 'gone', 'lost', 'failed'), 1)}
        copies = {radio: {'hostname': name, 'slot': 'manet_' + radio,
                          'state': {'failed': 'failed', 'gone': 'streaming'}.get(name, 'seeding')}
                  for name, radio in ids.items()}
        live = {'replication': [
            {'name': ids['current'], 'state': 'streaming', 'behind': 0, 'lag': 0.02},
            {'name': ids['behind'], 'state': 'streaming', 'behind': 3 << 20, 'lag': 1.5},
            {'name': ids['catching'], 'state': 'catchup', 'behind': 9 << 20, 'lag': None},
            {'name': ids['lost'], 'state': 'streaming', 'behind': 0, 'lag': 0}],
            'backup': [{'name': ids['copying'], 'phase': 'streaming database files', 'total': 200, 'streamed': 50}],
            'slots': [{'name': 'manet_' + ids['lost'], 'active': False, 'wal_status': 'lost'}]}
        result = self.status(live, copies)
        expected = {'copying': ('copying', None), 'current': ('streaming', True), 'behind': ('streaming', False),
                    'catching': ('catching_up', None), 'waiting': ('waiting', None),
                    'gone': ('disconnected', None), 'lost': ('lost', False), 'failed': ('failed', None)}
        for name, (state, current) in expected.items():
            with self.subTest(name):
                self.assertEqual(result[ids[name]]['state'], state)
                self.assertEqual(result[ids[name]].get('current'), current)
        self.assertEqual(result[ids['copying']]['percent'], 25)

    def test_an_unreadable_database_reports_copies_as_not_streaming(self):
        self.write(copy.REPLICAS, {COPY: {'hostname': 'b', 'slot': 'manet_' + COPY, 'state': 'streaming'}})
        with patch.object(copy, 'host_sql', side_effect=peer.PeerError('docker failed')):
            self.assertEqual(copy.copies_status()[0]['state'], 'disconnected')


class StartCopyTests(StateDirectory):
    def setUp(self):
        super().setUp()
        self.calls = []
        for name, value in {'service_description': lambda: dict(SOURCE)}.items():
            patcher = patch.object(replica, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in {'host_sql': Mock(return_value=''), 'bridge_address': lambda: '10.30.0.11',
                            'server_sha256': lambda: 'e' * 64,
                            'lift_airtime_outside_sandbox': Mock(),
                            'restore_airtime_outside_sandbox': Mock()}.items():
            patcher = patch.object(copy, name, value)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def answer(self, preflight, prepare):
        found = peer.PeerRadio(COPY, 'radio-b', '02:00:00:00:00:02', fingerprint='ab' * 16)

        def call_peer(address, operation, arguments, expect=None, timeout=30):
            self.calls.append((operation, arguments, expect))
            return found, {'preflight': preflight, 'prepare': prepare}[operation]
        return patch.object(peer, 'call', call_peer)

    def test_a_ready_radio_gets_a_slot_and_its_client_pin_is_recorded(self):
        with self.answer({'ready': True, 'checks': []}, {'accepted': True, 'client_sha256': 'f' * 64}):
            result = copy.start_copy('10.30.0.12', {'bridge_mac': '02:00:00:00:00:02'})
        self.assertEqual(result, {'accepted': True, 'radio_id': COPY, 'error': None})
        self.assertIn(f"pg_create_physical_replication_slot('manet_{COPY}')", self.host_sql.call_args.args[0])
        operation, arguments, expect = self.calls[1]
        self.assertEqual((operation, expect), ('prepare', {'radio_id': COPY}))
        self.assertEqual(arguments['host'], {'address': '10.30.0.11', 'server_sha256': 'e' * 64})
        record = json.loads(copy.REPLICAS.read_text())[COPY]
        self.assertEqual((record['state'], record['client_sha256'], record['slot']),
                         ('seeding', 'f' * 64, 'manet_' + COPY))
        self.assertEqual(record['fingerprint'], 'ab' * 16)
        self.lift_airtime_outside_sandbox.assert_called_once()

    def test_a_lost_slot_is_replaced_and_the_copy_reseeds(self):
        self.host_sql.side_effect = lambda sql: 'lost' if 'wal_status' in sql else ''
        with self.answer({'ready': True}, {'accepted': True, 'client_sha256': 'f' * 64}):
            copy.start_copy('10.30.0.12', None)
        statements = [item.args[0] for item in self.host_sql.call_args_list]
        self.assertTrue(any('pg_drop_replication_slot' in sql for sql in statements))
        self.assertIs(self.calls[1][1]['reseed'], True)

    def test_a_radio_that_is_not_ready_gets_nothing(self):
        with self.answer({'ready': False, 'checks': []}, None):
            self.assertFalse(copy.start_copy('10.30.0.12', None)['accepted'])
        self.host_sql.assert_not_called()
        self.assertFalse(copy.REPLICAS.exists())

    def test_a_lost_prepare_reply_restores_airtime_and_can_be_retried(self):
        found = peer.PeerRadio(COPY, 'radio-b', '02:00:00:00:00:02', fingerprint='ab' * 16)

        def call_peer(address, operation, arguments, expect=None, timeout=30):
            if operation == 'prepare':
                raise peer.PeerError('The other radio did not answer in time')
            return found, {'ready': True}
        with patch.object(peer, 'call', call_peer), \
                patch.object(copy, 'restore_airtime_outside_sandbox') as restore:
            result = copy.start_copy('10.30.0.12', None)
        self.assertFalse(result['accepted'])
        self.assertIn('Copy again', result['error'])
        restore.assert_called_once()
        self.assertEqual(json.loads(copy.REPLICAS.read_text())[COPY]['state'], 'failed')

    def test_a_declined_prepare_leaves_no_pin_for_the_relay(self):
        with self.answer({'ready': True}, {'accepted': False, 'error': 'Not ready'}):
            self.assertFalse(copy.start_copy('10.30.0.12', None)['accepted'])
        record = json.loads(copy.REPLICAS.read_text())[COPY]
        self.assertEqual((record['state'], record['client_sha256']), ('failed', ''))
        self.assertIsNone(relay.authorized_copy(''))


class CopyRequestTests(StateDirectory):
    def setUp(self):
        super().setUp()
        radio = Mock(radio_id=COPY)
        for module, name, value in ((peer, 'load_radio', lambda *args, **kwargs: radio),
                                    (copy, 'issue_client_certificate', lambda: 'f' * 64),
                                    (copy, 'step', Mock(return_value=''))):
            patcher = patch.object(module, name, value)
            started = patcher.start()
            self.addCleanup(patcher.stop)
            if name == 'step':
                self.step = started
        self.arguments = {'service': dict(SOURCE), 'slot': 'manet_' + COPY,
                          'host': {'address': '10.30.0.11', 'server_sha256': 'e' * 64}}

    def test_prepare_records_the_host_pins_and_starts_the_seed(self):
        copy.FENCE.write_text('{}')
        with patch.object(replica, 'evaluate', return_value={'ready': True, 'checks': []}):
            self.assertEqual(copy.handle_prepare(self.arguments, SOURCE_PEER),
                             {'accepted': True, 'client_sha256': 'f' * 64})
            # A retry after a lost reply gets the same answer without a second seed.
            self.assertEqual(copy.handle_prepare(self.arguments, SOURCE_PEER)['client_sha256'], 'f' * 64)
        record = json.loads(copy.REPLICA.read_text())
        self.assertEqual((record['source'], record['server_sha256'], record['source_address'], record['state'],
                          record['source_fingerprint']), (HOST, 'e' * 64, '10.30.0.11', 'seeding', 'a' * 32))
        self.assertFalse(copy.FENCE.exists())
        # Enabled before the record exists, started after it. A retry restarts it.
        self.assertEqual(self.step.call_args_list, [
            call(['systemctl', 'enable', copy.SEED_UNIT], timeout=30),
            call(['systemctl', 'start', '--no-block', copy.SEED_UNIT], timeout=30),
            call(['systemctl', 'enable', '--now', '--no-block', copy.SEED_UNIT], timeout=30)])

    def test_a_reseed_request_starts_a_new_seed_for_a_streaming_copy(self):
        self.write(copy.REPLICA, {'source': HOST, 'state': 'streaming', 'client_sha256': 'e' * 64, 'seeded': 1})
        with patch.object(replica, 'evaluate', return_value={'ready': True, 'checks': []}):
            answer = copy.handle_prepare({**self.arguments, 'reseed': True}, SOURCE_PEER)
        self.assertEqual(answer['client_sha256'], 'f' * 64)
        self.assertEqual(json.loads(copy.REPLICA.read_text())['state'], 'seeding')

    def test_prepare_rechecks_and_rejects_foreign_slots_and_bad_pins(self):
        with patch.object(replica, 'evaluate', return_value={'ready': False, 'checks': []}):
            self.assertFalse(copy.handle_prepare(self.arguments, SOURCE_PEER)['accepted'])
        for change in ({'slot': 'manet_' + 'd' * 32}, {'host': {'address': 'x', 'server_sha256': 'e' * 64}},
                       {'host': {'address': '10.30.0.11', 'server_sha256': 'E' * 64}}):
            with self.subTest(change=change), self.assertRaises(peer.PeerError):
                copy.handle_prepare({**self.arguments, **change}, SOURCE_PEER)
        self.assertFalse(copy.REPLICA.exists())
        self.step.assert_not_called()

    def test_promote_requires_the_host_final_files(self):
        self.write(copy.REPLICA, {'source': HOST, 'state': 'streaming', 'files_digest': 'd' * 64,
                                  'files_state': 'running'})
        request = {'final_lsn': 0x6000028, 'digest': 'd' * 64}
        self.assertEqual(copy.handle_promote(request, SOURCE_PEER),
                         {'error': "The copy does not hold the host's final files", 'safe_to_resume': True})
        self.write(copy.REPLICA, {'source': HOST, 'state': 'streaming', 'files_digest': 'd' * 64,
                                  'files_state': 'done'})
        for bad in ({'digest': 'e' * 64}, {'final_lsn': 0}, {'final_lsn': '0/6000028'}):
            with self.subTest(bad=bad):
                self.assertTrue(copy.handle_promote({**request, **bad}, SOURCE_PEER)['safe_to_resume'])
        # A radio that does not follow the asking host never says it is safe to resume.
        self.assertEqual(copy.handle_promote(request, peer.PeerRadio('b' * 32, 'other', '02:00:00:00:00:09')),
                         {'error': 'This radio is not a copy of that OTS host', 'safe_to_resume': False})
        self.step.assert_not_called()
        self.assertEqual(copy.handle_promote(request, SOURCE_PEER), {'accepted': True})
        self.assertIn('promote', self.step.call_args.args[0])
        # Once promoted, a repeated request is answered from the history.
        self.write(copy.HISTORY, {HOST: {'final_lsn': 0x6000028}})
        self.assertEqual(copy.handle_promote(request, SOURCE_PEER), {'accepted': True})


STREAMING = {'state': 'streaming', 'error': None, 'bundle': ''}


class PromotionOrderTests(StateDirectory):
    def setUp(self):
        super().setUp()
        self.events = []
        self.write(copy.REPLICAS, {COPY: {'hostname': 'radio-b', 'address': '10.30.0.12', 'state': 'streaming',
                                          'slot': 'manet_' + COPY}})
        for name, value in {
            'copies_status': lambda: [{'radio_id': COPY, 'current': True}],
            'step': lambda command, **kwargs: self.events.append(' '.join(command)) or '',
            'files_digest': lambda: 'd' * 64,
            'resume_here': lambda: self.events.append('resume'),
        }.items():
            patcher = patch.object(copy, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in {
            'volume_mountpoint': lambda: '/volume',
            'database': lambda mountpoint: {'state': 'initialized', 'cluster_state': replica.SHUT_DOWN,
                                            'checkpoint_lsn': 0x6000028},
        }.items():
            patcher = patch.object(replica, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(copy.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)

    def peer_answers(self, answers):
        def call_peer(address, operation, arguments, expect=None, timeout=30):
            self.events.append(operation + (' fenced' if copy.FENCE.exists() else ''))
            answer = answers[operation]
            answer = answer.pop(0) if isinstance(answer, list) else answer
            if isinstance(answer, Exception):
                raise answer
            return peer.PeerRadio(COPY, 'radio-b', ''), answer
        return patch.object(peer, 'call', call_peer)

    def test_the_host_fences_itself_before_asking_the_copy_to_promote(self):
        files = {'files_digest': 'd' * 64, 'files_state': 'done', 'state': 'streaming'}
        with self.peer_answers({'sync_files': {'started': True}, 'promote': {'accepted': True},
                                'status': [STREAMING, files, {'state': 'promoted'}, {'state': 'serving'}]}):
            self.assertEqual(copy.promote_copy(COPY), {'moved': True, 'hostname': 'radio-b'})
        expected = ['status', 'stop proxy stream parser ots', 'manet_tak_vip.py release', 'sync_files', 'status',
                    'stop db', 'disable --now manet-ots.service', 'promote fenced', 'status fenced',
                    'status fenced']
        self.assertEqual(len(self.events), len(expected))
        for event, wanted in zip(self.events, expected):
            self.assertTrue(event.endswith(wanted), (event, wanted))
        self.assertEqual(json.loads(copy.FENCE.read_text())['final_lsn'], 0x6000028)
        self.assertEqual(json.loads(copy.HANDOVER.read_text())['phase'], 'moved')
        self.assertEqual(json.loads(copy.REPLICAS.read_text()), {})

    def test_a_copy_with_another_ots_version_is_refused_before_the_host_stops(self):
        # Radios up to 0.590 do not report their bundle.
        for status in ({**STREAMING, 'bundle': 'e' * 64}, {'state': 'streaming', 'error': None}):
            with self.subTest(status=status), self.peer_answers({'status': status}), \
                    self.assertRaisesRegex(peer.PeerError, 'different OpenTAKServer versions'):
                copy.promote_copy(COPY)
        self.assertEqual(self.events, ['status', 'status'])
        self.assertFalse(copy.HANDOVER.exists())

    def test_an_authenticated_refusal_resumes_service_here(self):
        files = {'files_digest': 'd' * 64, 'files_state': 'done'}
        with self.peer_answers({'sync_files': {}, 'status': [STREAMING, files],
                                'promote': {'error': 'not caught up', 'safe_to_resume': True}}), \
                self.assertRaisesRegex(peer.PeerError, 'refused promotion'):
            copy.promote_copy(COPY)
        self.assertEqual(self.events[-1], 'resume')
        with self.peer_answers({'sync_files': {}, 'status': [STREAMING, files,
                                                              {'state': 'streaming', 'error': 'behind',
                                                               'safe_to_resume': True}],
                                'promote': {'accepted': True}}), \
                self.assertRaisesRegex(peer.PeerError, 'could not promote'):
            copy.promote_copy(COPY)
        self.assertEqual(self.events[-1], 'resume')

    def test_failed_file_copy_resumes_before_the_database_stops(self):
        with self.peer_answers({'sync_files': {}, 'status': [STREAMING, {
                'files_digest': 'd' * 64, 'files_state': 'failed', 'error': 'mismatch'}]}), \
                self.assertRaisesRegex(peer.PeerError, 'final files'):
            copy.promote_copy(COPY)
        self.assertNotIn('stop db', self.events)
        self.assertEqual(self.events[-1], 'resume')
        self.assertFalse(copy.FENCE.exists())

    def test_nothing_stops_here_unless_the_copy_itself_reports_streaming(self):
        for status in ({'state': 'failed', 'error': 'seed interrupted'}, {'state': 'seeding'},
                       {'state': 'streaming', 'error': 'behind'}):
            with self.subTest(status=status), self.peer_answers({'status': [status]}), \
                    self.assertRaisesRegex(peer.PeerError, 'Copy the service there again'):
                copy.promote_copy(COPY)
        self.assertEqual(self.events, ['status', 'status', 'status'])
        self.assertFalse(copy.HANDOVER.exists())

    def test_a_refused_file_sync_resumes_at_once(self):
        with self.peer_answers({'status': [STREAMING], 'sync_files': {'error': 'not a streaming copy'}}), \
                self.assertRaisesRegex(peer.PeerError, 'refused the final files'):
            copy.promote_copy(COPY)
        self.assertEqual(self.events[-1], 'resume')
        # An unreachable copy or a local failure before the fence also resumes here.
        self.events.clear()
        with self.peer_answers({'status': [STREAMING], 'sync_files': peer.PeerError('Could not reach')}), \
                self.assertRaisesRegex(peer.PeerError, 'stopped before the copy took over'):
            copy.promote_copy(COPY)
        self.assertEqual(self.events[-1], 'resume')
        self.events.clear()
        with self.peer_answers({'status': [STREAMING]}), \
                patch.object(copy, 'files_digest', side_effect=OSError('symlink in app')), \
                self.assertRaisesRegex(peer.PeerError, 'symlink in app'):
            copy.promote_copy(COPY)
        self.assertEqual(self.events[-1], 'resume')
        self.assertNotIn('stop db', ' '.join(self.events))

    def test_an_abandoned_move_before_the_fence_shows_as_interrupted(self):
        self.write(copy.HANDOVER, {'hostname': 'radio-b', 'phase': 'copying files'})
        self.assertEqual(copy.handover_view()['phase'], 'interrupted')
        import fcntl
        with open(copy.HANDOVER_LOCK, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with patch.object(copy, 'handover_running', return_value=True):
                self.assertEqual(copy.handover_view()['phase'], 'copying files')
        self.write(copy.HANDOVER, {'hostname': 'radio-b', 'phase': 'uncertain'})
        self.assertEqual(copy.handover_view()['phase'], 'uncertain')
        self.write(copy.HANDOVER, {'hostname': 'radio-b', 'phase': 'moved'})
        self.assertIsNone(copy.handover_view())

    def test_an_unsafe_refusal_keeps_this_radio_fenced(self):
        files = {'files_digest': 'd' * 64, 'files_state': 'done'}
        with self.peer_answers({'sync_files': {}, 'status': [STREAMING, files],
                                'promote': {'error': 'not a copy of that host', 'safe_to_resume': False}}), \
                self.assertRaisesRegex(peer.PeerError, 'stays stopped'):
            copy.promote_copy(COPY)
        self.assertNotIn('resume', self.events)
        self.assertTrue(copy.FENCE.exists())

    def test_settling_an_old_move_keeps_a_newer_copy_on_that_radio(self):
        self.write(copy.HANDOVER, {'target': COPY, 'hostname': 'radio-b', 'address': '10.30.0.12',
                                   'phase': 'uncertain', 'final_lsn': 5, 'digest': 'd' * 64, 'client_sha256': 'a' * 64})
        self.write(copy.REPLICAS, {COPY: {'hostname': 'radio-b', 'client_sha256': 'b' * 64, 'state': 'streaming'}})
        with self.peer_answers({'promote': {'accepted': True}, 'status': [{'state': 'moved_on'}]}):
            self.assertTrue(copy.settle_handover()['moved'])
        self.assertIn(COPY, json.loads(copy.REPLICAS.read_text()))

    def test_a_lost_reply_keeps_this_radio_fenced_until_the_copy_answers(self):
        files = {'files_digest': 'd' * 64, 'files_state': 'done'}
        with self.peer_answers({'sync_files': {}, 'status': [STREAMING, files],
                                'promote': peer.PeerError('The other radio did not answer in time')}), \
                self.assertRaises(peer.PeerError):
            copy.promote_copy(COPY)
        self.assertNotIn('resume', self.events)
        self.assertTrue(copy.FENCE.exists())
        self.assertEqual(json.loads(copy.HANDOVER.read_text())['phase'], 'uncertain')
        self.assertEqual(copy.handover_view()['phase'], 'uncertain')
        # Asking again sends the request again: it may never have arrived.
        with self.peer_answers({'promote': {'accepted': True}, 'status': [{'state': 'serving'}]}):
            self.assertTrue(copy.settle_handover()['moved'])
        self.assertIn('promote fenced', self.events)
        self.assertTrue(copy.FENCE.exists())


class PromotionJobTests(StateDirectory):
    def setUp(self):
        super().setUp()
        self.commands = []
        self.recovery = ['t']
        patcher = patch.object(copy, 'step', side_effect=lambda command, **kwargs: self.commands.append(
            ' '.join(command)) or '')
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in {'copy_sql': self.sql, 'postgis': lambda: 'manet-ots-postgis:18-3.6',
                            'finish_promotion': lambda: self.commands.append('finish')}.items():
            patcher = patch.object(copy, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(copy.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write(copy.REPLICA, {'source': HOST, 'state': 'streaming', 'final_lsn': 0x6000028})

    def sql(self, query):
        if 'replay' in query:
            return '0/6000100'
        return self.recovery.pop(0) if len(self.recovery) > 1 else self.recovery[0]

    def test_a_promotion_that_happens_is_recorded_before_finishing(self):
        self.recovery = ['t', 't', 'f']
        copy.promote_here()
        self.assertEqual(json.loads(copy.REPLICA.read_text())['state'], 'promoting')
        self.assertEqual(json.loads(copy.PROMOTED.read_text())['final_lsn'], 0x6000028)
        self.assertEqual(self.commands[-1], 'finish')
        self.assertIn('pg_ctl promote -W', self.commands[0])

    def test_an_unconsumed_promote_request_is_dropped_before_reporting_failure(self):
        self.recovery = ['t']
        with self.assertRaisesRegex(peer.PeerError, 'did not complete'):
            copy.promote_here()
        joined = ' | '.join(self.commands)
        self.assertLess(joined.index('stop db'), joined.index('promote.signal'))
        self.assertLess(joined.index('promote.signal'), joined.index('up --detach'))
        record = json.loads(copy.REPLICA.read_text())
        self.assertEqual(record['state'], 'streaming')
        self.assertFalse(copy.PROMOTED.exists())

    def test_a_promotion_finished_after_its_request_timed_out_still_counts(self):
        # pg_ctl reported a failure, but PostgreSQL promoted after the restart.
        def step(command, **kwargs):
            self.commands.append(' '.join(command))
            if 'pg_ctl' in command:
                raise peer.PeerError('pg_ctl failed: server did not promote in time')
            if 'up' in command:
                self.recovery[:] = ['f']
            return ''
        with patch.object(copy, 'step', step):
            copy.promote_here()
        self.assertTrue(copy.PROMOTED.exists())

    def test_a_retry_while_promoting_never_refuses(self):
        self.write(copy.REPLICA, {'source': HOST, 'state': 'promoting', 'final_lsn': 0x6000028})
        with patch.object(copy, 'launch_promotion', side_effect=peer.PeerError('systemd-run failed: timeout')):
            self.assertEqual(copy.handle_promote({'final_lsn': 0x6000028, 'digest': 'd' * 64}, SOURCE_PEER),
                             {'accepted': True})

    def test_a_former_host_asking_late_learns_the_service_moved_on(self):
        # B promoted from A, then moved the service to C and became C's copy.
        self.write(copy.HISTORY, {HOST: {'final_lsn': 0x6000028}})
        self.write(copy.REPLICA, {'source': 'f' * 32, 'state': 'streaming'})
        with patch.object(replica, 'service_state', return_value={'active': 'inactive', 'enabled': False}):
            status = copy.handle_status({'final_lsn': 0x6000028}, SOURCE_PEER)
        self.assertEqual(status['state'], 'moved_on')
        self.assertTrue(copy.promotion_outcome(status))
        self.assertEqual(copy.handle_promote({'final_lsn': 0x6000028, 'digest': 'd' * 64}, SOURCE_PEER),
                         {'accepted': True})
        # Without that history, a radio following another host still never allows a resume.
        self.write(copy.HISTORY, {})
        status = copy.handle_status({'final_lsn': 0x6000028}, SOURCE_PEER)
        self.assertEqual(status, {'state': 'none'})
        self.assertIsNone(copy.promotion_outcome(status))

    def test_a_recorded_promotion_that_has_not_started_ots_is_not_moved_on(self):
        self.write(copy.HISTORY, {HOST: {'final_lsn': 0x6000028}})
        self.write(copy.REPLICA, {'source': HOST, 'state': 'promoting', 'final_lsn': 0x6000028})
        with patch.object(copy, 'launch_promotion') as launch:
            status = copy.handle_status({'final_lsn': 0x6000028}, SOURCE_PEER)
            self.assertEqual(status, {'state': 'promoting'})
            self.assertIsNone(copy.promotion_outcome(status))
            launch.assert_called_once()
            self.assertEqual(copy.handle_promote({'final_lsn': 0x6000028, 'digest': 'd' * 64}, SOURCE_PEER),
                             {'accepted': True})
            self.assertEqual(launch.call_count, 2)

    def test_ancestors_are_kept_so_copies_of_any_earlier_host_can_follow(self):
        self.recovery = ['f']
        self.write(copy.REPLICA, {'source': HOST, 'state': 'streaming', 'final_lsn': 0x6000028,
                                  'ancestors': ['b' * 32]})
        copy.promote_here()
        with patch.object(replica, 'STATE', self.state):
            self.assertEqual(replica.predecessors(), sorted([HOST, 'b' * 32]))

    def test_history_is_written_before_the_promotion_record_and_repaired_at_boot(self):
        self.recovery = ['f']
        order = []
        original = copy.private_json_write
        with patch.object(copy, 'private_json_write', side_effect=lambda path, value: (
                order.append(Path(path).name), original(path, value))[1]):
            copy.promote_here()
        self.assertLess(order.index('promotions.json'), order.index('promoted.json'))
        # Power was cut after promoted.json but a history entry is missing: boot repairs it.
        copy.HISTORY.unlink()
        self.write(copy.REPLICA, {'source': HOST, 'state': 'promoting', 'final_lsn': 0x6000028})
        copy.promote_here()
        self.assertEqual(json.loads(copy.HISTORY.read_text())[HOST]['final_lsn'], 0x6000028)

    def test_a_promotion_is_added_to_the_permanent_history(self):
        self.recovery = ['f']
        copy.promote_here()
        self.assertEqual(json.loads(copy.HISTORY.read_text())[HOST]['final_lsn'], 0x6000028)

    def test_a_request_never_refuses_after_launching(self):
        self.write(copy.REPLICA, {'source': HOST, 'state': 'streaming', 'files_digest': 'd' * 64,
                                  'files_state': 'done'})
        request = {'final_lsn': 0x6000028, 'digest': 'd' * 64}
        with patch.object(copy, 'launch_promotion', side_effect=peer.PeerError('systemd-run failed: timeout')):
            self.assertEqual(copy.handle_promote(request, SOURCE_PEER), {'accepted': True})
        self.write(copy.REPLICA, {'source': HOST, 'state': 'promoting', 'final_lsn': 0x6000028})
        with patch.object(copy, 'launch_promotion') as launch:
            self.assertEqual(copy.handle_promote(request, SOURCE_PEER), {'accepted': True})
            launch.assert_called_once()


class CopyRecordTests(StateDirectory):
    def test_a_seeded_copy_heals_its_record_when_the_standby_starts(self):
        self.write(copy.REPLICA, {'source': HOST, 'state': 'failed', 'error': 'canceled', 'seeded': 1})
        copy.copy_started()
        record = json.loads(copy.REPLICA.read_text())
        self.assertEqual((record['state'], record['error']), ('streaming', None))
        self.write(copy.REPLICA, {'source': HOST, 'state': 'failed', 'error': 'basebackup', 'seeded': None})
        copy.copy_started()
        self.assertEqual(json.loads(copy.REPLICA.read_text())['state'], 'failed')

    def test_a_copy_promoted_before_a_power_loss_finishes_at_boot(self):
        self.write(copy.REPLICA, {'source': HOST, 'state': 'promoting', 'seeded': 1})
        self.write(copy.PROMOTED, {'source': HOST, 'final_lsn': 5})
        with patch.object(copy, 'step', return_value='') as step, \
                patch.object(copy.subprocess, 'run', return_value=subprocess.CompletedProcess([], 3)):
            copy.copy_started()
            self.assertIn('promote', step.call_args.args[0])
            self.assertEqual(json.loads(copy.REPLICA.read_text())['state'], 'promoting')
            copy.finish_promotion()
        self.assertFalse(copy.REPLICA.exists())
        commands = [' '.join(item.args[0]) for item in step.call_args_list[1:]]
        self.assertEqual(commands, ['systemctl enable manet-ots.service',
                                    f'systemctl disable {copy.COPY_UNIT} {copy.LINK_UNIT}',
                                    'systemctl start manet-ots.service', f'systemctl stop {copy.LINK_UNIT}'])

    def test_an_unfinished_seed_from_the_same_host_may_be_seeded_again(self):
        self.write(copy.REPLICA, {'source': HOST, 'state': 'failed', 'seeded': None})
        described = {'state': 'unreadable'}
        with patch.object(replica, 'database', return_value=described), \
                patch.object(replica, 'volume_mountpoint', return_value='/v'):
            self.assertEqual(replica.lineage(described, SOURCE), 'separate')
            with patch.multiple(replica, service_state=lambda: {'active': 'inactive', 'enabled': False},
                                image_ids=lambda: SOURCE['images'], file_sha256=lambda path: SOURCE['compose'],
                                read_value=lambda path: {'ots-host': SOURCE['host'], 'bundle.sha256':
                                                         SOURCE['bundle']}.get(Path(path).name, '0.589'),
                                certificate_problem=lambda host: '', free_bytes=lambda state: 1 << 40,
                                separate_files=lambda state: 0):
                (self.state / 'compose.env').touch()
                checks = {item['code']: item['status'] for item in replica.evaluate(SOURCE, HOST)['checks']}
                self.assertEqual(checks['data'], 'ok')
                self.assertEqual({item['code']: item['status'] for item in
                                  replica.evaluate(SOURCE, 'b' * 32)['checks']}['data'], 'fail')


class AirtimeTests(StateDirectory):
    def setUp(self):
        super().setUp()
        self.phys = self.state / 'phys'
        self.writes = []
        for phy, name in (('phy0', 'mt7915_phy0'), ('phy1', 'mt7915_phy1'), ('phy2', 'iwlwifi_1')):
            hwmon = self.phys / phy / 'hwmon3'
            hwmon.mkdir(parents=True)
            (hwmon / 'name').write_text(name + '\n')
            (hwmon / 'temp1_max').write_text('90000\n')
            (hwmon / 'temp1_crit').write_text('90000\n')
        for module, name, value in ((copy, 'PHYS', self.phys), (copy, 'AIRTIME_STATE', self.state / 'airtime.json'),
                                    (copy, 'AIRTIME_LOCK', self.state / 'airtime.lock')):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        original = Path.write_text

        def record(path, text, *args, **kwargs):
            if path.name.startswith('temp1_'):
                self.writes.append((path.parent.parent.name, path.name, text))
            return original(path, text, *args, **kwargs)
        patcher = patch.object(Path, 'write_text', record)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run = patch.object(copy.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', ''))
        self.systemd = self.run.start()
        self.addCleanup(self.run.stop)

    def test_lift_raises_the_trigger_first_and_restore_lowers_crit_first(self):
        copy.airtime_lift(600)
        self.assertEqual(self.writes, [('phy0', 'temp1_max', '120000'), ('phy0', 'temp1_crit', '110000'),
                                       ('phy1', 'temp1_max', '120000'), ('phy1', 'temp1_crit', '110000')])
        timer = [item.args[0] for item in self.systemd.call_args_list if 'systemd-run' in item.args[0]]
        self.assertIn('--on-active=600', timer[0])
        # A second lift keeps the original values for restore.
        copy.airtime_lift(600)
        self.writes.clear()
        copy.airtime_restore()
        self.assertEqual(self.writes, [('phy0', 'temp1_crit', '90000'), ('phy0', 'temp1_max', '90000'),
                                       ('phy1', 'temp1_crit', '90000'), ('phy1', 'temp1_max', '90000')])
        self.assertFalse(copy.AIRTIME_STATE.exists())

    def test_the_timer_is_armed_before_any_write_and_failures_keep_the_saved_values(self):
        self.systemd.return_value = subprocess.CompletedProcess([], 1, '', 'Failed to start transient timer')
        with self.assertRaises(peer.PeerError):
            copy.airtime_lift(600)
        self.assertEqual(self.writes, [])
        self.systemd.return_value = subprocess.CompletedProcess([], 0, '', '')
        original = Path.write_text

        def fail_crit(path, text, *args, **kwargs):
            if path.name == 'temp1_crit' and text == '110000':
                raise OSError('EINVAL')
            return original(path, text, *args, **kwargs)
        with patch.object(Path, 'write_text', fail_crit), self.assertRaises(OSError):
            copy.airtime_lift(600)
        self.assertEqual((self.phys / 'phy0' / 'hwmon3' / 'temp1_max').read_text(), '90000')
        self.assertFalse(copy.AIRTIME_STATE.exists())
        copy.airtime_lift(600)

        def fail_restore(path, text, *args, **kwargs):
            if path.parent.parent.name == 'phy1':
                raise OSError('busy')
            return original(path, text, *args, **kwargs)
        with patch.object(Path, 'write_text', fail_restore):
            copy.airtime_restore()
        self.assertEqual(list(json.loads(copy.AIRTIME_STATE.read_text())['saved']),
                         [str(self.phys / 'phy1' / 'hwmon3')])
        timers = [item.args[0] for item in self.systemd.call_args_list if 'systemd-run' in item.args[0]]
        self.assertIn('--on-active=300', timers[-1])
        # Each timer has its own unit name, so a running restore can arm the next.
        names = [command[command.index('--unit') + 1] for command in timers]
        self.assertEqual(len(set(names)), len(names))

    def test_a_restore_cancels_only_its_own_timer(self):
        copy.airtime_lift(600)
        first = json.loads(copy.AIRTIME_STATE.read_text())['timer']
        copy.airtime_lift(600)
        second = json.loads(copy.AIRTIME_STATE.read_text())['timer']
        self.assertNotEqual(first, second)
        stops = [item.args[0] for item in self.systemd.call_args_list if item.args[0][:2] == ['systemctl', 'stop']]
        self.assertEqual(stops, [['systemctl', 'stop', first + '.timer']])
        copy.airtime_restore()
        stops = [item.args[0] for item in self.systemd.call_args_list if item.args[0][:2] == ['systemctl', 'stop']]
        self.assertEqual(stops[-1], ['systemctl', 'stop', second + '.timer'])
        self.assertFalse(any('*' in ' '.join(command) for command in stops))

    def test_a_stale_timer_does_not_restore_a_newer_lift(self):
        copy.airtime_lift(600)
        current = json.loads(copy.AIRTIME_STATE.read_text())['timer']
        copy.airtime_restore('manet-ots-airtime-restore-old')
        self.assertTrue(copy.AIRTIME_STATE.exists())
        self.assertEqual((self.phys / 'phy0' / 'hwmon3' / 'temp1_max').read_text(), '120000')
        copy.airtime_restore(current)
        self.assertFalse(copy.AIRTIME_STATE.exists())

    def test_radios_without_an_mt7916_change_nothing(self):
        shutil.rmtree(self.phys / 'phy0')
        shutil.rmtree(self.phys / 'phy1')
        copy.airtime_lift(600)
        self.assertEqual(self.writes, [])
        self.systemd.assert_not_called()

    def test_seed_time_bounds_the_lift(self):
        self.assertEqual(copy.seed_seconds(0), 300)
        self.assertEqual(copy.seed_seconds(1 << 40), 1800)


class FileInstallTests(StateDirectory):
    def test_a_mismatched_final_sync_leaves_the_current_tree(self):
        (self.state / 'app').mkdir()
        (self.state / 'app' / 'kept').write_text('current')
        self.write(copy.REPLICA, {'source': HOST, 'files_digest': 'd' * 64})

        def fetch(staging):
            (Path(staging) / 'app').mkdir()
            (Path(staging) / 'app' / 'new').write_text('other')
        with patch.object(relay, 'fetch_files', fetch), patch.object(copy, 'files_digest', return_value='e' * 64), \
                self.assertRaises(peer.PeerError):
            copy.fetch_final_files()
        self.assertEqual((self.state / 'app' / 'kept').read_text(), 'current')
        self.assertEqual(json.loads(copy.REPLICA.read_text())['files_state'], 'failed')

    def test_a_tree_left_aside_by_a_power_loss_is_put_back(self):
        (self.state / '.app.old').mkdir()
        (self.state / '.app.old' / 'config.yml').write_text('x')
        copy.recover_trees()
        self.assertEqual((self.state / 'app' / 'config.yml').read_text(), 'x')
        self.assertFalse((self.state / '.app.old').exists())

    def test_files_are_flushed_before_done_and_a_newer_request_wins(self):
        (self.state / 'app').mkdir()
        self.write(copy.REPLICA, {'source': HOST, 'files_digest': 'd' * 64})
        events = []

        def fetch(staging):
            (Path(staging) / 'app').mkdir()
            # A newer request arrives during the first transfer.
            if not events:
                record = json.loads(copy.REPLICA.read_text())
                record['files_digest'] = 'e' * 64
                copy.REPLICA.write_text(json.dumps(record))
            events.append('fetch')
        with patch.object(relay, 'fetch_files', fetch), patch.object(copy, 'files_digest', return_value='e' * 64), \
                patch.object(copy.os, 'sync', side_effect=lambda: events.append('sync')):
            copy.fetch_final_files()
        record = json.loads(copy.REPLICA.read_text())
        self.assertEqual((record['files_digest'], record['files_state']), ('e' * 64, 'done'))
        self.assertEqual(events, ['fetch', 'fetch', 'sync'])

    def test_a_queued_second_file_worker_leaves_completed_files_alone(self):
        self.write(copy.REPLICA, {'source': HOST, 'files_digest': 'd' * 64, 'files_state': 'done'})
        with patch.object(relay, 'fetch_files', side_effect=AssertionError('must not fetch')):
            copy.fetch_final_files()
        self.assertEqual(json.loads(copy.REPLICA.read_text())['files_state'], 'done')

    def test_a_file_job_that_died_is_started_again(self):
        self.write(copy.REPLICA, {'source': HOST, 'state': 'streaming', 'files_digest': 'd' * 64,
                                  'files_state': 'running'})
        with patch.object(copy.subprocess, 'run', return_value=subprocess.CompletedProcess([], 3)), \
                patch.object(copy, 'step', return_value='') as step:
            copy.handle_sync_files({'digest': 'd' * 64}, SOURCE_PEER)
        self.assertIn('fetch-files', step.call_args.args[0])


class ConcurrentRecordTests(StateDirectory):
    def test_concurrent_updates_keep_every_copy(self):
        import threading
        barrier = threading.Barrier(8)

        def add(index):
            barrier.wait()
            copy.update_copies(lambda copies: copies.update({format(index, '032x'): {'client_sha256': 'f' * 64}}))
        threads = [threading.Thread(target=add, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(json.loads(copy.REPLICAS.read_text())), 8)


class RelayTests(StateDirectory):
    def test_an_open_stream_ends_when_its_copy_is_removed(self):
        import asyncio
        self.write(relay.REPLICAS, {COPY: {'client_sha256': 'f' * 64, 'state': 'streaming'}})

        async def scenario():
            guard = asyncio.ensure_future(relay.still_authorized('f' * 64, COPY))
            await asyncio.sleep(0.05)
            self.assertFalse(guard.done())
            self.write(relay.REPLICAS, {COPY: {'client_sha256': 'f' * 64, 'state': 'removed'}})
            await asyncio.wait_for(guard, 1)
        with patch.object(relay, 'RECHECK_SECONDS', 0.01):
            asyncio.run(scenario())

    def test_a_copy_never_follows_a_revoked_or_unproven_host(self):
        import asyncio
        for record, allowed in (({'source_fingerprint': 'a' * 32}, True), ({}, False),
                                ({'source_fingerprint': 'b' * 32}, False)):
            with self.subTest(record=record), patch.object(relay, 'revoked_fingerprints', return_value=['b' * 32]):
                self.assertEqual(relay.source_allowed(record), allowed)
                if not allowed:
                    with self.assertRaisesRegex(PermissionError, 'revoked'):
                        asyncio.run(relay.open_host(record))
        # A host revoked during an open stream ends the stream's guard.
        self.write(relay.REPLICA, {'source_fingerprint': 'a' * 32})
        revoked = []

        async def scenario():
            guard = asyncio.ensure_future(relay.source_still_allowed())
            await asyncio.sleep(0.05)
            self.assertFalse(guard.done())
            revoked.append('a' * 32)
            await asyncio.wait_for(guard, 1)
        with patch.object(relay, 'RECHECK_SECONDS', 0.01), \
                patch.object(relay, 'revoked_fingerprints', side_effect=lambda: list(revoked)):
            asyncio.run(scenario())

    def test_only_recorded_pins_of_active_copies_are_admitted(self):
        self.write(relay.REPLICAS, {COPY: {'client_sha256': 'f' * 64, 'state': 'streaming'},
                                    HOST: {'client_sha256': 'e' * 64, 'state': 'removed'}})
        self.assertEqual(relay.authorized_copy('f' * 64), COPY)
        self.assertIsNone(relay.authorized_copy('e' * 64))
        self.assertIsNone(relay.authorized_copy(''))

    def receive(self, staging, stream):
        """Feed a raw byte stream to the copy's file receiver."""
        async def open_host(copy_record):
            reader = __import__('asyncio').StreamReader()
            reader.feed_data(stream)
            reader.feed_eof()
            return reader, Mock()
        self.write(relay.REPLICA, {'source_fingerprint': 'a' * 32})
        with patch.object(relay, 'open_host', open_host):
            relay.fetch_files(staging)

    @staticmethod
    def archive(names):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode='w') as tar:
            for name in names:
                info = tarfile.TarInfo(name)
                info.size = 1
                tar.addfile(info, io.BytesIO(b'x'))
        return data.getvalue()

    @staticmethod
    def frame(data, digest=None, cut=None):
        import hashlib
        chunks = [data[i:i + relay.CHUNK] for i in range(0, len(data), relay.CHUNK)]
        stream = b''.join(len(chunk).to_bytes(4, 'big') + chunk for chunk in chunks)
        stream = stream[:cut] if cut is not None else stream + bytes(4) + (digest or hashlib.sha256(data).digest())
        return stream

    def test_received_archives_may_only_hold_app(self):
        for index, (names, allowed) in enumerate(((['./app/config.yml'], True), (['./app/a', './policy/b'], False),
                                                  (['./compose.env'], False), (['./identity/key'], False))):
            with self.subTest(names=names):
                staging = self.state / f'staging-{index}'
                staging.mkdir()
                if allowed:
                    self.receive(staging, self.frame(self.archive(names)))
                    self.assertTrue((staging / 'app').is_dir())
                else:
                    with self.assertRaisesRegex(ValueError, 'unexpected files'):
                        self.receive(staging, self.frame(self.archive(names)))

    def test_a_cut_or_damaged_file_stream_is_rejected(self):
        data = self.archive(['./app/config.yml', './app/uploads/a'])
        for label, stream, message in (
                ('cut at a frame boundary', self.frame(data, cut=4 + relay.CHUNK if len(data) > relay.CHUNK
                                                         else 4 + len(data)), 'incomplete'),
                ('cut inside a frame', self.frame(data, cut=100), 'incomplete'),
                ('wrong digest', self.frame(data, digest=bytes(32)), 'damaged')):
            with self.subTest(label):
                staging = self.state / label.replace(' ', '-')
                staging.mkdir()
                with self.assertRaisesRegex(ValueError, message):
                    self.receive(staging, stream)
                self.assertFalse((staging / 'app').exists())


@unittest.skipUnless(shutil.which('openssl'), 'OpenSSL is required')
class ClientCertificateTests(StateDirectory):
    def test_the_client_certificate_verifies_for_client_auth_under_the_mesh_root(self):
        pki = mesh_pki()
        profile = self.state / 'profile'
        profile.mkdir(mode=0o700)
        pki.create(profile, PASSPHRASE)
        radio = self.state / 'pki'
        radio.mkdir(mode=0o700)
        for name, data in pki.issue(profile, PASSPHRASE, 'tak.mesh.local', BUNDLE).items():
            (radio / name).write_bytes(data)
        original = peer.load_radio
        with patch.object(replica, 'PKI', radio), \
                patch.object(peer, 'load_radio', lambda path: original(path, hostname='b', mac='02:00:00:00:00:02')):
            digest = copy.issue_client_certificate()
        chain = (copy.CLIENT / 'client.pem').read_text()
        leaf = chain[:chain.index('-----END CERTIFICATE-----') + 26]
        (self.state / 'leaf.pem').write_text(leaf)
        result = subprocess.run(['openssl', 'verify', '-purpose', 'sslclient', '-CAfile', str(radio / 'root.pem'),
                                 '-untrusted', str(radio / 'issuer.pem'), str(self.state / 'leaf.pem')],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        server = subprocess.run(['openssl', 'verify', '-purpose', 'sslserver', '-CAfile', str(radio / 'root.pem'),
                                 '-untrusted', str(radio / 'issuer.pem'), str(self.state / 'leaf.pem')],
                                capture_output=True, text=True)
        self.assertNotEqual(server.returncode, 0)
        self.assertEqual(oct((copy.CLIENT / 'client.key').stat().st_mode & 0o777), '0o600')
        self.assertRegex(digest, '^[0-9a-f]{64}$')
        # The service identity verifies the same way and is created only once.
        identity = self.state / 'app' / 'service-identity'
        with patch.object(replica, 'PKI', radio), patch.object(copy, 'SERVICE_IDENTITY', identity), \
                patch.object(peer, 'load_radio', lambda path: original(path, hostname='b', mac='02:00:00:00:00:02')):
            self.assertTrue(copy.ensure_service_identity())
            first = (identity / 'service.key').read_bytes()
            self.assertFalse(copy.ensure_service_identity())
        self.assertEqual((identity / 'service.key').read_bytes(), first)
        self.assertEqual(oct((identity / 'service.key').stat().st_mode & 0o777), '0o600')
        service = (identity / 'service.pem').read_text()
        (self.state / 'service-leaf.pem').write_text(service[:service.index('-----END CERTIFICATE-----') + 26])
        result = subprocess.run(['openssl', 'verify', '-purpose', 'sslclient', '-CAfile', str(radio / 'root.pem'),
                                 '-untrusted', str(radio / 'issuer.pem'), str(self.state / 'service-leaf.pem')],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        public = subprocess.run(['openssl', 'x509', '-in', str(self.state / 'service-leaf.pem'), '-noout', '-pubkey'],
                                capture_output=True, text=True).stdout
        self.assertEqual(public, (identity / 'service.pub').read_text())


class AdminPassword(StateDirectory):
    def test_writes_the_mesh_admin_password_owner_only(self):
        conf = self.state / 'mesh.conf'
        conf.write_text('ipv4_network=10.30.0.0/24\nadmin_password="new secret"\n')
        target = self.state / 'admin-password'
        target.write_text('old\n')
        copy.write_admin_password(target, conf)
        self.assertEqual(target.read_text(), 'new secret\n')
        self.assertEqual(oct(target.stat().st_mode & 0o777), '0o600')
        self.assertEqual([path.name for path in self.state.iterdir() if path.name.startswith('.admin')], [])

    def test_refuses_to_start_without_an_admin_password(self):
        conf = self.state / 'mesh.conf'
        conf.write_text('ipv4_network=10.30.0.0/24\n')
        target = self.state / 'admin-password'
        with self.assertRaises(ValueError):
            copy.write_admin_password(target, conf)
        self.assertFalse(target.exists())


if __name__ == '__main__':
    unittest.main()
