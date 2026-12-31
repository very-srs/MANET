#!/usr/bin/env python3
"""Install and update OpenTAKServer on a radio that is already set up.

Every MANET release carries one OTS bundle: the container images and the
Debian packages they need. A tools update brings new Compose and configuration
files, but not the images. The files that belong to the installed images are
therefore kept in the OTS state directory, and the services run from there. A
radio keeps its OTS version until its administrator asks for the new one, or
chose to always update it.

This module selects the bundle that belongs to the radio's MANET version.
/usr/local/share/manet/ots/install.sh downloads, checks and installs it.
"""

import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

import manet_release


STATE = Path('/var/lib/manet-ots')
ASSETS = Path('/usr/local/share/manet/ots')
PKI = Path('/etc/manet/tak-pki')
VERSION_FILE = Path('/etc/manet_version.txt')
# A link to the directory with the files of the installed version.
PACKAGE = STATE / 'package'
# What compose.yml mounts from beside itself.
FILES = ('compose.yml', 'nginx.conf', 'rabbitmq.conf', 'rabbitmq-offline-entrypoint.sh', 'relay.py')
# The digest of the installed bundle's SHA256SUMS. Copies compare it.
BUNDLE = 'bundle.sha256'
# Present when this radio takes the new OTS version with every MANET update.
ALWAYS = STATE / 'always-update'
UNIT = 'manet-ots-install.service'
SERVICES = ('manet-ots.service', 'manet-ots-copy.service')
# What the web page shows. install.sh writes the step and the download size.
STATUS = Path('/run/manet-ots-install/status')
ERROR = STATUS.with_name('error')
# The certificates a radio gets when it is flashed. Only the flashing
# computer can issue them.
CERTIFICATES = ('root.pem', 'issuer.key', 'ots-host', 'ots-server.pem', 'ots-server.key')
SHA256 = re.compile(r'[0-9a-f]{64}')


class PackageError(ValueError):
    """An installation or update that cannot go on, with the reason."""


def read(path):
    """Return a stripped small text file, or '' when it is absent."""
    try:
        return Path(path).read_text(encoding='utf-8').strip()
    except (OSError, UnicodeError):
        return ''


def images(package=None):
    """List the container images that a package's compose.yml names."""
    text = read(Path(package or PACKAGE) / 'compose.yml')
    return tuple(dict.fromkeys(re.findall(r'^\s*image: (\S+)$', text, re.M)))


def ots_version(package=None):
    """Return a package's OTS version, the tag of its OTS image, or ''."""
    return next((image.partition(':')[2] for image in images(package)
                 if image.startswith('manet-ots:')), '')


def newer(offered, current):
    """Return whether one OTS version, such as 1.8.4-p4, follows another."""
    return [int(part) for part in re.findall(r'\d+', offered)] > \
        [int(part) for part in re.findall(r'\d+', current)]


def certified():
    """Return whether this radio got the certificates that OTS needs."""
    return all((PKI / name).is_file() for name in CERTIFICATES)


def installed():
    """Return whether an OTS installation finished on this radio."""
    return (STATE / 'compose.env').is_file()


def update_available():
    """Return the newer OTS version of the installed MANET release, or ''."""
    offered, current = ots_version(ASSETS), ots_version()
    return offered if installed() and current and newer(offered, current) else ''


def set_package(source, bundle):
    """Make the files in source the installed package, in one step."""
    source = Path(source)
    staged = Path(tempfile.mkdtemp(prefix='package.', dir=STATE))
    link = staged.with_name('.' + staged.name)
    try:
        for name in FILES:
            shutil.copyfile(source / name, staged / name)
            # The containers read these files as other users.
            (staged / name).chmod((source / name).stat().st_mode & 0o755)
        (staged / BUNDLE).write_text(bundle + '\n', encoding='ascii')
        staged.chmod(0o755)
        os.sync()
        link.symlink_to(staged.name)
        os.replace(link, PACKAGE)
    except OSError:
        link.unlink(missing_ok=True)
        shutil.rmtree(staged, ignore_errors=True)
        raise
    os.sync()
    for old in STATE.glob('package.*'):
        if old.name != staged.name:
            shutil.rmtree(old, ignore_errors=True)


def matches(source, bundle):
    """Return whether the installed package already is this one."""
    try:
        return read(PACKAGE / BUNDLE) == bundle and all(
            (PACKAGE / name).read_bytes() == (Path(source) / name).read_bytes() for name in FILES)
    except OSError:
        return False


