import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError
from urllib.parse import urlsplit

import droppedneedle_plugin as sdk
import pytest
from conftest import PLUGIN_DIR, SDK_DIR

import plugin as p


def _form(data):
    return {key: [value] for key, value in (data or {}).items()}


def _query(params):
    items = params.items() if isinstance(params, dict) else (params or [])
    out = {}
    for key, value in items:
        out.setdefault(key, []).append(str(value))
    return out


class Wire:
    """qBittorrent, Prowlarr and a Torznab feed, as ``ctx.http`` sees them."""

    def __init__(self):
        self.rows = []
        self.adds = 0
        self.added_urls = []
        self.deletes = []
        self.search_rows = [
            {
                "title": "Artist - Album FLAC",
                "protocol": "torrent",
                "size": 1000,
                "seeders": 5,
                "infoHash": "abc",
                "downloadUrl": "/download/abc?apikey=secret",
                "categories": [{"id": 3040}],
            }
        ]
        self.xml = b"<rss><channel/></rss>"
        self.version = "v5.2.0"
        self.qbt_down = False
        # Prowlarr's indexer list. Empty: the plugin searches them all at once.
        self.indexers = []
        self.indexer_list_calls = 0
        # Per-indexer search answers: rows, an HTTP status, or no answer at all.
        self.indexer_rows = {}
        self.indexer_status = {}
        self.slow_indexers = set()
        self.searched_indexers = []

    def __call__(self, method, url, params, headers, data):
        parts = urlsplit(url)
        query = _query(params)
        reply = sdk.Response
        if parts.hostname == "qbt":
            if self.qbt_down:
                raise URLError("connection refused")
            assert headers["Authorization"] == "Bearer qbt-key"
            if parts.path.endswith("/app/version"):
                return reply(200, {}, self.version.encode(), url)
            if parts.path.endswith("/torrents/info"):
                rows = self.rows
                if query.get("tag"):
                    rows = [r for r in rows if query["tag"][0] in r["tags"].split(",")]
                return reply(200, {}, json.dumps(rows).encode(), url)
            if parts.path.endswith("/torrents/add"):
                self.adds += 1
                form = _form(data)
                self.added_urls.append(form["urls"][0])
                self.rows.append(
                    {
                        "hash": "abc",
                        "tags": form["tags"][0],
                        "category": form["category"][0],
                        "state": "downloading",
                        "progress": 0.4,
                        "size": 1000,
                        "downloaded": 400,
                        "save_path": "/remote/music",
                        "content_path": "/remote/music/Album",
                    }
                )
                return reply(200, {}, b"Ok.", url)
            if parts.path.endswith("/torrents/delete"):
                self.deletes.append(_form(data))
                self.rows.clear()
                return reply(200, {}, b"", url)
        if parts.hostname == "prowlarr":
            assert headers["X-Api-Key"] == "prowlarr-key"
            if parts.path.endswith("/system/status"):
                return reply(200, {}, json.dumps({"version": "2.0"}).encode(), url)
            if parts.path.endswith("/indexer"):
                self.indexer_list_calls += 1
                return reply(200, {}, json.dumps(self.indexers).encode(), url)
            assert query["categories"] == ["3000"]
            if "indexerIds" in query:
                (indexer,) = (int(i) for i in query["indexerIds"])
                self.searched_indexers.append(indexer)
                status = self.indexer_status.get(indexer, 200)
                body = self.indexer_rows.get(indexer, []) if status == 200 else {}
                return reply(status, {}, json.dumps(body).encode(), url)
            return reply(200, {}, json.dumps(self.search_rows).encode(), url)
        if parts.hostname == "torznab":
            return reply(200, {}, self.xml, url)
        raise AssertionError(f"Unexpected endpoint {parts.hostname}{parts.path}")


