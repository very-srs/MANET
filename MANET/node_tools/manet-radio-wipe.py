#!/usr/bin/env python3
"""Erase the root disk of a radio with a locally verified wipe order."""

import base64
from contextlib import ExitStack
import ctypes
import errno
import fcntl
import mmap
import os
from pathlib import Path
import re
import signal
import stat
import struct
import subprocess
import sys
import time

import NodeInfo_pb2
from manet_admin import password_from_conf
from manet_radio_wipe import CONFIRMATION, CONFIRMATION_TYPE, WipeState, fingerprint_of_issuer, record, root_disk

BLKGETSIZE64 = 0x80081272
BLKDISCARD = 0x1277
BLKSECDISCARD = 0x127d
FIFREEZE = 0xc0045877
FITHAW = 0xc0045878
MMC_COMMAND = struct.Struct('=ii14IQ')
MMC_IOC_CMD = 0xc000b300 | (MMC_COMMAND.size << 16)
MMC_R1 = 0x15
MMC_R1B = MMC_R1 | 0x08
MMC_ADTC = 0x20
MMC_STATUS_ERROR = 0xfdffa080
EXT_CSD_SEC_FEATURE_SUPPORT = 231
EXT_CSD_SEC_SANITIZE = 1 << 6
MMC_SANITIZE_TIMEOUT_MS = 30 * 60 * 1000
RFKILL_BLOCK_ALL = struct.pack('=IBBBB', 0, 0, 3, 1, 0)
LINUX_REBOOT_CMD_POWER_OFF = 0x4321fedc
CHUNK = 4 * 1024 * 1024
ALFRED_SEND_WINDOW = 12
UNSUPPORTED = {errno.ENOTTY, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS}
BUSCTL = ['/usr/bin/busctl', '--system', '--timeout=5s']
MANAGER = ['org.freedesktop.systemd1', '/org/freedesktop/systemd1', 'org.freedesktop.systemd1.Manager']
HUNG_TASK_PANIC = Path('/proc/sys/kernel/hung_task_panic')


def mmc_command(opcode, *, arg=0, flags=MMC_R1, write=0, pointer=0, size=0, timeout=0):
    """Pack linux/mmc/ioctl.h's 72-byte arm64 mmc_ioc_cmd."""
    return bytearray(MMC_COMMAND.pack(write, 0, opcode, arg, 0, 0, 0, 0,
                                      flags, size, int(bool(size)), 0, 0, 0, timeout, 0, pointer))


def sanitize_command():
    """Request the eMMC EXT_CSD SANITIZE_START switch and wait for R1B."""
    arg = (3 << 24) | (165 << 16) | (1 << 8)
    return mmc_command(6, arg=arg, flags=MMC_R1B, write=1, timeout=MMC_SANITIZE_TIMEOUT_MS)


class Device:
    """Use already-open file descriptors for all operations after confirmation."""

    def __init__(self, disk, size, emmc=False, *, rfkill=None, sysrq=None, reboot=None):
        """Prepare I/O buffers and probe eMMC while the filesystem is intact."""
        self.disk, self.size = disk, size
        self.rfkill, self.sysrq, self.reboot = rfkill, sysrq, reboot
        self.extent = struct.pack('=QQ', 0, size)
        self.supports_sanitize = False
        if emmc:
            try:
                self.supports_sanitize = self.read_sanitize_support()
            except OSError as error:
                # Erase by the other methods rather than not at all.
                print(f'Radio wipe: no eMMC sanitize ({error})', file=sys.stderr, flush=True)
        self.sanitize_request = sanitize_command()
        self.zeroes = mmap.mmap(-1, CHUNK)

    def read_sanitize_support(self):
        """Read EXT_CSD on a confirmed MMC card, never send CMD8 to an SD card."""
        data = ctypes.create_string_buffer(512)
        request = mmc_command(8, flags=MMC_R1 | MMC_ADTC, pointer=ctypes.addressof(data), size=512)
        fcntl.ioctl(self.disk, MMC_IOC_CMD, request)
        if MMC_COMMAND.unpack(request)[4] & MMC_STATUS_ERROR:
            raise OSError(errno.EIO, 'Reading eMMC EXT_CSD failed')
        return bool(data.raw[EXT_CSD_SEC_FEATURE_SUPPORT] & EXT_CSD_SEC_SANITIZE)

    def discard(self, secure=False):
        """Return false for media or drivers without the requested discard."""
        try:
            fcntl.ioctl(self.disk, BLKSECDISCARD if secure else BLKDISCARD, self.extent)
        except OSError as error:
            if error.errno not in UNSUPPORTED:
                raise
            return False
        return True

    def sanitize(self):
        """Run the kernel's synchronous MMC sanitize command."""
        fcntl.ioctl(self.disk, MMC_IOC_CMD, self.sanitize_request)
        return True

    def overwrite(self):
        """Zero every logical sector with preallocated, page-aligned large writes."""
        data = memoryview(self.zeroes)
        for offset in range(0, self.size, CHUNK):
            length = min(CHUNK, self.size - offset)
            if os.pwrite(self.disk, data[:length], offset) != length:
                raise OSError(errno.EIO, 'Short write while erasing the radio')
        os.fsync(self.disk)

    def block_radios(self):
        """Block all rfkill technologies with a single kernel event."""
        if self.rfkill is None:
            return
        if os.write(self.rfkill, RFKILL_BLOCK_ALL) != len(RFKILL_BLOCK_ALL):
            raise OSError(errno.EIO, 'Short rfkill write')

    def power_off(self):
        """Use SysRq poweroff, with the immediate reboot syscall as fallback."""
        try:
            if self.sysrq is not None and os.write(self.sysrq, b'o') == 1:
                # SysRq queues power-off work and can return before it runs.
                time.sleep(10)
        except OSError:
            pass
        self.reboot(LINUX_REBOOT_CMD_POWER_OFF)