def keep():
    """Hold on to the files of the installed version during a tools update.

    The updater runs this before and after it replaces the shipped files.
    Releases up to 0.590 had no copy of them. Fixes to the files of the same
    OTS version are taken at once, as they need no new images.
    """
    if not installed():
        return
    current = ots_version()
    if current and current != ots_version(ASSETS):
        return
    bundle = read(PACKAGE / BUNDLE) or read(PKI / 'ots-bundle.sha256')
    if not matches(ASSETS, bundle):
        set_package(ASSETS, bundle)


def check_allowed():
    """Refuse an installation or update that cannot work, before its download."""
    if not certified():
        raise PackageError('This radio has no certificates for OpenTAKServer. Flash it again to add them.')
    offered, current = ots_version(ASSETS), ots_version()
    if current and newer(current, offered):
        raise PackageError(f'This radio has OpenTAKServer {current}. MANET {release_version()} '
                           f'carries the older {offered}.')
    if not installed():
        return
    import manet_ots_copy as copy
    if copy.handover_view():
        raise PackageError('A move of the OpenTAKServer service is not finished. Finish it first.')
    if copy.relay.read_record(copy.REPLICA).get('state') in ('seeding', 'promoting'):
        raise PackageError('This radio is receiving the OpenTAKServer service. Wait until that is done.')


def release_version():
    """Return the installed MANET version."""
    return read(VERSION_FILE).split('\n')[0]


def release_bundle(fetch=manet_release.download):
    """Return the URL, digests and size of the bundle for this MANET version."""
    installed_version = release_version()
    tag = 'v' + installed_version
    if not manet_release.TAG_PATTERN.fullmatch(tag):
        raise PackageError('This radio\'s MANET version is unknown.')
    with tempfile.TemporaryDirectory(prefix='manet-ots-') as scratch:
        target = Path(scratch) / 'manifest.json'
        try:
            fetch(f'{manet_release.DOWNLOADS}/{tag}/manet-release.json', target, 4 * 1024 * 1024)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            if '404' in str(error):
                raise PackageError(f'MANET {installed_version} is no longer available for download. '
                                   'Update MANET on this radio, then try again.') from error
            raise PackageError('Could not reach the MANET releases on GitHub. '
                               'Connect this radio to the internet and try again.') from error
        manifest = manet_release.validate_manifest(json.loads(target.read_text(encoding='utf-8')), tag)
    record = manifest.get('ots_bundle')
    if not record:
        raise PackageError(f'MANET {installed_version} was released without OpenTAKServer.')
    if record['version'] != ots_version(ASSETS):
        raise PackageError(f'The release carries OpenTAKServer {record["version"]}, '
                           f'but this radio expects {ots_version(ASSETS)}.')
    asset = manifest['assets'][manet_release.OTS_BUNDLE]
    return (manet_release.asset_url(manifest, manet_release.OTS_BUNDLE), asset['sha256'],
            record['sums_sha256'], str(asset['size']))


@contextlib.contextmanager
def move_lock():
    """Keep moves of the service out while its containers are replaced."""
    from manet_ots_copy import HANDOVER_LOCK

    # Learning a phone issuer also takes this lock, for a moment.
    deadline = time.monotonic() + 30
    with open(HANDOVER_LOCK, 'a') as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() > deadline:
                    raise PackageError('The OpenTAKServer service is being moved. '
                                       'Wait until that is done.') from error
            time.sleep(1)
        yield


def run_step(*args, check=True, timeout=300):
    """Run a local command and report its last line when it fails."""
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        message = (result.stderr or result.stdout).strip().splitlines()
        raise PackageError(f'{args[0]} failed: {message[-1] if message else result.returncode}')
    return result


def enabled(unit):
    """Return whether systemd starts a unit at boot."""
    return run_step('systemctl', 'is-enabled', '--quiet', unit, check=False).returncode == 0


