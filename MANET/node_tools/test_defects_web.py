"""Regression coverage for measurement and voice review defects."""

import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import decoder
import manet_manage as manage
import test_voice_beacon as beacon


class OtsHostControlTests(unittest.TestCase):
    def read_progress(self, state, timestamps='', docker=''):
        handler = manage.ManageRoutes()
        handler.path = '/api/ots'
        handler.send_json = Mock()
        systemd = SimpleNamespace(stdout=f'ActiveState={state}\nUnitFileState=enabled\n' + timestamps)
        docker_result = docker if isinstance(docker, Exception) else SimpleNamespace(stdout=docker)
        with patch.object(manage, 'OTS_READY') as prepared, \
                patch.object(manage, 'ots_registry', return_value=('local', {})), \
                patch.object(manage.manet_ots_copy.relay, 'read_record', return_value=None), \
                patch.object(manage.manet_ots_copy, 'handover_view', return_value=None), \
                patch.object(manage.manet_ots_package, 'progress', return_value={'running': False}), \
                patch.object(manage.time, 'monotonic', return_value=200.5), \
                patch.object(manage.subprocess, 'run', side_effect=[systemd, docker_result]) as run:
            prepared.is_file.return_value = True
            handler.manage_do_GET()
        handler.send_json.assert_called_once()
        self.assertEqual(len(handler.send_json.call_args.args), 1)
        return handler.send_json.call_args.args[0], run.call_args_list

    def test_start_progress_reports_monotonic_elapsed_and_compose_readiness(self):
        status, calls = self.read_progress(
            'activating', 'InactiveExitTimestampMonotonic=95000000\nActiveExitTimestampMonotonic=10\n',
            'rabbitmq\trunning\tUp 4 seconds (healthy)\n'
            'db\trunning\tUp 9 seconds (healthy)\n'
            'ots\trunning\tUp 2 seconds (health: starting)\n'
            'stream\trunning\tUp 1 second (unhealthy)\n'
            'relay\texited\tExited (0) 1 second ago\n'
            'parser\trunning\tUp 1 second\n'
            'net\trunning\tUp 9 seconds\nextra\trunning\tUp 1 second\n')
        self.assertEqual(status['state'], 'activating')
        self.assertEqual(status['elapsed_seconds'], 105.5)
        self.assertEqual(status['parts'], {
            'ready': ['database', 'message queue', 'message parser'],
            'waiting': ['ATAK connections', 'OpenTAKServer', 'ATAK streaming', 'web page'],
        })
        self.assertEqual(len(calls), 2)
        self.assertIn('--property=ActiveState,UnitFileState,InactiveExitTimestampMonotonic,'
                      'ActiveExitTimestampMonotonic', calls[0].args[0])
        self.assertEqual(calls[1].args[0][:5], ['/usr/bin/docker', 'ps', '-a', '--filter',
                                              'label=com.docker.compose.project=manet-ots'])
        self.assertEqual(calls[1].kwargs['timeout'], 3)

    def test_stop_progress_and_steady_states_do_not_query_docker(self):
        for state, elapsed in (('deactivating', 12.0), ('active', None), ('inactive', None)):
            with self.subTest(state=state):
                status, calls = self.read_progress(
                    state, 'InactiveExitTimestampMonotonic=50000000\nActiveExitTimestampMonotonic=188500000\n')
                self.assertEqual(status['state'], state)
                self.assertEqual(status.get('elapsed_seconds'), elapsed)
                self.assertNotIn('parts', status)
                self.assertEqual(len(calls), 1)

    def test_failure_reports_only_parts_still_known_to_docker(self):
        status, calls = self.read_progress(
            'failed', docker='db\trunning\tUp 8 seconds (healthy)\nots\texited\tExited (1) 1 second ago\n')
        self.assertEqual(status['parts'], {'ready': ['database'], 'waiting': ['OpenTAKServer']})
        self.assertNotIn('elapsed_seconds', status)
        self.assertEqual(len(calls), 2)
        status, _ = self.read_progress('failed', docker='net\texited\tExited (0) 1 second ago\n')
        self.assertNotIn('parts', status)

    def test_docker_errors_leave_elapsed_time_available(self):
        for error in (subprocess.TimeoutExpired('docker', 3), subprocess.CalledProcessError(1, 'docker'),
                      FileNotFoundError('docker')):
            with self.subTest(error=error):
                status, calls = self.read_progress('activating', 'InactiveExitTimestampMonotonic=95000000\n', error)
                self.assertEqual(status['elapsed_seconds'], 105.5)
                self.assertNotIn('parts', status)
                self.assertEqual(len(calls), 2)

    def test_status_reports_only_another_active_announced_host(self):
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        registry = {
            '020000000001': {'HOSTNAME': 'local', 'IS_TAK_SERVER': 'true',
                             'OBSERVED_AT_UPTIME': str(now)},
            '020000000002': {'HOSTNAME': 'stale', 'IS_TAK_SERVER': 'true',
                             'OBSERVED_AT_UPTIME': str(now - 301)},
            '020000000003': {'HOSTNAME': 'peer', 'IS_TAK_SERVER': 'true',
                             'OBSERVED_AT_UPTIME': str(now)},
        }
        with patch.object(manage, 'OTS_READY') as prepared, \
                patch.object(manage, 'get_my_hostname', return_value='local'), \
                patch.object(manage, 'Path') as mac_path, \
                patch.object(manage, 'parse_registry', return_value=registry), \
                patch.object(manage.subprocess, 'run') as systemctl:
            systemctl.return_value.stdout = 'ActiveState=inactive\nUnitFileState=disabled\n'
            mac_path.return_value.read_text.return_value = '02:00:00:00:00:01\n'
            prepared.is_file.return_value = False
            self.assertEqual(manage.ots_status()['active_hosts'], ['peer'])
            systemctl.assert_not_called()
            prepared.is_file.return_value = True
            self.assertEqual(manage.ots_status()['peer_host'], 'peer')
            systemctl.return_value.stdout = 'ActiveState=active\nUnitFileState=enabled\n'
            status = manage.ots_status()
            self.assertEqual(status['active_hosts'], ['local', 'peer'])
            self.assertFalse(status['can_plan_migration'])
            registry['020000000003']['IS_TAK_SERVER'] = 'false'
            status = manage.ots_status()
            self.assertIsNone(status['peer_host'])
            self.assertTrue(status['can_plan_migration'])

    def test_migration_targets_use_selected_originators_and_keep_unknown_peers(self):
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        registry = {
            '01': {'HOSTNAME': 'slow', 'MAC_ADDRESS': '02:00:00:00:00:01', 'OBSERVED_AT_UPTIME': str(now)},
            '02': {'HOSTNAME': 'fast', 'MAC_ADDRESSES': '02:00:00:00:00:02', 'OBSERVED_AT_UPTIME': str(now)},
            '03': {'HOSTNAME': 'stale', 'MAC_ADDRESS': '02:00:00:00:00:03', 'OBSERVED_AT_UPTIME': str(now - 301)},
            '04': {'HOSTNAME': 'unknown', 'MAC_ADDRESS': '02:00:00:00:00:04', 'OBSERVED_AT_UPTIME': str(now)},
        }
        rows = '\n'.join((
            '* 02:00:00:00:00:01 100ms (29.9) 02:00:00:00:00:04 [wlan0]',
            '  02:00:00:00:00:01 200ms (120.0) 02:00:00:00:00:02 [wlan1]',
            '* 02:00:00:00:00:02 0.3s (96.3) 02:00:00:00:00:02 [wlan1]',
            '* 02:00:00:00:00:03 0.6s (75.0) 02:00:00:00:00:03 [wlan1]',
        ))
        with patch.object(manage, 'ots_registry', return_value=('local', registry)), \
                patch.object(manage.subprocess, 'run', return_value=SimpleNamespace(stdout=rows)):
            targets = manage.ots_migration_targets()
        self.assertEqual([(row['id'], row['mbps']) for row in targets],
                         [('02', 96.3), ('01', 29.9), ('03', None), ('04', None)])
        self.assertEqual(targets[2]['state'], 'STALE')

    def test_destination_checks_bind_the_registry_mac_and_run_in_the_background(self):
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        registry = {
            '0200000000AB': {'HOSTNAME': 'peer', 'IPV4_ADDRESS': '10.30.0.12', 'OBSERVED_AT_UPTIME': str(now)},
            '020000000003': {'HOSTNAME': 'noip', 'OBSERVED_AT_UPTIME': str(now)},
        }
        threads = []
        with patch.object(manage, '_ots_checks', {}), \
                patch.object(manage, 'ots_status', return_value={'can_plan_migration': False}) as host, \
                patch.object(manage, 'ots_registry', return_value=('local', registry)), \
                patch.object(manage.threading, 'Thread', side_effect=lambda **kw: threads.append(kw) or Mock()), \
                patch.object(manage.manet_ots_replica, 'check_destination') as check:
            self.assertEqual(manage.start_ots_check('0200000000AB')[0], 409)
            host.return_value['can_plan_migration'] = True
            self.assertEqual(manage.start_ots_check('missing')[0], 404)
            self.assertEqual(manage.start_ots_check('020000000003')[0], 409)
            self.assertEqual(manage.start_ots_check('0200000000AB'), (202, None))
            self.assertEqual(threads[0]['args'],
                             ('0200000000AB', '10.30.0.12', {'bridge_mac': '02:00:00:00:00:ab'}))
            self.assertEqual(manage.ots_replica_checks()['0200000000AB']['state'], 'checking')
            # A repeated request joins the running check. A third radio waits.
            self.assertEqual(manage.start_ots_check('0200000000AB'), (202, None))
            self.assertEqual(len(threads), 1)
            manage._ots_checks['other'] = {'state': 'checking', 'hostname': 'other'}
            registry['0200000000CD'] = {'HOSTNAME': 'third', 'IPV4_ADDRESS': '10.30.0.13'}
            self.assertEqual(manage.start_ots_check('0200000000CD')[0], 429)
            check.return_value = {'radio_id': 'a' * 32, 'hostname': 'peer', 'ready': True, 'checks': []}
            manage._run_ots_check(*threads[0]['args'])
            check.side_effect = manage.manet_ots_replica.peer.PeerError('Could not reach the other radio')
            manage._run_ots_check('other', '10.30.0.2', {})
            checks = manage.ots_replica_checks()
            self.assertEqual((checks['0200000000AB']['state'], checks['0200000000AB']['ready']), ('done', True))
            self.assertEqual(checks['other'], {'state': 'failed', 'hostname': 'other',
                                               'error': 'Could not reach the other radio'})
            manage._ots_checks['other']['finished'] -= manage.OTS_CHECK_SECONDS + 1
            self.assertNotIn('other', manage.ots_replica_checks())

    def test_copy_actions_route_to_the_recorded_copy_and_allow_one_move(self):
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        registry = {'0200000000AB': {'HOSTNAME': 'peer', 'IPV4_ADDRESS': '10.30.0.12', 'OBSERVED_AT_UPTIME': str(now)}}
        copies = {'c' * 32: {'bridge_mac': '02:00:00:00:00:ab', 'hostname': 'peer'}}
        threads = []
        with patch.object(manage, '_ots_actions', {}), \
                patch.object(manage, 'ots_status', return_value={'can_plan_migration': True}), \
                patch.object(manage, 'ots_registry', return_value=('local', registry)), \
                patch.object(manage.manet_ots_copy.relay, 'read_record', return_value=copies), \
                patch.object(manage.manet_ots_copy, 'handover_view', return_value=None), \
                patch.object(manage.threading, 'Thread', side_effect=lambda **kw: threads.append(kw) or Mock()):
            self.assertEqual(manage.start_ots_action('copy', '0200000000AB'), (202, None))
            self.assertEqual(threads[-1]['args'][2:], (manage.manet_ots_copy.start_copy,
                                                     ('10.30.0.12', {'bridge_mac': '02:00:00:00:00:ab'})))
            self.assertEqual(manage.start_ots_action('remove', '0200000000ab')[0], 202)
            self.assertEqual(threads[-1]['args'][2:], (manage.manet_ots_copy.remove_copy, ('c' * 32,)))
            self.assertEqual(manage.start_ots_action('promote', '0200000000AB')[0], 409)
            manage._ots_actions.clear()
            self.assertEqual(manage.start_ots_action('promote', '0200000000AB'), (202, None))
            self.assertEqual(threads[-1]['args'][2:], (manage.manet_ots_copy.promote_copy, ('c' * 32,)))
            self.assertEqual(manage.start_ots_action('copy', '0200000000AB')[0], 409)
            self.assertEqual(manage.start_ots_action('remove', '0200000000AB')[0], 409)
            manage._ots_actions.clear()
            self.assertEqual(manage.start_ots_action('remove', '0200000000CD')[0], 404)
            for kind in ('confirm', 'resume'):
                self.assertEqual(manage.start_ots_action(kind, 'handover')[0], 409)
            manage.manet_ots_copy.handover_view.return_value = {'phase': 'interrupted'}
            self.assertEqual(manage.start_ots_action('resume', 'handover'), (202, None))
            self.assertEqual(threads[-1]['args'][2], manage.manet_ots_copy.resume_here)

    def test_copies_and_former_hosts_report_their_role_and_cannot_start(self):
        handler = manage.ManageRoutes()
        handler.path = '/api/ots'
        handler.allow_local_json_write = Mock(return_value=True)
        handler.send_json = Mock()
        handler.read_body = Mock(return_value=b'{"enabled":true}')
        for role, message in (({'copy': {'source': 'radio-a', 'state': 'streaming'}}, 'holds a copy'),
                              ({'moved_to': 'radio-b'}, 'moved to radio-b')):
            with self.subTest(role=role), patch.object(manage.subprocess, 'run') as systemctl, \
                    patch.object(manage, 'OTS_READY') as prepared, \
                    patch.object(manage, 'ots_status', return_value=role):
                prepared.is_file.return_value = True
                handler.manage_do_POST()
                self.assertEqual(handler.send_json.call_args.args[1], 409)
                self.assertIn(message, handler.send_json.call_args.args[0]['error'])
                systemctl.assert_not_called()

    def test_install_and_always_update_need_a_local_admin_and_report_refusals(self):
        handler = manage.ManageRoutes()
        handler.allow_local_json_write = Mock(return_value=False)
        handler.send_json = Mock()
        tool = manage.manet_ots_package
        with patch.object(tool, 'check_allowed') as check, patch.object(tool, 'start_installer') as start, \
                patch.object(tool, 'set_always') as always:
            def post(path, body):
                handler.path, handler.read_body = path, Mock(return_value=body)
                handler.manage_do_POST()
            post('/api/ots/install', b'{}')
            post('/api/ots/always-update', b'{"enabled":true}')
            start.assert_not_called()
            always.assert_not_called()
            handler.allow_local_json_write.return_value = True
            post('/api/ots/install', b'{}')
            start.assert_called_once_with()
            self.assertEqual(handler.send_json.call_args.args[1], 202)
            check.side_effect = tool.PackageError('Flash it again to add them.')
            post('/api/ots/install', b'{}')
            start.assert_called_once_with()
            self.assertEqual(handler.send_json.call_args.args, ({'error': 'Flash it again to add them.'}, 409))
            for body in (b'{"enabled":"true"}', b'[]', b'{'):
                post('/api/ots/always-update', body)
                self.assertEqual(handler.send_json.call_args.args[1], 400)
            always.assert_not_called()
            post('/api/ots/always-update', b'{"enabled":true}')
            always.assert_called_once_with(True)

    def test_a_host_announced_by_any_radio_shows_that_the_mesh_runs_ots(self):
        for announced in ('true', 'false'):
            with self.subTest(announced=announced), \
                    patch.object(manage, 'parse_registry', return_value={'02': {'IS_TAK_SERVER': announced}}), \
                    patch.object(manage.tak_package, 'available', side_effect=lambda hosted: hosted):
                self.assertEqual(manage.mesh_has_ots(), announced == 'true')

    def test_host_control_accepts_only_local_authorized_boolean_changes(self):
        handler = manage.ManageRoutes()
        handler.path = '/api/ots'
        handler.allow_local_json_write = Mock(return_value=False)
        handler.send_json = Mock()
        handler.read_body = Mock(return_value=b'{"enabled":true}')
        with patch.object(manage.subprocess, 'run') as systemctl, \
                patch.object(manage, 'OTS_READY') as prepared:
            handler.manage_do_POST()
            systemctl.assert_not_called()
            handler.allow_local_json_write.return_value = True
            prepared.is_file.return_value = False
            handler.manage_do_POST()
            self.assertEqual(handler.send_json.call_args.args[1], 409)
            systemctl.assert_not_called()
            prepared.is_file.return_value = True
            handler.read_body.return_value = b'{"enabled":"true"}'
            handler.manage_do_POST()
            self.assertEqual(handler.send_json.call_args.args[1], 400)
            systemctl.assert_not_called()
            for choice, action in ((b'true', 'enable'), (b'false', 'disable')):
                handler.read_body.return_value = b'{"enabled":' + choice + b'}'
                handler.manage_do_POST()
                self.assertEqual(handler.send_json.call_args.args[1], 202)
                self.assertEqual(systemctl.call_args.args[0],
                                 ['systemctl', '--no-block', action, '--now', manage.OTS_UNIT])


