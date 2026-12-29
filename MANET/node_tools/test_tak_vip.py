"""Tests for the manual TAK service address and advertisement."""

import base64
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import call, patch

import manet_tak_vip as tak
import NodeInfo_pb2
from manet_service_handover import publish_service_flag


class TakVipTests(unittest.TestCase):
    def test_publish_updates_the_existing_alfred_record(self):
        mac = '02:00:00:00:00:01'
        original = NodeInfo_pb2.NodeTelemetry(is_mumble_server=True)
        payload = base64.b64encode(original.SerializeToString()).decode('ascii')
        record = f'{{ "{mac}", "{payload}" }}\n'
        with tempfile.TemporaryDirectory() as scratch, \
                patch.object(tak.subprocess, 'run',
                             return_value=SimpleNamespace(stdout=record)) as run:
            for serving in ('true', 'false'):
                publish_service_flag('tak', mac, serving, Path(scratch) / 'lock')
                encoded = run.call_args.kwargs['input']
                message = NodeInfo_pb2.NodeTelemetry.FromString(base64.b64decode(encoded))
                self.assertEqual(message.is_tak_server, serving == 'true')
                self.assertTrue(message.is_mumble_server)

    def test_claim_and_release_use_the_reserved_br0_address(self):
        with tempfile.TemporaryDirectory() as scratch:
            conf = Path(scratch) / 'mesh.conf'
            conf.write_text('ipv4_network=10.30.2.64/26\n')
            marker = Path(scratch) / 'vip'
            with patch.multiple(tak, CONF=conf, CLAIM=marker), \
                    patch.object(tak.subprocess, 'run') as run, \
                    patch.object(tak, 'announce_ipv4_vip') as arp, \
                    patch.object(tak, 'advertise') as advertise:
                tak.claim()
                self.assertEqual(marker.read_text(), '10.30.2.68\n')
                arp.assert_called_once_with('br0', '10.30.2.68')
                tak.release()
                tak.release()
                self.assertFalse(marker.exists())
                self.assertEqual(run.call_args_list, [
                    call(['ip', 'address', 'add', '10.30.2.68/32', 'dev', 'br0'],
                         check=True, timeout=5),
                    call(['ip', 'address', 'del', '10.30.2.68/32', 'dev', 'br0'],
                         check=True, timeout=5),
                ])
                self.assertEqual(advertise.call_args_list, [call(True), call(False)])
