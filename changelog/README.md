# Server changelog

**Owns:** what changed in each release of the sync server, one file per release.
**Not here:** how the API works now ([`docs/architecture.md`](../docs/architecture.md)), and
the desktop app's release notes, which are in the app repo.

A file is named after `SERVICE_VERSION` in [`src/version.py`](../src/version.py). To start a
release, raise the version there and in `pyproject.toml`, and add the file. A test fails when
the three do not agree. Releases before `2.2.0` are only in git.

| Raise | When |
|---|---|
| The last number | Only fixes |
| The middle number | Anything added to the API |
| The first number | An app has to update to keep working |

Each file says which API version the release serves, what apps and operators have to do, and
which routes, fields and events were added or removed. A release that brings a new API version
or encryption format also says what it changes from the one before.