def execute(device, confirm, minimum_radio_time=0):
    """Publish the receipt, erase the media, then take the radios and power down."""
    confirm()
    return erase_and_power_off(device, time.monotonic() + minimum_radio_time)


def attempt(step, *args):
    """Run one erase step, reporting a failure and letting the next method try."""
    try:
        return step(*args)
    except OSError as error:
        os.write(2, b'Radio erase step failed, errno %d\n' % (error.errno or errno.EIO))
        return None


def erase(device):
    """Destroy as much as the media allows, falling back method by method."""
    discarded = attempt(device.discard)
    # Sanitize purges every unmapped block, so it finishes a discard.
    if device.supports_sanitize and discarded and attempt(device.sanitize) is not None:
        return
    if attempt(device.discard, True):
        return
    attempt(device.overwrite)
    attempt(device.discard)
    if device.supports_sanitize:
        # Purges the stale copies the overwrite left behind.
        attempt(device.sanitize)


def erase_and_power_off(device, radio_deadline):
    """Run only memory-resident operations against pre-opened descriptors.

    Every outcome ends with the radios off and the power down: a radio that
    has started erasing is of no further use, and the mesh has revoked it.
    """
    erase(device)
    # A fast discard still leaves Alfred time to sync its queued receipt.
    time.sleep(max(0, radio_deadline - time.monotonic()))
    try:
        device.block_radios()
    except OSError as error:
        os.write(2, b'Radio rfkill failed, errno %d\n' % (error.errno or errno.EIO))
    device.power_off()
    return 1


def confirmation_payload(state):
    """Recheck that the order still names the certificate installed on disk."""
    own = fingerprint_of_issuer(state.issuer)
    snapshot = state.snapshot()
    boot, seconds = state.clock()
    orders = state.live(snapshot, state.elapsed(snapshot, boot, seconds))
    order = next((entry['wire'] for entry in orders if entry['wire'][:32] == own), None)
    if not order:
        raise ValueError('No live verified wipe order names this radio')
    password = password_from_conf(state.conf)
    receipt = record(password, own, CONFIRMATION)
    frame = NodeInfo_pb2.NodeTelemetry(radio_wipe=[bytes.fromhex(order)], radio_wiped=[receipt])
    return base64.b64encode(frame.SerializeToString())


def publish(payload):
    """Hand the prepared receipt to the already-running Alfred daemon."""
    subprocess.run(['/usr/sbin/alfred', '-s', str(CONFIRMATION_TYPE)], input=payload,
                   stdout=subprocess.DEVNULL, check=True, timeout=5)


def watchdog_property(*args):
    """Read or update PID 1's runtime watchdog via systemd's manager interface."""
    verb, *value = args
    result = subprocess.run([*BUSCTL, verb, *MANAGER,
                             'RuntimeWatchdogUSec', *value],
                            capture_output=True, text=True, check=True, timeout=6)
    return result.stdout.strip()


def pause_reset_sources(rollback):
    """Suppress configured watchdog and hung-task resets before the disk vanishes."""
    kind, value = watchdog_property('get-property').split()
    if kind != 't' or not value.isdecimal():
        raise ValueError('Could not verify the runtime watchdog configuration')
    if value != '0':
        watchdog_property('set-property', 't', '0')
        rollback.callback(watchdog_property, 'set-property', 't', value)
    deadline = time.monotonic() + 5
    while True:
        armed = any(path.read_text().strip() != 'inactive'
                    for path in Path('/sys/class/watchdog').glob('watchdog*/state'))
        if not armed:
            break
        if time.monotonic() >= deadline:
            raise ValueError('A hardware watchdog is still armed')
        time.sleep(.1)
    if HUNG_TASK_PANIC.exists():
        prior = HUNG_TASK_PANIC.read_text()
        if int(prior):
            HUNG_TASK_PANIC.write_text('0\n')
            rollback.callback(HUNG_TASK_PANIC.write_text, prior)


