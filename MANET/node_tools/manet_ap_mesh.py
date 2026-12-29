#!/usr/bin/env python3
"""Move the selected EUD radio between AP and mesh ownership.

Never invoke the Ethernet detector or uplink dispatcher here: those callers
hold policy locks while invoking this helper. Hostapd starts only outside the
channel lock, because its ExecStartPre takes that same lock.
"""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from manet_admin import clock_ready
from manet_config_io import atomic_write, load_kv_file, supplicant_string
import manet_acs_agreement as agreement
from manet_dfs import dfs_states
import manet_rendezvous as rendezvous
import manet_rejoin_channel as rejoin
import manet_static_channels as static

ROLE_FILES = {'2.4': 'mesh_24_if', '5': 'mesh_5_if'}
BORROWED_AP = 'manet-eud-ap/borrowed'
ACTIVE_AP = 'manet-eud-ap/interface'
# Lock acquisition and readiness deadlines use monotonic seconds.
LOCK_TIMEOUT = 10
READY_TIMEOUT = 10


@contextmanager
def locked(path):
    """Hold an exclusive file lock, allowing ten seconds to acquire it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as lock:
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    raise RuntimeError('Radio transition busy; retry shortly') from error
                # Retry lock acquisition every 50 ms without blocking flock.
                time.sleep(.05)
        yield


def text(path, default=''):
    """Read stripped file contents, using a default when absent."""
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return default


def borrowed_radio(run=None):
    """Read the radio and optional band withheld from mesh this boot."""
    run = Path(run or os.environ.get('MANET_ACS_RUN_DIR', '/run'))
    iface, _, band = text(run / BORROWED_AP).partition(' ')
    return iface, band


def active_ap(run=None):
    """Read the interface last prepared for hostapd this boot."""
    run = Path(run or os.environ.get('MANET_ACS_RUN_DIR', '/run'))
    return text(run / ACTIVE_AP)


def radar_backup(run, freq):
    """Return the MHz the mesh agreed to use after radar on this channel.

    On the channel in use the operating contract counts. A pending one can
    carry another backup, which no radio uses before it takes effect.
    """
    contract = read_json(run / 'manet-dfs-contract.json')
    for key in ('operating', 'pending'):
        plan = contract.get(key)
        if plan and plan['channels'].get('5') == freq:
            return plan.get('dfs', {}).get('fallback', {}).get('5')
    return None


def read_json(path):
    """Read object state, treating a missing or empty file as empty."""
    raw = text(path)
    result = json.loads(raw) if raw else {}
    if not isinstance(result, dict):
        raise ValueError(f'Invalid state in {path.name}')
    return result


class Transition:
    """Reconcile AP and mesh roles, radio state and supplicant files."""
    def __init__(self):
        """Resolve runtime paths and initialize channel selection details."""
        self.roles = Path(os.environ.get('MANET_IFACE_STATE_DIR', '/var/lib'))
        self.wpa = Path(os.environ.get('MANET_WPA_DIR', '/etc/wpa_supplicant'))
        self.run = Path(os.environ.get('MANET_ACS_RUN_DIR', '/run'))
        self.state = Path(os.environ.get('MANET_ACS_STATE_DIR', '/var/lib/manet-acs'))
        self.conf = Path(os.environ.get('MANET_MESH_CONF', '/etc/mesh.conf'))
        self.sysnet = Path(os.environ.get('MANET_SYS_NET', '/sys/class/net'))
        self.channel_lock = Path(os.environ.get('MANET_ACS_LOCK_FILE', '/run/channel-election.lock'))
        self.role_lock = Path(os.environ.get('MANET_AP_ROLE_LOCK', str(self.run / 'manet-ap-role.lock')))
        self.radio_state = Path(os.environ.get('MANET_RADIO_STATE_FILE', str(self.roles / 'mesh_radio_state.json')))
        self.boot_id = Path(os.environ.get('MANET_BOOT_ID_FILE', '/proc/sys/kernel/random/boot_id'))
        self.static_plan = Path(os.environ.get('MANET_STATIC_CHANNELS', str(static.PATH)))
        self.registry = Path(os.environ.get('REGISTRY_FILE', '/var/run/mesh_node_registry'))
        self.gateway = Path(os.environ.get('MANET_GATEWAY_STATE', '/var/run/manet-uplink/mesh-gateway.state'))
        self.ap_file = self.run / ACTIVE_AP
        self.borrow_file = self.run / BORROWED_AP
        self.network = Path(os.environ.get('MANET_AP_NETWORK_DIR', str(self.run / 'systemd/network')))
        self.selection = {}
        self.csa_channels = set()
        self.radar_channels = set()

    def command(self, args, timeout=10):
        """Run a checked command with a seconds timeout and return stdout."""
        return subprocess.run(args, check=True, capture_output=True, text=True,
                              timeout=timeout).stdout

    def active(self, service):
        """Check systemd activity with a three-second timeout."""
        try:
            self.command(['systemctl', 'is-active', '--quiet', service], timeout=3)
            return True
        except subprocess.CalledProcessError:
            return False

    def radio_info(self, iface):
        """Read iw interface details with a three-second timeout."""
        return self.command(['iw', 'dev', iface, 'info'], timeout=3)

    def settings(self):
        """Read mesh.conf assignments as literal values."""
        return load_kv_file(self.conf)

    def dedicated_ap(self):
        """Read the provisioned non-mesh AP identity."""
        return text(self.roles / 'ap_interface')

    def mesh_ap(self):
        """Select the 5 GHz mesh role, falling back to the first mesh radio."""
        iface = text(self.roles / ROLE_FILES['5'])
        if iface:
            return iface, '5'
        iface = next(iter(text(self.roles / 'mesh_if').split()), '')
        return iface, '2.4' if iface and iface == text(self.roles / ROLE_FILES['2.4']) else ''

    def ap_target(self):
        """Resolve the current AP interface and whether it borrows a mesh role."""
        from manet_wifi_uplink import AP_VIF, ONBOARD, uplink_owner
        owner = uplink_owner(self.roles)
        dedicated = self.dedicated_ap()
        if owner:
            saved = read_json(self.roles / 'wifi-uplink-restore.json')
            handling = saved.get('hotspot') or ('vif' if saved.get('shared') else '')
            if saved.get('iface') == owner:
                if handling == 'vif':
                    return AP_VIF, False, ''
                if owner == ONBOARD and owner == dedicated:
                    if handling == 'move':
                        iface = text(self.roles / ROLE_FILES['5'])
                        return (AP_VIF, False, '5') if iface else ('', False, '')
                    return '', False, ''
        if dedicated:
            return (dedicated, False, '') if dedicated != owner else ('', False, '')
        iface, band = self.mesh_ap()
        # While the 5 GHz client is reserved but its AP VIF is still absent,
        # leave the hotspot down until the client owner chooses its handling.
        if owner and owner in ('wlan1', iface):
            return '', False, ''
        if band == '5':
            return AP_VIF, False, band
        return iface, bool(iface), band

    def mesh_parent(self):
        """Only a mesh-backed VIF has a band without borrowing a radio."""
        from manet_wifi_uplink import AP_VIF
        if self.ap_target() == (AP_VIF, False, '5'):
            return text(self.roles / ROLE_FILES['5'])
        return ''

    def mesh_frequency(self, iface):
        """Use the joined 20 MHz mesh, including peer-initiated moves."""
        if self.disabled(iface):
            raise ValueError('5 GHz mesh disabled')
        info = self.radio_info(iface)
        match = re.search(r'channel .*?\((5\d{3}) MHz\), width: 20 MHz', info)
        flags = int(text(self.sysnet / iface / 'flags', '0'), 0)
        if (not match or 'type mesh point' not in info or not (flags & 1) or
                not self.active(f'wpa_supplicant@{iface}.service')):
            raise ValueError('Waiting for the 5 GHz mesh')
        freq = int(match[1])
        self.check_mesh_channel(iface, freq)
        return freq

    def check_mesh_channel(self, iface, freq):
        """A hotspot may use existing radar clearance but never request CAC."""
        phy = text(self.sysnet / iface / 'phy80211/name')
        if not re.fullmatch(r'phy\d+', phy):
            raise ValueError('Mesh PHY unavailable')
        channels = self.command(['iw', 'phy', phy, 'info'], timeout=3)
        # Keep the slow PHY dump out of the CSA countdown.
        flags = {int(m[1]): m[2] for m in re.finditer(
            r'\* (5\d{3})(?:\.0+)? MHz (.*)', channels)
            if 'disabled' not in m[2] and 'no IR' not in m[2]}
        self.csa_channels = {f for f, line in flags.items()
                             if 'radar detection' not in line}
        self.radar_channels = flags.keys() - self.csa_channels
        if freq not in flags:
            raise ValueError('Mesh channel unavailable for the hotspot')
        if freq in self.csa_channels:
            return
        states = dfs_states(self.command(['iw', 'phy', phy, 'channels'], timeout=3))
        if states.get(freq) != 'available':
            raise ValueError('Hotspot off until the mesh has radar clearance')
        # Peer radar can leave local clearance intact during evacuation.
        contract = read_json(self.run / 'manet-dfs-contract.json')
        for key in ('operating', 'pending'):
            plan = contract.get(key)
            if plan and plan['channels'].get('5') == freq:
                token = agreement.digest(plan)
                for name in ('manet-dfs-csa.json', 'manet-dfs-peer-csa.json'):
                    if read_json(self.run / name).get('plan') == token:
                        raise ValueError('Mesh is evacuating the radar channel')

    def ap_channels(self, iface):
        """Read the AP PHY's channel table."""
        phy = re.search(r'\bwiphy (\d+)', self.radio_info(iface))
        if not phy:
            raise ValueError('Cannot identify the AP radio PHY')
        return self.command(['iw', 'phy', 'phy' + phy[1], 'info'], timeout=3)

    def ap_wanted(self, config):
        """Apply the wired-port and ACS gateway conditions at AP start."""
        if config.get('eud') == 'wireless':
            return True
        if config.get('eud') != 'auto':
            return False
        if config.get('acs', '').lower() in ('y', 'yes', '1', 'true') and not self.gateway.exists():
            return False
        for port in self.sysnet.iterdir():
            if ((port / 'master').resolve().name != 'br0' or port.name.startswith('wlan')
                    or (port.name != 'end0' and (port / 'device/subsystem').resolve().name != 'usb')):
                continue
            try:
                if text(port / 'carrier') == '1':
                    return False
            except OSError:
                # A down link can report EINVAL instead of a carrier value.
                continue
        return True

    def validate_ap(self, iface):
        """Validate an AP name before using it in commands and paths."""
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', iface):
            raise ValueError('Invalid or missing AP interface')
        driver = (self.sysnet / iface / 'device/driver').resolve().name
        if iface in text(self.roles / 'halow_if').split() or driver.startswith('morse'):
            raise ValueError('HaLow hardware cannot serve as the EUD AP')

    def phy_power(self, iface, value):
        """Set power on an unshared PHY and verify a fixed cap."""
        # iw reports a decimal wiphy index used by the PHY power command.
        phy = re.search(r'\bwiphy (\d+)', self.radio_info(iface))
        if not phy:
            raise ValueError('Cannot identify radio PHY')
        name = 'phy' + phy[1]
        # PHY power affects every virtual interface on that radio. A second
        # active interface may have a different AP/mesh/uplink policy.
        for other in self.sysnet.iterdir():
            if (other.name != iface and text(other / 'phy80211/name') == name
                    and int(text(other / 'flags', '0x1'), 0) & 1):
                raise ValueError(f'Cannot change {iface} power: {name} also serves {other.name}')
        self.command(['iw', 'phy', name, 'set', 'txpower', *value])
        if value[0] == 'fixed':
            # iw fixed power takes mBm, while its readback uses dBm.
            ceiling = int(value[1]) / 100
            # A regulatory/driver ceiling below the request is valid. A
            # successful iw exit alone does not prove the requested cap stuck.
            # Try five readbacks, 100 ms apart, with 0.01 dBm tolerance.
            for attempt in range(5):
                actual = re.search(r'^\s*txpower (-?\d+(?:\.\d+)?) dBm', self.radio_info(iface), re.M)
                if actual and float(actual[1]) <= ceiling + .01:
                    return
                if attempt < 4:
                    time.sleep(.1)
            raise RuntimeError(f'TX power on {iface} did not settle at or below {ceiling:g} dBm')

    def ap_power(self):
        """Apply the 5 dBm cap only while the radio serves the AP."""
        # Called by hostapd ExecStartPost and by policy reconciliation. A
        # queued old AP job must not cap a radio which has since joined mesh.
        with locked(self.channel_lock):
            iface = active_ap(self.run)
            if not iface or (iface in text(self.roles / 'mesh_if').split()
                             and iface != borrowed_radio(self.run)[0]):
                return {'mode': 'ap-power', 'changed': False}
            self.validate_ap(iface)
            from manet_wifi_uplink import AP_VIF, uplink_owned
            if iface == AP_VIF or uplink_owned(iface, self.roles):
                return {'mode': 'ap-power', 'changed': False}
            info = self.radio_info(iface)
            if not re.search(r'^\s*type AP\s*$', info, re.M):
                return {'mode': 'ap-power', 'changed': False}
            actual = re.search(r'^\s*txpower (-?\d+(?:\.\d+)?) dBm', info, re.M)
            if actual and float(actual[1]) <= 5.01:
                # Keep healing driver resets without rewriting a healthy cap
                # or raising a deliberately lower operator setting.
                return {'mode': 'ap-power', 'changed': False}
            self.phy_power(iface, ['fixed', '500'])
            return {'mode': 'ap-power', 'changed': True}

    def disabled(self, iface):
        """Check whether persistent desired state disables this radio."""
        desired = read_json(self.radio_state).get('desired', {})
        if not isinstance(desired, dict):
            raise ValueError('Invalid desired radio state')
        return desired.get(iface) == 'down'

    def attached(self, iface):
        """Check whether batctl lists this interface as attached."""
        # Match the interface field before the colon in batctl if output.
        return bool(re.search(r'^\s*' + re.escape(iface) + r':',
                              self.command(['batctl', 'if']), re.M))

    def healthy(self, iface, freq):
        """Verify supplicant response, service, mesh type and frequency."""
        try:
            # Require a full PONG line plus mesh type and parenthesized MHz.
            pong = self.command(['wpa_cli', '-p', '/var/run/wpa_supplicant', '-i', iface, 'ping'], timeout=3)
            info = self.radio_info(iface)
            return ('PONG' in pong.splitlines() and self.active(f'wpa_supplicant@{iface}.service')
                    and bool(re.search(r'^\s*type mesh point\s*$', info, re.M))
                    and bool(re.search(r'channel.*\(' + str(freq) + r' MHz\)', info)))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return False

    def set_roles(self, iface, band=''):
        """Update band and mesh role files without replacing another owner."""
        for candidate, filename in ROLE_FILES.items():
            old = text(self.roles / filename)
            new = iface if band == candidate else ('' if old == iface else old)
            if band == candidate and old not in ('', iface):
                raise ValueError(f'{candidate} GHz mesh role already belongs to another radio')
            if new != old:
                atomic_write(self.roles / filename, new + '\n')
        names = [name for name in text(self.roles / 'mesh_if').split() if name != iface]
        if band:
            names.append(iface)
        updated = ''.join(name + '\n' for name in dict.fromkeys(names))
        if updated.strip() != text(self.roles / 'mesh_if'):
            atomic_write(self.roles / 'mesh_if', updated)

    def snapshot(self, paths):
        """Save file bytes and metadata, recording absent paths as None."""
        return {path: (path.read_bytes(), path.stat()) if path.exists() else None for path in paths}

    def restore(self, before):
        """Restore saved files and remove paths absent from the snapshot."""
        failures = []
        for path, saved in before.items():
            try:
                if saved is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write(path, saved[0], metadata=saved[1])
            except OSError:
                failures.append(path.name)
        if failures:
            raise RuntimeError('Cannot restore ' + ', '.join(failures))

    def render_config(self, config, freq):
        """Render a validated SAE mesh configuration at the given MHz."""
        ssid, key = config.get('mesh_ssid', ''), config.get('mesh_key', '')
        # SSID/key bounds are UTF-8 bytes. Control characters are forbidden.
        if (not 1 <= len(ssid.encode()) <= 32 or not 8 <= len(key.encode()) <= 63
                or any(ord(c) < 32 or ord(c) == 127 for c in ssid + key)):
            raise ValueError('Invalid mesh SSID or SAE key')
        country = config.get('regulatory_domain', 'US')
        if not re.fullmatch(r'[A-Z]{2}|00', country):
            raise ValueError('Invalid regulatory domain')
        beacon = '    beacon_int=100\n' if freq >= 5000 else ''
        # SAE with required protected management frames and no mesh forwarding.
        return (f'ctrl_interface=/var/run/wpa_supplicant\ncountry={country}\n'
                'update_config=1\nsae_pwe=1\nap_scan=2\n'
                'mesh_max_inactivity=10\nnetwork={\n'
                f'    ssid={supplicant_string(ssid)}\n    mode=5\n    frequency={freq}\n{beacon}'
                '    max_oper_chwidth=0\n    disable_ht40=1\n'
                f'    key_mgmt=SAE\n    sae_password={supplicant_string(key)}\n'
                '    ieee80211w=2\n    mesh_fwding=0\n    group_rekey=0\n}\n')

    def select_frequency(self, iface, band, acs, *, allow_busy=False):
        """Read a permitted static/committed channel or recovery anchor.

        The caller holds the channel lock. Client release may allow a busy
        agreement so disconnect can restore mesh without starting a round.
        Ordinary AP transitions wait for agreement to finish.
        """
        info = self.radio_info(iface)
        # Resolve the PHY index before reading mesh and frequency capabilities.
        phy = re.search(r'\bwiphy (\d+)', info)
        if not phy:
            raise ValueError('Cannot identify the AP radio PHY')
        capabilities = self.command(['iw', 'phy', 'phy' + phy[1], 'info'], timeout=3)
        if not re.search(r'^\s*\* mesh point\s*$', capabilities, re.M):
            raise ValueError('The AP radio does not support mesh mode')
        permitted = rendezvous.permitted_frequencies(capabilities)
        own_macs = [text(path) for path in self.sysnet.glob('*/address')]
        nodes = rejoin.load_registry(self.registry)
        if not acs:
            freq = static.load(self.static_plan)[band]
            reason = 'static-plan'
            searching = False
        else:
            now = int(time.time())
            boot = text(self.boot_id).replace('-', '')
            try:
                # The busy marker must belong to this boot and expire within
                # 125 boottime seconds. Stale or malformed markers do not block.
                busy_boot, expiry = text(self.run / 'manet-acs-busy').split()
                busy = busy_boot == boot and 0 <= float(expiry) - time.clock_gettime(time.CLOCK_BOOTTIME) <= 125
            except ValueError:
                busy = False
            if busy and not allow_busy:
                raise RuntimeError('Channel agreement is in progress; retry the role transition')
            state = read_json(self.state / 'agreement.json')
            current, configured = {}, {}
            stable = True
            for other, filename in ROLE_FILES.items():
                name = text(self.roles / filename)
                if not name or name in (iface, borrowed_radio(self.run)[0]) or self.disabled(name):
                    continue
                # Compare live MHz with the saved supplicant frequency.
                actual = re.search(r'channel.*\((\d+) MHz\)', self.radio_info(name))
                saved = re.search(r'^\s*frequency=(\d+)\s*$',
                                  text(self.wpa / f'wpa_supplicant-{name}.conf'), re.M)
                if actual and saved:
                    current[other] = int(actual[1]); configured[other] = int(saved[1])
                else:
                    stable = False
            searching = not current
            # Without a usable commitment, join the fixed recovery anchor.
            freq = rendezvous.ANCHORS[band]
            status = {'boot': boot, 'acs': True, 'ready': False,
                      'current': current, 'allowed': {b: sorted(agreement.CHANNELS[b]) for b in current},
                      'stable': stable and current == configured,
                      'discovery': read_json(self.run / 'manet-rendezvous.json').get('mode') == 'search'}
            if clock_ready() and state.get('clock_boot') == status['boot']:
                destination = agreement.live_destination(state.get('destination'), status, now)
                if (destination and band in destination['plan']['channels']
                        and destination['plan']['channels'][band] in permitted):
                    freq = destination['plan']['channels'][band]
            # Telemetry can corroborate a committed ACS destination. An
            # unagreed channel move requires recovery authorization.
            reason = 'anchor' if freq == rendezvous.ANCHORS[band] else 'acs-agreement'
        if freq not in permitted:
            raise ValueError(f'The AP radio cannot initiate mesh operation at {freq} MHz')
        evidence, peers, other = rejoin.check_frequency(band, freq, nodes, own_macs)
        self.selection = {'frequency': freq, 'source': reason, 'registry': evidence,
                          'peers': peers, 'peer_frequency': other}
        return freq, searching

    def ready(self, iface, freq):
        """Poll mesh health until ready or the ten-second deadline expires."""
        deadline = time.monotonic() + READY_TIMEOUT
        while True:
            if self.healthy(iface, freq):
                return
            if time.monotonic() >= deadline:
                raise RuntimeError('Mesh supplicant did not reach the requested channel')
            # Recheck health every 250 ms between bounded driver queries.
            time.sleep(.25)

    def start_mesh(self, iface, freq):
        """Configure mesh mode and attach after supplicant readiness."""
        self.command(['ip', 'link', 'set', iface, 'down'])
        self.command(['ip', 'link', 'set', iface, 'nomaster'])
        self.command(['iw', 'dev', iface, 'set', 'type', 'mp'])
        # Leave space for BATMAN encapsulation on the mesh interface.
        self.command(['ip', 'link', 'set', iface, 'mtu', '1532'])
        self.command(['ip', 'link', 'set', iface, 'up'])
        # AP operation sets a PHY-wide 5 dBm cap. Stopping its oneshot does
        # not undo that cap. Mesh radios ask for 30 dBm and leave any lower
        # limit to the card's own firmware and hardware.
        self.phy_power(iface, ['fixed', '3000'])
        self.command(['systemctl', 'restart', f'wpa_supplicant@{iface}.service'], timeout=30)
        self.ready(iface, freq)
        if not self.attached(iface):
            self.command(['batctl', 'if', 'add', iface])
        if not self.attached(iface):
            raise RuntimeError('Radio did not attach to bat0')

    def ap_network(self, iface, *, borrowed):
        """Let hostapd own a borrowed link and restore networkd on release."""
        path = self.network / f'05-{iface}-hotspot.network'
        if borrowed:
            if path.exists():
                return
            self.network.mkdir(parents=True, exist_ok=True)
            atomic_write(path, f'[Match]\nName={iface}\n[Link]\nUnmanaged=yes\n'
                               'ActivationPolicy=manual\n', mode=0o644)
        else:
            # Retry the reload even if a previous return removed the file
            # but networkd did not process the change.
            path.unlink(missing_ok=True)
        self.command(['networkctl', 'reload'])

    def record_ap(self, iface=''):
        """Publish the prepared AP identity and refresh ATAK port admission."""
        if iface == active_ap(self.run):
            return
        if iface:
            # The markers have their own directory so watchers need not
            # follow every write in /run.
            self.ap_file.parent.mkdir(mode=0o755, exist_ok=True)
            atomic_write(self.ap_file, iface + '\n', mode=0o644)
        else:
            self.ap_file.unlink(missing_ok=True)
        # ATAK installs its exact EUD interface allow-list in unit hooks.
        # Queue the refresh without waiting for its network/firewall probes.
        try:
            self.command(['systemctl', '--no-block', 'try-restart', 'manet-atak.service'], timeout=3)
        except (OSError, subprocess.SubprocessError) as error:
            print(f'WARNING: Cannot refresh ATAK AP admission: {error}', file=sys.stderr)

    def clear_borrow(self, iface):
        """Drop the borrow after hostapd stops, under the channel lock."""
        self.ap_network(iface, borrowed=False)
        self.borrow_file.unlink(missing_ok=True)

    def return_borrowed(self, *, allow_busy=False):
        """Return a borrowed interface to its unchanged mesh assignment."""
        iface, band = borrowed_radio(self.run)
        if not iface:
            return {'mode': 'off', 'changed': False}
        self.validate_ap(iface)
        if (iface not in text(self.roles / 'mesh_if').split()
                or band and (band not in ROLE_FILES or text(self.roles / ROLE_FILES[band]) != iface)):
            raise RuntimeError('Borrowed AP no longer holds its configured mesh assignment')
        config = self.settings()
        acs = config.get('acs', '').lower() in ('y', 'yes', '1', 'true')
        down = self.disabled(iface)
        live = self.wpa / f'wpa_supplicant-{iface}.conf'
        lobby = self.wpa / f'wpa_supplicant-{iface}-lobby.conf'
        discovery = self.run / 'manet-rendezvous.json'
        before = self.snapshot([live, lobby, discovery, self.borrow_file])
        search = False
        if band:
            freq, search = self.select_frequency(iface, band, acs, allow_busy=allow_busy)
        elif not down:
            # An extra, unassigned mesh interface uses its existing config.
            saved = re.search(r'^\s*frequency=(\d+)\s*$', text(live), re.M)
            if not saved:
                raise ValueError('Missing mesh frequency for the fallback AP interface')
            freq = int(saved[1])
        try:
            self.command(['ip', 'link', 'set', iface, 'down'])
            self.command(['ip', 'link', 'set', iface, 'nomaster'])
            if band:
                atomic_write(live, self.render_config(config, freq))
                atomic_write(lobby, self.render_config(config, rendezvous.ANCHORS[band] if acs else freq))
            self.clear_borrow(iface)
            if not down:
                if acs and search:
                    rendezvous.Discovery(self.run).set_mode('search')
                self.start_mesh(iface, freq)
        except Exception:
            # Fence the radio again before exposing it as borrowed. The
            # caller will retry with hostapd stopped when policy wants mesh.
            self.restore(before)
            self.command(['systemctl', 'stop', f'wpa_supplicant@{iface}.service'], timeout=20)
            if self.attached(iface):
                self.command(['batctl', 'if', 'del', iface])
            self.command(['ip', 'link', 'set', iface, 'down'])
            raise
        return {'mode': 'mesh-disabled' if down else 'mesh', 'iface': iface,
                'band': band, 'changed': True, **self.selection}

    def to_mesh(self):
        """Stop the AP and return any borrowed radio, with retry on failure."""
        with locked(self.role_lock):
            iface, _ = borrowed_radio(self.run)
            # Stop before acquiring the lock used by the hostapd startup hook.
            if self.active('hostapd.service') or self.ap_file.exists() or iface:
                self.command(['systemctl', 'stop', 'hostapd.service', 'ap-txpower.service'], timeout=30)
                self.record_ap()
            with locked(self.channel_lock):
                if self.mesh_parent():
                    from manet_wifi_uplink import WifiUplink
                    WifiUplink(self).remove_ap()
                return self.return_borrowed()

    def prepare_ap(self):
        """Claim the chosen interface before hostapd can use it."""
        from manet_eud_ap import EudSsid
        from manet_wifi_uplink import WifiUplink, uplink_owned
        with locked(self.channel_lock):
            config = self.settings()
            if not self.ap_wanted(config):
                if (config.get('eud') == 'auto' and config.get('acs', '').lower() in ('y', 'yes', '1', 'true')
                        and not self.gateway.exists()):
                    raise ValueError('With ACS in auto mode, only a gateway serves the AP')
                raise ValueError('EUD policy does not currently allow an AP')
            iface, borrow, band = self.ap_target()
            self.validate_ap(iface)
            if borrow and band != '5':
                print(f'WARNING: No 5 GHz mesh role. Borrowing first mesh interface {iface}.',
                      file=sys.stderr)
            if not EudSsid(self.conf).write_hostapd(self, retarget=True):
                raise ValueError('EUD Wi-Fi requires a name and a local password')
            parent = self.mesh_parent()
            if parent:
                freq = self.mesh_frequency(parent)
                wifi = WifiUplink(self)
                wifi.create_ap(text(self.sysnet / parent / 'phy80211/name'))
                self.record_ap(iface)
                # A pause can now cancel this job, even during startup.
                if self.mesh_frequency(parent) != freq or not self.ap_wanted(
                        self.settings()):
                    raise ValueError('Mesh or hotspot policy changed')
                wifi.write_ap_channel(freq)
                return {'mode': 'mesh-ap', 'changed': True}
            if uplink_owned(iface, self.roles):
                WifiUplink(self).prepare_shared_ap()
                self.record_ap(iface)
                return {'mode': 'shared-ap', 'changed': False}
            if self.active('hostapd.service'):
                return {'mode': 'ap', 'changed': False}
            before = self.snapshot([self.ap_file, self.borrow_file])
            if borrow:
                self.borrow_file.parent.mkdir(mode=0o755, exist_ok=True)
                atomic_write(self.borrow_file, f'{iface} {band}\n', mode=0o644)
            try:
                self.command(['/usr/local/bin/unblock-wifi-rfkill.sh'], timeout=5)
                # The marker fences new jobs. Stop and wait for any supplicant
                # already starting before handing this PHY to hostapd.
                self.command(['systemctl', 'stop', f'wpa_supplicant@{iface}.service'], timeout=20)
                if self.attached(iface):
                    self.command(['batctl', 'if', 'del', iface])
                self.command(['ip', 'link', 'set', iface, 'down'])
                self.command(['ip', 'link', 'set', iface, 'nomaster'])
                if borrow:
                    self.ap_network(iface, borrowed=True)
                self.command(['iw', 'dev', iface, 'set', 'type', 'managed'])
                self.command(['ip', 'link', 'set', iface, 'up'])
                self.record_ap(iface)
            except Exception:
                if borrow and before[self.borrow_file] is None:
                    self.ap_network(iface, borrowed=False)
                    self.restore(before)
                    old = re.search(r'^\s*frequency=(\d+)\s*$',
                                    text(self.wpa / f'wpa_supplicant-{iface}.conf'), re.M)
                    if old and not self.disabled(iface):
                        self.start_mesh(iface, int(old[1]))
                raise
            return {'mode': 'ap', 'changed': True}


