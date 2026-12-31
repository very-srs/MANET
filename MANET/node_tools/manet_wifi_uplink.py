#!/usr/bin/env python3
"""Local built-in Wi-Fi client ownership, discovery and shared AP following."""

import argparse
import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

from manet_ap_mesh import (Transition, active_ap, borrowed_radio, locked, radar_backup,
                           read_json, text)
from manet_config_io import atomic_write, load_kv_file, rewrite_keys, supplicant_string
from manet_dfs import dfs_states
from manet_wifi_events import UplinkEvents
from manet_wifi_saved import SavedNetworks, network_key

AP_VIF = 'manetap'
DFS_FOLLOW_CAP = Path('/sys/module/cfg80211/parameters/dfs_follow_ap_v1')
DFS_FOLLOW_MARKER = '2.10-manet-dfs-follow-v1'
DFS_FAILURE_REASON = ('EUD hotspot off: DFS follower startup failed. The Wi-Fi '
                      'uplink can stay connected. Reconnect the uplink to retry.')
# The MT7916 mesh radios, each limited to one band.
BANDS = {'wlan0': '2.4', 'wlan1': '5'}
# The board's own Wi-Fi, pinned to wlan3 by radio-setup. It is never a mesh
# radio, so using it as the uplink leaves every mesh band in place.
ONBOARD = 'wlan3'
RADIOS = (*BANDS, ONBOARD)
DRIVERS = {'wlan0': 'mt7915e', 'wlan1': 'mt7915e', ONBOARD: 'brcmfmac'}
# What the onboard radio's phone hotspot does while that radio is the uplink:
# move to the MT7916 5 GHz radio, stay off, or share the onboard chip.
HOTSPOT_MODES = ('move', 'off', 'share')
# Broadcom firmware has been reported to crash running a hotspot and a client
# together. Sharing stays hidden until it passes a hardware test.
ONBOARD_SHARE = False
DFS_AP_REASON = ('EUD hotspot off: the upstream uses a DFS channel. '
                 'The Wi-Fi uplink can stay connected. Use Ethernet or '
                 'another node for access, or choose a non-DFS upstream.')
SAFETY_INTERVAL = 120
RECOVERY_INTERVAL = 3
# Passive dwell per channel in TU (mac80211 applies it as ms). The default
# is HZ/9, 108 ms at HZ=250, barely one 102.4 TU beacon interval. 250 hears
# at least two beacons, so one lost beacon does not hide a network.
PRESENCE_DWELL = 250
# Seconds a heard network has to complete association and key handshake.
JOIN_WINDOW = 30
# Seconds a running client has to reconnect by itself. A full reset of the
# MT7916 takes about 6 s, two in a row about 11 s.
RECONNECT_WINDOW = 15
# Presence results that hand the band back until the next boot or Connect.
GAVE_UP = ('not-found', 'ap-changed', 'join-failed')


OWN_HOTSPOT_REASON = "This network is one of this mesh's own hotspots and cannot be used as an uplink"


def is_mesh_hotspot(ssid, settings=None):
    """Match the configured EUD stem literally and its lowercase MAC suffix."""
    if settings is None:
        settings = load_kv_file(os.environ.get('MANET_MESH_CONF', '/etc/mesh.conf'))
    prefix = settings.get('lan_ap_ssid')
    return bool(isinstance(ssid, str) and prefix and
                re.fullmatch(re.escape(prefix) + r'-[0-9a-f]{4}', ssid))


def reject_mesh_hotspot(ssid, settings=None):
    """Reject both typed credentials and replayed scan selections."""
    if is_mesh_hotspot(ssid, settings):
        raise ValueError(OWN_HOTSPOT_REASON)


def uplink_profile_allowed(iface):
    """Gate gateway qualification even before the client watcher cleans up."""
    if iface not in RADIOS:
        return False
    path = Path(os.environ.get('MANET_WIFI_UPLINK_CONFIG', '/etc/manet/wifi-uplink.json'))
    profile = json.loads(text(path, '{}'))
    if profile.get('iface', profile.get('blocked_iface')) != iface:
        return True
    return not is_mesh_hotspot(profile.get('ssid', profile.get('blocked_ssid')))


def uplink_owner(roles=None):
    """Return the reserved physical radio, even before its client associates."""
    roles = Path(roles or os.environ.get('MANET_IFACE_STATE_DIR', '/var/lib'))
    value = text(roles / 'wifi_uplink_if')
    return value if value in RADIOS else ''


def uplink_owned(iface, roles=None):
    """Exclude the physical client and its AP VIF from mesh operations."""
    owner = uplink_owner(roles)
    return bool(owner and iface in (owner, AP_VIF))


def frequency_channel(freq):
    """Convert supported 2.4/5 GHz primary MHz to an IEEE channel."""
    if freq == 2484:
        return 14
    if 2412 <= freq <= 2472 and (freq - 2407) % 5 == 0:
        return (freq - 2407) // 5
    if 5180 <= freq <= 5885 and freq % 5 == 0:
        return (freq - 5000) // 5
    raise ValueError('Unsupported upstream frequency')


def scan_records(output, settings=None):
    """Parse iw BSS records, keeping SSIDs literal and unsupported auth visible."""
    if settings is None:
        settings = load_kv_file(os.environ.get('MANET_MESH_CONF', '/etc/mesh.conf'))
    records = []
    for block in re.split(r'^BSS ', output, flags=re.M)[1:]:
        mac = re.match(r'([0-9a-fA-F:]{17})\b', block)
        freq = re.search(r'^\s*freq: (\d+)', block, re.M)
        signal = re.search(r'^\s*signal: (-?[\d.]+)', block, re.M)
        ssid = re.search(r'^[ \t]*SSID: ?(.*)$', block, re.M)
        if not mac or not freq or not signal or not ssid:
            continue
        mhz = int(freq[1])
        try:
            channel = frequency_channel(mhz)
        except ValueError:
            continue
        # iw escapes backslashes, edge spaces and non-printable bytes as \xNN.
        # Decode once, keeping invalid UTF-8/control bytes visible but disabled.
        raw = b''.join(bytes.fromhex(part[2:]) if re.fullmatch(r'\\x[0-9a-fA-F]{2}', part)
                       else part.encode() for part in re.split(r'(\\x[0-9a-fA-F]{2})', ssid[1]))
        reason = ''
        try:
            name = raw.decode('utf-8')
            if any(ord(c) < 32 or ord(c) == 127 for c in name):
                name, reason = ssid[1], 'Network name contains unsupported control characters'
        except UnicodeDecodeError:
            name, reason = ssid[1], 'Network name uses unsupported text encoding'
        if is_mesh_hotspot(name, settings):
            continue
        if not raw or not raw.strip(b'\0'):
            name, reason = '', 'Hidden network: its name is not broadcast'
        elif len(raw) > 32:
            reason = 'Network name is too long'
        auth = re.findall(r'Authentication suites: (.*)', block)
        suites = ' '.join(auth)
        if 'SAE' in suites:
            security = 'sae'
        elif 'PSK' in suites and re.search(r'^\s*RSN:', block, re.M):
            security = 'wpa2'
        elif 'Privacy' not in block and not auth:
            security = 'open'
        else:
            security = 'unsupported'
        if security == 'unsupported' and not reason:
            reason = 'This sign-in method is not supported'
        records.append({'ssid': name, 'bssid': mac[1].lower(), 'freq': mhz,
                        'channel': channel, 'signal': float(signal[1]),
                        'security': security, 'selectable': not reason,
                        'reason': reason, 'ssid_hex': raw.hex(),
                        'wpa2_available': bool('PSK' in suites and re.search(r'^\s*RSN:', block, re.M))})
    return sorted(records, key=lambda row: row['signal'], reverse=True)


def validate_profile(value):
    """Accept only local, single-radio personal/open network credentials."""
    if not isinstance(value, dict) or type(value.get('enabled', True)) is not bool:
        raise ValueError('Invalid Wi-Fi uplink request')
    if not value.get('enabled', True):
        return {'enabled': False}
    iface, ssid = value.get('iface'), value.get('ssid')
    password, security = value.get('password', ''), value.get('security')
    freq, bssid = value.get('freq'), value.get('bssid', '')
    hotspot = value.get('hotspot', '')
    if iface not in RADIOS or type(freq) is not int:
        raise ValueError('Choose a radio and a scanned network')
    frequency_channel(freq)
    if iface in BANDS and (freq < 3000) != (iface == 'wlan0'):
        raise ValueError('Upstream band does not match the selected radio')
    # Only the onboard radio can be the provisioned hotspot radio.
    if hotspot not in ('', *HOTSPOT_MODES) or (hotspot and iface != ONBOARD):
        raise ValueError('Invalid phone hotspot choice')
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32:
        raise ValueError('SSID must be 1 to 32 UTF-8 bytes')
    if not isinstance(password, str) or any(c in ssid + password for c in '\r\n\0'):
        raise ValueError('Credentials must occupy one line')
    if not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', bssid):
        raise ValueError('Choose a scanned access point')
    if security not in ('open', 'wpa2', 'sae'):
        raise ValueError('Only open, WPA2 Personal and WPA3 Personal are supported')
    if security != 'open' and not 8 <= len(password.encode()) <= 63:
        raise ValueError('Password must be 8 to 63 UTF-8 bytes')
    profile = dict(enabled=True, iface=iface, ssid=ssid, password=password,
                   security=security, freq=freq, bssid=bssid.lower())
    if hotspot:
        profile['hotspot'] = hotspot
    return profile