def disk_devices(sysdisk):
    """List device numbers for the disk and all its normal partitions."""
    known = {(sysdisk / 'dev').read_text().strip()}
    for child in sysdisk.iterdir():
        if (child / 'partition').is_file():
            known.add((child / 'dev').read_text().strip())
    return known


def proc_path(value):
    """Decode an escaped path from proc mount or swap tables."""
    return re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), value)


def mounted_filesystems(known):
    """Find writable filesystems on the disk and reject a separate boot disk."""
    mounts = {}
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        before, _, after = line.partition(' - ')
        fields = before.split()
        dev, fsroot, pathname = fields[2:5]
        path = proc_path(pathname)
        if dev not in known:
            if path in ('/boot', '/boot/firmware'):
                raise ValueError('The boot filesystem is on a different disk')
            continue
        filesystem, _, flags = after.split(maxsplit=2)
        if fsroot == '/' and 'rw' in flags.split(','):
            mounts.setdefault(dev, (path, filesystem))
    return sorted(mounts.values(), reverse=True)


def prevent_writeback(sysdisk, files, rollback):
    """Quiesce mounted filesystems before issuing raw writes to their backing disk."""
    devices = disk_devices(sysdisk)
    for line in Path('/proc/swaps').read_text().splitlines()[1:]:
        entry = os.stat(proc_path(line.split()[0]))
        dev = entry.st_rdev if stat.S_ISBLK(entry.st_mode) else entry.st_dev
        if f'{os.major(dev)}:{os.minor(dev)}' in devices:
            raise ValueError('The wipe disk has active swap')
    for path, filesystem in mounted_filesystems(devices):
        if filesystem in ('vfat', 'msdos'):
            # FAT has no FIFREEZE. Remounting the boot filesystem flushes it.
            subprocess.run(['/usr/bin/mount', '-o', 'remount,ro', path], check=True, timeout=20)
            rollback.callback(subprocess.run, ['/usr/bin/mount', '-o', 'remount,rw', path],
                              check=True, timeout=20)
        else:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
            files.callback(os.close, fd)
            fcntl.ioctl(fd, FIFREEZE, 0)
            rollback.callback(fcntl.ioctl, fd, FITHAW, 0)


def warn(text):
    """Report a degraded step before the disk is touched."""
    print(f'Radio wipe: {text}', file=sys.stderr, flush=True)


def optional_open(path, files):
    """Open a power or radio control file, or carry on without it."""
    try:
        fd = os.open(path, os.O_WRONLY)
    except OSError as error:
        warn(f'cannot open {path}: {error}')
        return None
    files.callback(os.close, fd)
    return fd


def run_wipe_executor(instance):
    """Preflight all device and kernel resources before the point of no return."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    disk, sysdisk = root_disk()
    if instance != disk.name:
        raise ValueError('Wipe unit instance does not match the disk holding root')
    payload = confirmation_payload(WipeState())
    libc = ctypes.CDLL(None, use_errno=True)
    libc.reboot.argtypes = [ctypes.c_int]
    with ExitStack() as files:
        disk_fd = os.open(disk, os.O_RDWR | os.O_DIRECT | os.O_SYNC | os.O_NOFOLLOW)
        files.callback(os.close, disk_fd)
        device_stat = os.fstat(disk_fd)
        dev = f'{os.major(device_stat.st_rdev)}:{os.minor(device_stat.st_rdev)}'
        if not stat.S_ISBLK(device_stat.st_mode) or dev != (sysdisk / 'dev').read_text().strip():
            raise ValueError('Opened device does not match the physical root disk')
        length = struct.unpack('=Q', fcntl.ioctl(disk_fd, BLKGETSIZE64, bytes(8)))[0]
        if not length:
            raise ValueError('The root disk has no usable capacity')
        sysrq, rfkill = optional_open('/proc/sysrq-trigger', files), optional_open('/dev/rfkill', files)
        emmc = disk.name.startswith('mmcblk') and (sysdisk / 'device/type').read_text().strip() == 'MMC'
        device = Device(disk_fd, length, emmc, rfkill=rfkill, sysrq=sysrq, reboot=libc.reboot)
        if libc.mlockall(1 | 2) != 0:
            warn(f'mlockall failed with errno {ctypes.get_errno()}')
        with ExitStack() as rollback:
            # These safeguards help the erase finish. None of them may stop it.
            for safeguard in (lambda: pause_reset_sources(rollback),
                              lambda: prevent_writeback(sysdisk, files, rollback)):
                try:
                    safeguard()
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    warn(f'continuing without a safeguard: {error}')

            def confirm():
                try:
                    publish(payload)
                except (OSError, subprocess.SubprocessError) as error:
                    warn(f'receipt not sent: {error}')
                # Beyond this point the disk may disappear. Do not roll back
                # or open files, import modules, or invoke any helper.
                rollback.pop_all()

            return execute(device, confirm, ALFRED_SEND_WINDOW)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit('The instance must name the whole physical disk holding root')
    try:
        result = run_wipe_executor(sys.argv[1])
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'Radio wipe preflight failed: {error}')
    os._exit(result)