class OriginatorTests(unittest.TestCase):
    def hop_count(self, rows):
        registry = {'peer': {
            'IPV4_ADDRESS': '10.0.0.2',
            'MAC_ADDRESSES': '0c:bf:74:00:2b:f1',
        }}
        with patch.object(manage, 'parse_registry', return_value=registry), \
                patch.object(manage.subprocess, 'run', return_value=
                             SimpleNamespace(stdout=rows, returncode=0)):
            return manage.get_session_hop_count('10.0.0.2')

    def test_padded_batctl_rows_with_and_without_selected_marker(self):
        # Format from mesh-throughput-mean.sh, including separate * and (.
        for marker in ('    * ', '      '):
            for nexthop, hops in (('0c:bf:74:00:2b:f1', 1),
                                  ('00:0a:52:09:60:fe', 2)):
                with self.subTest(marker=marker, nexthop=nexthop):
                    row = (marker + '0c:bf:74:00:2b:f1    0.372s '
                           '(       43.2)  ' + nexthop + ' [     wlan2]')
                    self.assertEqual(self.hop_count(row), (hops, 'batctl'))

    def test_selected_route_wins_over_an_earlier_alternative(self):
        rows = (
            '      Originator        last-seen ( throughput)  Nexthop'
            '           [outgoingIF]\n'
            '      0c:bf:74:00:2b:f1    0.372s (        4.2)  '
            '00:0a:52:09:60:fe [     wlan0]\n'
            '    * 0c:bf:74:00:2b:f1    0.372s (       43.2)  '
            '0c:bf:74:00:2b:f1 [     wlan2]\n')
        self.assertEqual(self.hop_count(rows), (1, 'batctl'))

    def test_headers_and_unknown_originators_stay_unknown(self):
        self.assertEqual(self.hop_count('Originator last-seen Nexthop'),
                         (None, 'unknown'))
        self.assertEqual(self.hop_count(
            ' * 00:0a:52:09:60:fe 0.372s ( 43.2) '
            '0c:bf:74:00:2b:f1 [ wlan2]'), (None, 'unknown'))


class MeasurementBudgetTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.status = {'running': False}
        for name, value in (
                ('SESSIONS_DIR', str(self.root)),
                ('get_my_ip', Mock(return_value='10.0.0.1')),
                ('get_my_hostname', Mock(return_value='actual-local')),
                ('_measure_status', self.status),
                ('_measure_mono', {'started': None, 'current': None})):
            patcher = patch.object(manage, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.pair = {'src_ip': '10.0.0.1', 'dst_ip': '10.0.0.2',
                     'src_name': 'one', 'dst_name': 'two'}

    def start_batch(self, pairs, tests, duration):
        handler = manage.ManageRoutes()
        handler.path = '/api/measure/start'
        handler.read_body = Mock(return_value=json.dumps({
            'label': 'budget', 'pairs': [self.pair] * pairs,
            'tests': tests, 'duration': duration,
        }).encode())
        handler.send_json = Mock()
        with patch.object(manage.threading, 'Thread') as worker:
            handler.manage_do_POST()
        return handler.send_json.call_args, worker

    def test_admission_includes_pause_route_storage_and_setup(self):
        for pairs, tests in ((64, ['tcp_1stream']),
                             (32, ['tcp_1stream', 'reverse']),
                             (53, ['tcp_1stream'])):
            with self.subTest(pairs=pairs, tests=tests):
                self.status['running'] = False
                response, worker = self.start_batch(pairs, tests, 30)
                self.assertEqual(response.args[1:], (400,))
                self.assertFalse(response.args[0]['ok'])
                self.assertIn('one hour', response.args[0]['error'])
                worker.assert_not_called()

    def test_batches_that_fit_still_start(self):
        for pairs, tests in ((52, ['tcp_1stream']), (64, ['icmp_ping'])):
            with self.subTest(pairs=pairs, tests=tests):
                self.status['running'] = False
                response, worker = self.start_batch(pairs, tests, 30)
                self.assertTrue(response.args[0]['ok'])
                worker.return_value.start.assert_called_once()

    def test_remote_source_is_rejected_before_worker_starts(self):
        self.pair['src_ip'] = '10.0.0.3'
        response, worker = self.start_batch(1, ['icmp_ping'], 5)
        self.assertEqual(response.args[1:], (400,))
        self.assertIn('this node', response.args[0]['error'])
        worker.assert_not_called()

    def test_worker_records_real_executor_and_requires_a_ping_reply(self):
        topo = {'active_interfaces': [], 'halow_channel': '', 'halow_bw': '', 'ch_2g': ''}
        for received in (0, 1):
            with patch.object(manage, 'snapshot_topology', return_value=topo), \
                    patch.object(manage, 'get_session_hop_count', return_value=(1, 'batctl')), \
                    patch.object(manage.time, 'sleep'), \
                    patch.object(manage.subprocess, 'run', return_value=SimpleNamespace(
                        stdout=f'100 packets transmitted, {received} received, {100-received}% packet loss',
                        returncode=0 if received else 1)):
                label = f'replies-{received}'
                manage.run_measurement_session(label, [self.pair], ['icmp_ping'], 5, '4M')
                result = manage.get_session_results(label)[0]
                self.assertEqual(result['ok'], received > 0)
                self.assertEqual(result['source_node'], 'actual-local')
                self.assertEqual(result['executing_node'], 'actual-local')
                self.assertEqual(result['executing_ip'], '10.0.0.1')
                self.assertEqual(result['destination_ip'], '10.0.0.2')

    def run_worker(self, slow_stage):
        clock = [0.0]
        topology = {'active_interfaces': [], 'halow_channel': '',
                    'halow_bw': '', 'ch_2g': ''}

        def snapshot():
            if slow_stage == 'topology':
                clock[0] = 3601.0
            return topology

        def route(_):
            if slow_stage == 'route':
                clock[0] = 3580.0
            return 1, 'batctl'

        real_save = manage.save_result

        def save(*args):
            real_save(*args)
            if slow_stage == 'storage':
                clock[0] = 3601.0

        with patch.object(manage.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(manage.time, 'sleep') as pause, \
                patch.object(manage, 'snapshot_topology', side_effect=snapshot), \
                patch.object(manage, 'get_session_hop_count', side_effect=route), \
                patch.object(manage, 'save_result', side_effect=save), \
                patch.object(manage, 'run_local_ping',
                             return_value={'loss_pct': 0}) as ping:
            manage.run_measurement_session(
                'deadline', [self.pair] * 2, ['icmp_ping'], 30, '4M')
        return ping, pause

    def test_worker_stops_if_setup_or_route_uses_the_remaining_budget(self):
        for stage in ('topology', 'route'):
            with self.subTest(stage=stage):
                ping, pause = self.run_worker(stage)
                ping.assert_not_called()
                pause.assert_not_called()
                self.assertFalse(self.status['running'])
                self.assertIn('one-hour', self.status['error'])
                self.assertEqual(self.status['done'], 0)

    def test_worker_keeps_saved_results_and_stops_after_storage_overrun(self):
        ping, pause = self.run_worker('storage')
        ping.assert_called_once()
        pause.assert_not_called()
        self.assertFalse(self.status['running'])
        self.assertIn('one-hour', self.status['error'])
        self.assertEqual(self.status['done'], 1)
        self.assertEqual(len(manage.get_session_results('deadline')), 1)
        self.assertIsNone(self.status['current'])


class VoiceRegistryTests(unittest.TestCase):
    def test_registry_hostnames_unescape_writer_quote_breaks(self):
        names = ["Test's radio", "'quoted'", "two''quotes", r"literal\path"]
        with tempfile.TemporaryDirectory() as directory:
            registry = Path(directory) / 'registry'
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                for i, name in enumerate(names, 1):
                    decoder.emit(f'NODE_{i:012x}_IPV4_ADDRESS', f'10.0.0.{i}')
                    decoder.emit(f'NODE_{i:012x}_HOSTNAME', name)
                    decoder.emit(f'NODE_{i:012x}_NODE_STATE', 'ACTIVE')
            registry.write_text(output.getvalue())
            with patch.object(beacon.voice, 'REGISTRY_FILE', str(registry)):
                self.assertEqual(beacon.voice.read_registry({'10.0.0.4'}),
                                 [(f'10.0.0.{i}', name)
                                  for i, name in enumerate(names[:3], 1)])


class VoiceDefectTests(unittest.TestCase):
    def setUp(self):
        # Reuse the existing fake pipelines while exercising the real daemon.
        self.fixture = beacon.VoiceBeaconTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.daemon = self.fixture.daemon
        self.daemon.cfg.codec = 'lyra'
        self.daemon.packing = 1

    def test_sparse_windows_restart_the_clean_hold(self):
        daemon = self.daemon
        for sparse in (0, beacon.voice.PACKING_MIN_SAMPLE - 1):
            with self.subTest(packets=sparse):
                daemon.packing = 1
                daemon._pk_clean_since = 0.0
                daemon._pk_last_pushed = daemon._pk_last_lost = 0
                clock = [0.0]
                pushed = [0]
                with patch.object(beacon.voice.time, 'monotonic',
                                  side_effect=lambda: clock[0]), \
                        patch.object(daemon, '_rx_loss_stats',
                                     side_effect=lambda: (pushed[0], 0)), \
                        patch.object(daemon, '_link_mbps', return_value=10), \
                        patch.object(daemon, '_set_packing') as packing:
                    for tick in range(2, 60, 2):
                        clock[0] = tick
                        pushed[0] += sparse
                        self.assertTrue(daemon._tick_packing())
                    for tick in range(60, 88, 2):
                        clock[0] = tick
                        pushed[0] += 25
                        self.assertTrue(daemon._tick_packing())
                        packing.assert_not_called()
                    clock[0] = 90
                    pushed[0] += 25
                    self.assertTrue(daemon._tick_packing())
                    self.assertEqual(packing.call_args.args[0], 2)

    def test_transmit_only_windows_do_not_count_as_clean_receive_time(self):
        daemon = self.daemon
        daemon._pk_clean_since = 0.0
        daemon.transmitting = True
        with patch.object(beacon.voice.time, 'monotonic', return_value=58), \
                patch.object(daemon, '_rx_loss_stats', return_value=(25, 0)), \
                patch.object(daemon, '_link_mbps', return_value=10), \
                patch.object(daemon, '_set_packing') as packing:
            daemon._tick_packing()
            daemon.transmitting = False
            beacon.voice.time.monotonic.return_value = 60
            daemon._tick_packing()
        packing.assert_not_called()

    def build_codec(self, configured, plugins=True, model=True):
        self.daemon.cfg.codec = configured
        self.daemon.cfg.bitrate = 24000
        self.daemon.cfg.frame_ms = 60
        self.fixture.gst.ElementFactory = SimpleNamespace(
            find=Mock(return_value=object() if plugins else None))
        with patch.object(beacon.voice.os.path, 'isdir', return_value=model):
            self.daemon.build()

    def test_fallback_state_uses_opus_bitrate_and_packet_duration(self):
        for plugins, model in ((False, True), (True, False)):
            with self.subTest(plugins=plugins, model=model):
                self.build_codec('lyra', plugins=plugins, model=model)
                self.daemon.write_state()
                state = self.fixture.state()
                self.assertEqual(state['codec'], 'opus')
                self.assertEqual(state['codec_configured'], 'lyra')
                self.assertTrue(state['codec_fallback'])
                self.assertIn('bitrate=24000 frame-size=60',
                              self.daemon.tx.desc)
                self.assertEqual(state['bitrate'], 24000)
                self.assertEqual(state['frame_ms'], 60)
                self.assertIsNone(state['frames_per_packet'])

    def test_native_codec_state_matches_pipeline(self):
        for codec, bitrate, frame_ms, fpp in (
                ('lyra', 6000, 20, 1), ('opus', 24000, 60, None)):
            with self.subTest(codec=codec):
                self.build_codec(codec)
                self.daemon.write_state()
                state = self.fixture.state()
                self.assertFalse(state['codec_fallback'])
                self.assertEqual(state['codec'], codec)
                self.assertEqual(state['bitrate'], bitrate)
                self.assertEqual(state['frame_ms'], frame_ms)
                self.assertEqual(state['frames_per_packet'], fpp)

    def test_fallback_does_not_adapt_the_opus_payloader(self):
        self.build_codec('lyra', plugins=False)
        self.daemon._pk_clean_since = 0.0
        with patch.object(beacon.voice.time, 'monotonic', return_value=60), \
                patch.object(self.daemon, '_rx_loss_stats', return_value=(25, 0)), \
                patch.object(self.daemon, '_link_mbps', return_value=10):
            self.daemon._tick_packing()
        self.assertNotIn('frames-per-packet', self.daemon.payloader.props)


if __name__ == '__main__':
    unittest.main()
