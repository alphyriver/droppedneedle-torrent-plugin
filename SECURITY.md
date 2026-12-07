# Security policy

Report a vulnerability privately through
[GitHub's private vulnerability reporting](https://github.com/alphyriver/droppedneedle-torrent-plugin/security/advisories/new),
not in a public issue.

Fixes land in the latest release only. DroppedNeedle v2 builds (0.x) are no
longer maintained.

The plugin runs as its own process with the same file and network access as
DroppedNeedle, and it handles qBittorrent, Prowlarr and Torznab API keys.
Reports about key leakage (logs, stored payloads, error messages) or about
files escaping the `downloads_dir` staging folder are especially welcome.
