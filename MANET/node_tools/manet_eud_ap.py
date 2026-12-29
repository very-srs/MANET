"""Node AP naming and reversible local configuration activation."""

import json
import os
from pathlib import Path
import re
import socket
import subprocess

from manet_admin import (AdminError, derive_publisher_key, password_from_conf, private_json_write,
                         publisher_auth_cache, publisher_mac, publisher_tag, verify_publisher_tag)
from manet_config_io import atomic_write, rewrite_keys, load_kv_file, ensure_ap_pmf
from mesh_config import (AP_SSID_MESH_ONLY, MAX_EUD_SSID_EPOCH, apply_local_to_conf,
                         valid_eud_ssid_epoch, validate_config, validate_eud_mode, valid_value)

AP_IDENTITY = '/var/lib/manet-ap-ssid'
HOSTAPD_CONF = '/etc/hostapd/hostapd.conf'
EUD_SSID_DOMAIN = b'MANET EUD SSID v2\0'


def ap_suffix():
    """Derive four hex digits from end0, falling back to the mesh hostname."""
    # end0 is the provisioned Ethernet identity, independent of current uplink.
    try:
        mac = Path('/sys/class/net/end0/address').read_text().strip()
        if re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', mac):
            return mac.replace(':', '')[-4:]
    except FileNotFoundError:
        pass
    # The provisioned hostname preserves the suffix if end0 is absent.
    match = re.fullmatch(r'mesh-([0-9a-f]{4})', socket.gethostname())
    if match:
        return match[1]
    raise ValueError('Cannot determine the node AP suffix')


def broadcast_ssid(base):
    """Append the node suffix and enforce the 32-byte SSID limit."""
    result = base + '-' + ap_suffix()
    if not 1 <= len(result.encode('utf-8')) <= 32:
        raise ValueError('Broadcast SSID exceeds 32 UTF-8 bytes')
    return result


def configured_ssid(path=HOSTAPD_CONF):
    """Read the literal hostapd SSID, returning empty when unavailable."""
    try:
        for line in Path(path).read_text().split('\n'):
            if line.startswith('ssid='):
                return line.partition('=')[2]
    except OSError:
        pass
    return ''


def setup_ssid(mesh_conf='/etc/mesh.conf', hostapd=HOSTAPD_CONF,
               identity=AP_IDENTITY, provisioned='/var/lib/radio-setup.done'):
    """Record the initial name or verify the last authorized name on a rerun.

    Existing nodes can use their hostapd name as the epoch-zero identity.
    The caller holds the setup lock, which also excludes live name changes.
    """
    conf = load_kv_file(mesh_conf)
    base = conf.get('lan_ap_ssid', '')
    record = Path(identity)
    state = EudSsid(mesh_conf, identity=record, hostapd=hostapd).state()
    if state and (state.get('pending') or state['base'] != base):
        raise ValueError(AP_SSID_MESH_ONLY + '. Check the applied name in mesh.conf.')
    fixed = record.read_text().rstrip('\n') if record.exists() else configured_ssid(hostapd)
    if fixed:
        if not re.fullmatch(re.escape(base) + r'-[0-9a-f]{4}', fixed):
            raise ValueError(AP_SSID_MESH_ONLY + '. Restore the applied lan_ap_ssid in mesh.conf.')
    elif not base and conf.get('eud') == 'wired':
        # Wired flashers can leave the name empty until the mesh sets one.
        fixed = ''
    else:
        if record.exists() or Path(provisioned).exists():
            raise ValueError(AP_SSID_MESH_ONLY + '. The saved AP identity is unavailable.')
        ok, why = valid_value('lan_ap_ssid', base)
        if not ok:
            raise ValueError('Invalid flash-time AP SSID: ' + why)
        fixed = broadcast_ssid(base)
    if not record.exists():
        atomic_write(record, fixed + '\n')
    return fixed


def display_ssid(base):
    """Show the full configured name, including when the AP is inactive."""
    current = configured_ssid()
    if current:
        return current
    try:
        return Path(AP_IDENTITY).read_text().strip()
    except FileNotFoundError:
        try:
            return broadcast_ssid(base) if base else ''
        except ValueError:
            return ''


def radio_setup_lock():
    """Select the lock shared with setup and Wi-Fi ownership changes."""
    return Path(os.environ.get('MANET_RADIO_SETUP_LOCK', '/run/lock/manet-radio-setup.lock'))


def eud_ssid_statement(epoch, base):
    """Encode the domain, fixed-width epoch and literal UTF-8 name."""
    return EUD_SSID_DOMAIN + epoch.to_bytes(4, 'big') + base.encode('utf-8')


