"""Linux event inputs for the optional built-in Wi-Fi uplink follower.

No background commands or threads. Control sockets carry wireless events,
rtnetlink carries link/address changes, and inotify carries local intent and
service lifecycle notifications. All inputs are hints to re-read live state.
"""

import ctypes
import errno
import os
from pathlib import Path
import re
import selectors
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

from manet_dfs import attributes, netlink_messages, subscribe_wireless

# Seconds after a radar report before the hotspot is judged. The mesh and
# hostapd announce their move and land within about half a second.
RADAR_SETTLE = 1.5

CONTROL_EVENTS = (
    'CTRL-EVENT-CONNECTED', 'CTRL-EVENT-DISCONNECTED',
    'CTRL-EVENT-CHANNEL-SWITCH', 'CTRL-EVENT-STARTED-CHANNEL-SWITCH',
    'CTRL-EVENT-REGDOM-CHANGE',
    'CTRL-EVENT-TERMINATING', 'INTERFACE-ENABLED', 'INTERFACE-DISABLED',
    'MESH-GROUP-STARTED', 'MESH-GROUP-REMOVED', 'AP-ENABLED', 'AP-DISABLED', 'AP-CSA-FINISHED', 'DFS-CAC-START',
    'DFS-CAC-COMPLETED', 'DFS-RADAR-DETECTED',
)

LEASES = Path('/var/lib/misc/dnsmasq.leases')


def present_phones(command):
    """Return hardware addresses that are on the hotspot or on another EUD port."""
    present = set()
    mac = ''
    for line in command(['iw', 'dev', 'manetap', 'station', 'dump']).splitlines():
        fields = line.split()
        if fields[:1] == ['Station']:
            mac = fields[1].lower()
        elif fields[:2] == ['authorized:', 'yes']:
            present.add(mac)
    stations = set(present)
    for line in command(['bridge', 'fdb', 'show', 'br', 'br0']).splitlines():
        fields = line.split()
        # The bridge remembers a phone on the hotspot port after it has left.
        if fields and 'dev' in fields and fields[fields.index('dev') + 1] != 'manetap':
            present.add(fields[0].lower())
    return stations, present


def release_leases(departed, command, joined='', leases=LEASES, port=67):
    """Give back the addresses of phones that left the hotspot.

    Phones may use a new hardware address each time they join. On a radio with
    one EUD address, the lease of the last visit would lock the same phone out
    until it expires. DHCPRELEASE frees it without restarting dnsmasq.
    Return the phones that still wait for somebody else to join.
    """
    try:
        # Events can be late or lost, so the live state decides who has left.
        stations, present = present_phones(command)
        if joined:
            # hostapd reports a phone just before the kernel authorizes it.
            stations.add(joined)
            present.add(joined)
        departed = departed - present
        if not stations or not departed:
            return departed
        rows = [line.split() for line in leases.read_text().splitlines()]
        # dnsmasq ignores a release that names another server than its offer did.
        # That was one of this node's br0 addresses.
        servers = re.findall(r' inet ([0-9.]+)/', command(
            ['ip', '-4', '-o', 'addr', 'show', 'dev', 'br0']))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for row in rows:
                if len(row) != 5 or row[1].lower() not in departed:
                    continue
                _, mac, ip, _, client = row
                identity = b''
                if client != '*':
                    value = bytes.fromhex(client.replace(':', ''))
                    identity = bytes((61, len(value))) + value
                for server in servers:
                    packet = (struct.pack('!4BIHH', 1, 1, 6, 0, 0, 0, 0) +
                              socket.inet_aton(ip) + bytes(12) +
                              bytes.fromhex(mac.replace(':', '')).ljust(16, b'\0') +
                              bytes(192) + b'\x63\x82\x53\x63' +
                              bytes((53, 1, 7, 54, 4)) + socket.inet_aton(server) +
                              identity + b'\xff')
                    sock.sendto(packet, (server, port))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        # The lease still expires by itself. The hotspot must keep running.
        print(f'Could not free an old EUD address: {error}', file=sys.stderr)
    return set()


