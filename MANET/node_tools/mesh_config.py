"""Split per-node EUD/AP settings from mesh-wide config packages.

Alfred type 70 stages shared settings, including the EUD Wi-Fi base name.
The EUD mode and AP password belong to each radio.
"""

import ipaddress
from pathlib import Path
import re

from manet_config_io import atomic_write, rewrite_keys

SAFE_KEYS = ('admin_password', 'mtx', 'mumble', 'auto_update', 'lan_ap_ssid')
DANGEROUS_KEYS = ('mesh_ssid', 'mesh_key', 'ipv4_network')
MESH_KEYS = frozenset(SAFE_KEYS + DANGEROUS_KEYS + ('regulatory_domain', 'acs'))

LOCAL_KEYS = frozenset({
    'eud',
    'lan_ap_key',
    'max_euds_per_node',
    'device_name',
})

# These flash-time settings are stripped from Alfred, but never rewritten.
LOCAL_APPLY_KEYS = LOCAL_KEYS - {'max_euds_per_node'}
AP_SSID_MESH_ONLY = 'Change the EUD Wi-Fi name through mesh configuration'
MAX_EUD_SSID_EPOCH = 2**32 - 1
EUD_SSID_REQUIRED = 'Set and apply the mesh EUD Wi-Fi name first.'
EUD_KEY_REQUIRED = 'Enter this radio’s EUD Wi-Fi password (8-63 printable ASCII characters).'


def valid_eud_ssid_epoch(epoch, minimum=0):
    """Accept an integer in the telemetry counter range."""
    return type(epoch) is int and minimum <= epoch <= MAX_EUD_SSID_EPOCH


def package_eud_ssid(package):
    """Return an explicit type-70 name and epoch, or reject malformed metadata."""
    config = package['config']
    if 'lan_ap_ssid' not in config:
        if 'eud_ssid_epoch' in package:
            raise ValueError('EUD Wi-Fi epoch requires a name')
        return None
    epoch, base = package.get('eud_ssid_epoch'), config['lan_ap_ssid']
    if not valid_eud_ssid_epoch(epoch, minimum=1) or not valid_value('lan_ap_ssid', base)[0]:
        raise ValueError('Invalid mesh EUD Wi-Fi name or epoch')
    return epoch, base


def valid_value(key, value):
    """Validate one known setting's text, byte limits and allowed values."""
    if key not in MESH_KEYS | LOCAL_KEYS:
        return False, 'unknown setting'
    if not isinstance(value, str):
        return False, 'not a string'
    if key == 'lan_ap_key':
        return (True, '') if re.fullmatch(r'[ -~]{8,63}', value) else (False, EUD_KEY_REQUIRED)
    # Reject quote delimiters, C0 controls and DEL before rendering config.
    if re.search(r'["\'\x00-\x1f\x7f]', value):
        return False, 'contains a quote or control character'
    try:
        length = len(value.encode('utf-8'))
    except UnicodeError:
        return False, 'invalid UTF-8'
    if length > 128 or value != value.strip():
        return False, 'too long or contains leading/trailing whitespace'
    if key in ('mesh_ssid', 'lan_ap_ssid'):
        limit = 27 if key == 'lan_ap_ssid' else 32  # -xxxx node suffix
        if not 1 <= length <= limit:
            return False, f'SSID must be 1-{limit} UTF-8 bytes before the node suffix'
    elif key == 'mesh_key':
        if not 8 <= length <= 63:
            return False, 'wireless key must be 8-63 bytes'
    elif key == 'admin_password':
        if not value:
            return False, 'admin password must not be empty'
    elif key == 'ipv4_network':
        try:
            network = ipaddress.IPv4Network(value, strict=True)
            # /16 is the largest mesh: chunk selection enumerates every
            # free chunk and draws from bash $RANDOM (0-32767).
            if not 16 <= network.prefixlen <= 28:
                return False, 'network must be /16 to /28 with room for reserved services and a node allocation'
        except ValueError:
            return False, 'not a canonical IPv4 CIDR block'
    elif key == 'eud' and value not in ('wired', 'wireless', 'auto'):
        return False, 'must be wired, wireless or auto'
    elif key in ('mtx', 'mumble', 'auto_update', 'acs') and value not in ('y', 'n'):
        return False, 'must be y or n'
    elif key == 'regulatory_domain' and not re.fullmatch(r'[A-Z]{2}', value):
        return False, 'must be a 2-letter country code'
    elif key == 'max_euds_per_node' and (not value.isascii() or not value.isdigit() or int(value) > 253):
        return False, 'must be a number 0-253'
    elif key == 'device_name' and length > 32:
        return False, 'must be 32 UTF-8 bytes or fewer'
    return True, ''