def eud_ssid_tag(key, epoch, base):
    """Authenticate a fixed-width epoch followed by the literal UTF-8 name."""
    return publisher_mac(key, eud_ssid_statement(epoch, base))


def eud_ssid_state_lock():
    """Locate the lock for the durable epoch and public announcement salt."""
    return radio_setup_lock().with_name('manet-eud-ssid-state.lock')


def eud_ssid_auth(password):
    """Share finished announcements and password-specific verification results."""
    runtime = Path(os.environ.get('MANET_RUN_DIR', '/run')) / 'manet-eud-ssid'
    return publisher_auth_cache(runtime / 'auth.json', password)


class EudSsid:
    """Share the applied name and reconcile authenticated updates to AP files."""

    def __init__(self, mesh_conf, *, identity=None, hostapd=None):
        """Use the installed AP paths unless a caller supplies an isolated layout."""
        self.conf = Path(mesh_conf)
        self.identity = Path(identity or os.environ.get('MANET_AP_SSID_IDENTITY', AP_IDENTITY))
        self.hostapd = Path(hostapd or os.environ.get('MANET_HOSTAPD_CONF', HOSTAPD_CONF))
        self.epoch_file = self.identity.with_name(self.identity.name + '.json')

    def credentials(self):
        """Return the configured base and local passphrase when both are valid."""
        config = load_kv_file(self.conf)
        base, key = config.get('lan_ap_ssid', ''), config.get('lan_ap_key', '')
        if valid_value('lan_ap_ssid', base)[0] and valid_value('lan_ap_key', key)[0]:
            return base, key
        return None

    def write_hostapd(self, radio, full_name=None, *, retarget=False, reset=False):
        """Stage credentials for the configured AP, creating its file if needed."""
        credentials = self.credentials()
        if not credentials:
            return False
        base, key = credentials
        if full_name is None:
            try:
                saved = self.identity.read_text().rstrip('\n')
            except FileNotFoundError:
                saved = ''
            full_name = saved if re.fullmatch(re.escape(base) + r'-[0-9a-f]{4}', saved) else broadcast_ssid(base)
        existing = load_kv_file(self.hostapd)
        iface, _, band = radio.ap_target() if retarget or not existing.get('interface') else (
            existing['interface'], False, '')
        # When an onboard uplink keeps its hotspot off, stage the file for
        # the dedicated radio it will use after disconnect.
        iface = iface or radio.dedicated_ap()
        if not iface:
            return False
        radio.validate_ap(iface)
        values = {'ssid': full_name, 'wpa_passphrase': key}
        try:
            source = self.hostapd.read_text()
        except FileNotFoundError:
            source = ''
        if reset or existing.get('interface') != iface or not source:
            from manet_wifi_uplink import AP_VIF, uplink_owner
            if iface == AP_VIF:
                # The follower sets the live channel before starting hostapd.
                phy_iface = radio.mesh_parent() or uplink_owner(radio.roles)
            else:
                phy_iface = iface
            channels = radio.ap_channels(phy_iface)
            five = band == '5' or bool(re.search(r'\b5180(?:\.0)? MHz', channels))
            default = '36' if five else '11'
            channel = default if iface == AP_VIF else radio.settings().get('lan_ap_channel') or default
            values.update(interface=iface, bridge='br0', driver='nl80211',
                          country_code=radio.settings().get('regulatory_domain', 'US'),
                          ieee80211d='1', hw_mode='a' if five else 'g', channel=channel,
                          ieee80211n='1', ieee80211ac='1' if five else '0', wmm_enabled='1',
                          auth_algs='1', wpa='2', wpa_key_mgmt='WPA-PSK', wpa_pairwise='CCMP',
                          rsn_pairwise='CCMP', ieee80211w=existing.get('ieee80211w') or '1')
            rendered = rewrite_keys('', values)
        else:
            rendered = ensure_ap_pmf(rewrite_keys(source, values))
        if rendered != source:
            self.hostapd.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(self.hostapd, rendered, mode=0o600)
        return True

    def state(self):
        """Read the durable epoch and any interrupted change."""
        try:
            return json.loads(self.epoch_file.read_text())
        except FileNotFoundError:
            return None

    def current(self, state=None):
        """Return the applied pair, using the setup identity for epoch zero."""
        state = self.state() if state is None else state
        if state:
            return state['epoch'], state['base']
        try:
            saved = self.identity.read_text().rstrip('\n')
        except FileNotFoundError:
            saved = configured_ssid(self.hostapd)
            if not saved and not Path('/var/lib/radio-setup.done').exists():
                return 0, load_kv_file(self.conf).get('lan_ap_ssid', '')
        return 0, saved[:-5] if re.search(r'-[0-9a-f]{4}$', saved) else ''

    def announcement(self):
        """Sign the radio's current name if admin credentials are configured."""
        try:
            password = password_from_conf(self.conf)
        except (AdminError, FileNotFoundError):
            return None
        from manet_ap_mesh import locked
        with locked(eud_ssid_state_lock()), eud_ssid_auth(password) as cache:
            state = self.state()
            epoch, base = self.current(state)
            if base != load_kv_file(self.conf).get('lan_ap_ssid', ''):
                return None
            if base and not valid_value('lan_ap_ssid', base)[0]:
                return None
            state = state or {'epoch': epoch, 'base': base}
            if 'salt' not in state:
                state['salt'] = os.urandom(16).hex()
                private_json_write(self.epoch_file, state)
            salt = bytes.fromhex(state['salt'])
            announcement = cache.get('announcement', {})
            if (announcement.get('epoch'), announcement.get('base'),
                    announcement.get('salt')) != (epoch, base, state['salt']):
                mac = publisher_tag(password, salt, eud_ssid_statement(epoch, base),
                                    derive_publisher_key)
                announcement = {'epoch': epoch, 'base': base, 'salt': state['salt'],
                                'tag': (salt + mac).hex()}
                cache['announcement'] = announcement
            return epoch, base, bytes.fromhex(announcement['tag'])

    def observe(self, nodes):
        """Return the best verified pair and the highest epoch seen with this password."""
        current = self.current()
        winner = current
        try:
            password = password_from_conf(self.conf)
        except (AdminError, FileNotFoundError):
            return winner, current[0]
        with eud_ssid_auth(password) as cache:
            seen = cache['seen']
            for node in nodes:
                epoch = node.get('EUD_SSID_EPOCH', '')
                base = node.get('EUD_SSID_BASE', '')
                tag = node.get('EUD_SSID_TAG', '')
                if not re.fullmatch(r'[0-9]{1,10}', epoch) or not re.fullmatch(r'[0-9a-f]{64}', tag):
                    continue
                pair = (int(epoch), base)
                if (pair == current or not valid_eud_ssid_epoch(pair[0])
                        or not valid_value('lan_ap_ssid', base)[0]):
                    continue
                if verify_publisher_tag(password, eud_ssid_statement(*pair), bytes.fromhex(tag),
                                        seen, derive=derive_publisher_key):
                    winner = max(winner, pair)
                    cache['highest'] = max(cache.get('highest', 0), pair[0])
            return winner, max(current[0], cache.get('highest', 0))

    def next_epoch(self, nodes):
        """Allocate a higher epoch for a new mesh configuration package."""
        _, highest = self.observe(nodes)
        state = self.state()
        if state and state.get('pending'):
            highest = max(highest, state['pending'][0])
        if highest == MAX_EUD_SSID_EPOCH:
            raise ValueError('The mesh EUD Wi-Fi epoch is exhausted')
        return highest + 1

    def matches(self, candidate):
        """Verify the requested pair or a newer winner and all of its files."""
        state = self.state()
        if not state or state.get('pending') or self.current(state) < candidate:
            return False
        base = state['base']
        full_name = self.identity.read_text().rstrip('\n')
        return (load_kv_file(self.conf).get('lan_ap_ssid') == base
                and re.fullmatch(re.escape(base) + r'-[0-9a-f]{4}', full_name) is not None
                and (not self.hostapd.exists() or configured_ssid(self.hostapd) == full_name))

    def apply(self, candidate=None):
        """Durably reconcile an authorized winner, resuming partial writes."""
        from manet_ap_mesh import locked
        with locked(radio_setup_lock()):
            state = self.state()
            current = self.current(state)
            pending = tuple(state['pending']) if state and state.get('pending') else current
            target = max(candidate or current, pending, current)
            if target == current:
                return False
            epoch, base = target
            if not valid_eud_ssid_epoch(epoch) or not valid_value('lan_ap_ssid', base)[0]:
                raise ValueError('Invalid mesh EUD Wi-Fi name or epoch')
            full_name = broadcast_ssid(base)
            if pending != target:
                with locked(eud_ssid_state_lock()):
                    state = self.state() or {'epoch': current[0], 'base': current[1]}
                    private_json_write(self.epoch_file, dict(state, pending=target))
            # Each file is replaced and fsynced. The intent above stays
            # durable until all files and any required AP restart succeed.
            atomic_write(self.conf, rewrite_keys(self.conf.read_text(), {'lan_ap_ssid': base}))
            atomic_write(self.identity, full_name + '\n')
            from manet_ap_mesh import Transition
            radio = Transition()
            with locked(radio.role_lock):
                if self.write_hostapd(radio, full_name) and base != current[1]:
                    restart_hostapd()
            with locked(eud_ssid_state_lock()):
                private_json_write(self.epoch_file, {'epoch': epoch, 'base': base,
                                                     'salt': os.urandom(16).hex()})
            return True