class UplinkEvents:
    """Coalesce relevant events and survive replaced control sockets/files."""

    def __init__(self, uplink):
        self.uplink = uplink
        self.selector = selectors.DefaultSelector()
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p,
                                               ctypes.c_uint32]
        self.fd = self.libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), 'inotify_init1')
        self.selector.register(self.fd, selectors.EVENT_READ, 'files')
        self.net = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW,
                                 socket.NETLINK_ROUTE)
        self.net.bind((0, 1 | 0x10))  # RTMGRP_LINK | RTMGRP_IPV4_IFADDR
        self.mesh = ''
        self.wireless = None
        self.net.setblocking(False)
        self.selector.register(self.net, selectors.EVENT_READ, 'net')
        uplink.events_dir.mkdir(parents=True, exist_ok=True)
        self.directory = Path(tempfile.mkdtemp(prefix='control-',
                                              dir=uplink.events_dir))
        self.watches = {}
        self.files = {}
        self.controls = {}
        self.retry_after = {}
        self.serial = 0
        self.iface = ''
        self.links = {}
        self.pending = set()
        self.departed = set()  # Phones whose address may be free

    def __enter__(self):
        return self

    def __exit__(self, *args):
        for path in list(self.controls):
            self.drop_control(path)
        if self.wireless:
            self.wireless.close()
        self.net.close()
        os.close(self.fd)
        self.selector.close()
        shutil.rmtree(self.directory)

    @staticmethod
    def canonical(path):
        # /var/run and /run share an inotify watch descriptor. Keep event
        # names and input keys in the same namespace, including absent files.
        return path.parent.resolve() / path.name

    @staticmethod
    def fingerprint(path):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    def watch_directories(self, paths):
        # Create missing socket/input directories before subscribing. Watching
        # an ancestor such as /run wakes us for unrelated service churn even
        # when file_events later discards every notification.
        directories = {path.parent.resolve() for path in paths}
        for wd, directory in list(self.watches.items()):
            if directory not in directories:
                self.libc.inotify_rm_watch(self.fd, wd)
                del self.watches[wd]
        for directory in directories:
            directory.mkdir(parents=True, exist_ok=True)
            if directory in self.watches.values():
                continue
            mask = 0x4 | 0x8 | 0x80 | 0x100 | 0x200 | 0x400 | 0x800
            wd = self.libc.inotify_add_watch(self.fd, os.fsencode(directory), mask)
            if wd < 0:
                raise OSError(ctypes.get_errno(), 'inotify_add_watch')
            self.watches[wd] = directory

    def sync(self, iface, *, probe=False):
        """Subscribe before reconciliation, and resample after ATTACH ACK."""
        u = self.uplink
        self.iface = iface
        self.mesh = u.radio.mesh_parent()
        if self.mesh and not self.wireless:
            self.wireless = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 16)
            self.family = subscribe_wireless(self.wireless)
            self.selector.register(self.wireless, selectors.EVENT_READ, 'wireless')
        elif not self.mesh and self.wireless:
            self.selector.unregister(self.wireless)
            self.wireless.close()
            self.wireless = None
        if probe:
            self.retry_after.clear()
        inputs = {u.config, u.radio.conf, u.repair_path, u.radio.gateway,
                  u.events_dir / 'client-event',
                  u.events_dir / 'ap-event'}
        inputs.update((u.radio.ap_file, u.radio.borrow_file, u.saved,
                       u.radio.radio_state))
        inputs.update(u.roles / name for name in
                      ('mesh_if', 'mesh_24_if', 'mesh_5_if', 'ap_interface'))
        inputs = {self.canonical(path) for path in inputs}
        for path in inputs:
            if path not in self.files:
                self.files[path] = self.fingerprint(path)
        targets = ({u.run / 'wpa_supplicant' / iface,
                    u.run / 'hostapd' / 'manetap'} if iface else set())
        if self.mesh:
            targets.update((u.run / 'wpa_supplicant' / self.mesh, u.run / 'hostapd' / 'manetap'))
        targets = {self.canonical(path) for path in targets}
        self.watch_directories(inputs | targets)
        for path in list(self.controls):
            endpoint = self.controls[path]
            try:
                stat = path.stat()
                same = (stat.st_dev, stat.st_ino, stat.st_ctime_ns) == endpoint['identity']
            except FileNotFoundError:
                same = False
            if path not in targets or not same:
                self.drop_control(path)
                self.pending.add('change')
            elif probe and endpoint['deadline'] is None:
                try:
                    endpoint['socket'].send(b'PING')
                    endpoint['deadline'] = time.monotonic() + 3
                except OSError:
                    self.drop_control(path)
                    self.pending.add('change')
        for path in targets - self.controls.keys():
            self.attach(path)

    def attach(self, path):
        if time.monotonic() < self.retry_after.get(path, 0):
            return
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.serial += 1
        local = self.directory / str(self.serial)
        try:
            sock.bind(str(local))
            sock.setblocking(False)
            sock.connect(str(path))
            stat = path.stat()
            sock.send(b'ATTACH')
        except OSError:
            sock.close()
            local.unlink(missing_ok=True)
            # Service start/stop and socket creation trigger another attach.
            # The slow safety pass covers a stale socket after an unclean exit.
            return
        self.controls[path] = {'socket': sock, 'local': local,
                               'identity': (stat.st_dev, stat.st_ino, stat.st_ctime_ns),
                               'deadline': time.monotonic() + 3}
        self.selector.register(sock, selectors.EVENT_READ, path)

    def drop_control(self, path):
        endpoint = self.controls.pop(path)
        sock = endpoint['socket']
        try:
            sock.send(b'DETACH')
        except OSError:
            pass
        self.selector.unregister(sock)
        sock.close()
        endpoint['local'].unlink(missing_ok=True)

    def file_events(self, data):
        changed = set()
        offset = 0
        while offset + 16 <= len(data):
            wd, mask, _, size = struct.unpack_from('iIII', data, offset)
            name = os.fsdecode(data[offset + 16:offset + 16 + size].rstrip(b'\0'))
            offset += 16 + size
            if mask & 0x4000:  # IN_Q_OVERFLOW
                changed.add('change')
            parent = self.watches.get(wd)
            if mask & (0x400 | 0x800 | 0x8000):
                self.watches.pop(wd, None)
                if not mask & 0x8000:
                    self.libc.inotify_rm_watch(self.fd, wd)
                changed.add('change')
            if parent is None:
                continue
            path = parent / name
            if path in self.files:
                value = self.fingerprint(path)
                # Lifecycle markers use touch, so equal content still signals.
                if value != self.files[path] or path.name in (
                        'client-event', 'ap-event'):
                    self.files[path] = value
                    changed.add('change')
            if path.name in ('hostapd', 'wpa_supplicant', self.iface, self.mesh, 'manetap'):
                self.retry_after.pop(path, None)
                if path in self.controls and mask & (0x80 | 0x100 | 0x200):
                    self.drop_control(path)
                changed.add('change')
        return changed

    def control_events(self, path, data):
        message = data.decode(errors='replace').strip()
        if message in ('OK', 'PONG'):
            self.controls[path]['deadline'] = None
            return {'change'} if message == 'OK' else set()
        event, _, detail = message.partition('>')[2].partition(' ')
        if event in ('AP-STA-CONNECTED', 'AP-STA-DISCONNECTED') and path.name == 'manetap':
            mac = detail.split(' ', 1)[0].lower()
            joined = mac if event == 'AP-STA-CONNECTED' else ''
            if not joined:
                self.departed.add(mac)
            if self.departed:
                self.departed = release_leases(self.departed, self.uplink.radio.command, joined)
            return set()
        if event not in CONTROL_EVENTS:
            return set()
        if event == 'CTRL-EVENT-REGDOM-CHANGE':
            self.uplink.radio.csa_channels.clear()
        if event == 'MESH-GROUP-STARTED' and path.name == self.mesh:
            return {'change', 'mesh-joined'}
        if event == 'CTRL-EVENT-TERMINATING':
            self.drop_control(path)
        if event == 'CTRL-EVENT-DISCONNECTED' and path.name == self.iface:
            return {'change', 'disconnect'}
        if event == 'CTRL-EVENT-STARTED-CHANNEL-SWITCH' and path.name == self.iface:
            return {'change', 'csa-start'}
        if event == 'CTRL-EVENT-CHANNEL-SWITCH' and path.name == self.iface:
            return {'change', 'csa-complete'}
        return {'change'}

    def mesh_events(self, data):
        """Reply to mesh CSA immediately, before any policy or lock waits."""
        changed = set()
        for kind, _, body in netlink_messages(data):
            if not self.mesh or kind != self.family or not body:
                continue
            if body[0] == 94:  # CAC or radar event
                changed.add('change')
                event = dict(attributes(body[4:])).get(168, b'')
                if len(event) == 4 and not struct.unpack('I', event)[0]:
                    # Radar. The move that follows takes the hotspot along.
                    self.uplink.mesh_settle = time.monotonic() + RADAR_SETTLE
            if body[0] not in (110, 88):  # CH_SWITCH_STARTED_NOTIFY, CH_SWITCH_NOTIFY
                continue
            fields = dict(attributes(body[4:]))
            if any(len(fields.get(k, b'')) != 4 for k in (3, 38)):
                continue
            try:
                index = socket.if_nametoindex(self.mesh)
            except OSError:
                continue
            if index != struct.unpack('I', fields[3])[0]:
                continue
            if body[0] == 110:
                count = fields.get(183, b'')  # CH_SWITCH_COUNT
                self.uplink.mesh_switch(
                    self.mesh, struct.unpack('I', fields[38])[0],
                    struct.unpack('I', count)[0] if len(count) == 4 else 0,
                    quiet=184 in fields)
                changed.add('mesh-switch')
            else:
                changed.add('mesh-landed')
        return changed

    def net_events(self, data):
        changed = set()
        offset = 0
        while offset + 16 <= len(data):
            size, kind = struct.unpack_from('IH', data, offset)
            if size < 16 or offset + size > len(data):
                break
            body = data[offset + 16:offset + size]
            offset += (size + 3) & ~3
            if kind in (16, 17) and len(body) >= 16:  # NEWLINK/DELLINK
                _, _, _, index, flags, _ = struct.unpack_from('BBHiII', body)
                attrs, pos = {}, 16
                while pos + 4 <= len(body):
                    length, key = struct.unpack_from('HH', body, pos)
                    if length < 4 or pos + length > len(body):
                        break
                    attrs[key] = body[pos + 4:pos + length]
                    pos += (length + 3) & ~3
                name = attrs.get(3, b'').rstrip(b'\0').decode(errors='replace')
                if name not in (self.iface, self.mesh, 'manetap', 'end0'):
                    continue
                state = kind, flags, attrs.get(10), attrs.get(16)  # master/operstate
                if self.links.get(index) != state:
                    self.links[index] = state
                    changed.add('change')
            elif kind in (20, 21) and len(body) >= 8:  # NEWADDR/DELADDR
                index = struct.unpack_from('I', body, 4)[0]
                try:
                    name = socket.if_indextoname(index)
                except OSError:
                    continue
                if name == self.iface:
                    changed.add('address')
        return changed

    def wait(self, timeout):
        """Block until a relevant event or the caller's recovery deadline."""
        until = time.monotonic() + timeout if timeout is not None else float("inf")
        while True:
            now = time.monotonic()
            deadlines = [e['deadline'] for e in self.controls.values()
                         if e['deadline'] is not None]
            delay = max(0, min([until, *deadlines]) - now)
            if delay == float("inf"):
                delay = None
            ready = self.selector.select(0 if self.pending else delay)
            result, self.pending = self.pending, set()
            for key, _ in ready:
                try:
                    if key.data == 'wireless':
                        data, address = self.wireless.recvfrom(65536)
                        if address[0] == 0:
                            result.update(self.mesh_events(data))
                    elif key.data == 'files':
                        result.update(self.file_events(os.read(self.fd, 65536)))
                    elif key.data == 'net':
                        result.update(self.net_events(self.net.recv(65536)))
                    elif key.data in self.controls:
                        result.update(self.control_events(key.data, key.fileobj.recv(65536)))
                except BlockingIOError:
                    continue
                except OSError as error:
                    if error.errno == errno.ENOBUFS:
                        result.add('change')
                    elif key.data in self.controls:
                        self.drop_control(key.data)
                        result.add('change')
                    else:
                        raise
            now = time.monotonic()
            for path, endpoint in list(self.controls.items()):
                if endpoint['deadline'] is not None and endpoint['deadline'] <= now:
                    self.drop_control(path)
                    self.retry_after[path] = now + 120
                    result.add('change')
            if result or now >= until:
                return result
