# SPDX-License-Identifier: AGPL-3.0-only
"""DroppedNeedle v3 torrent source (plugin API 2). Adapted from the fork at 51d8565d (NOTICE).

The plugin runs as its own process. It has only the standard library and the
``droppedneedle_plugin`` helper the server ships: no httpx, no msgspec, no
server internals.
"""

import asyncio
import dataclasses
import errno
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urljoin, urlsplit

from droppedneedle_plugin import (
    DownloadFailure,
    DownloadMaterialization,
    DownloadTaskStatus,
    EnqueueRequest,
    IndexerResult,
    PluginSearchResult,
    ServiceStatus,
    TaskHandle,
)

SOURCE = "plugin:prowlarr-qbittorrent"
# Indexer API keys embedded in grab links are replaced by this marker in the stored
# payload (search candidates are returned to browsers) and restored at enqueue.
_KEY_PLACEHOLDER = "DROPPEDNEEDLE_INDEXER_KEY"
# What a request through ``ctx.http`` raises when it never gets an answer: urllib's
# URLError, timeouts and resets are OSErrors; a garbled answer is an HTTPException.
_TRANSPORT_ERRORS = (OSError, http.client.HTTPException)

logger = logging.getLogger(__name__)


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


def _convert(cls, data: Any, *, camel: bool = False):
    """Build a dataclass from one JSON object, loosely: unknown keys are ignored,
    numbers given as strings are read, and a field whose default is None keeps
    None (an unknown count stays unknown)."""
    if not isinstance(data, dict):
        return cls()
    values = {}
    for item in dataclasses.fields(cls):
        key = _camel(item.name) if camel else item.name
        if key not in data:
            continue
        value, default = data[key], item.default
        if default is None:
            values[item.name] = _number(value)
        elif isinstance(default, bool):
            values[item.name] = bool(value)
        elif isinstance(default, int):
            values[item.name] = _number(value, default)
        elif isinstance(default, float):
            values[item.name] = _decimal(value, default)
        elif isinstance(default, str):
            values[item.name] = "" if value is None else str(value)
        else:
            values[item.name] = value
    return cls(**values)


@dataclass
class QbtTorrentInfo:
    """One row from ``GET /api/v2/torrents/info``. ``content_path`` is the absolute
    path (in qBittorrent's namespace) of the torrent's root file/folder; ``save_path``
    is the category/save dir - the remap-prefix onto DroppedNeedle's mount."""

    hash: str = ""
    name: str = ""
    state: str = ""
    progress: float = 0.0
    size: int = 0
    downloaded: int = 0
    dlspeed: int = 0
    num_seeds: int = 0
    category: str = ""
    tags: str = ""
    content_path: str = ""
    save_path: str = ""


@dataclass
class ProwlarrSearchResult:
    """One release row from ``GET /api/v1/search`` (camelCase on the wire).
    ``protocol`` discriminates ``usenet`` vs ``torrent``. ``download_url`` is
    Prowlarr's proxied grab link; torrents may also carry ``magnet_url``."""

    guid: str = ""
    title: str = ""
    size: int = 0
    indexer_id: int = 0
    indexer: str = ""
    protocol: str = ""
    download_url: str = ""
    magnet_url: str = ""
    info_hash: str = ""
    categories: list = field(default_factory=list)
    seeders: int | None = None
    leechers: int | None = None
    grabs: int | None = None
    files: int | None = None
    publish_date: str = ""

    @property
    def category_ids(self) -> list[int]:
        return [_number(c.get("id"), 0) for c in self.categories or [] if isinstance(c, dict)]


@dataclass
class ProwlarrSystemStatus:
    version: str = ""
    app_name: str = ""


class ConfigError(ValueError):
    """A settings problem. Its message names the setting and never a value, so
    health checks may show it to the admin."""


