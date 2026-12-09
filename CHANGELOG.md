# Changelog

Each release's GitHub notes are this file's section for it, rendered by
`.github/scripts/release_notes.py`. Every section starts with the
DroppedNeedle versions it needs, then uses only these headings, in this order,
leaving out empty ones: Upgrade notes, Added, Changed, Fixed, Removed.

## [Unreleased]

## [1.0.1] - 2026-12-09

Requires DroppedNeedle v3 (plugin API 2).

### Fixed

- A slow Prowlarr indexer no longer loses every search result. Each enabled
  torrent indexer is searched on its own, with most of DroppedNeedle's search
  deadline, and indexers that miss it are left out with a warning instead of
  failing the whole search. The enabled-indexer list is cached for five
  minutes.

## [1.0.0] - 2026-12-07

Requires DroppedNeedle v3 (plugin API 2).

### Upgrade notes

- DroppedNeedle v3 refuses 0.x builds, and this release does not run on v2.
- Set **Import staging directory** (`downloads_dir`) to your old
  `staging_path` value before enabling the plugin. The old value is not
  carried over.

### Added

- Published as GitHub releases, so **Settings > Plugins** installs it from the
  repository URL and **Update** follows new releases.

### Changed

- Runs as a DroppedNeedle v3 plugin process on the image's Python 3.11
  standard library.
- Finished torrents are copied to staging in the background and reported as
  processing until the copy is done, so large albums do not hit the host's
  call timeout.
- Failures say whose fault they are: settings, qBittorrent outages and
  rejected API keys are local; a rejected torrent or unusable payload blames
  the release.

### Removed

- Fork migration tooling (`prepare_migration.py`, `MIGRATION.md`). v3 passes
  plugins their secrets already decrypted.

## [0.2.0] - 2026-10-01

Requires DroppedNeedle v2.13 or later (plugin API 1).

### Changed

- Indexer API keys in grab links are replaced with a placeholder in stored
  search results, and restored only for links to a configured indexer.
- Staging copies use `copy_file_range`, so they are reflinks on btrfs and XFS.

## [0.1.0] - 2026-09-30

Requires DroppedNeedle v2.13 or later (plugin API 1).

### Added

- Prowlarr or Torznab search with qBittorrent 5.2+ downloads, moved out of the
  DroppedNeedle fork into a plugin for unmodified DroppedNeedle.
- Imports get copies in a separate staging directory, so torrents keep seeding
  untouched.
- Tasks are tracked by qBittorrent tags across restarts; unrelated torrents
  are never adopted or deleted.
- A qBittorrent outage while polling keeps the last known progress instead of
  failing the task.
- `prepare_migration.py` carries the fork's encrypted API keys into the
  plugin's settings.

[Unreleased]: https://github.com/alphyriver/droppedneedle-torrent-plugin/compare/v1.0.1...HEAD
[1.0.1]: https://github.com/alphyriver/droppedneedle-torrent-plugin/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/alphyriver/droppedneedle-torrent-plugin/compare/v0.2.0...v1.0.0
[0.2.0]: https://github.com/alphyriver/droppedneedle-torrent-plugin/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/alphyriver/droppedneedle-torrent-plugin/commits/v0.1.0