def pause_mesh_ap(iface):
    """Release the channel before a fresh mesh join, even under caller locks."""
    from manet_wifi_uplink import AP_VIF
    radio = Transition()
    if active_ap(radio.run) == AP_VIF and iface == radio.mesh_parent():
        # Stop cancels any pending start. Never wait for the startup locks.
        radio.command(['systemctl', 'stop', 'hostapd.service'], timeout=25)


def main():
    """Run the requested role or power action and print change details."""
    transition = Transition()
    if len(sys.argv) == 3 and sys.argv[1] == 'pause':
        pause_mesh_ap(sys.argv[2])
        return
    if sys.argv[1:] == ['target']:
        from manet_eud_ap import EudSsid
        if EudSsid(transition.conf).credentials():
            # Cable policy can change without a wireless link event.
            if transition.mesh_parent():
                marker = transition.run / 'manet-wifi-uplink/ap-event'
                if marker.parent.is_dir():
                    marker.touch()
            print(transition.ap_target()[0])
        return
    if sys.argv[1:] == ['mesh']:
        result = transition.to_mesh()
    elif sys.argv[1:] == ['prepare-ap']:
        result = transition.prepare_ap()
    elif sys.argv[1:] == ['ap-power']:
        result = transition.ap_power()
    elif sys.argv[1:] == ['ap-power-post-start']:
        try:
            result = transition.ap_power()
        except Exception as error:
            # The EUD range cap is a preference, not a prerequisite for AP
            # availability. Keep hostapd up. The standalone policy action
            # still fails visibly and reconciliation retries it.
            print(f'WARNING: AP TX power cap failed: {error}', file=sys.stderr)
            result = {'mode': 'ap-power', 'changed': False, 'warning': str(error)}
    else:
        raise ValueError('usage: manet_ap_mesh.py {target|mesh|prepare-ap|ap-power|ap-power-post-start}')
    if sys.argv[1:] != ['ap-power'] or result.get('changed'):
        print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'manet_ap_mesh.py: {error}', file=sys.stderr)
        sys.exit(1)
