#!/usr/bin/env python3
"""Rebind Libation's default profile to snapd's identical refresh copy."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile


class MigrationError(RuntimeError):
    pass


class CommittedMigrationError(MigrationError):
    """The atomic replacement committed, but directory durability is uncertain."""


def require(ok, message):
    if not ok:
        raise MigrationError(message)


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, 'The profile configuration has duplicate keys.')
        value[key] = item
    return value


def ordinary(path, directory=False):
    require(path.is_absolute() and path.resolve() == path and '..' not in path.parts,
            'A profile path contains an alias.')
    info = path.lstat()
    require(info.st_uid == os.getuid(), 'A profile file has a different owner.')
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode),
            'A profile entry is not an ordinary file or directory.')
    return info


def identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def make_private(path, directory=False):
    before = ordinary(path, directory)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK |
                 (os.O_DIRECTORY if directory else 0))
    try:
        opened = os.fstat(fd)
        require(identity(opened) == identity(before), 'Backup changed while opening it.')
        require(directory or opened.st_nlink == 1, 'A migration backup has multiple links.')
        os.fchmod(fd, 0o700 if directory else 0o600)
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def digest(path):
    before = ordinary(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        require(identity(os.fstat(stream.fileno())) == identity(before), 'Profile changed while opening it.')
        result = hashlib.file_digest(stream, 'sha256').digest()
        require(identity(os.fstat(stream.fileno())) == identity(before), 'Profile changed while reading it.')
    return result


def configuration(path):
    before = ordinary(path)
    require(before.st_size <= 1 << 20, 'The profile configuration is unexpectedly large.')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        require(identity(os.fstat(stream.fileno())) == identity(before), 'Configuration changed while opening it.')
        raw = stream.read((1 << 20) + 1)
        require(len(raw) <= 1 << 20 and identity(os.fstat(stream.fileno())) == identity(before),
                'Configuration changed while reading it.')
    value = json.loads(raw, object_pairs_hook=unique_object)
    require(isinstance(value, dict) and isinstance(value.get('LibationFiles'), str),
            'The profile configuration has no explicit location.')
    return raw, value


def inventory(root):
    result = {}
    ordinary(root, directory=True)
    for parent, dirs, files in os.walk(root, followlinks=False):
        for name in sorted(dirs + files):
            path = Path(parent) / name
            info = ordinary(path, directory=name in dirs)
            relative = str(path.relative_to(root))
            # appsettings is the pointer we are repairing. SQLite's shared-memory
            # index is disposable; the database and WAL must match byte for byte.
            if relative in ('appsettings.json', 'LibationContext.db-shm'):
                require(stat.S_ISREG(info.st_mode), 'An excluded profile entry is not a regular file.')
                continue
            result[relative] = (identity(info), stat.S_ISDIR(info.st_mode))
    return result


def equivalent(source, target):
    source_raw, source_config = configuration(source / 'appsettings.json')
    target_raw, target_config = configuration(target / 'appsettings.json')
    def other_fields(value):
        return json.dumps({k: v for k, v in value.items() if k != 'LibationFiles'},
                          sort_keys=True, allow_nan=False)
    require(other_fields(source_config) == other_fields(target_config),
            'The old and copied configuration fields differ; automatic selection was refused.')
    before_source, before_target = inventory(source), inventory(target)
    require(before_source.keys() == before_target.keys(),
            'The old and copied profiles have different entries; automatic selection was refused.')
    for name, (_, directory) in before_source.items():
        require(directory == before_target[name][1], 'The old and copied profiles have different entry types.')
        if not directory:
            require(digest(source / name) == digest(target / name),
                    'The old and copied profiles differ; automatic selection was refused.')
    require(inventory(source) == before_source and inventory(target) == before_target,
            'Profile data changed during the comparison.')
    require(configuration(source / 'appsettings.json')[0] == source_raw and
            configuration(target / 'appsettings.json')[0] == target_raw,
            'Configuration changed during the comparison.')


@contextlib.contextmanager
def migration_lock(common):
    ordinary(common, directory=True)
    fd = os.open(common / '.libation-refresh.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1,
                'The profile migration lock is not an owned regular file.')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MigrationError('Another Libation launch is checking the profile; try again shortly.') from None
        yield
    finally:
        os.close(fd)


def rebind(data, common, xdg):
    data, common, xdg = Path(data), Path(common), Path(xdg)
    require(re.fullmatch(r'(?:[1-9][0-9]*|x[1-9][0-9]*)', data.name), 'Invalid snap data revision.')
    require(common == data.parent / 'common', 'Snap data and common directories disagree.')
    if xdg != data / '.local/share':
        return 'custom-xdg'
    ordinary(data, directory=True)
    with migration_lock(common):
        target = xdg / 'Libation'
        config = target / 'appsettings.json'
        if not config.exists() and not config.is_symlink():
            return 'fresh-profile'
        raw, value = configuration(config)
        source = Path(value['LibationFiles'])
        if source == target:
            return 'current-profile'
        try:
            relative = source.relative_to(data.parent)
        except ValueError:
            return 'custom-profile'
        if len(relative.parts) != 4 or relative.parts[1:] != ('.local', 'share', 'Libation') or not re.fullmatch(r'(?:[1-9][0-9]*|x[1-9][0-9]*)', relative.parts[0]):
            return 'custom-profile'
        if not source.exists() and not source.is_symlink():
            # Preserve Libation's existing missing-directory recovery. There is
            # no old profile left against which to verify our automatic repair.
            return 'prior-profile-missing'
        equivalent(source, target)
        require(config.read_bytes() == raw, 'The profile configuration changed during comparison.')
        backups = common / '.libation-profile-backups'
        backups.mkdir(mode=0o700, exist_ok=True)
        make_private(backups, directory=True)
        require(backups.stat().st_dev == ordinary(target, directory=True).st_dev,
                'Backup and profile directories must share a filesystem for atomic replacement.')
        backup = backups / (data.name + '-appsettings.json')
        if backup.exists() or backup.is_symlink():
            make_private(backup)
            require(backup.read_bytes() == raw, 'A different migration backup already exists.')
        else:
            with os.fdopen(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        sync_directory(backups)
        sync_directory(common)
        value['LibationFiles'] = str(target)
        temporary = None
        try:
            # Stage outside the profile: an abrupt exit may leave a partial
            # private file, but it cannot become profile data or block retry.
            with tempfile.NamedTemporaryFile(prefix=data.name + '-appsettings-', dir=backups, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write((json.dumps(value, indent=2) + '\n').encode())
                stream.flush()
                os.fsync(stream.fileno())
            # Keep the launcher lock and recheck after backup and temporary-file
            # preparation, immediately before the atomic pointer replacement.
            equivalent(source, target)
            require(configuration(config)[0] == raw, 'The profile configuration changed before replacement.')
            os.replace(temporary, config)
            try:
                sync_directory(target)
                sync_directory(backups)
            except OSError as error:
                raise CommittedMigrationError('The profile pointer was updated but its directory could not be synced.') from error
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return 'rebound-profile'


def main():
    try:
        override = os.environ.get('LIBATION_FILES_DIR')
        # Match Libation's own override rule: a nonexistent directory falls
        # back to appsettings.json and must still receive the refresh repair.
        if not override or not Path(override).is_dir():
            xdg = os.environ.get('XDG_DATA_HOME') or str(Path(os.environ['HOME']) / '.local/share')
            rebind(os.environ['SNAP_USER_DATA'], os.environ['SNAP_USER_COMMON'], xdg)
    except CommittedMigrationError:
        print('Libation updated its profile path, but syncing the configuration directory failed. '
              'The original configuration backup is retained. Retry the launch to use the updated path.', file=sys.stderr)
        return 1
    except (MigrationError, OSError, ValueError, KeyError) as error:
        # Do not include JSON contents, database contents or account material.
        detail = str(error) if isinstance(error, MigrationError) else type(error).__name__
        print('Libation could not safely update its profile path. Profile data files were not changed. ' + detail,
              file=sys.stderr)
        return 1
    binary = str(Path(os.environ['SNAP']) / 'usr/lib/libation/Libation')
    os.execv(binary, [binary, *sys.argv[1:]])


if __name__ == '__main__':
    sys.exit(main())
