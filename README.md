# DroppedNeedle torrent plugin

Prowlarr or Torznab search and qBittorrent downloads for **unmodified DroppedNeedle v3**, using plugin API 2. It began as the torrent integration of [alphyriver/DroppedNeedle](https://github.com/alphyriver/DroppedNeedle), so torrent downloads no longer need a fork of the application.

Status: 39 tests pass against the plugin helper from upstream **v3.4.0** (`0191ade4`), on Python 3.11 (what the image ships) and 3.14. A disposable v3.4.0 server accepted the manifest and started the plugin with both capabilities active; it refuses the 0.x (API 1) manifest. A real download and library import has not been run yet.

Version 1.0.0 needs DroppedNeedle v3. For DroppedNeedle v2.13 to v2.15, use version 0.2.0 (API 1).

## Requirements

- DroppedNeedle v3 (tested with v3.4.0). The plugin runs as its own process and uses only the Python standard library plus the `droppedneedle_plugin` helper the server ships.
- qBittorrent 5.2+ with a Web API bearer key. Username/password login is not implemented.
- Your Prowlarr instance, or one direct Torznab feed. Prowlarr can combine several feeds into one.
- A persistent `/app/plugins` volume, a readable torrent downloads mount, and a **separate, dedicated, writable staging directory**. Leave room for one extra copy of each release while it imports. Copies use `copy_file_range`, so on btrfs/XFS, with staging on the same filesystem, they are reflinks that share blocks.

## Install

In **Settings > Plugins**, paste `https://github.com/alphyriver/droppedneedle-torrent-plugin`, press **Preview**, check the version and commit, then **I trust it, install**. This installs the latest release, pinned to its commit, and **Update** on the plugin card later moves it to the newest release. Settings and plugin data survive an update.

You can also copy `plugin.toml` and `plugin.py` into `/app/plugins/prowlarr-qbittorrent`, but then Update has nothing to follow. Installing from the URL over a hand-copied folder replaces the code and keeps its settings.

Fill in the settings below, then enable the plugin. Installing does not enable it. The host encrypts the API keys and masks them on screen.

| Setting | Example / meaning |
| --- | --- |
| qBittorrent URL | `http://qbittorrent:8080` |
| qBittorrent API key | Your existing bearer API key |
| Torrent downloads mount | `/qbittorrent-downloads`; maps the qBittorrent category's save directory |
| Import staging directory (`downloads_dir`) | `/plugin-staging`; separate from torrent downloads and the library. The host imports only from here |
| qBittorrent category | `droppedneedle` (default); create it with the intended save directory first |
| Search backend | `prowlarr` (default) or `torznab` |
| Prowlarr URL / API key | Required for Prowlarr mode |
| Torznab URL / API key | Required for Torznab mode; accepts the complete feed `/api` URL |
| Audio category IDs | `3000` (default), comma-separated |

Select **Torrents** in source priority. DroppedNeedle's own Prowlarr settings stay a separate **Usenet** configuration; torrent settings belong to this plugin.

## Upgrading from 0.x on DroppedNeedle v2

DroppedNeedle's v2 → v3 upgrade carries over the plugin's settings, switched off, and refuses the 0.x code (`written for api_version 1`). After the upgrade:

1. Replace the plugin folder with this version (Settings > Plugins > Update, or copy it in).
2. Set **Import staging directory**. The setting is now `downloads_dir`, because the v3 host confines imported files to the folder in that exact setting. Use the value the old `staging_path` had (for example `/plugin-staging`). The old value is not carried into the new key; until you set it, the card shows `Configure downloads_dir`.
3. Enable the plugin. If its card says an API key is "still encrypted from the fork migration", type that key again.

Downloads that were still running in v2 do not carry over: v3 starts with an empty queue. Their torrents stay in qBittorrent under the old task tags. If you request the same album again, qBittorrent refuses the duplicate torrent. The plugin reports that as the release's fault, so DroppedNeedle moves on to the next release. To reuse such a torrent, remove it from qBittorrent first (its files can stay).

## Behavior

- Filters Prowlarr results to torrents; drops zero-seeder releases and the audio-video category 3020. Removes duplicates by reported info hash, otherwise by magnet or download URL. Proxied magnet links (Prowlarr/Jackett return `magnetUrl` as an HTTP redirect) are sent as download URLs.
- Scores titles with the host's word-overlap helper; the host applies its own quality and threshold policy on top. Lossless and MP3 320/256/192 in the title become host quality tiers. A missing seeder count caps the score at 0.69, just under the host's default 0.70 auto-accept line.
- Downloads whole releases, including for single-track requests; the host picks and imports the tracks it needs.
- Finds its torrents again by persistent qBittorrent task tag and category, after a restart or an ambiguous add response. It never adopts or deletes a torrent it did not add.
- Completed torrents keep seeding. Once qBittorrent finishes, the plugin copies the audio into a per-task folder under `downloads_dir`. Until the copy is done, the task reports `processing` with an active transfer, so the host waits instead of timing out. The copy runs in the background because an album can take longer than the host's 30 s call limit. Only then does the task report `completed`, and only those copies are ever reported to the host, which may move, retag or delete them. The torrent payload is never reported.
- Staged copies survive a restart and the torrent being removed later. A copy that fails three polls in a row is reported as a local fault (full disk, unwritable folder), which moves to the next release without blaming this one. A finished torrent with no audio files fails as the release's fault.
- Cancel/discard deletes **incomplete, task-tagged torrents** and their partial data. Completed torrents are kept. Discarding a task also removes its staging folder.
- Failures say whose fault they were (`DownloadFailure`). Settings problems, qBittorrent outages and a rejected qBittorrent key are `local`. A torrent qBittorrent rejects, or a payload the plugin cannot use, is `source`.
- A qBittorrent outage while polling reports the last known progress with no active transfer instead of failing the task. The host's stall timeout stays the backstop.
- Indexer API keys inside grab links are replaced with a placeholder in the stored search payload, because candidates are sent to browsers. They are put back at enqueue, and only for the configured Prowlarr/Torznab origin.
- Torznab responses over 8 MiB are rejected, as is XML with DTD or entity declarations. The host's HTTP helper reads the whole body and follows redirects, so the size limit applies after reading.

Keep the category save path and plugin paths stable while tasks are active.

## Tests

```sh
DROPPEDNEEDLE_SOURCE=/path/to/DroppedNeedle python -m pytest -q
python -m ruff check .
python -m ruff format --check .
```

`DROPPEDNEEDLE_SOURCE` is a v3 checkout. Only `sdk/python/droppedneedle_plugin.py` is used. The tests use fake qBittorrent/Prowlarr/Torznab answers and real files in temporary folders. They cover restart recovery, background staging, concurrent enqueue, ambiguous add failures, failure faults, search filtering, Torznab XML limits, path confinement as the host checks it, staging failure, and seeding preservation. One test also runs the plugin as a real process and talks the JSON-RPC protocol to it, as the server does. None of this replaces a real download and library import.

CI (`.github/workflows/test.yml`) runs the tests and ruff on Python 3.11 against upstream v3.4.0 for every pull request and push to `main`.

## Releasing

Move the **Unreleased** entries in `CHANGELOG.md` into a new `## [1.2.3] - YYYY-MM-DD` section (with its link at the bottom), bump `version` in `plugin.toml`, merge, then push a matching tag (`git tag -a v1.2.3 -m v1.2.3 && git push origin v1.2.3`). `.github/workflows/release.yml` refuses a tag that disagrees with `plugin.toml` or has no valid changelog section, runs the tests, and publishes the GitHub release, titled with the tag, with that section as its notes. Preview them with `python3 .github/scripts/release_notes.py 1.2.3`. `.gitattributes` keeps tests and CI files out of the installed folder.

AGPL-3.0-only; see [LICENSE](LICENSE) and [NOTICE](NOTICE).
