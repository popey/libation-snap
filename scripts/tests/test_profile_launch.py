import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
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
        with sqlite3.connect(self.old / 'LibationContext.db') as db:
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
        with sqlite3.connect(self.new / 'LibationContext.db') as db:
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

    def test_conflicting_backup_is_not_overwritten(self):
        backups = self.common / '.libation-profile-backups'
        backups.mkdir()
        p = backups / '242-appsettings.json'
        p.write_bytes(b'owned conflicting backup')
        with self.assertRaisesRegex(launch.MigrationError, 'different migration backup'):
            self.run_rebind()
        self.assertEqual(p.read_bytes(), b'owned conflicting backup')

    def test_wal_data_is_preserved_and_volatile_shm_can_differ(self):
        with sqlite3.connect(self.old / 'LibationContext.db') as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute("INSERT INTO owned_marker VALUES('in the WAL')")
            db.commit()
            shutil.rmtree(self.new)
            shutil.copytree(self.old, self.new)
            (self.new / 'LibationContext.db-shm').write_bytes(b'disposable index')
            self.assertEqual(self.run_rebind(), 'rebound-profile')
            with sqlite3.connect(self.new / 'LibationContext.db') as copied:
                self.assertEqual(copied.execute('SELECT value FROM owned_marker ORDER BY rowid').fetchall(),
                                 [('persist me',), ('in the WAL',)])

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


if __name__ == '__main__':
    unittest.main()