def restart_hostapd():
    """Restart only a running AP while the caller holds the AP role lock."""
    # try-restart also preserves an intervening stop.
    running = subprocess.run(['systemctl', 'is-active', '--quiet', 'hostapd.service'],
                             capture_output=True, timeout=5).returncode == 0
    if not running:
        return
    subprocess.run(['systemctl', 'try-restart', 'hostapd.service'], check=True,
                   capture_output=True, timeout=90)
    subprocess.run(['systemctl', 'is-active', '--quiet', 'hostapd.service'],
                   check=True, capture_output=True, timeout=5)


EUD_RECONCILE = '/usr/local/bin/manet-uplink-dispatch.sh'


def request_eud_reconcile(dispatch=EUD_RECONCILE):
    """Queue one EUD policy pass now rather than at the next manager pass."""
    # The web service is sandboxed, so the pass runs as its own transient
    # unit. A pass already queued or running covers this request.
    if not os.access(dispatch, os.X_OK):
        return False
    try:
        return subprocess.run(['systemd-run', '--no-block', '--no-ask-password', '--collect', '--quiet',
                               '--unit=manet-eud-reconcile', dispatch, 'reconcile'],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def apply_local(changes, mesh_conf, hostapd=None, ap_role=None):
    """Validate and activate local settings, restoring files on failure."""
    ok, why = validate_config(changes, local=True)
    if not ok:
        raise ValueError(why)
    from manet_ap_mesh import Transition, locked
    radio = Transition()
    if ap_role is not None:
        radio.roles = Path(ap_role).parent
    name = EudSsid(mesh_conf, hostapd=hostapd)
    with locked(radio_setup_lock()), locked(radio.role_lock):
        _apply_local_ap_settings(changes, name, radio)
    # After the locks are released, which the pass takes itself.
    if 'eud' in changes or 'lan_ap_key' in changes:
        request_eud_reconcile()


def _apply_local_ap_settings(changes, name, radio):
    """Reconcile local AP settings under the setup and AP role locks."""
    conf_path, ap_path = name.conf, name.hostapd
    from manet_wifi_uplink import uplink_owner
    current = load_kv_file(conf_path)
    ok, why = validate_eud_mode(changes, current)
    if not ok:
        raise ValueError(why)
    if ('eud' in changes and changes['eud'] != current.get('eud')
            and uplink_owner(radio.roles)):
        raise ValueError('Disconnect the built-in Wi-Fi uplink before changing EUD mode')
    before = conf_path.read_bytes()
    ap_before = ap_path.read_bytes() if ap_path.exists() else None
    changed = []
    try:
        changed.append((conf_path, before))
        apply_local_to_conf(changes, conf_path)
        if 'lan_ap_key' in changes:
            changed.append((ap_path, ap_before))
            if name.write_hostapd(radio):
                restart_hostapd()
    except Exception as error:
        failures = []
        # Restore the last attempted write first, including failed writes. The
        # restored AP config is still written in the current PMF format.
        for path, content in reversed(changed):
            try:
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    if path == ap_path:
                        content = ensure_ap_pmf(content.decode('utf-8'))
                    atomic_write(path, content)
            except OSError:
                failures.append(path.name)
        if any(path == ap_path for path, _ in changed):
            try:
                restart_hostapd()
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                failures.append('hostapd restart')
        detail = '; recovery failed: ' + ', '.join(failures) if failures else '; previous settings restored'
        # CalledProcessError may contain argv. Exclude configuration data.
        raise RuntimeError('Cannot activate local AP settings' + detail) from error


if __name__ == '__main__':
    import sys
    if len(sys.argv) == 2 and sys.argv[1] == 'suffix':
        print(ap_suffix())
    elif len(sys.argv) == 3 and sys.argv[1] == 'ssid':
        print(broadcast_ssid(sys.argv[2]))
    elif len(sys.argv) == 2 and sys.argv[1] == 'current':
        print(configured_ssid())
    elif len(sys.argv) == 2 and sys.argv[1] == 'setup-ssid':
        try:
            print(setup_ssid())
        except (OSError, ValueError) as error:
            sys.exit(str(error))
    elif len(sys.argv) == 2 and sys.argv[1] == 'setup-hostapd':
        from manet_ap_mesh import Transition
        radio = Transition()
        try:
            EudSsid(radio.conf).write_hostapd(radio, retarget=True, reset=True)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            sys.exit(str(error))
    else:
        sys.exit('usage: manet_eud_ap.py {suffix|ssid BASE|current|setup-ssid|setup-hostapd}')