class ExternalServiceError(RuntimeError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details


class QbittorrentApiError(ExternalServiceError):
    """Transport/HTTP/qBittorrent error.

    ``fault`` follows the host's download-failure contract: qBittorrent is this
    installation's own client, so its outages and auth failures are ``local``;
    only a torrent qBittorrent itself rejects is the release's (``source``)."""

    def __init__(
        self, message: str, details: Any = None, *, auth: bool = False, fault: str = "local"
    ) -> None:
        super().__init__(message, details)
        self.auth = auth
        self.fault = fault


class QbittorrentClient:
    def __init__(
        self,
        http,
        base_url: str,
        api_key: str,
        *,
        max_attempts: int = 3,
        retry_backoff: float = 0.5,
    ) -> None:
        self._http = http
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._max_attempts = max(1, max_attempts)
        self._retry_backoff = retry_backoff

    def _url(self, path: str) -> str:
        return f"{self._base_url}/api/v2/{path.lstrip('/')}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: float,
        retry: bool = True,
        **kwargs: Any,
    ):
        """Send a Bearer-authenticated request; retry transient failures."""
        attempts = self._max_attempts if retry else 1
        last_exc: BaseException | None = None
        resp = None
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(self._retry_backoff * (2 ** (attempt - 1)))
            try:
                resp = await self._http.request(
                    method,
                    self._url(path),
                    timeout=timeout,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    **kwargs,
                )
            except _TRANSPORT_ERRORS as exc:
                last_exc, resp = exc, None
                continue
            if resp.status_code in (401, 403):
                raise QbittorrentApiError("qBittorrent rejected the API key", auth=True)
            if resp.status_code < 500:
                return resp
        if resp is not None:
            return resp
        raise QbittorrentApiError("qBittorrent transport request failed") from last_exc

    async def version(self, *, timeout: float = 15.0) -> str:
        resp = await self._request("GET", "app/version", timeout=timeout)
        if resp.status_code >= 400:
            raise QbittorrentApiError(
                f"qBittorrent returned HTTP {resp.status_code}", details=resp.text[:200]
            )
        return resp.text.strip()

    async def add_torrent(
        self,
        *,
        urls: str,
        category: str | None = None,
        tag: str | None = None,
        timeout: float = 60.0,
    ) -> None:
        """``POST torrents/add`` with a magnet and/or .torrent URL (newline-separated
        in ``urls``; qBittorrent fetches .torrent URLs itself, private-tracker cookies
        already embedded in Prowlarr's proxied download link). NOT retried (a re-send
        can race the first add); the endpoint returns no hash - correlate by ``tag``."""
        data: dict[str, str] = {"urls": urls}
        if category:
            data["category"] = category
        if tag:
            data["tags"] = tag
        resp = await self._request("POST", "torrents/add", data=data, timeout=timeout, retry=False)
        if resp.status_code == 415:
            raise QbittorrentApiError("qBittorrent rejected the torrent (invalid)", fault="source")
        if resp.text.strip().lower().startswith("fails"):
            raise QbittorrentApiError("qBittorrent rejected the torrent", fault="source")
        if resp.status_code >= 400:
            raise QbittorrentApiError(
                f"qBittorrent add returned HTTP {resp.status_code}",
                details=resp.text[:200],
                fault="unknown",
            )

    async def torrents_info(
        self,
        *,
        category: str | None = None,
        tag: str | None = None,
        hashes: str | None = None,
        timeout: float = 30.0,
    ) -> list[QbtTorrentInfo]:
        params: dict[str, str] = {}
        if category:
            params["category"] = category
        if tag:
            params["tag"] = tag
        if hashes:
            params["hashes"] = hashes
        resp = await self._request("GET", "torrents/info", params=params, timeout=timeout)
        if resp.status_code >= 400:
            raise QbittorrentApiError(
                f"qBittorrent info returned HTTP {resp.status_code}", details=resp.text[:200]
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise QbittorrentApiError("qBittorrent returned non-JSON") from exc
        if not isinstance(data, list):
            return []
        return [_convert(QbtTorrentInfo, row) for row in data]

    async def delete_torrents(
        self, hashes: str, *, delete_files: bool, timeout: float = 30.0
    ) -> bool:
        resp = await self._request(
            "POST",
            "torrents/delete",
            data={"hashes": hashes, "deleteFiles": "true" if delete_files else "false"},
            timeout=timeout,
            retry=False,
        )
        return resp.status_code < 400


class ProwlarrApiError(ExternalServiceError):
    """Transport/HTTP/Prowlarr error."""

    def __init__(self, message: str, details: Any = None, *, auth: bool = False) -> None:
        super().__init__(message, details)
        self.auth = auth


class ProwlarrClient:
    def __init__(
        self,
        http,
        base_url: str,
        api_key: str,
        *,
        max_attempts: int = 3,
        retry_backoff: float = 0.5,
    ) -> None:
        self._http = http
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._max_attempts = max(1, max_attempts)
        self._retry_backoff = retry_backoff

    def _url(self, path: str) -> str:
        return f"{self._base_url}/api/v1/{path.lstrip('/')}"

    def _headers(self) -> dict[str, str]:
        return {"X-Api-Key": self._api_key}

    def absolute_url(self, value: str) -> str:
        """Resolve Prowlarr-relative result links against the configured origin."""
        return urljoin(f"{self._base_url}/", value)

    async def system_status(self, *, timeout: float = 15.0) -> ProwlarrSystemStatus:
        data = await self._get_json("system/status", timeout=timeout)
        return _convert(ProwlarrSystemStatus, data, camel=True)

    async def search(
        self,
        query: str,
        categories: list[int],
        *,
        limit: int = 100,
        timeout: float = 30.0,
        indexer_ids: list[int] | None = None,
    ) -> list[ProwlarrSearchResult]:
        """``GET /api/v1/search`` - Prowlarr's aggregate search across all its
        enabled indexers, or only ``indexer_ids`` when given. ``type=search``
        (free-text) is the reliable baseline: Prowlarr maps it onto each
        indexer's best-supported mode itself."""
        params: list[tuple[str, str]] = [
            ("query", query),
            ("type", "search"),
            ("limit", str(limit)),
        ]
        params.extend(("categories", str(c)) for c in categories)
        params.extend(("indexerIds", str(i)) for i in indexer_ids or [])
        data = await self._get_json("search", params=params, timeout=timeout)
        if not isinstance(data, list):
            return []
        return [_convert(ProwlarrSearchResult, row, camel=True) for row in data]

    async def torrent_indexer_ids(self, *, timeout: float = 10.0) -> list[int]:
        """``GET /api/v1/indexer`` - the enabled torrent indexers' ids."""
        data = await self._get_json("indexer", timeout=timeout)
        if not isinstance(data, list):
            return []
        return [
            row["id"]
            for row in data
            if isinstance(row, dict)
            and row.get("enable")
            and str(row.get("protocol", "")).lower() == "torrent"
            and isinstance(row.get("id"), int)
        ]

    async def _get_json(
        self,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        timeout: float,
    ) -> Any:
        url = self._url(path)
        last_exc: BaseException | None = None
        resp = None
        for attempt in range(self._max_attempts):
            if attempt:
                await asyncio.sleep(self._retry_backoff * (2 ** (attempt - 1)))
            try:
                resp = await self._http.get(
                    url, params=params, headers=self._headers(), timeout=timeout
                )
            except _TRANSPORT_ERRORS as exc:
                last_exc, resp = exc, None
                continue
            if resp.status_code < 500:
                break
        if resp is None:
            raise ProwlarrApiError("Prowlarr transport request failed") from last_exc
        if resp.status_code in (401, 403):
            raise ProwlarrApiError("Prowlarr rejected the API key", auth=True)
        if resp.status_code >= 400:
            raise ProwlarrApiError(
                f"Prowlarr returned HTTP {resp.status_code}", details=resp.text[:200]
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise ProwlarrApiError("Prowlarr returned non-JSON") from exc


# Mirror of the host's audio suffixes.
_AUDIO_SUFFIXES = {".flac", ".mp3", ".m4a", ".m4b", ".mp4", ".ogg", ".oga", ".opus", ".wav"}

_FAILED_STATES = {"error", "missingfiles"}
# Downloading-phase states that move payload bytes right now.
_ACTIVE_STATES = {"downloading", "forceddl"}
# Downloading-phase states that legitimately move 0 bytes (waiting/stalled/paused).
_WAITING_STATES = {"metadl", "stalleddl", "queueddl", "pauseddl", "stoppeddl", "allocating"}
_CHECKING_STATES = {"checkingdl", "checkingup", "checkingresumedata", "moving"}
# Post-completion (seeding/idle) states - the download itself is done.
_SEEDING_STATES = {"uploading", "stalledup", "queuedup", "pausedup", "stoppedup", "forcedup"}

# Share of the host's search deadline each Prowlarr indexer gets; the rest
# covers building the results.
_INDEXER_BUDGET_SHARE = 0.8
# How long the enabled-indexer list is reused before Prowlarr is asked again.
_INDEXER_CACHE_SECONDS = 300.0

# How many correlation polls to give a just-added torrent before the add is declared
# failed (magnet resolution can take a few seconds before the row appears).
_ADD_CORRELATE_ATTEMPTS = 10
_ADD_CORRELATE_DELAY = 1.0
# Staging copies that fail this many polls in a row give the download up as a local
# problem (full disk, unwritable folder) instead of retrying forever.
_STAGING_ATTEMPTS = 3


class QbittorrentDownloadClient:
    def __init__(
        self,
        client: QbittorrentClient,
        url: str,
        api_key: str,
        downloads_mount: Path,
        *,
        category: str = "droppedneedle",
    ) -> None:
        self._client = client
        self._url = url
        self._api_key = api_key
        self._mount = Path(downloads_mount)
        self._category = category

    def is_configured(self) -> bool:
        return bool(self._url and self._api_key)

    async def health_check(self) -> ServiceStatus:
        try:
            version = await self._client.version()
        except Exception as exc:  # noqa: BLE001 - health check never raises
            return ServiceStatus(status="error", message=str(exc))
        if not _supports_api_key(version):
            return ServiceStatus(
                status="error",
                version=version or None,
                message="qBittorrent 5.2 or newer is required for API-key authentication",
            )
        return ServiceStatus(
            status="ok",
            version=version or None,
            message=f"qBittorrent {version}" if version else "qBittorrent",
        )

    async def enqueue(self, request: EnqueueRequest) -> TaskHandle:
        payload = json.loads(request.payload)
        urls = [payload.get("magnet_url"), payload.get("download_url")]
        urls = [url for url in urls if url]
        if not urls:
            raise QbittorrentApiError(
                "enqueue requires a magnet_uri or torrent_url for the torrent source",
                fault="source",
            )
        correlation_id = request.job_name or f"droppedneedle-{request.task_id}"
        existing = await self._recover(correlation_id)
        if existing is not None:
            return self._handle(correlation_id)

        for url in dict.fromkeys(urls):
            try:
                await self._client.add_torrent(
                    urls=url, category=self._category, tag=correlation_id
                )
            except QbittorrentApiError:
                existing = await self._recover(correlation_id)
                if existing is not None:
                    return self._handle(correlation_id)
                # A timeout can mean the add succeeded. Do not submit a second URL.
                raise
            for _ in range(_ADD_CORRELATE_ATTEMPTS):
                existing = await self._recover(correlation_id)
                if existing is not None:
                    return self._handle(correlation_id)
                await asyncio.sleep(_ADD_CORRELATE_DELAY)
            raise QbittorrentApiError(
                "Torrent metadata is not visible yet; retry the task to recover by tag",
                fault="unknown",
            )
        raise QbittorrentApiError("qBittorrent accepted the add but no torrent appeared")

    async def abort(self, handle: TaskHandle) -> bool:
        """Stop an active torrent and remove only client-owned incomplete data.

        A completed torrent is never deleted: it keeps seeding under its
        category while the host imports separate copies. Only an
        incomplete torrent is removed, WITH its partial data. A torrent that is
        already gone leaves nothing to stop, so that is success - returning False
        would wedge the cleanup journal in a retry loop."""
        return await self._remove_unless_seeding(handle, action="abort")

    async def discard_client_artifacts(self, handle: TaskHandle) -> bool:
        """Discard client-owned records once local cleanup is durable.

        For qBittorrent the "record" IS the live seeding session, so a completed
        torrent is retained on purpose and reported as success - there is nothing
        left that the attempt owns. An incomplete torrent has no seeding value, so
        it is removed with its partial data (same rule as ``abort``)."""
        return await self._remove_unless_seeding(handle, action="discard")

    async def downloads_mount_healthy(self) -> bool:
        """Whether the downloads MOUNT itself is usable; only the mount root is
        checked, never the per-job folder."""

        def _ok() -> bool:
            try:
                if not self._mount.is_dir():
                    return False
                next(self._mount.iterdir(), None)
                return True
            except OSError:
                return False

        return await asyncio.to_thread(_ok)

    # --- internals --------------------------------------------------------------

    async def _remove_unless_seeding(self, handle: TaskHandle, *, action: str) -> bool:
        """Remove an incomplete torrent WITH its partial data, never touch a
        completed one, and treat "already gone" as success."""
        info = await self._find(handle)
        if info is None:
            return True
        if info.progress >= 1.0:
            logger.info(
                "qbittorrent: %s left completed torrent %s seeding (no delete)",
                action,
                info.hash,
            )
            return True
        return await self._client.delete_torrents(info.hash, delete_files=True)

    async def _recover(self, correlation_id: str) -> QbtTorrentInfo | None:
        return await self._find(TaskHandle(source=SOURCE, job_name=correlation_id))

    @staticmethod
    def _handle(correlation_id: str) -> TaskHandle:
        return TaskHandle(source=SOURCE, job_name=correlation_id)

    async def _find(self, handle: TaskHandle) -> QbtTorrentInfo | None:
        if handle.job_name:
            rows = await self._client.torrents_info(tag=handle.job_name)
            owned = [
                row
                for row in rows
                if handle.job_name in {tag.strip() for tag in row.tags.split(",")}
                and row.category == self._category
            ]
            if len(owned) == 1:
                return owned[0]
        return None

    def _local_path(self, info: QbtTorrentInfo) -> Path:
        """Map the category save directory onto the configured downloads mount."""
        remote = PurePosixPath(info.content_path)
        if not info.save_path:
            raise ValueError("qBittorrent did not report its save path")
        rel = remote.relative_to(PurePosixPath(info.save_path))
        if not rel.parts or ".." in rel.parts:
            raise ValueError("Torrent path is outside its save directory")
        local = self._mount / Path(*rel.parts)
        if not local.resolve().is_relative_to(self._mount.resolve()):
            raise ValueError("Torrent path escapes the downloads mount")
        return local

    def _enumerate_audio(self, root_path: Path) -> list[Path]:
        """Audio files under the torrent's content path (bounded DFS), confined to
        the mount. A single-file torrent returns just that file."""
        mount = self._mount.resolve()
        try:
            root = root_path.resolve()
        except OSError:
            return []
        if not root.is_relative_to(mount):
            return []
        if root.is_file():
            return [root] if root.suffix.lower() in _AUDIO_SUFFIXES else []
        if not root.is_dir():
            return []
        out: list[Path] = []
        stack = [root]
        seen = 0
        while stack:
            try:
                entries = list(stack.pop().iterdir())
            except OSError:
                continue
            for entry in entries:
                seen += 1
                if seen > 10000:
                    return out
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    stack.append(entry)
                elif entry.is_file() and entry.suffix.lower() in _AUDIO_SUFFIXES:
                    out.append(entry)
        return out


def _supports_api_key(version: str) -> bool:
    """qBittorrent added Bearer API-key authentication in 5.2.0."""
    match = re.search(r"(\d+)\.(\d+)", version or "")
    return bool(match and (int(match.group(1)), int(match.group(2))) >= (5, 2))


def _map_status(info: QbtTorrentInfo) -> DownloadTaskStatus:
    state = info.state.lower()
    bytes_total = info.size
    bytes_downloaded = min(info.downloaded, bytes_total) if bytes_total else info.downloaded
    percent = round(info.progress * 100.0, 1)
    if state in _FAILED_STATES:
        return DownloadTaskStatus(
            task_id="",
            status="failed",
            error="qBittorrent reported an error for this torrent",
            bytes_total=bytes_total,
            matched_transfers=1,
        )
    if (info.progress >= 1.0 or state in _SEEDING_STATES) and state not in _CHECKING_STATES:
        # Download done - seeding continues in qBittorrent but the lifecycle here is over.
        return DownloadTaskStatus(
            task_id="",
            status="completed",
            files_total=1,
            files_completed=1,
            bytes_total=bytes_total,
            bytes_downloaded=bytes_total,
            progress_percent=100.0,
            matched_transfers=1,
        )
    if state in _CHECKING_STATES:
        return DownloadTaskStatus(
            task_id="",
            status="processing",
            files_total=1,
            bytes_total=bytes_total,
            bytes_downloaded=bytes_downloaded,
            progress_percent=percent,
            matched_transfers=1,
        )
    if state in _ACTIVE_STATES:
        return DownloadTaskStatus(
            task_id="",
            status="downloading",
            files_total=1,
            bytes_total=bytes_total,
            bytes_downloaded=bytes_downloaded,
            progress_percent=percent,
            has_active_transfer=True,
            matched_transfers=1,
        )
    # metaDL / stalled / queued / paused / allocating / unknown: waiting, 0-byte states.
    return DownloadTaskStatus(
        task_id="",
        status="queued",
        files_total=1,
        bytes_total=bytes_total,
        bytes_downloaded=bytes_downloaded,
        progress_percent=percent,
        matched_transfers=1,
    )


class TorrentPlugin(QbittorrentDownloadClient):
    """Prowlarr or direct Torznab search, qBittorrent transfer, isolated import copies.

    The host imports only what ``inspect_materialization`` reports, and only from
    the plugin's data folder or its ``downloads_dir`` setting. Torrent payloads
    stay where qBittorrent seeds them: a finished torrent's audio is copied into a
    per-task folder under ``downloads_dir`` first, and only those copies are ever
    reported, so the host may move, retag or delete them freely."""

    def __init__(self, context):
        self.ctx = context
        self._locks = {}
        self._validated = None
        # Last good status per job, replayed while qBittorrent is briefly unreachable.
        self._last_status = {}
        # Background staging copies per job folder, and their failures in a row.
        self._staging = {}
        self._staging_failures = {}
        # (prowlarr_url, expiry, ids) of the enabled torrent indexers.
        self._indexer_ids = None
        self._refresh()

    def _refresh(self):
        settings = self.ctx.settings
        url = settings.get("qbittorrent_url", "").strip().rstrip("/")
        key = settings.get("qbittorrent_api_key", "").strip()
        QbittorrentDownloadClient.__init__(
            self,
            QbittorrentClient(self.ctx.http, url, key),
            url,
            key,
            Path(settings.get("downloads_path", "") or "."),
            category=settings.get("category", "").strip() or "droppedneedle",
        )
        self._stage = Path(settings.get("downloads_dir", "").strip() or ".")

    def _validate(self):
        settings = dict(self.ctx.settings)
        snapshot = tuple(sorted(settings.items()))
        # Polls call this for every task; only re-check paths when settings change.
        if snapshot == self._validated:
            return
        self._refresh()
        for key in ("qbittorrent_url", "qbittorrent_api_key", "downloads_path", "downloads_dir"):
            if not str(settings.get(key, "")).strip():
                raise ConfigError(f"Configure {key}")
        for key in ("qbittorrent_api_key", "prowlarr_api_key", "torznab_api_key"):
            _secret(settings.get(key, ""))
        _http_url(self._url)
        if not self._mount.is_absolute() or not self._stage.is_absolute():
            raise ConfigError("downloads_path and downloads_dir must be absolute paths")
        mount, stage = self._mount.resolve(), self._stage.resolve()
        if stage.is_relative_to(mount) or mount.is_relative_to(stage):
            raise ConfigError("downloads_dir and downloads_path must be separate, non-nested")
        backend = settings.get("search_backend", "").strip() or "prowlarr"
        if backend not in ("prowlarr", "torznab"):
            raise ConfigError("search_backend must be prowlarr or torznab")
        for suffix in ("url", "api_key"):
            if not settings.get(f"{backend}_{suffix}", "").strip():
                raise ConfigError(f"Configure {backend}_{suffix}")
        _http_url(settings[f"{backend}_url"])
        self._categories()
        self._validated = snapshot

    def _validate_for_task(self):
        """``_validate`` for download calls: a settings problem is this machine's,
        never the release's."""
        try:
            self._validate()
        except (ValueError, OSError) as exc:
            raise DownloadFailure(f"Torrent plugin settings: {exc}", fault="local") from exc

    def _categories(self):
        raw = self.ctx.settings.get("categories", "").strip() or "3000"
        try:
            values = [int(x.strip()) for x in raw.split(",")]
        except ValueError:
            raise ConfigError("categories must be comma-separated numeric IDs") from None
        if not values or any(x <= 0 for x in values):
            raise ConfigError("categories must be positive comma-separated IDs")
        return values

    def is_configured(self):
        try:
            self._validate()
            return True
        except (ValueError, OSError):
            return False

    async def health_check(self):
        try:
            self._validate()
            status = await super().health_check()
            if status.status != "ok":
                return status
            if not await self.downloads_mount_healthy():
                return ServiceStatus(status="error", message="downloads_path is not readable")
            await asyncio.to_thread(self._check_staging)
            if self.ctx.settings.get("search_backend", "prowlarr") == "torznab":
                await self._torznab("", 15.0, caps=True)
            else:
                await self._prowlarr().system_status()
            return ServiceStatus(
                status="ok",
                version=status.version,
                message="Torrent indexer, qBittorrent, and folders are ready",
            )
        except ConfigError as exc:
            return ServiceStatus(status="error", message=str(exc))
        except Exception:  # noqa: BLE001 - health must never expose credentials
            return ServiceStatus(
                status="error",
                message="Check plugin settings, service connectivity, and folder permissions",
            )

    def _check_staging(self):
        self._stage.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=self._stage):
            pass

    def _prowlarr(self):
        return ProwlarrClient(
            self.ctx.http,
            self.ctx.settings["prowlarr_url"].strip(),
            _secret(self.ctx.settings["prowlarr_api_key"]),
        )

    # --- indexer ----------------------------------------------------------------

    async def _prowlarr_search(self, client, query, timeout):
        """Search each enabled torrent indexer on its own; keep what answers in time.

        Prowlarr's aggregate search answers only when its slowest indexer does, so
        one indexer stuck behind a Cloudflare error made the host's deadline expire
        and lose every result. Each indexer now gets most of the deadline, and the
        ones that miss it are left out."""
        categories = self._categories()
        budget = timeout * _INDEXER_BUDGET_SHARE
        ids = await self._torrent_indexer_ids(client, min(10.0, budget / 2))
        if len(ids) < 2:
            return await client.search(query, categories, timeout=budget)
        tasks = {
            asyncio.create_task(
                client.search(query, categories, indexer_ids=[i], timeout=budget)
            ): i
            for i in ids
        }
        done, pending = await asyncio.wait(tasks, timeout=budget)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
            logger.warning(
                "Prowlarr indexers %s did not answer within %.0f s; using the others",
                sorted(tasks[t] for t in pending),
                budget,
            )
        hits, errors = [], []
        for task in done:
            exc = task.exception()
            if exc is None:
                hits.extend(task.result())
            else:
                errors.append(exc)
        for exc in errors:
            if isinstance(exc, ProwlarrApiError) and exc.auth:
                raise exc
        if errors and len(errors) == len(tasks):
            raise errors[0]
        if errors:
            logger.warning("%d Prowlarr indexer searches failed; using the others", len(errors))
        # Each indexer returns up to the limit; keep the best-seeded when trimming.
        hits.sort(key=lambda r: r.seeders or 0, reverse=True)
        return hits

    async def _torrent_indexer_ids(self, client, timeout):
        """Enabled torrent indexers, cached briefly; empty means "search them all at once"."""
        key = self.ctx.settings.get("prowlarr_url", "").strip()
        now = asyncio.get_running_loop().time()
        cached = self._indexer_ids
        if cached and cached[0] == key and cached[1] > now:
            return cached[2]
        try:
            ids = await client.torrent_indexer_ids(timeout=timeout)
        except ProwlarrApiError as exc:
            if exc.auth:
                raise
            return []
        self._indexer_ids = (key, now + _INDEXER_CACHE_SECONDS, ids)
        return ids

    async def search_album(
        self, artist_name, album_title, year=None, track_count=None, *, timeout=30.0
    ):
        return await self._search(artist_name, album_title, timeout)

    async def search_track(
        self, artist_name, track_title, album_title=None, duration_seconds=None, *, timeout=30.0
    ):
        return await self._search(artist_name, album_title or track_title, timeout)

    async def _search(self, artist, title, timeout):
        self._validate()
        async with asyncio.timeout(timeout):
            query = f"{artist} {title}".strip()
            backend = self.ctx.settings.get("search_backend", "prowlarr")
            secret = _secret(self.ctx.settings.get(f"{backend}_api_key", ""))
            if backend == "torznab":
                rows = await self._torznab(query, timeout)
            else:
                client = self._prowlarr()
                hits = await self._prowlarr_search(client, query, timeout)
                rows = [
                    {
                        "title": r.title,
                        "size": r.size,
                        "seeders": r.seeders,
                        "download_url": client.absolute_url(r.download_url)
                        if r.download_url
                        else "",
                        "magnet_url": r.magnet_url,
                        "info_hash": r.info_hash,
                        "categories": r.category_ids,
                    }
                    for r in hits
                    if r.protocol.lower() == "torrent"
                ]
        results, seen = [], set()
        for row in rows[:100]:
            if row["seeders"] == 0 or 3020 in row.get("categories", []):
                continue
            download, magnet = row.get("download_url", ""), row.get("magnet_url", "")
            if magnet and not magnet.startswith("magnet:"):
                # Prowlarr (and Jackett) proxy magnets as HTTP links that redirect.
                download, magnet = download or magnet, ""
            if not download and not magnet:
                continue
            download = download.replace(secret, _KEY_PLACEHOLDER) if secret else download
            payload = json.dumps(
                {
                    "download_url": download,
                    "magnet_url": magnet,
                    "info_hash": row.get("info_hash", ""),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            identity = row.get("info_hash", "").lower() or magnet or download
            if identity in seen:
                continue
            seen.add(identity)
            score = self.ctx.scoring.album_match(artist, title, row["title"])
            # Unknown seeder counts require manual selection with the default host thresholds.
            if row["seeders"] is None:
                score = min(score, 0.69)
            results.append(
                IndexerResult(
                    source=SOURCE,
                    plugin=PluginSearchResult(
                        title=row["title"],
                        size_bytes=max(0, row["size"]),
                        score=score,
                        quality_tier=_quality(row["title"], row.get("categories", [])),
                        payload=payload,
                    ),
                )
            )
        return results

    async def _torznab(self, query, timeout, *, caps=False):
        from xml.etree import ElementTree as ET

        settings = self.ctx.settings
        url = settings["torznab_url"].strip().rstrip("/")
        if not url.endswith("/api"):
            url += "/api"
        params = {"apikey": _secret(settings["torznab_api_key"]), "t": "caps" if caps else "search"}
        if not caps:
            params.update(
                q=query, cat=",".join(map(str, self._categories())), extended="1", limit="100"
            )
        response = await self.ctx.http.get(url, params=params, timeout=timeout)
        if response.status_code != 200:
            raise RuntimeError(f"Torznab HTTP {response.status_code}")
        raw = response.content
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Torznab response exceeds 8 MiB")
        # Reject non-UTF-8 XML (including UTF-16 entity-declaration bypasses).
        xml = bytes(raw).decode("utf-8-sig")
        if "\x00" in xml or re.search(r"<!\s*(DOCTYPE|ENTITY)", xml, re.IGNORECASE):
            raise ValueError("Torznab XML contains a forbidden declaration")
        root = ET.fromstring(xml)
        if root.tag.rsplit("}", 1)[-1] == "error":
            raise RuntimeError("Torznab API rejected the request")
        if caps:
            return []
        rows = []
        for item in root.findall(".//item")[:100]:
            attrs = {}
            for child in item:
                if child.tag.rsplit("}", 1)[-1] == "attr":
                    attrs.setdefault(child.get("name", "").lower(), []).append(
                        child.get("value", "")
                    )

            def first(name, default="", attrs=attrs):
                return attrs.get(name, [default])[0]

            enclosure = item.find("enclosure")
            link = (
                (enclosure.get("url", "") if enclosure is not None else "")
                or item.findtext("link")
                or ""
            )
            magnet = first("magneturl") or (link if link.startswith("magnet:") else "")
            rows.append(
                {
                    "title": (item.findtext("title") or "").strip(),
                    "size": _number(
                        first("size") or (enclosure.get("length") if enclosure is not None else ""),
                        0,
                    ),
                    "seeders": _number(first("seeders")),
                    "magnet_url": magnet,
                    "download_url": urljoin(url, link)
                    if link and not link.startswith("magnet:")
                    else "",
                    "info_hash": first("infohash"),
                    "categories": [_number(c, 0) for c in attrs.get("category", [])],
                }
            )
        return rows

    # --- download client --------------------------------------------------------

    async def enqueue(self, request):
        self._validate_for_task()
        try:
            payload = json.loads(request.payload)
            if not isinstance(payload, dict):
                raise TypeError("Invalid torrent payload")
            for key in ("download_url", "magnet_url"):
                value = payload.get(key, "")
                if not isinstance(value, str) or any(c in value for c in "\r\n"):
                    raise ValueError("Invalid torrent URL")
                if value:
                    if key == "download_url":
                        _http_url(value)
                    elif not value.startswith("magnet:?"):
                        raise ValueError("Invalid magnet URL")
            tag = request.job_name or f"droppedneedle-{request.task_id}"
            if not re.fullmatch(r"droppedneedle-[A-Za-z0-9_-]+", tag):
                raise ValueError("Invalid task correlation tag")
            download = payload.get("download_url", "")
            if _KEY_PLACEHOLDER in download:
                payload["download_url"] = download.replace(
                    _KEY_PLACEHOLDER, self._indexer_key(download)
                )
                request = dataclasses.replace(request, payload=json.dumps(payload))
        except (TypeError, ValueError) as exc:
            # A payload this plugin cannot use is the release's problem, not ours.
            raise DownloadFailure(str(exc), fault="source") from exc
        try:
            async with self._locks.setdefault("enqueue:" + tag, asyncio.Lock()):
                return await super().enqueue(request)
        except QbittorrentApiError as exc:
            raise DownloadFailure(str(exc), fault=exc.fault) from exc

    def _indexer_key(self, url):
        """The configured key for the indexer that issued ``url``; never another host."""
        for backend in ("prowlarr", "torznab"):
            base = self.ctx.settings.get(f"{backend}_url", "").strip()
            key = self.ctx.settings.get(f"{backend}_api_key", "").strip()
            if base and key and _origin(base) == _origin(url):
                return _secret(key)
        raise ValueError("Grab link does not belong to a configured indexer")

    async def get_status(self, handle):
        self._validate_for_task()
        job = self._job_dir(handle)
        # Staged copies survive the torrent being removed or rechecked later.
        staged = await asyncio.to_thread(self._read_manifest, job)
        if staged is not None:
            return _staged_status(staged)
        try:
            info = await self._find(handle)
        except QbittorrentApiError as exc:
            # A raise here fails the task and moves on to the next release. Report no
            # active transfer instead, so the host's queued timeout stays the backstop.
            if exc.auth:
                raise DownloadFailure(str(exc), fault="local") from exc
            logger.warning("qbittorrent unavailable while polling %s: %s", handle.job_name, exc)
            last = self._last_status.get(handle.job_name)
            if last is None:
                return DownloadTaskStatus(task_id="", status="queued", matched_transfers=1)
            return dataclasses.replace(last, has_active_transfer=False)
        if info is None:
            # Not visible yet (just-added) or removed out-of-band.
            return DownloadTaskStatus(task_id="", status="queued", matched_transfers=0)
        status = _map_status(info)
        if status.status == "completed":
            self._last_status.pop(handle.job_name, None)
            return await self._staging_status(job, info, status)
        if status.status in ("queued", "downloading", "processing") and status.matched_transfers:
            self._last_status.pop(handle.job_name, None)
            self._last_status[handle.job_name] = status
            while len(self._last_status) > 2000:
                self._last_status.pop(next(iter(self._last_status)))
        else:
            self._last_status.pop(handle.job_name, None)
        return status

    async def _staging_status(self, job, info, finished):
        """A finished torrent counts as completed only once its copies are staged.

        Copying runs in the background (an album from the SSD tier to the HDD can
        outlast the host's 30 s poll limit), so polls in between report
        ``processing`` with an active transfer, which keeps the host's stall
        timer from firing."""
        key = str(job)
        task = self._staging.get(key)
        if task is None:
            sources = await asyncio.to_thread(self._enumerate_audio, self._local_path(info))
            if not sources:
                return DownloadTaskStatus(
                    task_id="",
                    status="failed",
                    error="The finished torrent holds no audio files",
                    bytes_total=finished.bytes_total,
                    matched_transfers=1,
                )
            task = asyncio.create_task(self._run_staging(job, sources))
            self._staging[key] = task
        if task.done():
            self._staging.pop(key, None)
            error = None if task.cancelled() else task.exception()
            if error is None and not task.cancelled():
                self._staging_failures.pop(key, None)
                return _staged_status(task.result())
            failures = self._staging_failures.get(key, 0) + 1
            self._staging_failures[key] = failures
            logger.warning(
                "staging %s failed (%d/%d): %s", job.name, failures, _STAGING_ATTEMPTS, error
            )
            if failures >= _STAGING_ATTEMPTS:
                self._staging_failures.pop(key, None)
                raise DownloadFailure(
                    f"Could not copy the finished torrent for import: {error}", fault="local"
                )
        return dataclasses.replace(
            finished, status="processing", has_active_transfer=True, files_completed=0
        )

    async def _run_staging(self, job, sources):
        async with self._locks.setdefault(str(job), asyncio.Lock()):
            return await asyncio.to_thread(self._stage_files, job, sources)

    async def abort(self, handle):
        self._validate_for_task()
        # Only category + exact task-tag owned torrents can be removed by the base client.
        return await super().abort(handle)

    def _job_dir(self, handle):
        if not handle.job_name:
            raise ValueError("Missing durable torrent correlation tag")
        name = hashlib.sha256(handle.job_name.encode()).hexdigest()
        # The configured path, not its real path: the host confines reported files
        # to the downloads_dir it reads from the same setting.
        job = self._stage / name
        if job.is_symlink():
            raise ValueError("Staging job cannot be a symlink")
        return job

    @staticmethod
    def _read_manifest(job):
        marker = job / ".ready.json"
        if not marker.exists():
            return None
        candidates = [job / name for name in json.loads(marker.read_text())]
        if any(not p.resolve().is_relative_to(job.resolve()) or p.is_symlink() for p in candidates):
            raise ValueError("Invalid staging manifest path")
        return [p for p in candidates if p.is_file()]

    def _stage_files(self, job, sources):
        job.mkdir(parents=True, exist_ok=True)
        staged = self._read_manifest(job)
        if staged is not None:
            return staged
        mount = self._mount.resolve()
        names = []
        for source in sources:
            resolved = source.resolve()
            if source.is_symlink() or not resolved.is_relative_to(mount):
                raise ValueError("Torrent file escapes downloads mount")
            # Preserve relative paths (including disc directories and duplicate basenames).
            relative = resolved.relative_to(mount)
            target = job / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or not target.resolve().is_relative_to(job.resolve()):
                raise ValueError("Staging destination escapes job directory")
            fd, tmp = tempfile.mkstemp(prefix=".copy-", dir=target.parent)
            try:
                with os.fdopen(fd, "wb") as output, resolved.open("rb") as source_file:
                    _copy_file(source_file, output)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(tmp, target)
            finally:
                Path(tmp).unlink(missing_ok=True)
            names.append(str(relative))
        tmp_marker = job / ".ready.tmp"
        with tmp_marker.open("w") as output:
            json.dump(names, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(tmp_marker, job / ".ready.json")
        return [job / name for name in names]

    async def inspect_materialization(self, handle):
        """Current state, with the staged copies as the only files reported.

        ``completed`` only once the copies are staged; a torrent qBittorrent has
        finished but this plugin has not copied yet is still ``active``. The
        torrent payload is never reported: the host may delete what it imports."""
        self._validate()
        job = self._job_dir(handle)
        healthy = await self._folders_healthy()
        staged = await asyncio.to_thread(self._read_manifest, job)
        if staged is not None:
            return DownloadMaterialization(
                state="completed",
                mount_root=str(self._stage),
                file_paths=[str(path) for path in staged],
                mount_healthy=healthy,
            )
        info = await self._find(handle)
        if info is None:
            state = "missing"
        elif info.state.lower() in _FAILED_STATES:
            state = "failed"
        else:
            state = "active"
        return DownloadMaterialization(
            state=state, mount_root=str(self._stage), mount_healthy=healthy
        )

    async def _folders_healthy(self):
        if not await self.downloads_mount_healthy():
            return False
        return await asyncio.to_thread(self._stage.is_dir)

    async def discard_client_artifacts(self, handle):
        self._validate()
        job = self._job_dir(handle)
        result = await super().discard_client_artifacts(handle)
        if result:
            async with self._locks.setdefault(str(job), asyncio.Lock()):
                await asyncio.to_thread(shutil.rmtree, job, True)
        return result


def _staged_status(staged):
    return DownloadTaskStatus(
        task_id="",
        status="completed",
        files_total=len(staged),
        files_completed=len(staged),
        progress_percent=100.0,
        succeeded_filenames=[path.name for path in staged],
        matched_transfers=1,
    )


def _http_url(value):
    parsed = urlsplit(value)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.username
        or parsed.password
    ):
        raise ConfigError("Expected an HTTP(S) service URL without embedded credentials")


def _origin(url):
    parsed = urlsplit(url)
    default = {"http": 80, "https": 443}.get(parsed.scheme)
    return parsed.scheme, (parsed.hostname or "").lower(), parsed.port or default


def _copy_file(source, output):
    """Kernel-side copy (a reflink on btrfs/XFS), else a userspace copy."""
    copied = 0
    try:
        while chunk := os.copy_file_range(source.fileno(), output.fileno(), 1 << 30):
            copied += chunk
        return
    except (AttributeError, OSError) as exc:
        unsupported = {errno.EXDEV, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.EPERM}
        if copied or (isinstance(exc, OSError) and exc.errno not in unsupported):
            raise
    shutil.copyfileobj(source, output)


def _number(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _decimal(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _quality(title, categories):
    if re.search(r"\b(flac|alac|lossless)\b", title, re.IGNORECASE) or 3040 in categories:
        return "lossless"
    if 3020 in categories:
        return ""
    for bitrate in (320, 256, 192):
        if re.search(rf"\b{bitrate}\b", title):
            return f"mp3_{bitrate}"
    return ""


def _secret(value):
    """Secrets arrive decrypted from the host. A value still in the old fork's
    Fernet form cannot be used any more: ask for it to be typed again."""
    value = (value or "").strip()
    if value.startswith("gAAAA"):
        raise ConfigError("An API key is still encrypted from the fork migration; type it again")
    return value