def client_config(profile, frequencies, country):
    """Render literal credentials, locking band/BSSID but allowing AP channel moves."""
    if not re.fullmatch(r'[A-Z]{2}', country):
        raise ValueError('Set a two-letter Wi-Fi regulatory domain first')
    lines = ['ctrl_interface=/run/wpa_supplicant', 'country=' + country,
             'network={', '    ssid=' + profile['ssid'].encode().hex(),
             '    bssid=' + profile['bssid'],
             '    freq_list=' + ' '.join(str(f) for f in frequencies)]
    if re.fullmatch('[0-9a-f]{32}', profile.get('save_id', '')):
        lines.append('    id_str="' + profile['save_id'] + '"')
    security = profile['security']
    if security == 'open':
        lines.append('    key_mgmt=NONE')
    elif security == 'wpa2':
        psk = hashlib.pbkdf2_hmac('sha1', profile['password'].encode(),
                                  profile['ssid'].encode(), 4096, 32).hex()
        # ieee80211w=1 (PMF-optional): protect management frames with APs that
        # offer PMF, without refusing APs that do not. WPA3/SAE below requires it.
        lines += ['    key_mgmt=WPA-PSK', '    proto=RSN', '    psk=' + psk,
                  '    ieee80211w=1']
    else:
        # SAE passwords use wpa_supplicant's literal quoted string syntax.
        # Unlike SSID/PSK, sae_password does not accept a hexadecimal string.
        if '"' in profile['password']:
            raise ValueError('WPA3 passwords containing double quotes are unsupported')
        lines += ['    key_mgmt=SAE', '    ieee80211w=2',
                  '    sae_password=' + supplicant_string(profile['password'])]
    return '\n'.join(lines + ['}', ''])