class FakeHttp:
    """The surface of ``droppedneedle_plugin.HttpClient`` the plugin uses."""

    def __init__(self, wire):
        self._wire = wire

    async def request(
        self,
        method,
        url,
        *,
        params=None,
        headers=None,
        json=None,
        data=None,
        content=None,
        timeout=30.0,
    ):
        indexers = _query(params).get("indexerIds", [])
        if any(int(i) in self._wire.slow_indexers for i in indexers):
            await asyncio.sleep(60)
        return self._wire(method, url, params, headers or {}, data)

    async def get(self, url, **kwargs):
        return await self.request("GET", url, **kwargs)

    async def post(self, url, **kwargs):
        return await self.request("POST", url, **kwargs)


@pytest.fixture
def setup(tmp_path):
    settings = {
        "qbittorrent_url": "http://qbt",
        "qbittorrent_api_key": "qbt-key",
        "prowlarr_url": "http://prowlarr",
        "prowlarr_api_key": "prowlarr-key",
        "downloads_path": str(tmp_path / "downloads"),
        "downloads_dir": str(tmp_path / "staging"),
    }
    Path(settings["downloads_path"]).mkdir()
    Path(settings["downloads_dir"]).mkdir()
    wire = Wire()

    def factory():
        # Settings are shared, as the helper updates ctx.settings in place.
        ctx = SimpleNamespace(
            name="prowlarr-qbittorrent",
            settings=settings,
            http=FakeHttp(wire),
            scoring=sdk.ScoringHelper(),
            logger=logging.getLogger("prowlarr-qbittorrent"),
            plugin_dir=PLUGIN_DIR,
            data_dir=tmp_path / "data",
        )
        return p.TorrentPlugin(ctx)

    return factory, wire, settings


def _magnet(task_id="test", job_name=None):
    return p.EnqueueRequest(
        task_id=task_id,
        source=p.SOURCE,
        job_name=job_name,
        payload=json.dumps({"magnet_url": "magnet:?xt=urn:btih:abc"}),
    )


async def _wait_staged(instance, handle, polls=200):
    """Poll as the host does until staging finishes."""
    for _ in range(polls):
        status = await instance.get_status(handle)
        if status.status != "processing":
            return status
        await asyncio.sleep(0.01)
    raise AssertionError("staging never finished")


def _roundtrip(handle):
    """A handle as the host stores and sends it back after a restart."""
    return sdk._build(sdk.TaskHandle, json.loads(json.dumps(sdk._to_json(handle))))


def _assert_confined(paths, downloads_dir):
    """What the host's landing enforces: each file sits under downloads_dir,
    with no link anywhere below that folder."""
    root = Path(downloads_dir)
    for raw in paths:
        path = Path(raw)
        assert path.is_absolute()
        rel = path.relative_to(root)
        current = root
        for part in rel.parts:
            current = current / part
            assert not current.is_symlink()


def test_manifest():
    manifest = tomllib.loads((PLUGIN_DIR / "plugin.toml").read_text())
    plugin = manifest["plugin"]
    assert plugin["api_version"] == 2
    assert plugin["capabilities"] == ["download_client", "indexer"]
    assert plugin["entrypoint"] == "plugin:TorrentPlugin"
    keys = [s["key"] for s in manifest["settings"]]
    assert len(keys) == len(set(keys))
    # The host confines landed files to the folder in this exact setting.
    assert "downloads_dir" in keys
    assert "staging_path" not in keys
    assert {s["key"] for s in manifest["settings"] if s.get("secret")} == {
        "qbittorrent_api_key",
        "prowlarr_api_key",
        "torznab_api_key",
    }
    for setting in manifest["settings"]:
        assert set(setting) <= {"key", "label", "help", "secret"}
        assert isinstance(setting["secret"], bool)


