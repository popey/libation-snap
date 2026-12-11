# Libation snap

[![libation](https://github.com/popey/libation-snap/actions/workflows/test-snap-can-build.yml/badge.svg)](https://github.com/popey/libation-snap/actions)
[![libation](https://snapcraft.io/libation/badge.svg)](https://snapcraft.io/libation)
[![libation](https://snapcraft.io/libation/trending.svg?name=0)](https://snapcraft.io/libation)

**Libation is a free, open source audible library manager**

_Decrypt, backup, organize, and search your audible library_

"If you found this useful, tell a friend. If you found this REALLY useful, you can click here to PayPal.me: https://paypal.me/MBucari
...or just tell more friends. As long as I'm maintaining this software, it will remain free and open source.""

This snap is an unofficial package maintained by Alan Pope using configuration at https://github.com/popey/libation-snap

[![Get it from the Snap Store](https://snapcraft.io/static/images/badges/en/snap-store-black.svg)](https://snapcraft.io/libation)

## Profile paths across refreshes

Libation saves its default profile as an absolute path containing the snap revision.
Snapd copies that profile on refresh, but the copied configuration can still point
to the old revision. A confined launch can read the old database while failing to
open it for writing, even though the main window appears.

The launcher repairs that default path only when the old profile and the current
copy contain identical files. It includes database/WAL, settings, accounts and key
data in the comparison. Configuration fields other than `LibationFiles` are
compared separately; only that pointer and SQLite's disposable shared-memory
index are excluded. It changes no database or account data. Custom
profile locations and XDG overrides retain their existing behavior. If the old
directory is already absent, Libation's own missing-directory recovery still runs.

Differing or changing profiles, path aliases and conflicting migration backups
stop the automatic repair. The original configuration is retained privately in
`$SNAP_USER_COMMON/.libation-profile-backups/<revision>-appsettings.json` before an
atomic replacement. Existing backup directories and files are restricted to
owner-only permissions; files with multiple hard links are refused. No credentials
or profile contents are printed. The repair
lock prevents simultaneous launcher migrations. Data is rechecked after backup
and temporary-file preparation, immediately before replacement. This lock does
not coordinate arbitrary external profile editors; close them during a refresh.
An interrupted
replacement can reuse its matching backup. Temporary configuration files are
created beside the private backup on the same filesystem, outside the profile.
An abrupt exit can leave private staging files there; they are never selected as
profile data and do not prevent retry. A directory-sync failure after the
replacement reports that the pointer has already changed; retrying uses that
updated path. An unset or empty `XDG_DATA_HOME` uses Libation's
`$HOME/.local/share` fallback.

Run the owned-fixture regression tests with:

```sh
python3 -m unittest discover -s scripts/tests -v
python3 -O -m unittest discover -s scripts/tests -v
```

These tests cover preservation, WAL contents, differing copies, aliases,
concurrent launches and interrupted replacement. Real two-revision refresh and
confined database access are qualified separately in
[Snapstead issue 67](https://github.com/popey/snapstead/issues/67).