class WifiUplink:
    """Serialize client transitions with AP policy and mesh channel changes."""
    def __init__(self, radio=None):
        self.radio = radio or Transition()
        self.roles, self.run = self.radio.roles, self.radio.run
        self.events_dir = self.run / 'manet-wifi-uplink'
        self.config = Path(os.environ.get('MANET_WIFI_UPLINK_CONFIG', '/etc/manet/wifi-uplink.json'))
        self.saved = self.roles / 'wifi-uplink-restore.json'
        self.status_path = self.run / 'manet-wifi-uplink.json'
        self.scan_path = self.run / 'manet-wifi-scan.json'
        self.repair_path = self.events_dir / 'scan-repair.json'
        # Runtime only: a reboot clears it, so every boot checks again.
        self.presence_path = self.events_dir / 'presence.json'
        self.network = Path(os.environ.get('MANET_NETWORKD_DIR', '/etc/systemd/network'))
        self.hostapd = Path(os.environ.get('MANET_HOSTAPD_CONF', '/etc/hostapd/hostapd.conf'))
        self.lock = self.run / 'manet-wifi-uplink.lock'
        self.mesh_cac_failed = None
        self.mesh_settle = 0
        self.mesh_attempt = None
        self.mesh_reason = ''
        self.mesh_missing = None
        self.mesh_starts = 0
        self.mesh_switching = False
        self.mesh_target = None
        self.defer_ap_until = 0
        self.lost_at = None

    def invoke(self, args, timeout=15, optional=False):
        """Bound subprocesses and never expose their stderr or credential argv."""
        try:
            return self.radio.command(args, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as error:
            if optional:
                return ''
            if args[:2] == ['iw', 'dev'] and 'scan' in args:
                if isinstance(error, subprocess.TimeoutExpired):
                    raise RuntimeError('Wi-Fi scan timed out') from error
                # iw scan has no credential input; its driver reason is safe
                # to display as text. Other commands may carry private data.
                detail = getattr(error, 'stderr', '') or ''
                raise RuntimeError('Wi-Fi scan failed: ' +
                                   (detail.strip()[:300] or
                                    'radio rejected the scan')) from error
            raise RuntimeError('Wi-Fi uplink command failed: ' + args[0]) from error

    def profile(self):
        """Read the private desired profile, treating absence as disabled."""
        value = json.loads(text(self.config, '{"enabled":false}'))
        profile = validate_profile(value)
        if 'save_id' in value:
            profile['save_id'] = value['save_id']
        if not profile['enabled'] and value.get('blocked_ssid'):
            profile['blocked_ssid'] = value['blocked_ssid']
        return profile

    def store(self, path, value):
        """Durably save a private JSON record, including intent before mutation."""
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(value, sort_keys=True) + '\n', mode=0o600)

    def capabilities(self, iface):
        """Require a known uplink radio and parse live channel restrictions.

        Each MT7916 radio keeps to its own band. The onboard radio offers both.
        """
        if iface not in RADIOS:
            raise ValueError('Choose a radio for the uplink')
        driver = (self.radio.sysnet / iface / 'device/driver').resolve().name
        if driver != DRIVERS[iface]:
            raise ValueError('Selected radio is not an MT7916 interface'
                             if iface in BANDS else
                             'Selected radio is not the onboard Wi-Fi')
        phy = text(self.radio.sysnet / iface / 'phy80211/name')
        if not re.fullmatch(r'phy\d+', phy):
            raise ValueError('Radio PHY is unavailable')
        output = self.invoke(['iw', 'phy', phy, 'info'])
        channels = {}
        for line in output.splitlines():
            match = re.search(r'\* (\d+)(?:\.0)? MHz \[(\d+)\](.*)', line)
            if match:
                freq = int(match[1])
                if ((iface in BANDS and (freq < 3000) != (iface == 'wlan0'))
                        or 'disabled' in match[3]):
                    continue
                try:
                    frequency_channel(freq)
                except ValueError:
                    continue
                channels.setdefault(freq, {'dfs': 'radar detection' in match[3],
                    'no_ir': 'no IR' in match[3], 'unavailable': False})
        if any(channel['dfs'] for channel in channels.values()):
            states = dfs_states(self.invoke(['iw', 'phy', phy, 'channels']))
            for freq, channel in channels.items():
                channel['unavailable'] = states.get(freq) == 'unavailable'
        return phy, channels

    def choices(self):
        """Offer present uplink radios and describe their EUD consequences."""
        settings = self.radio.settings()
        eud = settings.get('eud', 'wireless')
        ap = self.hotspot_radio()
        result = []
        for iface in RADIOS:
            try:
                self.capabilities(iface)
                # Shared operation needs the MT7916 5 GHz EUD configuration.
                if iface == 'wlan1' and eud != 'wired' and ap not in ('wlan1', AP_VIF):
                    continue
                choice = {'iface': iface, 'band': BANDS.get(iface, 'onboard'),
                          'shared_ap': iface == 'wlan1' and eud != 'wired'}
                if iface == ONBOARD:
                    choice['hotspot'] = self.hotspot_options()
                result.append(choice)
            except (ValueError, RuntimeError):
                continue
        return result

    def hotspot_radio(self):
        """Return the dedicated radio or normal mesh AP candidate."""
        dedicated = self.radio.dedicated_ap()
        if dedicated:
            return dedicated
        saved = json.loads(text(self.saved, '{}'))
        # An already reserved 5 GHz PHY has no active mesh role. Preserve
        # shared uplink eligibility while reconnecting it after a reboot.
        if saved.get('iface') == 'wlan1' or uplink_owner(self.roles) == 'wlan1':
            return 'wlan1'
        return self.radio.mesh_ap()[0]

    def hotspot_options(self):
        """List the hotspot choices for an onboard uplink, empty if none apply.

        A choice applies only while the onboard radio is the hotspot radio
        and EUD mode can use a hotspot.
        """
        if (self.hotspot_radio() != ONBOARD
                or self.radio.settings().get('eud', 'wireless') == 'wired'):
            return []
        options = []
        if text(self.roles / 'mesh_5_if'):
            options.append('move')
        options.append('off')
        if ONBOARD_SHARE:
            options.append('share')
        return options

    def hotspot_on(self, iface):
        """True when hostapd's radio is this PHY, directly or by the AP VIF."""
        ap = active_ap(self.radio.run)
        if ap == AP_VIF:
            vif = text(self.radio.sysnet / AP_VIF / 'phy80211/name')
            return bool(vif) and vif == text(self.radio.sysnet / iface / 'phy80211/name')
        return ap == iface

    def ap_wanted(self):
        """Follow current wireless/auto EUD policy without acquiring dispatcher locks."""
        return self.radio.ap_wanted(self.radio.settings())

    def ipv4_address(self, iface):
        """Read the client address separately from wireless association."""
        try:
            rows = json.loads(self.invoke(
                ['ip', '-4', '-j', 'addr', 'show', 'dev', iface],
                optional=True))
            return next((a['local'] for row in rows
                         for a in row.get('addr_info', [])
                         if a.get('family') == 'inet'), '')
        except (ValueError, KeyError, TypeError):
            return ''

    def read_status(self):
        """Return public local state without credentials or recovery data."""
        profile = self.profile()
        status = json.loads(text(self.status_path, '{}'))
        gave_up = self.gave_up(profile)
        address = (self.ipv4_address(profile['iface'])
                   if profile['enabled'] and not gave_up else '')
        if status.get('state') in ('connected', 'waiting-address'):
            status['state'] = 'connected' if address else 'waiting-address'
        status.update(enabled=profile['enabled'], iface=profile.get('iface', ''),
                      ssid=profile.get('ssid', ''), bssid=profile.get('bssid', ''),
                      security=profile.get('security', ''), choices=self.choices(), ip=address,
                      gateway=bool(profile['enabled'] and not gave_up
                                   and self.radio.gateway.exists()
                                   and text(self.run / 'upstream_iface') == profile['iface']),
                      hotspot=profile.get('hotspot', ''),
                      # What the hotspot is doing now: 'vif', 'move', 'off' or ''.
                      hotspot_now=json.loads(text(self.saved, '{}')).get('hotspot', '')
                      if profile['enabled'] and not gave_up else '')
        if status['hotspot_now'] == 'none':
            status['hotspot_now'] = ''
        status.pop('candidate', None)
        if gave_up:
            record = self.presence()
            status.update(state=record['result'], connected=False)
            if 'candidate' in record:
                status['candidate'] = record['candidate']
        if profile.get('blocked_ssid') or is_mesh_hotspot(profile.get('ssid'), self.radio.settings()):
            status.update(enabled=False, connected=False, gateway=False, ip='',
                          state='blocked', error=OWN_HOTSPOT_REASON,
                          ssid=profile.get('blocked_ssid', profile.get('ssid', '')))
        status['scan'] = self.saved_scan()
        status['saved_networks'] = SavedNetworks().public()
        return status

    def publish(self, state, **values):
        """Record watcher progress for the admin UI."""
        self.store(self.status_path, dict(state=state, **values))

    def shared(self):
        """Identify the virtual EUD AP associated with the active client."""
        return self.radio.ap_target() == (AP_VIF, False, '')

    def ap_status(self, timeout=15):
        """Read hostapd state, including DFS CAC, without relying on carrier."""
        output = self.invoke(['hostapd_cli', '-s', str(self.run), '-i', AP_VIF,
                              'status'], timeout=timeout, optional=True)
        return dict(line.split('=', 1) for line in output.splitlines() if '=' in line)

    def dfs_follow_supported(self):
        """Require the loaded kernel opt-in and the paired hostapd protocol."""
        if text(DFS_FOLLOW_CAP) != 'Y':
            return False
        try:
            output = self.radio.command(['/usr/sbin/hostapd', '-v'], timeout=3)
        except subprocess.CalledProcessError as error:
            # hostapd 2.10 deliberately exits 1 after printing its version.
            if error.returncode != 1:
                return False
            output = (error.stdout or '') + (error.stderr or '')
        except (OSError, subprocess.SubprocessError):
            return False
        return DFS_FOLLOW_MARKER in output

    def prepare_shared_ap(self):
        """Validate shared AP start without downing or retyping the client PHY."""
        if not self.shared() or not (self.radio.sysnet / AP_VIF).exists():
            raise ValueError('Shared AP is not ready')
        owner = uplink_owner(self.roles)
        # Starts from policy/watchdogs must recheck the station, since its
        # channel can change between watcher passes.
        link = self.invoke(['iw', 'dev', owner, 'link'], optional=True)
        match = re.search(r'^\s*freq: (\d+)', link, re.M)
        if not match:
            raise ValueError('Waiting for upstream association before '
                             'starting the EUD AP')
        freq = int(match[1])
        _, channels = self.capabilities(owner)
        channel = channels.get(freq)
        if not channel or channel['unavailable']:
            raise ValueError('Upstream channel is unavailable for the EUD AP')
        if channel['dfs']:
            # The DFS follower is built for the MT7916 only.
            if owner != 'wlan1' or not self.dfs_follow_supported():
                raise ValueError(DFS_AP_REASON)
            prior = json.loads(text(self.status_path, '{}'))
            if prior.get('dfs_failed_freq') == freq:
                raise ValueError(DFS_FAILURE_REASON)
        if channel['no_ir']:
            raise ValueError('Upstream channel is unavailable for the EUD AP')
        self.write_ap_channel(freq, dfs_follow=channel['dfs'])

    def mesh_he(self, parent):
        """MT7916 exposes both bands through its primary PCI function."""
        device = self.radio.sysnet / parent / 'device'
        return ((device / 'driver').resolve().name == 'mt7915e'
                and text(device / 'device') == '0x7906')

    def write_ap_channel(self, freq, *, dfs_follow=False):
        """Set HT20, enabling the paired follower mode only for the shared DFS AP."""
        five = freq > 3000
        values = {'interface': AP_VIF, 'channel': str(frequency_channel(freq)),
                  'hw_mode': 'a' if five else 'g', 'ieee80211d': '1',
                  'ieee80211h': '1' if five else '0',
                  # radio-setup enables 802.11ac for a dual-band onboard
                  # radio. hostapd refuses it in 2.4 GHz mode.
                  **({} if five else {'ieee80211ac': '0'}),
                  'ctrl_interface': '/run/hostapd', 'ht_capab': '',
                  'vht_oper_chwidth': '0', 'vht_oper_centr_freq_seg0_idx': '0'}
        # The same VIF can move between mesh and upstream service.
        source = re.sub(r'^(dfs_follow_station|chanlist|ieee80211ax)=.*\n?',
                        '', self.hostapd.read_text(), flags=re.M)
        parent = self.radio.mesh_parent()
        if parent:
            # After radar hostapd announces a move by itself, to a channel
            # of this list: the backup that the mesh moves to as well.
            backup = radar_backup(self.run, freq)
            values['chanlist'] = str(frequency_channel(backup or freq))
            values['beacon_int'] = '100'
            if five and self.mesh_he(parent):
                values['ieee80211ax'] = '1'
        if dfs_follow:
            values['dfs_follow_station'] = '1'
        # Write the AP in the current PMF format: keep an explicit live value,
        # else default PMF-optional (the EUD AP is WPA2).
        values['ieee80211w'] = load_kv_file(self.hostapd).get('ieee80211w') or '1'
        atomic_write(self.hostapd, rewrite_keys(source, values))

    def withdraw(self, iface):
        """Remove only this PHY from mesh role files under the channel lock."""
        self.radio.set_roles(iface)
        atomic_write(self.roles / 'wifi_uplink_if', iface + '\n', mode=0o644)

    def activation_plan(self, profile):
        """Check activation preconditions before any radio change.

        Returns the PHY, its channels, what happens to the EUD hotspot, and
        the rendered client configuration. The hotspot handling is 'vif'
        (an AP VIF shares the PHY), 'move', 'off' or 'none'.
        """
        reject_mesh_hotspot(profile['ssid'], self.radio.settings())
        iface = profile['iface']
        phy, channels = self.capabilities(iface)
        choice = next((row for row in self.choices() if row['iface'] == iface), None)
        if choice is None:
            raise ValueError('Radio is unavailable in this EUD mode')
        if profile['freq'] not in channels:
            raise ValueError('Selected channel is disabled on this radio')
        settings = self.radio.settings()
        if iface == ONBOARD:
            # A BSSID belongs to one band. Keeping to it matches the MT7916
            # radios and keeps a dual-band router's other BSSID from looking
            # like a changed access point.
            channels = {freq: row for freq, row in channels.items()
                        if (freq < 3000) == (profile['freq'] < 3000)}
            options = choice['hotspot']
            mode = profile.get('hotspot', '')
            if options and mode not in options:
                raise ValueError('Choose what the phone hotspot does while connected')
            handling = ({'move': 'move', 'off': 'off', 'share': 'vif'}[mode]
                        if options else 'none')
            taken = set()
        else:
            handling = 'vif' if iface == 'wlan1' and settings.get('eud') != 'wired' else 'none'
            taken = {iface}
        if taken:
            members = self.invoke(['batctl', 'if'])
            survivors = set(re.findall(r'^(\S+):\s+active', members, re.M)) - taken
            # Without a 5 GHz mesh the hotspot takes another mesh radio.
            if (iface == 'wlan0' and settings.get('eud') != 'wired' and
                    self.radio.ap_target()[1]):
                survivors &= set(text(self.roles / 'halow_if').split())
            if not survivors:
                raise ValueError('A working mesh radio must remain after enabling the uplink')
        rendered = client_config(profile, sorted(channels), settings.get('regulatory_domain', ''))
        return phy, channels, handling, rendered

    def activate(self, profile):
        """Reserve the PHY, configure DHCP and start its dedicated client."""
        iface = profile['iface']
        phy, _, handling, rendered = self.activation_plan(profile)
        if not self.saved.exists():
            self.store(self.saved, {'iface': iface,
                'no_mesh_if': text(self.roles / 'no_mesh_if'),
                'shared': handling == 'vif',
                'hotspot': handling})
        if handling in ('vif', 'off') or self.hotspot_on(iface):
            self.invoke(['systemctl', 'stop', 'hostapd.service'], timeout=30)
            self.radio.record_ap()
        with locked(self.radio.channel_lock):
            self.withdraw(iface)
            if borrowed_radio(self.radio.run)[0] == iface:
                self.radio.clear_borrow(iface)
            self.invoke(['systemctl', 'stop', f'wpa_supplicant@{iface}.service'], timeout=30)
            if self.radio.attached(iface):
                self.invoke(['batctl', 'if', 'del', iface])
            self.invoke(['ip', 'link', 'set', iface, 'down'])
            self.invoke(['ip', 'link', 'set', iface, 'nomaster'])
            self.invoke(['iw', 'dev', iface, 'set', 'type', 'managed'])
            self.invoke(['iw', 'phy', phy, 'set', 'txpower', 'auto'])
            self.invoke(['ip', 'link', 'set', iface, 'mtu', '1500'])
            self.invoke(['ip', 'link', 'set', iface, 'up'])
            self.radio.wpa.mkdir(parents=True, exist_ok=True)
            target = self.radio.wpa / f'wpa_supplicant-{iface}-uplink.conf'
            atomic_write(target, rendered, mode=0o600)
            # Avahi serves the first no_mesh_if entry. A radio on the house
            # network must not be in it.
            nonmesh = set(text(self.roles / 'no_mesh_if').split()) - {iface}
            if handling == 'vif':
                self.create_ap(phy)
                nonmesh |= {AP_VIF}
            if handling in ('vif', 'move'):
                from manet_eud_ap import EudSsid
                EudSsid(self.radio.conf, hostapd=self.hostapd).write_hostapd(self.radio, retarget=True)
            if handling == 'vif' or iface == ONBOARD:
                atomic_write(self.roles / 'no_mesh_if', '\n'.join(sorted(nonmesh)) + '\n')
            if iface == ONBOARD:
                # Rewrite Avahi's interfaces before the client gets a house
                # address, not at the next IP manager pass. Without that the
                # client does not start: the watcher and callers retry.
                self.invoke(['/usr/local/bin/manet-dhcp-isolation.py', 'ensure'],
                            timeout=30, optional=True)
                if self.avahi_serves(iface):
                    raise RuntimeError('Radio transition busy; retry shortly')
            self.network.mkdir(parents=True, exist_ok=True)
            atomic_write(self.network / f'05-{iface}-wifi-uplink.network',
                f'[Match]\nName={iface}\n[Link]\nRequiredForOnline=no\nMTUBytes=1500\n'
                '[Network]\nDHCP=ipv4\nIPv6AcceptRA=yes\nBridge=\n'
                '[DHCPv4]\nUseDNS=no\nUseDomains=no\nRoutesToDNS=no\nRequestOptions=6 15 119\n'
                'UseRoutes=yes\nRouteMetric=1024\n[IPv6AcceptRA]\n'
                'UseDNS=no\nUseDomains=no\n', mode=0o644)
            self.invoke(['networkctl', 'reload'])
            self.invoke(['systemctl', 'restart', f'manet-wifi-client@{iface}.service'], timeout=30)
            self.invoke(['networkctl', 'reconfigure', iface])
        self.publish('connecting', shared_ap=handling == 'vif')

    def ap_address(self, phy):
        """Derive a stable unicast AP MAC, excluding all local addresses."""
        source = next((iface / 'phy80211/macaddress'
                       for iface in self.radio.sysnet.iterdir()
                       if iface.name != AP_VIF and text(iface / 'phy80211/name')
                       == phy), None)
        address = text(source) if source else ''
        if not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', address):
            raise ValueError('Radio PHY address is unavailable')
        octets = bytes.fromhex(address.replace(':', ''))
        first = (octets[0] | 2) & 0xfe
        suffix = int.from_bytes(octets[1:], 'big')
        used = {text(path).lower()
                for path in self.radio.sysnet.glob('*/address')
                if path.parent.name != AP_VIF}
        # Advance only the low 40 bits so local/unicast bits stay fixed.
        # At most len(used) candidates can collide, including br0 and bat0.
        for offset in range(len(used) + 1):
            tail = ((suffix + offset) % (1 << 40)).to_bytes(5, 'big')
            candidate = bytes([first]) + tail
            rendered = ':'.join(f'{byte:02x}' for byte in candidate)
            if rendered not in used:
                return rendered
        raise RuntimeError('No unused local AP address')

    def create_ap(self, phy):
        """Create a locally administered AP VIF without renaming physical radios."""
        if not (self.radio.sysnet / AP_VIF).exists():
            self.invoke(['iw', 'phy', phy, 'interface', 'add', AP_VIF,
                         'type', '__ap', 'addr', self.ap_address(phy)])
        elif text(self.radio.sysnet / AP_VIF / 'phy80211/name') != phy:
            raise ValueError('EUD virtual interface belongs to another PHY')
        else:
            address = self.ap_address(phy)
            if text(self.radio.sysnet / AP_VIF / 'address').lower() != address:
                self.invoke(['ip', 'link', 'set', AP_VIF, 'down'])
                self.invoke(['ip', 'link', 'set', AP_VIF, 'address', address])
        self.network.mkdir(parents=True, exist_ok=True)
        atomic_write(self.network / '05-manetap.network',
                     '[Match]\nName=manetap\n[Link]\nUnmanaged=yes\n'
                     'ActivationPolicy=manual\n', mode=0o644)

    def remove_ap(self):
        """Remove the virtual interface after hostapd releases it."""
        if (self.radio.sysnet / AP_VIF).exists():
            self.invoke(['iw', 'dev', AP_VIF, 'del'])
        path = self.network / '05-manetap.network'
        if path.exists():
            path.unlink(missing_ok=True)

    def avahi_serves(self, iface):
        """True while Avahi may still announce the mesh's services on iface.

        manet-dhcp-isolation.py writes allow-interfaces and clears its restart
        marker only after Avahi restarts. A config without the line allows
        every interface. No config means Avahi is not installed.
        """
        root = Path(os.environ.get('MANET_AVAHI_ROOT', '/'))
        path = root / 'etc/avahi/avahi-daemon.conf'
        if not path.exists():
            return False
        # An empty file leaves Avahi on its defaults: every interface.
        match = re.search(r'^\s*allow-interfaces\s*=(.*)$', text(path), re.M)
        return (match is None or iface in (name.strip() for name in match[1].split(','))
                or (root / 'run/manet-avahi-restart-needed').exists())

    def rejoin_mesh(self, iface):
        """Return a mesh radio to its band on the committed channel.

        The caller holds the channel lock. Disconnect must work during
        agreement, so this reads the existing commitment (or recovery
        anchor) without starting a round or changing agreement state.
        """
        self.radio.set_roles(iface, BANDS[iface])
        if self.radio.disabled(iface):
            return
        acs = self.radio.settings().get('acs', '').lower() in ('y', 'yes', 'true', '1')
        freq, _ = self.radio.select_frequency(iface, BANDS[iface], acs, allow_busy=True)
        conf = self.radio.wpa / f'wpa_supplicant-{iface}.conf'
        atomic_write(conf, self.radio.render_config(self.radio.settings(), freq))
        self.radio.start_mesh(iface, freq)

    def release(self):
        """Stop client ownership and restore current mesh/AP policy on this PHY."""
        saved = json.loads(text(self.saved, '{}'))
        iface = saved.get('iface') or uplink_owner(self.roles)
        if not iface:
            return
        # The client and its password go first. The hotspot and the channel
        # lock can hold up or fail the rest, which the watcher repeats.
        (self.radio.wpa / f'wpa_supplicant-{iface}-uplink.conf').unlink(missing_ok=True)
        self.invoke(['systemctl', 'stop', f'manet-wifi-client@{iface}.service'],
                    timeout=30, optional=True)
        handling = saved.get('hotspot') or ('vif' if saved.get('shared') else 'none')
        if handling != 'none':
            self.invoke(['systemctl', 'stop', 'hostapd.service'], timeout=30)
            self.radio.record_ap()
        with locked(self.radio.channel_lock):
            self.invoke(['systemctl', 'stop', f'manet-wifi-client@{iface}.service'], timeout=30)
            self.invoke(['ip', 'link', 'set', iface, 'down'])
            self.invoke(['ip', 'addr', 'flush', 'dev', iface])
            (self.network / f'05-{iface}-wifi-uplink.network').unlink(missing_ok=True)
            (self.radio.wpa / f'wpa_supplicant-{iface}-uplink.conf').unlink(missing_ok=True)
            if handling in ('vif', 'move'):
                self.remove_ap()
            if saved and (handling == 'vif' or iface == ONBOARD):
                atomic_write(self.roles / 'no_mesh_if', saved.get('no_mesh_if', '') + '\n')
            (self.roles / 'wifi_uplink_if').unlink(missing_ok=True)
            if iface in BANDS:
                self.rejoin_mesh(iface)
            if handling != 'none' or iface == ONBOARD:
                from manet_eud_ap import EudSsid
                EudSsid(self.radio.conf, hostapd=self.hostapd).write_hostapd(self.radio, retarget=True)
            self.invoke(['networkctl', 'reload'])
            self.invoke(['networkctl', 'reconfigure', iface])
        self.saved.unlink(missing_ok=True)
        # AP policy runs after all locks are released by the caller.
        self.publish('disabled')

    def now(self):
        """Return CLOCK_BOOTTIME seconds, which keep counting in suspend."""
        return time.clock_gettime(time.CLOCK_BOOTTIME)

    def presence(self):
        """Read this boot's record of the last saved-network check."""
        return json.loads(text(self.presence_path, '{}'))

    def gave_up(self, profile):
        """True once this boot found the enabled profile's network unusable."""
        record = self.presence()
        return bool(profile['enabled'] and record.get('result') in GAVE_UP
                    and record.get('save_id') == profile.get('save_id', ''))

    def joining(self, profile):
        """True while the profile has a pending join attempt."""
        record = self.presence()
        return (record.get('result') == 'joining'
                and record.get('save_id') == profile.get('save_id', ''))

    def attempt(self, profile):
        """Start the join window for this profile."""
        self.store(self.presence_path, {'save_id': profile.get('save_id', ''),
                                        'result': 'joining', 'at': self.now()})

    def associated(self, iface):
        """Report live station association, independent of DHCP.

        Returns None when iw fails, so a command error is never mistaken
        for a lost connection.
        """
        link = self.invoke(['iw', 'dev', iface, 'link'], optional=True)
        if re.search(r'^\s*freq: \d+', link, re.M):
            return True
        return False if link.startswith('Not connected') else None

    def joined(self, iface):
        """Report a completed join, including any WPA key handshake."""
        output = self.invoke(['wpa_cli', '-i', iface, 'status'], optional=True)
        return 'wpa_state=COMPLETED' in output.splitlines()

    def return_left(self):
        """Seconds a lost client still has to return by itself, or None."""
        if self.lost_at is None:
            return None
        return max(0.0, self.lost_at + RECONNECT_WINDOW - time.monotonic())

    def lost(self, iface):
        """Report a client that lost its link and did not return in time.

        A presence check stops the client, and while the card resets it hears
        nothing. The passes until then keep a shared hotspot off.
        """
        link = self.associated(iface)
        if link:
            self.lost_at = None
        elif link is False and self.lost_at is None:
            self.lost_at = time.monotonic()
        return link is False and self.return_left() == 0

    def scan_rows(self, output, channels):
        """Keep records on this band, disabling radar-unavailable channels."""
        rows = [dict(row, dfs=channels[row['freq']]['dfs'])
                for row in scan_records(output, self.radio.settings())
                if row['freq'] in channels]
        for row in rows:
            if channels[row['freq']]['unavailable']:
                row.update(selectable=False,
                           reason='Channel unavailable after radar detection')
        return rows

    def listen(self, profile):
        """Listen once on the reserved band before starting the client.

        Returns 'present' when the saved access point beacons. Otherwise
        records 'ap-changed' (same name and security, other BSSIDs only)
        or 'not-found' for this boot and returns it. The caller holds the
        client and role locks. The result is also saved as the scan list.
        """
        iface = profile['iface']
        _, channels, handling, _ = self.activation_plan(profile)
        # A moved hotspot keeps serving phones from the other radio.
        if handling == 'vif' or self.hotspot_on(iface):
            self.invoke(['systemctl', 'stop', 'hostapd.service'], timeout=30)
            self.radio.record_ap()
        with locked(self.radio.channel_lock):
            self.withdraw(iface)
            if borrowed_radio(self.radio.run)[0] == iface:
                self.radio.clear_borrow(iface)
            # A running client scans too, and the kernel refuses a second
            # scan with EBUSY.
            self.invoke(['systemctl', 'stop',
                         f'manet-wifi-client@{iface}.service'], timeout=30)
            self.invoke(['systemctl', 'stop',
                         f'wpa_supplicant@{iface}.service'], timeout=30)
            if self.radio.attached(iface):
                self.invoke(['batctl', 'if', 'del', iface])
            self.invoke(['ip', 'link', 'set', iface, 'down'])
            self.invoke(['ip', 'link', 'set', iface, 'nomaster'])
            self.invoke(['iw', 'dev', iface, 'set', 'type', 'managed'])
            self.invoke(['ip', 'link', 'set', iface, 'up'])
            # Passive: the check transmits nothing. Every selectable network
            # broadcasts its name in each beacon. One retry covers a transient
            # refusal. A radio that cannot scan counts as hearing nothing, so
            # the band is never held for a check that cannot run.
            # mac80211 applies the dwell. brcmfmac ignores it and listens for
            # 120 ms, about one beacon, so the onboard radio listens twice.
            args = ['iw', 'dev', iface, 'scan', 'freq', *map(str, sorted(channels))]
            if iface in BANDS:
                args += ['duration', str(PRESENCE_DWELL)]
            outputs = []
            for _ in range(1 if iface in BANDS else 2):
                for attempt in range(2):
                    try:
                        outputs.append(self.invoke(args + ['passive'], timeout=35))
                        break
                    except RuntimeError:
                        if not attempt:
                            time.sleep(1)
        heard = set()
        # Rows are strongest first. Keep one row per access point.
        rows = [row for row in self.scan_rows('\n'.join(outputs), channels)
                if not (row['bssid'] in heard or heard.add(row['bssid']))]
        at = self.now()
        self.store(self.scan_path, {'iface': iface, 'networks': rows, 'at': at})
        named = [row for row in rows if row['ssid'] == profile['ssid']]
        if any(row['bssid'] == profile['bssid'] for row in named):
            return 'present'
        # Rows are strongest first. A different security is a different
        # network, as for saved passwords.
        others = [row for row in named if row['selectable']
                  and row['security'] == profile['security']]
        record = {'save_id': profile.get('save_id', ''), 'at': at,
                  'result': 'ap-changed' if others else 'not-found'}
        if others:
            record['candidate'] = {key: others[0][key] for key in
                                   ('bssid', 'freq', 'channel', 'signal')}
        self.store(self.presence_path, record)
        return record['result']

    def give_up(self):
        """Return the band to its mesh/AP roles until the next boot or Connect.

        The profile stays enabled and saved. The caller holds the client and
        role locks and requests AP/gateway policy after releasing them.
        """
        record = self.presence()
        self.release()
        values = ({'candidate': record['candidate']}
                  if 'candidate' in record else {})
        self.publish(record['result'], connected=False, **values)

    def check_join(self, profile):
        """Give up for this boot when a heard network is not joined in time."""
        if not self.joining(profile):
            return False
        if self.joined(profile['iface']):
            self.presence_path.unlink(missing_ok=True)
            return False
        record = self.presence()
        if self.now() - record.get('at', 0) < JOIN_WINDOW:
            return False
        self.store(self.presence_path, dict(record, result='join-failed'))
        self.give_up()
        return True

    def join_left(self):
        """Seconds until a pending join attempt is judged, or None."""
        record = self.presence()
        if record.get('result') != 'joining':
            return None
        return max(0.0, record.get('at', 0) + JOIN_WINDOW - self.now())

    def disconnect(self, desired):
        """Store the disabled profile, then hand the radio back.

        Storing it first drops the password and keeps the client off through
        a failure, a killed helper or a restart. The watcher starts on the
        profile change and repeats a release that did not finish.
        """
        self.store(self.config, desired)
        self.presence_path.unlink(missing_ok=True)
        try:
            self.release()
        except Exception as error:
            self.publish('releasing')
            raise RuntimeError('Wi-Fi is disconnected, but its radio has not '
                               'returned to normal use yet. The radio keeps '
                               'trying') from error

    def apply(self, desired, old):
        """Replace the profile, restoring the prior one if activation fails.

        The caller holds the client and role locks.
        """
        desired['save_id'] = secrets.token_hex(16)
        if not desired['enabled']:
            self.disconnect(desired)
            return
        try:
            self.release()
            self.store(self.config, desired)
            self.activate(desired)
            self.attempt(desired)
        except Exception as error:
            try:
                self.release()
                self.store(self.config, old)
                if old['enabled'] and not self.gave_up(old):
                    self.activate(old)
                    self.attempt(old)
            except Exception as recovery:
                self.publish('recovery-failed')
                raise RuntimeError('Wi-Fi activation and recovery failed; retry or disconnect') from recovery
            detail = ': ' + str(error) if isinstance(error, ValueError) else ''
            raise RuntimeError('Wi-Fi activation failed' + detail + '; previous profile restored') from error

    def accept_access_point(self):
        """Replace the saved BSSID with the one the last check heard."""
        attempted = False
        try:
            with locked(self.lock), locked(self.radio.role_lock):
                old = self.profile()
                record = self.presence()
                candidate = record.get('candidate') or {}
                if not (old['enabled'] and record.get('result') == 'ap-changed'
                        and record.get('save_id') == old.get('save_id', '')
                        and candidate.get('bssid')):
                    raise ValueError('No new access point is waiting for approval')
                desired = validate_profile(dict(old, bssid=candidate['bssid'],
                                                freq=candidate['freq']))
                attempted = True
                self.apply(desired, old)
                # The password comes from the profile, not a new request, so a
                # network forgotten earlier must not be saved again on success.
                # The watcher cannot observe the join before these locks release.
                SavedNetworks().keep_unsaved(desired, old.get('save_id', ''))
        finally:
            # A failed apply restores the roles but can leave the hotspot
            # stopped. Only the dispatcher starts it, after these locks.
            if attempted:
                self.refresh_policy()
        return self.read_status()

    def set_profile(self, value):
        """Apply a local admin request, restoring the prior profile on failure."""
        credentials = SavedNetworks()
        desired = validate_profile(credentials.resolve(value))
        if desired['enabled']:
            reject_mesh_hotspot(desired['ssid'], self.radio.settings())
        attempted = False
        try:
            with locked(self.lock), locked(self.radio.role_lock):
                old = self.profile()
                if is_mesh_hotspot(old.get('ssid'), self.radio.settings()):
                    old = {'enabled': False, 'blocked_ssid': old['ssid'], 'blocked_iface': old['iface']}
                if desired['enabled']:
                    scans = json.loads(text(self.scan_path, '{}'))
                    age = time.clock_gettime(time.CLOCK_BOOTTIME) - scans.get('at', -1000)
                    matches = [r for r in scans.get('networks', []) if r.get('selectable') and all(
                        desired[k] == r.get(k) for k in ('ssid', 'bssid', 'freq', 'security'))]
                    if scans.get('iface') != desired['iface'] or not 0 <= age <= 300 or not matches:
                        raise ValueError('Scan again and choose a network from the fresh list')
                if desired['enabled']:
                    credentials.public()
                else:
                    try:
                        credentials.public()
                    except (ValueError, OSError):
                        pass
                attempted = True
                self.apply(desired, old)
        finally:
            # A failed apply restores the roles but can leave the hotspot
            # stopped. Only the dispatcher starts it, after these locks.
            if attempted:
                self.refresh_policy()
        return self.read_status()

    def forget_network(self, ssid, security):
        """Remove a saved password and leave that network if it is in use."""
        key = network_key({'ssid': ssid, 'security': security})
        released = False
        try:
            with locked(self.lock), locked(self.radio.role_lock):
                profile = self.profile()
                try:
                    in_use = profile['enabled'] and network_key(profile) == key
                except ValueError:
                    in_use = False   # an open network has no saved password
                # Turn the profile off first. If this stops halfway, the
                # network is still listed and can be forgotten again.
                if in_use:
                    self.store(self.config, {'enabled': False})
                SavedNetworks().forget(ssid, security)
                if in_use:
                    released = True
                    self.apply({'enabled': False}, profile)
        finally:
            if released:
                self.refresh_policy()
        return self.read_status()

    def refresh_policy(self):
        """Request gateway/EUD policy only after releasing every radio lock."""
        self.invoke(['/usr/local/bin/manet-uplink-dispatch.sh', 'reconcile'], timeout=60, optional=True)

    def saved_scan(self):
        """Expose saved scans with boot-clock age, without renewing them."""
        scan = json.loads(text(self.scan_path, '{}'))
        if not scan:
            return None
        settings = self.radio.settings()
        fields = ('ssid', 'ssid_hex', 'bssid', 'freq', 'channel', 'signal',
                  'security', 'selectable', 'reason', 'dfs')
        scan['networks'] = [{k: row[k] for k in fields if k in row}
                            for row in scan.get('networks', [])
                            if not is_mesh_hotspot(row.get('ssid'), settings)]
        SavedNetworks().annotate(scan['networks'])
        age = time.clock_gettime(time.CLOCK_BOOTTIME) - scan['at']
        return dict(scan, age_seconds=max(0, age), fresh=0 <= age <= 300)

    def scan_plan(self, iface, channels=None):
        """Describe interruption using live station and AP state."""
        if channels is None:
            _, channels = self.capabilities(iface)
        was_ap = self.hotspot_on(iface)
        was_ap = was_ap and self.radio.active('hostapd.service')
        keep_ap = False
        if was_ap and self.shared() and iface == uplink_owner(self.roles):
            link = self.invoke(['iw', 'dev', iface, 'link'], optional=True)
            match = re.search(r'^\s*freq: (\d+)', link, re.M)
            ap = self.ap_status()
            channel = channels.get(int(match[1]), {}) if match else {}
            keep_ap = bool(match and channel and
                           not channel.get('unavailable') and
                           ap.get('state') == 'ENABLED' and
                           ap.get('freq') == match[1] and
                           (not channel['dfs'] or
                            (ap.get('dfs_follow_station') == '1' and
                             self.dfs_follow_supported())))
        return {'iface': iface, 'interrupts_ap': bool(was_ap and not keep_ap)}

    def restore_scan_owner(self):
        """Retry interrupted ownership separately from successful observations.

        The caller holds the client and role locks. The mesh config was set
        to live MHz before scanning; a later agreement may have updated it.
        """
        repair = json.loads(text(self.repair_path, '{}'))
        if not repair:
            return
        iface = repair['iface']
        if repair['kind'] == 'mesh':
            with locked(self.radio.channel_lock):
                if (iface in text(self.roles / 'mesh_if').split()
                        and iface != borrowed_radio(self.radio.run)[0] and
                        not uplink_owned(iface, self.roles) and
                        not self.radio.disabled(iface)):
                    config = self.radio.wpa / f'wpa_supplicant-{iface}.conf'
                    match = re.search(r'^\s*frequency=(\d+)',
                                      text(config), re.M)
                    freq = int(match[1]) if match else repair['freq']
                    if not self.radio.healthy(iface, freq):
                        self.radio.start_mesh(iface, freq)
                    elif not self.radio.attached(iface):
                        self.invoke(['batctl', 'if', 'add', iface])
        elif self.ap_wanted():
            if self.shared():
                self.follow_ap(self.profile())
            else:
                self.invoke(['systemctl', 'start', 'hostapd.service'],
                            timeout=45)
        self.repair_path.unlink(missing_ok=True)
        scan = json.loads(text(self.scan_path, '{}'))
        if scan.get('at') == repair.get('at') and 'warning' in scan:
            scan.pop('warning')
            self.store(self.scan_path, scan)

    def scan_warning(self, error):
        """Keep public restore diagnostics free of subprocess arguments."""
        detail = (str(error) if isinstance(error, (ValueError, RuntimeError))
                  else 'Radio restore command failed')
        repair = json.loads(text(self.repair_path, '{}'))
        owner = 'Mesh' if repair.get('kind') == 'mesh' else 'Phone hotspot'
        return f'{owner} restore pending: {detail}. Retrying automatically.'

    def discover(self, iface, *, allow_ap_stop=True):
        """Keep a supported shared AP serving and retain scans across repair."""
        with locked(self.lock), locked(self.radio.role_lock):
            # A pending repair may start an AP. Observe interruption only
            # after it finishes, while still holding the ownership locks.
            self.restore_scan_owner()
            _, channels = self.capabilities(iface)
            plan = self.scan_plan(iface, channels)
            if plan['interrupts_ap'] and not allow_ap_stop:
                raise ValueError('Scan would disconnect phones on this '
                                 'hotspot for about 15 seconds. '
                                 'Confirm and scan again.')
            owner = uplink_owner(self.roles)
            was_mesh = (iface in text(self.roles / 'mesh_if').split()
                        and iface != borrowed_radio(self.radio.run)[0])
            result = None
            try:
                if plan['interrupts_ap']:
                    self.store(self.repair_path,
                               {'iface': iface, 'kind': 'ap'})
                    self.invoke(['systemctl', 'stop', 'hostapd.service'],
                                timeout=30)
                with locked(self.radio.channel_lock):
                    if was_mesh:
                        config = (self.radio.wpa /
                                  f'wpa_supplicant-{iface}.conf')
                        live = re.search(r'channel.*\((\d+) MHz\)',
                                         self.radio.radio_info(iface))
                        if live:
                            freq = int(live[1])
                        else:
                            acs = self.radio.settings().get('acs', '').lower()
                            freq, _ = self.radio.select_frequency(
                                iface, BANDS[iface],
                                acs in ('y', 'yes', '1', 'true'),
                                allow_busy=True)
                        # start_mesh reads this file. A stale frequency here
                        # otherwise defeats a correct readiness target.
                        source = text(config)
                        if re.search(r'^\s*frequency=\d+', source, re.M):
                            source = re.sub(r'^(\s*frequency=)\d+',
                                            lambda m: m[1] + str(freq),
                                            source, flags=re.M)
                        else:
                            source = self.radio.render_config(
                                self.radio.settings(), freq)
                        atomic_write(config, source + '\n')
                        self.store(self.repair_path, {'iface': iface,
                                   'kind': 'mesh', 'freq': freq})
                        self.invoke(['systemctl', 'stop',
                                     f'wpa_supplicant@{iface}.service'],
                                    timeout=30)
                        if self.radio.attached(iface):
                            self.invoke(['batctl', 'if', 'del', iface])
                    if owner != iface:
                        self.invoke(['ip', 'link', 'set', iface, 'down'])
                        self.invoke(['ip', 'link', 'set', iface, 'nomaster'])
                        self.invoke(['iw', 'dev', iface, 'set', 'type',
                                     'managed'])
                        self.invoke(['ip', 'link', 'set', iface, 'up'])
                    output = self.invoke(['iw', 'dev', iface, 'scan', 'freq',
                                          *map(str, sorted(channels)),
                                          'passive'], timeout=35)
                    rows = self.scan_rows(output, channels)
                    result = {'iface': iface, 'networks': rows,
                              'at': time.clock_gettime(time.CLOCK_BOOTTIME)}
                    # Save before any restart can fail or lose the browser.
                    self.store(self.scan_path, result)
                    if self.repair_path.exists():
                        repair = json.loads(self.repair_path.read_text())
                        self.store(self.repair_path,
                                   dict(repair, at=result['at']))
            finally:
                try:
                    self.restore_scan_owner()
                    profile = self.profile()
                    if profile['enabled'] and not self.gave_up(profile):
                        self.follow_ap(profile)
                except (ValueError, RuntimeError, OSError,
                        subprocess.SubprocessError) as error:
                    if result is not None:
                        if not self.repair_path.exists() and self.shared():
                            self.store(self.repair_path, {'iface': uplink_owner(self.roles),
                                       'kind': 'ap', 'at': result['at']})
                        result['warning'] = self.scan_warning(error)
                        self.store(self.scan_path, result)
                    # An unsuccessful scan keeps its original exception.
                    # The repair record and watcher own restoration retries.
        return self.saved_scan()

    def station_control(self, iface, action):
        """Require supplicant acknowledgement before relying on quiet/reconnect state."""
        result = self.invoke(['wpa_cli', '-s', str(self.run), '-i', iface, action])
        if 'OK' not in result.splitlines():
            raise RuntimeError('Wi-Fi client did not acknowledge ' + action)

    def follow_ap(self, profile):
        """Follow live station MHz with bounded starts and no local DFS CAC."""
        iface = profile['iface']
        link = self.invoke(['iw', 'dev', iface, 'link'], optional=True)
        match = re.search(r'^\s*freq: (\d+)', link, re.M)
        if match and profile.get('save_id'):
            output = self.invoke(['wpa_cli', '-i', iface, 'status'], optional=True)
            status = dict(line.split('=', 1) for line in output.splitlines() if '=' in line)
            try:
                SavedNetworks().observe(profile, status)
            except (ValueError, OSError):
                # Keep following the upstream even if persistence needs retry.
                pass
        prior = json.loads(text(self.status_path, '{}'))
        if match and self.lost_at is not None:
            # The client returned between lost() and this reading.
            self.lost_at = None
            prior.pop('dfs_failed_freq', None)
            prior.pop('dfs_attempts', None)
        associated_state = ('connected' if match and self.ipv4_address(iface)
                            else 'waiting-address')
        if not self.shared():
            self.publish(associated_state if match else 'connecting',
                         connected=bool(match),
                         freq=int(match[1]) if match else None)
            return
        ap = self.ap_status()
        if not match:
            # AP and STA cannot use different channel contexts. On loss,
            # release even an old CAC/reconnect wait before asking for a scan.
            if ap.get('state') or self.radio.active('hostapd.service'):
                self.invoke(['systemctl', 'stop', 'hostapd.service'],
                            timeout=30)
            self.station_control(iface, 'reconnect')
            self.publish('connecting', shared_ap=True, connected=False)
            return
        freq = int(match[1])
        _, channels = self.capabilities(iface)
        allowed = channels.get(freq)
        # The DFS follower is built for the MT7916 only.
        follower = bool(allowed and allowed['dfs'] and iface == 'wlan1' and
                        self.dfs_follow_supported())
        ap_channel = channels.get(int(ap.get('freq') or 0), {})
        configured_follow = ap.get('dfs_follow_station') == '1'
        # Release old CAC/radar contexts, including post-CAC state. A new
        # follower unexpectedly entering CAC is a failure, never a retry loop.
        unexpected_cac = ap.get('state') == 'DFS' and configured_follow
        if (ap.get('state') == 'DFS' or
                (ap_channel.get('dfs') and not (follower and configured_follow))):
            self.invoke(['systemctl', 'stop', 'hostapd.service'], timeout=30)
            ap = {}
        if not allowed or allowed['unavailable'] or (allowed['no_ir'] and not allowed['dfs']):
            self.invoke(['systemctl', 'stop', 'hostapd.service'], timeout=30)
            self.publish('ap-channel-unavailable', freq=freq, connected=True, shared_ap=True)
            return
        if allowed['dfs'] and not follower:
            # Missing/disabled kernel support or stock hostapd: retain 012c's
            # bounded fallback, without disconnecting the upstream.
            if ap.get('state') or self.radio.active('hostapd.service'):
                self.invoke(['systemctl', 'stop', 'hostapd.service'],
                            timeout=30)
            self.publish(associated_state, freq=freq, connected=True,
                         shared_ap=True, ap_blocked='dfs-upstream',
                         ap_reason=DFS_AP_REASON)
            return
        if follower and (unexpected_cac or prior.get('dfs_failed_freq') == freq):
            self.invoke(['systemctl', 'stop', 'hostapd.service'], timeout=30)
            self.publish(associated_state, freq=freq, connected=True,
                         shared_ap=True, ap_blocked='dfs-start-failed',
                         ap_reason=DFS_FAILURE_REASON, dfs_failed_freq=freq)
            return
        if not self.ap_wanted():
            if ap.get('state') or self.radio.active('hostapd.service'):
                self.invoke(['systemctl', 'stop', 'hostapd.service'], timeout=30)
            self.publish(associated_state, freq=freq, connected=True,
                         shared_ap=True)
            return
        if ap.get('state') == 'ENABLED' and ap.get('freq') == str(freq):
            self.publish(associated_state, freq=freq, connected=True,
                         shared_ap=True, dfs_follow=follower)
            return
        if time.monotonic() < self.defer_ap_until:
            # The kernel revokes a DFS follower during the upstream CSA
            # countdown. Wait for completion before spending a start attempt.
            # A missing completion gets a bounded live check after three seconds.
            self.publish('ap-starting', freq=freq, connected=True, shared_ap=True,
                         dfs_attempts=prior.get('dfs_attempts', 0))
            return
        attempts = (prior.get('dfs_attempts', 0)
                    if prior.get('freq') == freq else 0)
        if follower and attempts >= 3:
            self.invoke(['systemctl', 'stop', 'hostapd.service'], timeout=30)
            self.publish(associated_state, freq=freq, connected=True,
                         shared_ap=True, ap_blocked='dfs-start-failed',
                         ap_reason=DFS_FAILURE_REASON, dfs_failed_freq=freq)
            return
        self.publish('ap-starting', freq=freq, connected=True, shared_ap=True,
                     dfs_attempts=attempts + 1 if follower else 0)
        with locked(self.radio.channel_lock):
            self.write_ap_channel(freq, dfs_follow=follower)
        # Non-DFS CSA is preferred. An OK is only acceptance: verify next pass.
        # brcmfmac hotspots cannot switch channel, so the onboard one restarts.
        if (ap.get('state') == 'ENABLED' and iface in BANDS and not follower
                and not ap_channel.get('dfs')):
            result = self.invoke(['hostapd_cli', '-s', str(self.run), '-i', AP_VIF, 'chan_switch', '5', str(freq),
                                  'bandwidth=20', f'center_freq1={freq}', 'ht'], optional=True)
            if 'OK' in result.splitlines() and prior.get('state') != 'ap-starting':
                return
        self.invoke(['systemctl', 'stop', 'hostapd.service'], timeout=30)
        self.invoke(['systemctl', 'start', 'hostapd.service'], timeout=45)

    def reserve_profile(self):
        """Withdraw saved client roles before setup starts the remaining mesh radios."""
        with locked(self.lock), locked(self.radio.role_lock), locked(self.radio.channel_lock):
            profile = self.profile()
            if (profile['enabled'] and not self.gave_up(profile)
                    and not is_mesh_hotspot(profile['ssid'], self.radio.settings())):
                self.withdraw(profile['iface'])

    def reconcile(self, *, disconnected=False):
        """Recover saved ownership and follow events using live radio state.

        The client starts only after listen() hears the saved access point:
        at boot, after a client exit, and when a completed join loses its
        association and does not return by itself. Otherwise the band goes back to mesh/AP use.
        """
        blocked = released = False
        with locked(self.lock), locked(self.radio.role_lock):
            profile = self.profile()
            if profile['enabled'] and is_mesh_hotspot(profile['ssid'], self.radio.settings()):
                # Persist disabled intent before cleanup, so a partial restore
                # can retry without ever reconnecting the rejected network.
                self.store(self.config, {'enabled': False, 'blocked_ssid': profile['ssid'],
                                         'blocked_iface': profile['iface']})
                blocked = True
            if not self.profile()['enabled']:
                blocked = blocked or bool(uplink_owner(self.roles))
                self.release()
            try:
                self.restore_scan_owner()
            except (ValueError, RuntimeError, OSError,
                    subprocess.SubprocessError) as error:
                scan = json.loads(text(self.scan_path, '{}'))
                if scan:
                    scan['warning'] = self.scan_warning(error)
                    self.store(self.scan_path, scan)
            profile = self.profile()
            if self.gave_up(profile):
                # Finish handing the band back if a release was interrupted.
                if uplink_owner(self.roles) or self.saved.exists():
                    self.give_up()
                    released = True
            elif profile['enabled']:
                if disconnected:
                    # A loss/reconnect can be coalesced before this lock is
                    # available. It still resets a failed follower's latch.
                    prior = json.loads(text(self.status_path, '{}'))
                    prior.pop('dfs_failed_freq', None)
                    prior.pop('dfs_attempts', None)
                    self.store(self.status_path, prior)
                iface = profile['iface']
                start = (uplink_owner(self.roles) != iface or not self.radio.active(f'manet-wifi-client@{iface}.service')
                         or (self.saved.exists() and json.loads(self.saved.read_text()).get('shared')
                             and not (self.radio.sysnet / AP_VIF).exists()))
                # During the join window the client may associate and drop
                # (a wrong password does this). check_join judges that case.
                if start or self.joining(profile):
                    self.lost_at = None
                    lost = False
                else:
                    lost = self.lost(iface)
                if start and self.check_join(profile):
                    released = True
                elif start or lost:
                    self.lost_at = None
                    if self.listen(profile) == 'present':
                        try:
                            self.activate(profile)
                        finally:
                            # Failed starts and retries share one join window.
                            if not self.joining(profile):
                                self.attempt(profile)
                    else:
                        self.give_up()
                        released = True
                if not released:
                    with locked(self.radio.channel_lock):
                        self.withdraw(iface)
                    self.follow_ap(profile)
                    released = self.check_join(profile)
        if blocked or released:
            self.refresh_policy()

    def watch_once(self, *, disconnected=False):
        """Leave scan/role lock contention as progress, never a client error."""
        setup_lock = Path(os.environ.get('MANET_RADIO_SETUP_LOCK',
                                        '/run/lock/manet-radio-setup.lock'))
        setup_lock.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Setup keeps its exclusive lock through enumeration and restarts.
            with setup_lock.open('a') as setup:
                fcntl.flock(setup, fcntl.LOCK_SH | fcntl.LOCK_NB)
                self.reconcile(disconnected=disconnected)
            return True
        except BlockingIOError:
            return False
        except Exception as error:
            if str(error) == 'Radio transition busy; retry shortly':
                return False
            # Raw subprocess exceptions may include private config.
            previous = json.loads(text(self.status_path, '{}'))
            previous['error'] = ('Wi-Fi reconciliation failed; '
                                 'retry or disconnect')
            self.store(self.status_path, previous)
            return False

    def radar_channel_ready(self, timeout=.2):
        """Only the MANET hostapd announces moves to cleared radar channels."""
        return self.ap_status(timeout=timeout).get('csa_dfs_available') == '1'

    def set_backup(self, freq, timeout=.2):
        """Give the running hotspot the mesh's backup for this radar channel.

        hostapd moves there by itself when it hears of radar first.
        """
        backup = radar_backup(self.run, freq)
        if not backup:
            return True
        return self.invoke(['hostapd_cli', '-s', str(self.run), '-i', AP_VIF, 'set', 'chanlist',
                            str(frequency_channel(backup))],
                           timeout=timeout, optional=True).strip() == 'OK'

    def announce_move(self, iface, freq, beacons, *, quiet=False, timeout=.05):
        """Tell phones which channel the mesh moves to. Return False if refused.

        Quiet moves stop data at once, as radar rules ask. The MANET hostapd
        accepts a repeated request, so the watcher, the agreement and the
        radar guardian may all ask for the same move. One of them that gets
        no answer must not stop a hotspot that is already on its way.
        """
        started = time.clock_gettime(time.CLOCK_BOOTTIME)
        if not self.request_move(iface, freq, beacons, quiet, timeout):
            return self.move_accepted(freq, quiet)
        # A repeated request is accepted too, but does not make the move longer.
        if not self.move_accepted(freq, quiet):
            try:
                self.store(self.run / 'manet-hotspot-move.json',
                           {'frequency': freq, 'quiet': quiet, 'until': started + min(beacons, 10) * .1024})
            except OSError as error:
                print(f'Cannot record hotspot move: {error}', file=sys.stderr)
        return True

    def move_accepted(self, freq, quiet):
        """Return whether the hotspot is still counting down to this move."""
        move = read_json(self.run / 'manet-hotspot-move.json')
        return (move.get('frequency') == freq and (move.get('quiet') or not quiet)
                and time.clock_gettime(time.CLOCK_BOOTTIME) < move.get('until', 0))

    def request_move(self, iface, freq, beacons, quiet, timeout):
        """Return whether hostapd accepted this move."""
        if not self.set_backup(freq, timeout):
            return False
        # "cleared" keeps hostapd from starting a radar check of its own.
        reply = self.invoke([
            'hostapd_cli', '-s', str(self.run), '-i', AP_VIF, 'chan_switch', str(beacons), str(freq), f'center_freq1={freq}',
            'bandwidth=20', 'ht', 'vht', *(['he'] if self.mesh_he(iface) else []),
            'cleared', *(['blocktx'] if quiet else [])], timeout=timeout, optional=True)
        return reply.strip() == 'OK'

    def mesh_switch(self, iface, freq, count, *, quiet=False):
        """Give up the AP reservation if a joint switch is unsafe or late."""
        if self.radio.mesh_parent() != iface:
            return
        self.mesh_settle = time.monotonic() + RECOVERY_INTERVAL
        overlap = self.mesh_switching and self.mesh_target != freq
        self.mesh_switching, self.mesh_target = True, freq
        if (not overlap and count >= 2 and active_ap(self.run) == AP_VIF
                # hostapd itself asks the kernel whether a radar channel is
                # cleared, so an empty channel cache does not matter there.
                and (freq in self.radio.csa_channels or
                     5250 < freq < 5730 and
                     (self.radar_channel_ready(.05) or self.move_accepted(freq, quiet)))
                # Announce as long as the mesh does, for phones that sleep.
                # The AP must not finish last, or it would hold back the mesh.
                # Each call may take at most half a 100 TU beacon.
                and self.announce_move(iface, freq, max(2, count - 1), quiet=quiet)):
            return
        self.invoke(['systemctl', '--no-block', 'stop', 'hostapd.service'],
                    timeout=1, optional=True)

    def follow_mesh(self):
        """Recheck live state after joins, CSA and hostapd lifecycle events."""
        from manet_eud_ap import EudSsid
        iface = self.radio.mesh_parent()
        if not iface:
            return
        credentials = EudSsid(self.radio.conf).credentials()
        freq = None
        if self.ap_wanted() and credentials:
            try:
                freq = self.radio.mesh_frequency(iface)
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                # Every link event during a restart ends up here.
                if str(error) != self.mesh_reason:
                    self.mesh_reason = str(error)
                    print(f'Hotspot off: {error}', file=sys.stderr)
        if not freq:
            self.mesh_attempt = None
            if (active_ap(self.run) == AP_VIF and
                    self.radio.active('hostapd.service')):
                self.invoke(['systemctl', 'stop', 'hostapd.service'], timeout=30)
            return
        ap = self.ap_status(timeout=.2)
        state = ap.get('state')
        if state == 'DFS' or self.mesh_cac_failed == freq:
            self.mesh_cac_failed = freq
            if state:
                print('Hotspot off: unexpected radar check', file=sys.stderr)
                self.invoke(['systemctl', 'stop', 'hostapd.service'], timeout=30)
            return
        self.mesh_cac_failed = None
        if state == 'ENABLED' and ap.get('freq') == str(freq):
            self.mesh_attempt = None
            self.mesh_reason = ''
            return
        if state and state not in ('ENABLED', 'DISABLED'):
            # Initial country setup will emit AP-ENABLED or AP-DISABLED.
            return
        # Dispatcher unmasks Debian's unit and wakes us under the role lock.
        if os.path.realpath('/etc/systemd/system/hostapd.service') == '/dev/null':
            return
        # Stop-post and socket churn are not fresh requests to start.
        attempt = iface, freq, credentials
        if attempt != self.mesh_attempt:
            self.mesh_attempt, self.mesh_starts = attempt, 0
        if self.mesh_starts >= 2:
            return
        # ExecStartPre takes this lock. Defer during tourguide and plan changes.
        with self.radio.channel_lock.open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.mesh_settle = time.monotonic() + RECOVERY_INTERVAL
                return
        unit = self.invoke(['systemctl', 'show', '-p', 'ActiveState',
                            '--value', 'hostapd.service'],
                           optional=True, timeout=1).strip()
        if unit in ('activating', 'deactivating'):
            # The final hook can wake us just before the job finishes.
            self.mesh_settle = time.monotonic() + RECOVERY_INTERVAL
            return
        self.mesh_starts += 1
        # Lifecycle hooks report completion. Stay available for peer CSA.
        self.invoke(['systemctl', 'restart' if state else 'start',
                     'hostapd.service', '--no-block'], timeout=3)

    def rejoin_dropped_mesh(self, iface, switched):
        """Check missed CSA starts too. Give an ordinary join time to finish."""
        def missing():
            try:
                info = self.radio.radio_info(iface)
            except (OSError, subprocess.SubprocessError):
                return False  # Let follow_mesh stop an unverifiable AP.
            return ('type mesh point' in info and
                    not re.search(r'^\s*channel ', info, re.M))

        if not missing():
            self.mesh_missing = None
            return
        unit = f'wpa_supplicant@{iface}.service'
        with self.radio.channel_lock.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            saved = re.search(r'^\s*frequency=(\d+)\s*$', text(
                self.radio.wpa / f'wpa_supplicant-{iface}.conf'), re.M)
            if not saved or 5250 < int(saved[1]) < 5730:
                return
            # The guardian may already have saved non-DFS MHz while the
            # blocked countdown is still running. Leave it to agreement.
            contract = read_json(self.run / 'manet-dfs-contract.json')
            if (contract.get('iface') == iface and contract.get('operating') and
                    self.invoke(['wpa_cli', '-s', str(self.run), '-i', iface,
                                 'raw', 'MANET_DFS_STATUS'], timeout=2,
                                optional=True).strip() != 'MANET_DFS_V3 owner=0'):
                return
            flags = int(text(self.radio.sysnet / iface / 'flags', '0'), 0)
            if (not flags & 1 or self.radio.disabled(iface) or not self.radio.active(unit)
                    or self.radio.mesh_parent() != iface):
                return
            attempt = (iface, saved[1])
            if self.mesh_missing == attempt:
                return
            if not switched and self.mesh_missing != (attempt, 'waiting'):
                self.mesh_missing = (attempt, 'waiting')
                self.mesh_settle = time.monotonic() + RECOVERY_INTERVAL
                return
            if not missing():
                self.mesh_missing = None
                return
            # Keep setup, role and channel ownership until systemd finishes.
            # A stop racing this check must not be turned into a start.
            self.mesh_missing = attempt
            print(f'{iface} lost its mesh channel. Joining again.', file=sys.stderr)
            self.invoke(['systemctl', 'try-restart', unit], timeout=30)

    def mesh_event(self, reasons):
        """Let both interfaces land and avoid waiting behind a role change."""
        from manet_eud_ap import radio_setup_lock
        if 'mesh-joined' in reasons:
            self.mesh_attempt = None
        if 'mesh-landed' in reasons:
            self.mesh_settle = time.monotonic() + .25
        if time.monotonic() < self.mesh_settle or (not self.mesh_settle and reasons == {'safety'}):
            return
        self.mesh_settle = 0
        switched, self.mesh_switching = self.mesh_switching, False
        try:
            with radio_setup_lock().open('a') as setup, self.radio.role_lock.open('a') as role:
                fcntl.flock(setup, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(role, fcntl.LOCK_EX | fcntl.LOCK_NB)
                iface = self.radio.mesh_parent()
                if iface:
                    self.rejoin_dropped_mesh(iface, switched)
                self.follow_mesh()
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
            if not isinstance(error, BlockingIOError):
                print(f'Mesh hotspot: {error}', file=sys.stderr)
            self.mesh_switching = switched
            self.mesh_settle = time.monotonic() + RECOVERY_INTERVAL

    def watch_pending(self):
        """A mesh hotspot still follows channels after a client gives up."""
        return bool(self.radio.mesh_parent() or self.client_pending())

    def client_pending(self):
        """Keep the client safety timer only for client work or scan cleanup."""
        profile = self.profile()
        return ((profile['enabled'] and not self.gave_up(profile)) or
                self.saved.exists() or bool(uplink_owner(self.roles)) or
                self.repair_path.exists())

    def watch(self):
        """Sleep on events while enabled; leave disabled wakeups to systemd.path."""
        if not self.watch_pending():
            return
        last_policy = None
        disconnected = False
        safety_at = time.monotonic() + SAFETY_INTERVAL
        with UplinkEvents(self) as events:
            reasons = {'change'}
            while True:
                profile = self.profile()
                events.sync(profile.get('iface', ''))
                if events.mesh:
                    self.mesh_event(reasons)
                else:
                    self.mesh_settle = 0
                    self.mesh_cac_failed = None
                    self.mesh_missing = None
                    self.mesh_attempt = None
                    self.mesh_switching = False
                if not self.client_pending():
                    if not events.mesh:
                        return
                    delay = max(0, self.mesh_settle - time.monotonic()) if self.mesh_settle else None
                    reasons = events.wait(delay)
                    continue
                if 'csa-start' in reasons:
                    self.defer_ap_until = time.monotonic() + RECOVERY_INTERVAL
                if reasons & {'csa-complete', 'disconnect'}:
                    self.defer_ap_until = 0
                disconnected |= 'disconnect' in reasons
                success = self.watch_once(disconnected=disconnected)
                if success:
                    disconnected = False
                    profile = self.profile()
                    state = json.loads(text(self.status_path, '{}'))
                    # Do not let our own file/unit notifications cause a
                    # gateway reconcile feedback loop. DHCP changes count
                    # even if wireless association itself is unchanged.
                    policy = (profile.get('iface'), profile['enabled'],
                              state.get('state'), state.get('freq'),
                              self.ipv4_address(profile['iface'])
                              if profile['enabled'] else '',
                              self.ap_wanted())
                    # Node-manager already requalifies internet reachability
                    # every 60 seconds. Safety only dispatches changed policy.
                    if policy != last_policy:
                        self.refresh_policy()
                        last_policy = policy
                if not self.client_pending():
                    # Client release can restore a mesh parent in this pass.
                    reasons = {'change'}
                    continue
                profile = self.profile()
                events.sync(profile.get('iface', ''), probe='safety' in reasons)
                state = json.loads(text(self.status_path, '{}'))
                retry = (not success or self.repair_path.exists() or
                         state.get('state') == 'ap-starting')
                now = time.monotonic()
                if now >= safety_at:
                    safety_at = now + SAFETY_INTERVAL
                delay = min(RECOVERY_INTERVAL, safety_at - now) if retry else safety_at - now
                if self.mesh_settle:
                    delay = min(delay, max(0, self.mesh_settle - now))
                for left in (self.join_left(), self.return_left()):
                    if left is not None:
                        # Wake to judge the window. The floor keeps a
                        # failing pass from spinning faster than the retry.
                        delay = min(delay, max(left, RECOVERY_INTERVAL))
                reasons = events.wait(delay)
                if time.monotonic() >= safety_at:
                    reasons.add('safety')


def rewake(uplink, environ=os.environ):
    """Restart a watcher that exited just as new work arrived.

    systemd.path merges a change into the unit while its process is still
    running, so a profile written after watch() decided to exit is lost.
    ExecStopPost runs after that decision: a clean exit with work pending
    queues one more start. A stop request kills the process instead, so an
    operator or updater stop is left alone.
    """
    if (environ.get('EXIT_CODE') != 'exited' or environ.get('EXIT_STATUS') != '0'
            or not uplink.watch_pending()):
        return False
    subprocess.run(['systemctl', '--no-block', 'start', 'manet-wifi-uplink.service'],
                   check=False, capture_output=True, timeout=10)
    return True


def wifi_uplink_main():
    """Dispatch local operations; credentials are read from stdin, never argv."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('status', 'set', 'scan',
                        'scan-plan', 'reconcile', 'watch', 'setup-begin',
                        'reserve', 'forget', 'rewake', 'accept'))
    parser.add_argument('iface', nargs='?')
    parser.add_argument('--allow-ap-stop', action='store_true')
    args = parser.parse_args()
    uplink = WifiUplink()
    if args.action == 'status':
        result = uplink.read_status()
    elif args.action == 'forget':
        request = json.load(sys.stdin)
        result = uplink.forget_network(request.get('ssid'), request.get('security'))
    elif args.action == 'set':
        result = uplink.set_profile(json.load(sys.stdin))
    elif args.action == 'accept':
        result = uplink.accept_access_point()
    elif args.action == 'scan':
        result = uplink.discover(args.iface,
                                 allow_ap_stop=args.allow_ap_stop)
    elif args.action == 'scan-plan':
        result = uplink.scan_plan(args.iface)
    elif args.action == 'setup-begin':
        with locked(uplink.lock), locked(uplink.radio.role_lock):
            uplink.release()
        result = {'ok': True}
    elif args.action == 'reserve':
        uplink.reserve_profile()
        result = {'ok': True}
    elif args.action == 'reconcile':
        uplink.reconcile()
        result = {'ok': True}
    elif args.action == 'rewake':
        result = {'ok': True, 'restarted': rewake(uplink)}
    else:
        uplink.watch()
        result = {'ok': True}
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        wifi_uplink_main()
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(json.dumps({'ok': False, 'error': str(error) if isinstance(error, (ValueError, RuntimeError))
                          else 'Wi-Fi operation failed'}))
        sys.exit(1)
