import importlib.util
import io
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('profile_launch', Path(__file__).resolve().parents[2] / 'snap/local/profile-launch.py')
launch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launch)


class ProfileRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.common = self.root / 'common'
        self.common.mkdir()
        self.old = self.root / '232/.local/share/Libation'
        self.old.mkdir(parents=True)
        self.new = self.root / '242/.local/share/Libation'
        self.config = self.new / 'appsettings.json'
        (self.old / 'appsettings.json').write_text(json.dumps({'LibationFiles': str(self.old), 'preserve': 'value'}))
        (self.old / 'Settings.json').write_text(json.dumps({'Books': str(self.common / 'Books'), 'GridScaleFactor': 1.25}))
        (self.old / 'AccountsSettings.json').write_text('{"Accounts": [], "Cdm": null}')
        (self.old / 'libation-master.key').write_bytes(b'owned synthetic key fixture; not a credential')
        with closing(sqlite3.connect(self.old / 'LibationContext.db')) as db, db:
            db.execute('CREATE TABLE owned_marker(value TEXT)')
            db.execute("INSERT INTO owned_marker VALUES('persist me')")
        shutil.copytree(self.old, self.new)

    def run_rebind(self):
        return launch.rebind(self.root / '242', self.common, self.new.parent)

    def tree_bytes(self, root):
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}

    def test_rebind_preserves_database_settings_accounts_key_and_original(self):
        old = self.tree_bytes(self.old)
        new = self.tree_bytes(self.new)
        self.assertEqual(self.run_rebind(), 'rebound-profile')
        self.assertEqual(self.tree_bytes(self.old), old)
        self.assertEqual({k: v for k, v in self.tree_bytes(self.new).items() if k != 'appsettings.json'},
                         {k: v for k, v in new.items() if k != 'appsettings.json'})
        self.assertEqual(json.loads(self.config.read_text()), {'LibationFiles': str(self.new), 'preserve': 'value'})
        self.assertEqual((self.common / '.libation-profile-backups/242-appsettings.json').read_bytes(), new['appsettings.json'])
        self.assertEqual(self.run_rebind(), 'current-profile')
        with closing(sqlite3.connect(self.new / 'LibationContext.db')) as db, db:
            self.assertEqual(db.execute('SELECT value FROM owned_marker').fetchone()[0], 'persist me')

    def test_fresh_and_custom_profiles_are_not_changed(self):
        for value in (str(self.common / 'Library'), str(self.root / 'custom'), '/media/audible/Libation'):
            self.config.write_text(json.dumps({'LibationFiles': value}))
            before = self.config.read_bytes()
            self.assertEqual(self.run_rebind(), 'custom-profile')
            self.assertEqual(self.config.read_bytes(), before)
        self.config.unlink()
        self.assertEqual(self.run_rebind(), 'fresh-profile')
        self.assertEqual(launch.rebind(self.root / '242', self.common, self.common / 'custom-xdg'), 'custom-xdg')

    def test_directory_override_matches_application_fallback(self):
        env = {'SNAP': '/snap/libation/242', 'SNAP_USER_DATA': str(self.root / '242'),
               'SNAP_USER_COMMON': str(self.common), 'XDG_DATA_HOME': str(self.new.parent)}
        before = self.config.read_bytes()
        with patch.dict(os.environ, {**env, 'LIBATION_FILES_DIR': str(self.common)}), patch.object(launch.os, 'execv') as execute:
            launch.main()
            execute.assert_called_once()
        self.assertEqual(self.config.read_bytes(), before)
        with patch.dict(os.environ, {**env, 'LIBATION_FILES_DIR': str(self.root / 'absent')}), patch.object(launch.os, 'execv'):
            launch.main()
        self.assertEqual(json.loads(self.config.read_text())['LibationFiles'], str(self.new))

    def test_wrapper_uses_base_python_without_a_staged_interpreter(self):
        snap = self.root / 'owned-snap'
        script = snap / 'usr/lib/libation/profile-launch.py'
        script.parent.mkdir(parents=True)
        script.write_text('import json,sys;print(json.dumps([sys.flags.isolated,sys.argv[1:]]))')
        wrapper = Path(__file__).resolve().parents[2] / 'snap/local/libation-launch'
        env = {**os.environ, 'SNAP': str(snap), 'PYTHONHOME': str(self.root / 'not-python'),
               'PYTHONPATH': str(self.root / 'not-python')}
        result = subprocess.run(['/bin/sh', str(wrapper), 'owned argument with spaces'], env=env,
                                check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(result.stdout), [1, ['owned argument with spaces']])

    def test_unset_or_empty_xdg_uses_application_home_fallback(self):
        before = self.config.read_bytes()
        for xdg in (None, ''):
            with self.subTest(xdg=xdg):
                self.config.write_bytes(before)
                env = {'SNAP': '/snap/libation/242', 'SNAP_USER_DATA': str(self.root / '242'),
                       'SNAP_USER_COMMON': str(self.common), 'HOME': str(self.root / '242')}
                if xdg is not None:
                    env['XDG_DATA_HOME'] = xdg
                with patch.dict(os.environ, env, clear=True), patch.object(launch.os, 'execv') as execute:
                    launch.main()
                    execute.assert_called_once()
                self.assertEqual(json.loads(self.config.read_text())['LibationFiles'], str(self.new))

    def test_another_refresh_rebinds_again_without_overwriting_backups(self):
        self.run_rebind()
        backup = self.common / '.libation-profile-backups/242-appsettings.json'
        first = backup.read_bytes()
        next_profile = self.root / '243/.local/share/Libation'
        shutil.copytree(self.new, next_profile)
        self.assertEqual(launch.rebind(self.root / '243', self.common, next_profile.parent), 'rebound-profile')
        self.assertEqual(json.loads((next_profile / 'appsettings.json').read_text())['LibationFiles'], str(next_profile))
        self.assertEqual(backup.read_bytes(), first)
        self.assertTrue((self.common / '.libation-profile-backups/243-appsettings.json').is_file())

    def test_missing_old_profile_preserves_upstream_recovery(self):
        shutil.rmtree(self.old)
        before = self.config.read_bytes()
        self.assertEqual(self.run_rebind(), 'prior-profile-missing')
        self.assertEqual(self.config.read_bytes(), before)

    def test_divergent_database_or_account_data_cannot_be_selected(self):
        for name in ('LibationContext.db', 'Settings.json', 'AccountsSettings.json', 'libation-master.key'):
            with self.subTest(name=name):
                path = self.new / name
                before = path.read_bytes()
                config = self.config.read_bytes()
                path.write_bytes(before + b'changed')
                with self.assertRaisesRegex(launch.MigrationError, 'profiles differ'):
                    self.run_rebind()
                self.assertEqual(self.config.read_bytes(), config)
                path.write_bytes(before)

    def test_missing_entries_and_symbolic_links_are_refused(self):
        path = self.new / 'libation-master.key'
        path.unlink()
        with self.assertRaisesRegex(launch.MigrationError, 'different entries'):
            self.run_rebind()
        path.symlink_to(self.old / path.name)
        with self.assertRaisesRegex(launch.MigrationError, 'alias'):
            self.run_rebind()

    def test_shared_memory_directory_is_refused(self):
        before = self.config.read_bytes()
        for profile in (self.old, self.new):
            with self.subTest(profile=str(profile)):
                shm = profile / 'LibationContext.db-shm'
                shm.mkdir()
                with self.assertRaisesRegex(launch.MigrationError, 'not a regular file'):
                    self.run_rebind()
                self.assertEqual(self.config.read_bytes(), before)
                shm.rmdir()

    def test_duplicate_configuration_and_linked_lock_are_refused(self):
        before = self.config.read_bytes()
        self.config.write_text('{"LibationFiles":"a","LibationFiles":"b"}')
        with self.assertRaisesRegex(launch.MigrationError, 'duplicate'):
            self.run_rebind()
        self.config.write_bytes(before)
        lock = self.common / '.libation-refresh.lock'
        lock.unlink()
        lock.symlink_to(self.config)
        with self.assertRaises(OSError):
            self.run_rebind()
        self.assertEqual(self.config.read_bytes(), before)

    def test_concurrent_launch_is_refused(self):
        with launch.migration_lock(self.common):
            with self.assertRaisesRegex(launch.MigrationError, 'Another Libation launch'):
                self.run_rebind()

    def test_interrupted_replace_reuses_original_backup(self):
        before = self.config.read_bytes()
        with patch.object(launch.os, 'replace', side_effect=OSError('owned injected interruption')):
            with self.assertRaises(OSError):
                self.run_rebind()
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.run_rebind(), 'rebound-profile')
        self.assertEqual((self.common / '.libation-profile-backups/242-appsettings.json').read_bytes(), before)

    def test_abrupt_exit_leaves_private_staging_files_without_blocking_retry(self):
        script = str(Path(launch.__file__).resolve())
        before = self.config.read_bytes()
        code = '''import importlib.util,os,sys
spec=importlib.util.spec_from_file_location('launch',sys.argv[1])
launch=importlib.util.module_from_spec(spec);spec.loader.exec_module(launch)
create=launch.tempfile.NamedTemporaryFile;sync=launch.os.fsync;created=False
def temporary(*args,**kwargs):
 global created
 stream=create(*args,**kwargs);created=True
 if sys.argv[5]=='created':os._exit(91)
 return stream
def fsync(fd):
 sync(fd)
 if created:os._exit(91)
launch.tempfile.NamedTemporaryFile=temporary;launch.os.fsync=fsync
launch.rebind(sys.argv[2],sys.argv[3],sys.argv[4])
'''
        for point in ('created', 'synced'):
            with self.subTest(point=point):
                self.config.write_bytes(before)
                backups = self.common / '.libation-profile-backups'
                existing = set(backups.glob('242-appsettings-*'))
                result = subprocess.run([sys.executable, '-c', code, script, str(self.root / '242'),
                                         str(self.common), str(self.new.parent), point], capture_output=True)
                self.assertEqual(result.returncode, 91, result.stderr)
                self.assertEqual(self.config.read_bytes(), before)
                self.assertEqual(list(self.new.glob('.appsettings-*')), [])
                leftovers = list(backups.glob('242-appsettings-*'))
                self.assertTrue(leftovers)
                created = set(leftovers) - existing
                self.assertEqual(len(created), 1)
                staged = created.pop()
                if point == 'created':
                    self.assertEqual(staged.stat().st_size, 0)
                else:
                    self.assertEqual(json.loads(staged.read_text())['LibationFiles'], str(self.new))
                self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in leftovers))
                self.assertEqual(self.run_rebind(), 'rebound-profile')
                self.assertEqual(json.loads(self.config.read_text())['LibationFiles'], str(self.new))

    def test_conflicting_backup_is_not_overwritten(self):
        backups = self.common / '.libation-profile-backups'
        backups.mkdir()
        p = backups / '242-appsettings.json'
        p.write_bytes(b'owned conflicting backup')
        before = self.config.read_bytes()
        with self.assertRaisesRegex(launch.MigrationError, 'different migration backup'):
            self.run_rebind()
        self.assertEqual(p.read_bytes(), b'owned conflicting backup')
        self.assertEqual(self.config.read_bytes(), before)

    def test_existing_backup_permissions_are_made_private(self):
        backups = self.common / '.libation-profile-backups'
        backups.mkdir(mode=0o755)
        backup = backups / '242-appsettings.json'
        before = self.config.read_bytes()
        backup.write_bytes(before)
        backups.chmod(0o777)
        backup.chmod(0o666)
        self.assertEqual(self.run_rebind(), 'rebound-profile')
        self.assertEqual(backups.stat().st_mode & 0o777, 0o700)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(backup.read_bytes(), before)

    def test_hardlinked_backup_is_refused_without_changing_other_file(self):
        backups = self.common / '.libation-profile-backups'
        backups.mkdir(mode=0o700)
        original = self.root / 'owned-other-file'
        before = self.config.read_bytes()
        original.write_bytes(before)
        original.chmod(0o644)
        (backups / '242-appsettings.json').hardlink_to(original)
        with self.assertRaisesRegex(launch.MigrationError, 'multiple links'):
            self.run_rebind()
        self.assertEqual(original.stat().st_mode & 0o777, 0o644)
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(self.config.read_bytes(), before)

    def test_wal_data_is_preserved_and_volatile_shm_can_differ(self):
        with closing(sqlite3.connect(self.old / 'LibationContext.db')) as db, db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute("INSERT INTO owned_marker VALUES('in the WAL')")
            db.commit()
            shutil.rmtree(self.new)
            shutil.copytree(self.old, self.new)
            (self.new / 'LibationContext.db-shm').write_bytes(b'disposable index')
            wal = self.new / 'LibationContext.db-wal'
            original_wal = wal.read_bytes()
            self.assertTrue(original_wal)
            before = self.config.read_bytes()
            wal.write_bytes(original_wal + b'owned divergent WAL')
            with self.assertRaisesRegex(launch.MigrationError, 'profiles differ'):
                self.run_rebind()
            self.assertEqual(self.config.read_bytes(), before)
            wal.write_bytes(original_wal)
            self.assertEqual(self.run_rebind(), 'rebound-profile')
            with closing(sqlite3.connect(self.new / 'LibationContext.db')) as copied, copied:
                self.assertEqual(copied.execute('SELECT value FROM owned_marker ORDER BY rowid').fetchall(),
                                 [('persist me',), ('in the WAL',)])

    def test_nonpointer_configuration_changes_are_refused(self):
        for old_value, new_value in [('value', 'different'), (True, 1), (1, 1.0)]:
            with self.subTest(old=old_value, new=new_value):
                (self.old / 'appsettings.json').write_text(json.dumps(
                    {'LibationFiles': str(self.old), 'preserve': old_value}))
                self.config.write_text(json.dumps({'LibationFiles': str(self.old), 'preserve': new_value}))
                before = self.config.read_bytes()
                with self.assertRaisesRegex(launch.MigrationError, 'configuration fields differ'):
                    self.run_rebind()
                self.assertEqual(self.config.read_bytes(), before)

    def test_changes_after_temporary_file_sync_are_refused(self):
        original_fsync = launch.os.fsync
        for root in (self.old, self.new):
            with self.subTest(profile=root.name):
                changed = root / 'Settings.json'
                original = changed.read_bytes()
                before = self.config.read_bytes()
                injected = False

                def changing(fd):
                    nonlocal injected
                    original_fsync(fd)
                    if not injected and list((self.common / '.libation-profile-backups').glob('242-appsettings-*')):
                        injected = True
                        changed.write_bytes(original + b'owned concurrent change')

                with patch.object(launch.os, 'fsync', side_effect=changing):
                    with self.assertRaisesRegex(launch.MigrationError, 'profiles differ'):
                        self.run_rebind()
                self.assertTrue(injected)
                self.assertEqual(self.config.read_bytes(), before)
                self.assertEqual(list(self.new.glob('.appsettings-*')), [])
                self.assertEqual(list((self.common / '.libation-profile-backups').glob('242-appsettings-*')), [])
                changed.write_bytes(original)

    def test_directory_sync_failure_reports_committed_state_and_retry(self):
        before = self.config.read_bytes()
        original_sync = launch.sync_directory

        def fail_target(path):
            if path == self.new:
                raise OSError('owned injected directory sync failure')
            original_sync(path)

        with patch.object(launch, 'sync_directory', side_effect=fail_target):
            with self.assertRaises(launch.CommittedMigrationError):
                self.run_rebind()
        self.assertEqual(json.loads(self.config.read_text())['LibationFiles'], str(self.new))
        self.assertEqual((self.common / '.libation-profile-backups/242-appsettings.json').read_bytes(), before)
        self.assertEqual(self.run_rebind(), 'current-profile')
        self.config.write_bytes(before)
        env = {'SNAP': '/snap/libation/242', 'SNAP_USER_DATA': str(self.root / '242'),
               'SNAP_USER_COMMON': str(self.common), 'XDG_DATA_HOME': str(self.new.parent)}
        with patch.dict(os.environ, env, clear=True), patch.object(launch.os, 'execv') as execute:
            with patch.object(launch, 'sync_directory', side_effect=fail_target), patch('sys.stderr', new_callable=io.StringIO) as error:
                self.assertEqual(launch.main(), 1)
            execute.assert_not_called()
            self.assertIn('updated its profile path', error.getvalue())
            self.assertIn('backup is retained', error.getvalue())
            self.assertEqual(json.loads(self.config.read_text())['LibationFiles'], str(self.new))
            launch.main()
            execute.assert_called_once()

    def test_change_during_comparison_cannot_pass(self):
        original = launch.digest
        calls = 0

        def changing(path):
            nonlocal calls
            result = original(path)
            calls += 1
            if calls == 2:
                (self.new / 'new-data').write_bytes(b'owned concurrent change')
            return result

        with patch.object(launch, 'digest', side_effect=changing):
            with self.assertRaisesRegex(launch.MigrationError, 'changed during'):
                self.run_rebind()

    def test_configuration_change_during_comparison_cannot_pass(self):
        original = launch.digest
        before = self.config.read_bytes()

        def changing(path):
            result = original(path)
            (self.old / 'appsettings.json').write_text(json.dumps(
                {'LibationFiles': str(self.old), 'preserve': 'changed while comparing'}))
            return result

        with patch.object(launch, 'digest', side_effect=changing):
            with self.assertRaisesRegex(launch.MigrationError, 'Configuration changed during'):
                self.run_rebind()
        self.assertEqual(self.config.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