def validate_config(config, current=None, local=False):
    """Check allowed settings and room for the provisioned node allocation."""
    if not isinstance(config, dict) or not config:
        return False, 'No configuration provided'
    allowed = LOCAL_KEYS if local else MESH_KEYS
    for key, value in config.items():
        if key == 'lan_ap_ssid' and local:
            return False, AP_SSID_MESH_ONLY
        if key not in allowed:
            return False, f'unknown setting {key!r}'
        ok, why = valid_value(key, value)
        if not ok:
            return False, f'{key}: {why}'
        if key == 'max_euds_per_node' and current is not None and value != current.get(key):
            return False, 'max_euds_per_node is fixed at provisioning'
    if 'ipv4_network' in config:
        network = ipaddress.IPv4Network(config['ipv4_network'])
        try:
            max_euds = int((current or {}).get('max_euds_per_node', '1'))
        except (ValueError, TypeError):
            return False, 'Invalid provisioned allocation size'
        # Reserve network/broadcast, five service hosts and two node addresses.
        if network.num_addresses - 2 - 5 < max(max_euds, 1) + 2:
            return False, 'IPv4 network is too small for this node allocation and reserved services'
    return True, ''


def validate_eud_mode(changes, current):
    """Check local mode changes against the applied name and effective password."""
    if changes.get('eud') in ('wireless', 'auto'):
        if not valid_value('lan_ap_ssid', current.get('lan_ap_ssid', ''))[0]:
            return False, EUD_SSID_REQUIRED
        if not valid_value('lan_ap_key', changes.get('lan_ap_key', current.get('lan_ap_key', '')))[0]:
            return False, EUD_KEY_REQUIRED
    return True, ''


def submitted_changes(config, current):
    """Keep changed form fields and unknown keys (which validation must reject).

    Existing values need not pass current rules when editing an unrelated
    setting. Empty fields generally leave the value alone. A device name can
    be cleared, and an attempt to clear the mesh EUD Wi-Fi name is validated.
    """
    return {key: value for key, value in config.items()
            if key not in MESH_KEYS | LOCAL_KEYS
            or (key == 'lan_ap_ssid' and value == '')
            or (not (value == '' and key not in {'device_name', 'lan_ap_ssid'}
                     and key in MESH_KEYS | LOCAL_APPLY_KEYS)
                and value != current.get(key, ''))}


def strip_local_keys(config):
    """Return a copy with per-node keys removed, for Alfred / apply."""
    if not isinstance(config, dict):
        return {}
    return {k: v for k, v in config.items() if k not in LOCAL_KEYS}


def local_changes(config, current):
    """Local edits, allowing an empty device name to clear its label."""
    if not isinstance(config, dict):
        return {}
    current = current or {}
    changed = {}
    for key in LOCAL_APPLY_KEYS:
        val = config.get(key)
        if val is None or (val == '' and key != 'device_name'):
            continue
        if str(val) != str(current.get(key, '')):
            changed[key] = val
    return changed


def mesh_changes(config, current):
    """Mesh-wide keys in `config` whose non-empty value differs from mesh.conf."""
    if not isinstance(config, dict):
        return {}
    current = current or {}
    changed = {}
    for key, val in strip_local_keys(config).items():
        if val is None or val == '':
            continue
        if str(val) != str(current.get(key, '')):
            changed[key] = val
    return changed


def apply_local_to_conf(changes, mesh_conf):
    """Write per-node keys into mesh.conf. Returns the keys written."""
    if not changes:
        return []
    if 'lan_ap_ssid' in changes:
        raise ValueError(AP_SSID_MESH_ONLY)
    changes = {k: v for k, v in changes.items() if k in LOCAL_APPLY_KEYS}
    if not changes:
        return []
    ok, why = validate_config(changes, local=True)
    if not ok:
        raise ValueError(why)
    path = Path(mesh_conf)
    text = path.read_text() if path.exists() else ''
    atomic_write(path, rewrite_keys(text, changes))
    return list(changes)
