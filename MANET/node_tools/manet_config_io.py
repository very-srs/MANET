"""Literal configuration rendering and durable, permission-preserving writes."""

import io
import os
import json
from pathlib import Path
import re
import stat
import tempfile


def supplicant_string(value):
    """Render a literal UTF-8 value for wpa_supplicant."""
    # Ordinary wpa_supplicant quotes are literal, not C/Python string quotes.
    # Hex handles embedded quotes without relying on version-specific escapes.
    return value.encode('utf-8').hex() if '"' in value else '"' + value + '"'


def ensure_ap_pmf(text):
    """Return hostapd.conf text with PMF set for a WPA2 access point.

    Protected Management Frames (``ieee80211w``) default to PMF-optional (``1``)
    when a WPA2 config omits them, so every path that writes the EUD AP config
    emits the same format. An explicit value is kept, and a non-WPA2 (open)
    config is left unchanged. Idempotent and newline-safe.
    """
    if not re.search(r'(?m)^[ \t]*wpa=2([ \t\r]|$)', text):
        return text
    if re.search(r'(?m)^[ \t]*ieee80211w[ \t]*=', text):
        return text
    if text and not text.endswith('\n'):
        text += '\n'
    return text + 'ieee80211w=1\n'


def rewrite_keys(text, values, quoted_keys=()):
    """Replace matching assignments and append missing validated keys."""
    replacements = {}
    for key, value in values.items():
        # Accept lowercase configuration names only, never arbitrary syntax.
        if not re.fullmatch('[a-z][a-z0-9_]*', key):
            raise ValueError('Invalid configuration key')
        if not isinstance(value, str) or any(c in value for c in '\n\r\0'):
            raise ValueError('Configuration values must occupy one line')
        replacements[key] = supplicant_string(value) if key in quoted_keys else value
    lines, found = [], set()
    for line in io.StringIO(text):
        key = line.partition('=')[0].strip()
        if key in replacements:
            indent = line[:len(line) - len(line.lstrip())]
            lines.append(f'{indent}{key}={replacements[key]}\n')
            found.add(key)
        else:
            lines.append(line)
    for key, value in replacements.items():
        if key not in found:
            if lines and not lines[-1].endswith('\n'):
                lines[-1] += '\n'
            lines.append(f'{key}={value}\n')
    return ''.join(lines)


def atomic_write(path, contents, metadata=None, *, mode=None):
    """Replace durably, keeping radio secrets private even during rollback."""
    path = Path(path)
    if metadata is None:
        try:
            metadata = path.stat()
        except FileNotFoundError:
            pass
    # A same-directory temporary keeps replacement on one filesystem.
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as target:
            private = private_radio_config(path)
            permissions = 0o600 if private else mode
            if permissions is None:
                permissions = (stat.S_IMODE(metadata.st_mode)
                               if metadata else 0o600)
            os.fchmod(target.fileno(), permissions)
            if private and os.geteuid() == 0:
                os.fchown(target.fileno(), 0, 0)
            elif metadata and os.geteuid() == 0:
                os.fchown(target.fileno(), metadata.st_uid, metadata.st_gid)
            target.write(contents.encode('utf-8') if isinstance(contents, str) else contents)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
        # Persist the directory entry after persisting file contents.
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def private_radio_config(path):
    """Identify files that contain the shared admin password or HaLow SAE key."""
    return path.name == 'mesh.conf' or (
        path.name.startswith('wpa_supplicant-') and path.name.endswith('-s1g.conf'))


def secure_radio_configs(conf, wpa):
    """Tighten installed copies in place, including configurations from old releases."""
    for path in [Path(conf), *Path(wpa).glob('wpa_supplicant-*-s1g.conf')]:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        try:
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError(f'Expected a regular radio configuration file: {path}')
            private_owner = os.geteuid() == 0 and (metadata.st_uid != 0 or metadata.st_gid != 0)
            if private_owner:
                os.fchown(fd, 0, 0)
            if private_owner or stat.S_IMODE(metadata.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
                os.fsync(fd)
        finally:
            os.close(fd)


def read_json(path):
    """Read a JSON object, or return empty state on read/parse failure."""
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def load_kv_file(path):
    """Parse a key=value or key='value' file into a dict."""
    conf = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.rstrip('\n')
                if not line.strip() or line.lstrip().startswith('#'):
                    continue
                if '=' in line:
                    # Read assignments as data; never evaluate shell text.
                    k, v = line.split('=', 1)
                    key = k.strip()
                    # hostapd uses the AP passphrase literally, including any
                    # printable spaces or quotes at the ends.
                    conf[key] = v if key in {'lan_ap_key', 'wpa_passphrase'} else v.strip().strip('"\'')
    except Exception:
        pass
    return conf
