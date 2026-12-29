#!/usr/bin/env python3
"""Bring the radio roles and settings of releases before 0.589 up to date.

Before 0.589 a hotspot without a radio of its own took the 5 GHz radio out of
the mesh, and setup recorded that radio as the hotspot's. Now the hotspot
shares it, and only a radio outside the mesh is recorded. An update keeps the
role files, so the recorded radio would stay out of the mesh.
Remove this helper together with its block in manet-update-oneshot.sh.
"""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

from manet_config_io import atomic_write

IFACE = re.compile(r'wlan\d+')
SHARED = 'manetap'


class Migration:
    """Rewrite the files that radio-setup.sh derives from the radio roles."""

    def __init__(self, root=Path('/')):
        self.root = Path(root)
        self.roles = self.root / 'var/lib'
        # Repairing files under another root must not touch this host.
        self.live = self.root == Path('/')

    def run(self, *args):
        """Run a bounded command and fail the update on errors."""
        if not self.live:
            if args[0] != 'systemctl' or args[1] not in ('enable', 'disable'):
                return ''
            args = ('systemctl', '--root', str(self.root),
                    *(arg for arg in args[1:] if arg != '--now'))
        return subprocess.run(args, check=True, capture_output=True, text=True, timeout=60).stdout

    def role(self, name):
        """Read one role file, empty when it does not exist."""
        path = self.roles / name
        return path.read_text().strip() if path.exists() else ''

    def legacy(self):
        """Return the hotspot's own radio and the mesh radio it had taken."""
        saved = self.roles / 'wifi-uplink-restore.json'
        before = json.loads(saved.read_text()) if saved.exists() else {}
        # An active uplink replaced the live roles and saved the original ones.
        spare = before.get('no_mesh_if', self.role('no_mesh_if')).split()
        dedicated = next((name for name in spare if name != SHARED), '')
        others = {dedicated, *self.role('halow_if').split()}
        # A saved uplink can have moved the hotspot to a second radio.
        taken = [name for name in dict.fromkeys(
            (before.get('ap_interface', ''), self.role('ap_interface')))
            if IFACE.fullmatch(name) and name not in others]
        return dedicated, taken

    def network_file(self, iface):
        """Let networkd manage this mesh radio."""
        mac = (self.root / 'sys/class/net' / iface / 'address').read_text().strip()
        network = self.root / 'etc/systemd/network'
        atomic_write(network / f'30-{iface}.network',
                     f'[Match]\nMACAddress={mac}\n\n[Network]\n\n[Link]\n'
                     'RequiredForOnline=no\nMTUBytes=1532\n', mode=0o644)
        # An uplink on another radio had moved the hotspot here. This file
        # sorts first and would keep the radio away from networkd.
        (network / f'05-{iface}-hotspot.network').unlink(missing_ok=True)

    def mesh_config(self, radio, iface, band):
        """Write the mesh settings that setup left out for a hotspot radio.

        Both copies must exist before the record of the hotspot goes, because
        nothing else writes them after a power cut. They hold the start
        channel, as after setup. Joining the mesh writes the current one.
        """
        import manet_static_channels as static_channels
        config = radio.settings()
        acs = config.get('acs', '').lower() in ('y', 'yes', 'true', '1')
        plan = static_channels.DEFAULTS if acs else static_channels.load(radio.static_plan)
        for suffix in ('-lobby', ''):
            path = radio.wpa / f'wpa_supplicant-{iface}{suffix}.conf'
            if not path.exists():
                atomic_write(path, radio.render_config(config, plan[band]), mode=0o600)

    def roles_to_mesh(self):
        """Return a mesh radio that the hotspot had to itself."""
        dedicated, taken = self.legacy()
        if not taken and self.role('ap_interface') == dedicated:
            (self.roles / 'ap_mesh_band').unlink(missing_ok=True)
            if not (self.root / 'run/manet-eud-ap/interface').exists():
                # ATAK admits phones on the hotspot that its start hook records.
                self.run('systemctl', 'daemon-reload')
                self.run('systemctl', 'try-restart', 'hostapd.service')
            return
        from manet_ap_mesh import Transition, locked
        from manet_wifi_uplink import BANDS, WifiUplink
        radio = Transition()
        radio.roles = self.roles
        if not self.live:
            radio.channel_lock = self.root / 'run/channel-election.lock'
            radio.conf = self.root / 'etc/mesh.conf'
            radio.wpa = self.root / 'etc/wpa_supplicant'
            radio.static_plan = self.root / 'etc/manet/static-channels.json'
        uplink = WifiUplink(radio)
        # Stop outside the channel lock, which the hotspot's start also takes.
        self.run('systemctl', 'disable', '--now', 'hostapd.service')
        with locked(radio.channel_lock):
            for iface in taken:
                self.network_file(iface)
                if iface in BANDS:
                    self.mesh_config(radio, iface, BANDS[iface])
            self.run('systemctl', 'daemon-reload')
            for iface in taken:
                self.run('systemctl', 'enable', f'wpa_supplicant@{iface}.service')
            self.run('networkctl', 'reload')
            # An uplink returns its radio to the mesh when it ends.
            returned = [iface for iface in taken
                        if iface in BANDS and iface != self.role('wifi_uplink_if')]
            for iface in tuple(returned):
                try:
                    radio.set_roles(iface, BANDS[iface])
                except ValueError as error:
                    # Another radio has this band by now. Retrying cannot help.
                    print(f'WARNING: {iface} stays out of the mesh: {error}')
                    returned.remove(iface)
            # The guard keeps the mesh off the recorded hotspot radio. This
            # record also tells a repeated run what to do, so it goes last.
            atomic_write(self.roles / 'ap_interface', dedicated + '\n', mode=0o644)
            for iface in returned if self.live else ():
                try:
                    uplink.rejoin_mesh(iface)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                    # The roles are right, so the next start brings it up.
                    print(f'WARNING: {iface} joins the mesh at the next restart: {error}')
        (self.roles / 'ap_mesh_band').unlink(missing_ok=True)
        print('manet-migrate-0589: the hotspot now shares the mesh radio')

    def device_name(self):
        """Keep the label that is now called the Radio Device Name."""
        conf = self.root / 'etc/mesh.conf'
        if not conf.exists():
            return
        lines = conf.read_text().rstrip('\n').split('\n')
        if not any(line.startswith('operator_name=') for line in lines):
            return
        named = any(line.startswith('device_name=') for line in lines)
        kept = ['device_name=' + line.partition('=')[2] if line.startswith('operator_name=')
                else line for line in lines
                if not (named and line.startswith('operator_name='))]
        atomic_write(conf, '\n'.join(kept) + '\n', mode=0o600)
        print('manet-migrate-0589: kept the radio device name')


def main():
    """Apply both migrations under the given root."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path('/'))
    migration = Migration(parser.parse_args().root)
    migration.device_name()
    migration.roles_to_mesh()


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'manet-migrate-0589: {error}', file=sys.stderr)
        sys.exit(1)