def test_no_imports_beyond_stdlib_and_helper():
    """The server's Python ships nothing else: no httpx, no msgspec."""
    import ast

    tree = ast.parse((PLUGIN_DIR / "plugin.py").read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    allowed = set(sys.stdlib_module_names) | {"droppedneedle_plugin"}
    assert names <= allowed, names - allowed


async def test_wire_lifecycle_restart_and_seeding(setup, tmp_path):
    factory, wire, settings = setup
    instance = factory()
    assert (await instance.health_check()).status == "ok"
    results = await instance.search_album("Artist", "Album")
    assert len(results) == 1
    assert results[0].plugin.quality_tier == "lossless"
    request = p.EnqueueRequest(
        task_id="task1",
        source=p.SOURCE,
        job_name="droppedneedle-task1-0",
        payload=results[0].plugin.payload,
    )
    handle = await instance.enqueue(request)
    assert wire.adds == 1
    assert (await instance.get_status(handle)).status == "downloading"
    assert (await instance.inspect_materialization(handle)).state == "active"
    # A fresh process and a serialized handle, without any in-memory token map.
    instance = factory()
    handle = _roundtrip(handle)
    assert (await instance.get_status(handle)).status == "downloading"
    await instance.enqueue(request)
    assert wire.adds == 1
    album = Path(settings["downloads_path"]) / "Album"
    (album / "Disc 1").mkdir(parents=True)
    (album / "Disc 2").mkdir()
    originals = [album / "Disc 1/01.flac", album / "Disc 2/01.flac"]
    for i, source in enumerate(originals):
        source.write_bytes(f"torrent bytes {i}".encode())
    wire.rows[0].update(progress=1.0, state="uploading")
    status = await _wait_staged(instance, handle)
    assert status.status == "completed"
    assert status.files_completed == 2
    evidence = await instance.inspect_materialization(handle)
    assert evidence.state == "completed"
    assert len(evidence.file_paths) == 2
    _assert_confined(evidence.file_paths, settings["downloads_dir"])
    assert not any(path.startswith(settings["downloads_path"]) for path in evidence.file_paths)
    # The host imports by moving and retagging what it was given.
    library = tmp_path / "library"
    library.mkdir()
    for i, staged_file in enumerate(evidence.file_paths):
        dest = library / f"{i}.flac"
        shutil.move(staged_file, dest)
        dest.write_bytes(b"retagged imported music")
    instance = factory()
    assert (await instance.get_status(handle)).status == "completed"
    assert (await instance.inspect_materialization(handle)).file_paths == []  # never recopied
    assert await instance.abort(handle)
    assert await instance.discard_client_artifacts(handle)
    assert wire.deletes == []
    assert len(wire.rows) == 1
    assert [path.read_bytes() for path in originals] == [b"torrent bytes 0", b"torrent bytes 1"]
    assert not any(Path(settings["downloads_dir"]).iterdir())


async def test_completed_torrent_is_not_completed_until_staged(setup):
    factory, wire, settings = setup
    instance = factory()
    handle = await instance.enqueue(_magnet())
    album = Path(settings["downloads_path"]) / "Album"
    album.mkdir()
    (album / "01.flac").write_bytes(b"bytes")
    wire.rows[0].update(progress=1.0, state="uploading")
    gate = asyncio.Event()
    original = instance._run_staging

    async def slow(job, sources):
        await gate.wait()
        return await original(job, sources)

    instance._run_staging = slow
    first = await instance.get_status(handle)
    assert first.status == "processing"
    assert first.has_active_transfer  # keeps the host's stall timer quiet
    evidence = await instance.inspect_materialization(handle)
    assert evidence.state == "active"
    assert evidence.file_paths == [] and evidence.workspace_path == ""
    gate.set()
    assert (await _wait_staged(instance, handle)).status == "completed"


async def test_torrent_without_audio_fails_the_release(setup):
    factory, wire, settings = setup
    instance = factory()
    handle = await instance.enqueue(_magnet())
    album = Path(settings["downloads_path"]) / "Album"
    album.mkdir()
    (album / "cover.jpg").write_bytes(b"jpeg")
    wire.rows[0].update(progress=1.0, state="uploading")
    status = await instance.get_status(handle)
    assert status.status == "failed"
    assert wire.deletes == []


async def test_staging_failure_retries_then_reports_local_fault(setup, monkeypatch):
    factory, wire, settings = setup
    instance = factory()
    handle = await instance.enqueue(_magnet())
    album = Path(settings["downloads_path"]) / "Album"
    album.mkdir()
    (album / "01.flac").write_bytes(b"bytes")
    wire.rows[0].update(progress=1.0, state="uploading")

    def broken(*args):
        raise OSError("disk full")

    monkeypatch.setattr(p, "_copy_file", broken)
    with pytest.raises(sdk.DownloadFailure) as failure:
        for _ in range(500):
            await instance.get_status(handle)
            await asyncio.sleep(0.005)
    assert failure.value.fault == "local"
    assert not (instance._job_dir(handle) / ".ready.json").exists()


async def test_abort_removes_only_incomplete_owned_torrent(setup):
    factory, wire, _ = setup
    instance = factory()
    handle = await instance.enqueue(_magnet("abc"))
    assert await instance.abort(handle)
    assert wire.deletes == [{"hashes": ["abc"], "deleteFiles": ["true"]}]
    assert await instance.abort(handle)
    assert len(wire.deletes) == 1


async def test_unowned_torrent_never_removed_even_if_api_ignores_tag_filter(setup):
    factory, wire, _ = setup
    instance = factory()

    async def unfiltered(**kwargs):
        return [
            p.QbtTorrentInfo(
                hash="other", tags="someone-elses-task", category="droppedneedle", progress=0.5
            )
        ]

    instance._validate = lambda: None
    instance._client.torrents_info = unfiltered
    assert await instance.abort(p.TaskHandle(source=p.SOURCE, job_name="droppedneedle-abc"))
    assert not wire.deletes


async def test_search_filters_and_deduplicates(setup):
    factory, wire, _ = setup
    row = wire.search_rows[0]
    wire.search_rows.extend(
        [
            dict(row),
            dict(row, protocol="usenet"),
            dict(row, seeders=0),
            dict(row, infoHash="video", categories=[{"id": 3020}]),
            dict(row, infoHash="unknown", seeders=None),
        ]
    )
    results = await factory().search_album("Artist", "Album")
    assert len(results) == 2
    assert results[1].plugin.score <= 0.69


def _indexer_wire(wire):
    """Two enabled torrent indexers, one disabled and one usenet; each answers
    with a release named after it."""
    row = wire.search_rows[0]
    wire.indexers = [
        {"id": 1, "enable": True, "protocol": "torrent"},
        {"id": 2, "enable": True, "protocol": "torrent"},
        {"id": 3, "enable": False, "protocol": "torrent"},
        {"id": 4, "enable": True, "protocol": "usenet"},
    ]
    wire.indexer_rows = {
        i: [dict(row, title=f"Artist - Album {i}", infoHash=f"h{i}", seeders=i)] for i in (1, 2)
    }


async def test_slow_indexer_does_not_cost_the_others(setup):
    factory, wire, _ = setup
    _indexer_wire(wire)
    wire.slow_indexers = {2}
    results = await factory().search_album("Artist", "Album", timeout=0.5)
    assert [r.plugin.title for r in results] == ["Artist - Album 1"]
    assert sorted(wire.searched_indexers) == [1]


async def test_each_enabled_torrent_indexer_is_searched(setup):
    factory, wire, _ = setup
    _indexer_wire(wire)
    results = await factory().search_album("Artist", "Album")
    # Best-seeded first, disabled and usenet indexers never asked.
    assert [r.plugin.title for r in results] == ["Artist - Album 2", "Artist - Album 1"]
    assert sorted(wire.searched_indexers) == [1, 2]


async def test_failing_indexer_is_left_out(setup):
    factory, wire, _ = setup
    _indexer_wire(wire)
    wire.indexer_status = {2: 400}
    results = await factory().search_album("Artist", "Album")
    assert [r.plugin.title for r in results] == ["Artist - Album 1"]


async def test_every_indexer_failing_is_still_an_error(setup):
    factory, wire, _ = setup
    _indexer_wire(wire)
    wire.indexer_status = {1: 400, 2: 400}
    with pytest.raises(p.ProwlarrApiError):
        await factory().search_album("Artist", "Album")


async def test_rejected_key_fails_the_search(setup):
    factory, wire, _ = setup
    _indexer_wire(wire)
    wire.indexer_status = {2: 401}
    with pytest.raises(p.ProwlarrApiError) as caught:
        await factory().search_album("Artist", "Album")
    assert caught.value.auth


async def test_indexer_list_is_reused(setup):
    factory, wire, _ = setup
    _indexer_wire(wire)
    instance = factory()
    await instance.search_album("Artist", "Album")
    await instance.search_album("Artist", "Other")
    assert wire.indexer_list_calls == 1


async def test_search_results_serialize_for_the_host(setup):
    factory, _, _ = setup
    found = await factory().search_album("Artist", "Album")
    wire_form = sdk._search_results(found)
    assert json.loads(json.dumps(wire_form))[0]["title"] == "Artist - Album FLAC"


async def test_direct_torznab(setup):
    factory, wire, settings = setup
    settings.update(
        search_backend="torznab", torznab_url="http://torznab/feed/api", torznab_api_key="tor-key"
    )
    wire.xml = b"""<rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><item>
    <title>Artist - Album FLAC</title><enclosure url="/download/abc" length="1234"/>
    <torznab:attr name="seeders" value="5"/><torznab:attr name="category" value="3040"/>
    </item></channel></rss>"""
    results = await factory().search_album("Artist", "Album")
    assert len(results) == 1
    assert results[0].plugin.size_bytes == 1234
    assert json.loads(results[0].plugin.payload)["download_url"] == "http://torznab/download/abc"


@pytest.mark.parametrize(
    "xml", [b'<!DOCTYPE rss [<!ENTITY a "bad">]><rss/>', "<!DOCTYPE rss><rss/>".encode("utf-16")]
)
async def test_rejects_xml_entities(setup, xml):
    factory, wire, settings = setup
    settings.update(
        search_backend="torznab", torznab_url="http://torznab", torznab_api_key="tor-key"
    )
    wire.xml = xml
    with pytest.raises((ValueError, UnicodeError)):
        await factory().search_album("Artist", "Album")


async def test_live_settings_validation(setup):
    factory, _, settings = setup
    instance = factory()
    assert instance.is_configured()
    settings["downloads_dir"] = str(Path(settings["downloads_path"]) / "nested")
    assert not instance.is_configured()
    health = await instance.health_check()
    assert health.status == "error"
    assert "separate" in health.message


async def test_missing_downloads_dir_is_named_in_health(setup):
    factory, _, settings = setup
    del settings["downloads_dir"]
    settings["staging_path"] = "/plugin-staging"  # what a v2 install carried over
    health = await factory().health_check()
    assert health.status == "error"
    assert health.message == "Configure downloads_dir"


async def test_settings_problem_is_a_local_fault(setup):
    factory, _, settings = setup
    instance = factory()
    settings["qbittorrent_url"] = ""
    for call in (instance.enqueue(_magnet()), instance.get_status(_handle())):
        with pytest.raises(sdk.DownloadFailure) as failure:
            await call
        assert failure.value.fault == "local"


async def test_fork_ciphertext_secret_asks_to_retype(setup):
    factory, _, settings = setup
    settings["prowlarr_api_key"] = "gAAAAABfakeciphertext"
    health = await factory().health_check()
    assert health.status == "error"
    assert "type it again" in health.message


def _handle(job_name="droppedneedle-test"):
    return p.TaskHandle(source=p.SOURCE, job_name=job_name)


async def test_staging_rejects_symlink_escape(setup, tmp_path):
    factory, _, settings = setup
    instance = factory()
    outside = tmp_path / "outside.flac"
    outside.write_bytes(b"private")
    source = Path(settings["downloads_path"]) / "escape.flac"
    source.symlink_to(outside)
    with pytest.raises(ValueError):
        instance._stage_files(instance._job_dir(_handle()), [source])
    assert outside.read_bytes() == b"private"


async def test_staging_rejects_job_symlink(setup, tmp_path):
    factory, _, _ = setup
    instance = factory()
    handle = _handle()
    job = instance._job_dir(handle)
    job.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        await instance.discard_client_artifacts(handle)


async def test_enqueue_rejects_multiple_urls_in_one_value(setup):
    factory, wire, _ = setup
    with pytest.raises(sdk.DownloadFailure) as failure:
        await factory().enqueue(
            p.EnqueueRequest(
                task_id="test",
                source=p.SOURCE,
                payload=json.dumps({"download_url": "http://x/a\nhttp://x/b"}),
            )
        )
    assert failure.value.fault == "source"
    assert wire.adds == 0


async def test_health_rejects_old_qbittorrent(setup):
    factory, wire, _ = setup
    wire.version = "v5.1.4"
    assert (await factory().health_check()).status == "error"


@pytest.mark.parametrize("state", ["moving", "checkingUP", "checkingResumeData"])
async def test_completed_torrent_not_imported_during_move_or_check(setup, state):
    factory, wire, _settings = setup
    instance = factory()
    handle = await instance.enqueue(_magnet())
    wire.rows[0].update(progress=1.0, state=state)
    status = await instance.get_status(handle)
    assert status.status == "processing"
    assert not instance._staging  # no copy while qBittorrent is still moving/checking
    assert (await instance.inspect_materialization(handle)).file_paths == []
    assert await instance.abort(handle)
    assert wire.deletes == []


async def test_path_mapping_rejects_escape(setup):
    factory, _, _ = setup
    instance = factory()
    for path in ("/elsewhere/Album", "/remote/music/../Album", "/remote/music"):
        with pytest.raises(ValueError):
            instance._local_path(p.QbtTorrentInfo(save_path="/remote/music", content_path=path))


async def test_failed_copy_is_not_published_and_can_retry(setup, monkeypatch):
    factory, _, settings = setup
    instance = factory()
    source = Path(settings["downloads_path"]) / "track.flac"
    source.write_bytes(b"unchanged")
    job = instance._job_dir(_handle())
    original = p._copy_file

    def broken(*args):
        raise OSError("disk full")

    monkeypatch.setattr(p, "_copy_file", broken)
    with pytest.raises(OSError):
        instance._stage_files(job, [source])
    assert not (job / ".ready.json").exists()
    assert source.read_bytes() == b"unchanged"
    monkeypatch.setattr(p, "_copy_file", original)
    assert len(instance._stage_files(job, [source])) == 1


def test_quality_tiers_are_host_keys():
    # PLUGINS.md: lossless, mp3_320, mp3_256, mp3_192, low, or "".
    tiers = {"lossless", "mp3_320", "mp3_256", "mp3_192", "low", ""}
    assert p._quality("Artist Album MP3 320", []) in tiers
    assert p._quality("Artist Album", [3040]) == "lossless"


async def test_concurrent_enqueue_adds_once(setup):
    factory, wire, _ = setup
    instance = factory()
    request = _magnet()
    handles = await asyncio.gather(instance.enqueue(request), instance.enqueue(request))
    assert wire.adds == 1
    assert handles[0].job_name == handles[1].job_name


async def test_ambiguous_add_error_does_not_submit_fallback(setup, monkeypatch):
    factory, _wire, _ = setup
    calls = []

    async def failed_add(self, **kwargs):
        calls.append(kwargs)
        raise p.QbittorrentApiError("ambiguous timeout")

    monkeypatch.setattr(p.QbittorrentClient, "add_torrent", failed_add)
    with pytest.raises(sdk.DownloadFailure) as failure:
        await factory().enqueue(
            p.EnqueueRequest(
                task_id="test",
                source=p.SOURCE,
                payload=json.dumps(
                    {
                        "magnet_url": "magnet:?xt=urn:btih:abc",
                        "download_url": "http://prowlarr/grab",
                    }
                ),
            )
        )
    assert failure.value.fault == "local"
    assert len(calls) == 1


async def test_rejected_torrent_blames_the_release(setup, monkeypatch):
    factory, _, _ = setup

    async def rejected(self, **kwargs):
        raise p.QbittorrentApiError("qBittorrent rejected the torrent", fault="source")

    monkeypatch.setattr(p.QbittorrentClient, "add_torrent", rejected)
    with pytest.raises(sdk.DownloadFailure) as failure:
        await factory().enqueue(_magnet())
    assert failure.value.fault == "source"


async def test_add_timeout_recovers_tagged_torrent(setup, monkeypatch):
    factory, wire, _ = setup
    original = p.QbittorrentClient.add_torrent

    async def timed_out_after_accept(self, **kwargs):
        await original(self, **kwargs)
        raise p.QbittorrentApiError("ambiguous timeout")

    monkeypatch.setattr(p.QbittorrentClient, "add_torrent", timed_out_after_accept)
    instance = factory()
    handle = await instance.enqueue(_magnet())
    assert (await instance.get_status(handle)).status == "downloading"
    assert wire.adds == 1


async def test_qbittorrent_outage_does_not_fail_polling(setup, monkeypatch):
    factory, wire, _ = setup
    monkeypatch.setattr(p.asyncio, "sleep", _no_sleep)
    instance = factory()
    handle = await instance.enqueue(_magnet())
    before = await instance.get_status(handle)
    assert before.has_active_transfer
    wire.qbt_down = True
    during = await instance.get_status(handle)
    assert during.status == "downloading"
    assert during.bytes_downloaded == before.bytes_downloaded
    assert not during.has_active_transfer
    assert during.matched_transfers == 1
    wire.qbt_down = False
    assert (await instance.get_status(handle)).has_active_transfer


async def test_rejected_api_key_fails_polling_as_local(setup):
    factory, _, _ = setup
    instance = factory()
    instance._validate()
    instance._client._request = _auth_rejected
    with pytest.raises(sdk.DownloadFailure) as failure:
        await instance.get_status(_handle("droppedneedle-x"))
    assert failure.value.fault == "local"


async def _no_sleep(_):
    return None


async def _auth_rejected(*args, **kwargs):
    raise p.QbittorrentApiError("qBittorrent rejected the API key", auth=True)


async def test_prowlarr_proxied_magnet_becomes_download_url(setup):
    factory, wire, _ = setup
    proxied = "http://prowlarr/1/download?apikey=secret&link=abc&file=Album"
    wire.search_rows[0].update(downloadUrl="", magnetUrl=proxied)
    instance = factory()
    results = await instance.search_album("Artist", "Album")
    payload = json.loads(results[0].plugin.payload)
    assert payload["download_url"] == proxied
    assert payload["magnet_url"] == ""
    await instance.enqueue(
        p.EnqueueRequest(task_id="test", source=p.SOURCE, payload=results[0].plugin.payload)
    )
    assert wire.adds == 1


async def test_staged_files_survive_torrent_removal(setup):
    factory, wire, settings = setup
    instance = factory()
    handle = await instance.enqueue(_magnet())
    album = Path(settings["downloads_path"]) / "Album"
    album.mkdir()
    (album / "01.flac").write_bytes(b"bytes")
    wire.rows[0].update(progress=1.0, state="uploading")
    assert (await _wait_staged(instance, handle)).status == "completed"
    wire.rows.clear()  # e.g. a qBittorrent share-ratio limit removed it
    assert (await instance.get_status(handle)).status == "completed"
    evidence = await instance.inspect_materialization(handle)
    assert [Path(path).read_bytes() for path in evidence.file_paths] == [b"bytes"]


async def test_indexer_key_never_stored_in_payload(setup):
    factory, wire, _ = setup
    wire.search_rows[0].update(downloadUrl="/1/download?apikey=prowlarr-key&link=abc")
    instance = factory()
    results = await instance.search_album("Artist", "Album")
    assert "prowlarr-key" not in results[0].plugin.payload
    await instance.enqueue(
        p.EnqueueRequest(task_id="test", source=p.SOURCE, payload=results[0].plugin.payload)
    )
    assert wire.added_urls == ["http://prowlarr/1/download?apikey=prowlarr-key&link=abc"]


async def test_indexer_key_not_sent_to_foreign_host(setup):
    factory, wire, _ = setup
    payload = json.dumps({"download_url": f"http://evil/grab?apikey={p._KEY_PLACEHOLDER}"})
    with pytest.raises(sdk.DownloadFailure) as failure:
        await factory().enqueue(p.EnqueueRequest(task_id="test", source=p.SOURCE, payload=payload))
    assert failure.value.fault == "source"
    assert wire.adds == 0


def test_copy_file_preserves_bytes(tmp_path):
    source, target = tmp_path / "a.flac", tmp_path / "b.flac"
    source.write_bytes(b"x" * 300_000)
    with source.open("rb") as src, target.open("wb") as dst:
        p._copy_file(src, dst)
    assert target.read_bytes() == source.read_bytes()


class _Host:
    """Speaks the plugin protocol to a real plugin process, as the server does."""

    def __init__(self, cwd):
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": os.pathsep.join([str(SDK_DIR), str(PLUGIN_DIR)]),
        }
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "droppedneedle_plugin", "plugin:TorrentPlugin"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
        )
        self.next_id = 0

    def call(self, method, params=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}}
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        self.proc.stdin.flush()
        answer = json.loads(self.proc.stdout.readline())
        assert answer["id"] == self.next_id
        return answer

    def close(self):
        self.call("shutdown")
        self.proc.stdin.close()
        assert self.proc.wait(timeout=10) == 0


