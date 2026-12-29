#!/usr/bin/env python3
"""Capture and verify the file portion of a quiesced OTS handover."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile


STATE = Path('/var/lib/manet-ots')
TREES = ('app',)
REQUIRED_FILES = ('app/config.yml',)


def file_digest(directory_fd, name, relative):
    # O_NONBLOCK also prevents blocking if a regular file is replaced by a FIFO.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory_fd), 'rb') as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f'Expected a regular file at {relative}')
        digest = hashlib.sha256()
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
        after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
        ):
            raise ValueError(f'File changed during inspection at {relative}')
    return digest.hexdigest()


def raise_walk_error(error):
    raise error


def inventory(state):
    files = {}
    for tree in TREES:
        root = state / tree
        if not stat.S_ISDIR(root.lstat().st_mode):
            raise ValueError(f'Expected a real directory at {root}')
        for path, directories, names, directory_fd in os.fwalk(root, onerror=raise_walk_error):
            relative_directory = Path(path).relative_to(state)
            if relative_directory == Path('app'):
                directories[:] = [name for name in directories if name != 'logs']
                names = [name for name in names if name != 'logs']
            for name in directories:
                if not stat.S_ISDIR(os.stat(name, dir_fd=directory_fd, follow_symlinks=False).st_mode):
                    raise ValueError(f'Expected a real directory at {relative_directory / name}')
            for name in names:
                relative = relative_directory / name
                files[relative.as_posix()] = file_digest(directory_fd, name, relative)
    return files


def capture(state, manifest):
    if manifest.is_relative_to(state):
        raise ValueError('Write the manifest outside the OTS state directory')
    files = inventory(state)
    missing = sorted(set(REQUIRED_FILES) - files.keys())
    if missing:
        raise ValueError('Required files missing: ' + ', '.join(missing))
    content = (json.dumps({'version': 1, 'files': files}, sort_keys=True) + '\n').encode('ascii')
    with tempfile.NamedTemporaryFile(dir=manifest.parent, prefix='.ots-manifest-', delete=False) as output:
        staged = Path(output.name)
        try:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
            staged.replace(manifest)
        finally:
            staged.unlink(missing_ok=True)
    print(hashlib.sha256(content).hexdigest())


def verify(state, manifest, expected_digest):
    content = manifest.read_bytes()
    if hashlib.sha256(content).hexdigest() != expected_digest:
        raise ValueError('Manifest does not match the expected SHA-256')
    checkpoint = json.loads(content)
    if not isinstance(checkpoint, dict) or checkpoint.get('version') != 1:
        raise ValueError('Unsupported OTS manifest version')
    expected = checkpoint.get('files')
    if not isinstance(expected, dict) or not all(path in expected for path in REQUIRED_FILES):
        raise ValueError('Manifest is missing the required OTS file inventory')
    actual = inventory(state)
    differences = []
    for label, paths in (
        ('missing', expected.keys() - actual.keys()),
        ('unexpected', actual.keys() - expected.keys()),
        ('changed', {path for path in actual.keys() & expected.keys() if actual[path] != expected[path]}),
    ):
        differences.extend(f'{label}: {path!r}' for path in sorted(paths))
    if differences:
        raise ValueError('\n'.join(differences))
    print(f'OTS application files match ({len(expected)} files)')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, default=STATE, help='OTS state directory')
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('capture', help='Write a file manifest and print its SHA-256').add_argument('manifest', type=Path)
    check = actions.add_parser('verify', help='Compare local files with a trusted manifest')
    check.add_argument('manifest', type=Path)
    check.add_argument('--sha256', required=True, help='Expected manifest SHA-256 from the source host')
    args = parser.parse_args()
    try:
        state = args.state.resolve(strict=True)
        if args.action == 'capture':
            manifest = args.manifest.parent.resolve(strict=True) / args.manifest.name
            capture(state, manifest)
        else:
            if not re.fullmatch(r'[a-fA-F0-9]{64}', args.sha256):
                raise ValueError('Expected a 64-digit SHA-256')
            verify(state, args.manifest, args.sha256.lower())
    except (OSError, ValueError) as error:
        parser.exit(1, f'OTS state verification: {error}\n')


if __name__ == '__main__':
    main()