def adopt(bundle):
    """Switch this radio to the images install.sh just loaded.

    A radio that serves OTS, or keeps a copy of it, stops for the switch and
    then starts again. The database and files stay where they are.
    """
    if not SHA256.fullmatch(bundle):
        raise PackageError('Invalid OpenTAKServer bundle digest')
    if matches(ASSETS, bundle):
        return
    previous = images()
    if not previous or not installed():
        set_package(ASSETS, bundle)
        return
    with move_lock():
        check_allowed()
        restart = [unit for unit in SERVICES if enabled(unit)]
        try:
            run_step('systemctl', 'stop', *SERVICES)
            # Without the old containers their images can go. Volumes stay.
            run_step('docker', 'compose', '--env-file', str(STATE / 'compose.env'),
                '-f', str(PACKAGE / 'compose.yml'), 'down')
            set_package(ASSETS, bundle)
        except (OSError, ValueError, subprocess.SubprocessError):
            # The old version is still complete, so let it serve again.
            for unit in restart:
                run_step('systemctl', 'start', '--no-block', unit, check=False)
            raise
    for unit in restart:
        # The first start of a new version can also change the database.
        if run_step('systemctl', 'start', unit, check=False, timeout=1500).returncode:
            raise PackageError(f'OpenTAKServer {ots_version()} is installed but did not start. '
                               f'See journalctl -u {unit}.')
    for image in previous:
        if image not in images():
            run_step('docker', 'image', 'rm', image, check=False)


def run_installer():
    """Run install.sh for the web page, keeping its last line if it fails."""
    ERROR.unlink(missing_ok=True)
    message = ''
    with subprocess.Popen([str(ASSETS / 'install.sh')], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors='replace',
                          env=dict(os.environ, MANET_OTS_STATUS=str(STATUS))) as process:
        for line in process.stdout:
            print(line, end='', flush=True)
            message = line.strip() or message
    STATUS.unlink(missing_ok=True)
    if process.returncode:
        ERROR.write_text(message[:300] + '\n', encoding='utf-8')
    return process.returncode


def start_installer():
    """Start an installation or update in the background."""
    ERROR.unlink(missing_ok=True)
    run_step('systemctl', 'start', '--no-block', UNIT, timeout=10)


def set_always(wanted):
    """Remember whether this radio takes the new OTS version with every MANET update."""
    if wanted:
        ALWAYS.touch(mode=0o600)
    else:
        ALWAYS.unlink(missing_ok=True)


def auto():
    """Start the update after a MANET update if this radio always takes it."""
    if ALWAYS.is_file() and update_available():
        start_installer()
        print(f'Updating OpenTAKServer to {update_available()} in the background')


def progress():
    """Return the running installation's step, or why the last one failed."""
    state = run_step('systemctl', 'show', '--property=ActiveState', '--value', UNIT, check=False, timeout=3)
    if state.stdout.strip() != 'activating':
        error = read(ERROR)
        return {'running': False, **({'error': error} if error else {})}
    step, _, total = read(STATUS).partition('\n')
    view = {'running': True, 'step': step or 'Preparing'}
    if total.isdecimal() and int(total):
        sizes = []
        for part in STATE.glob('download.*/bundle.tar'):
            with contextlib.suppress(OSError):
                sizes.append(part.stat().st_size)
        view['percent'] = min(100, max(sizes, default=0) * 100 // int(total))
    return view


def main():
    """Run one step for install.sh, the updater or the installer service."""
    global STATE, ASSETS, PKI, PACKAGE
    parser = argparse.ArgumentParser(description=__doc__.partition('\n')[0])
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('install', help='install or update OTS from this MANET version\'s release')
    actions.add_parser('check', help='check that OTS can be installed or updated now')
    actions.add_parser('release', help='print the URL, digests and size of the release\'s bundle')
    switch = actions.add_parser('adopt', help='switch to the images just loaded')
    switch.add_argument('bundle', help='SHA-256 of the bundle\'s SHA256SUMS')
    keeping = actions.add_parser('keep', help='keep the files of the installed OTS version')
    keeping.add_argument('--root', type=Path, default=Path('/'))
    actions.add_parser('auto', help='update OTS if this radio always takes the new version')
    args = parser.parse_args()
    try:
        if args.action == 'install':
            sys.exit(run_installer())
        elif args.action == 'check':
            check_allowed()
        elif args.action == 'release':
            print(*release_bundle())
        elif args.action == 'adopt':
            adopt(args.bundle)
        elif args.action == 'keep':
            STATE, ASSETS, PKI = (args.root / path.relative_to('/') for path in (STATE, ASSETS, PKI))
            PACKAGE = STATE / 'package'
            keep()
        elif args.action == 'auto':
            auto()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(str(error))


if __name__ == '__main__':
    main()