def test_runs_under_the_real_helper(tmp_path):
    manifest = tomllib.loads((PLUGIN_DIR / "plugin.toml").read_text())["plugin"]
    downloads, staging = tmp_path / "downloads", tmp_path / "staging"
    downloads.mkdir()
    staging.mkdir()
    host = _Host(tmp_path)
    try:
        init = host.call(
            "initialize",
            {
                "protocol_version": 1,
                "host": {"name": "droppedneedle", "version": "3.4.0"},
                "plugin": {
                    "name": manifest["name"],
                    "version": manifest["version"],
                    "api_version": manifest["api_version"],
                    "entrypoint": manifest["entrypoint"],
                    "capabilities": manifest["capabilities"],
                },
                "settings": {
                    # Port 9 (discard) on loopback: nothing answers.
                    "qbittorrent_url": "http://127.0.0.1:9",
                    "qbittorrent_api_key": "qbt-key",
                    "prowlarr_url": "http://127.0.0.1:9",
                    "prowlarr_api_key": "prowlarr-key",
                    "downloads_path": str(downloads),
                    "downloads_dir": str(staging),
                },
                "plugin_dir": str(PLUGIN_DIR),
                "data_dir": str(tmp_path),
            },
        )
        assert init["result"] == {
            "protocol_version": 1,
            "capabilities": ["download_client", "indexer"],
        }
        health = host.call("plugin.health")["result"]
        assert health["configured"] is True
        assert health["status"] == "error"  # qBittorrent is unreachable
        assert "qbt-key" not in json.dumps(health)
        bad = host.call(
            "download_client.enqueue",
            {"task_id": "t", "source": p.SOURCE, "files": [], "payload": "{}", "job_name": None},
        )
        assert bad["error"]["data"] == {"fault": "source"}
        polled = host.call(
            "download_client.status",
            {"handle": {"source": p.SOURCE, "job_name": "droppedneedle-t"}},
        )
        # qBittorrent down while polling: no failure, no active transfer.
        assert polled["result"]["status"] == "queued"
        assert polled["result"]["has_active_transfer"] is False
    finally:
        host.close()
    assert b"qbt-key" not in host.proc.stderr.read()
