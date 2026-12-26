"""French-audio auto selection + cloud watermark payload."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess

import pytest

from bot.services.audio_pick import keep_only_audio, pick_french_audio, should_filter
from bot.services.cloudconvert import build_watermark_payload
from bot.services.ffprobe import AudioStream
from bot.services.planner import plan_from_options
from tests.conftest import make_media


def aud(lang="und", title="", i=1):
    return AudioStream(index=i, codec="aac", channels=2, language=lang,
                       title=title, bitrate=128_000)


def test_pick_by_language_code():
    assert pick_french_audio([aud("jpn"), aud("fre"), aud("eng")]) == 1
    assert pick_french_audio([aud("eng"), aud("fra")]) == 1
    assert pick_french_audio([aud("fr-FR")]) == 0


def test_pick_by_title_when_language_missing():
    assert pick_french_audio([aud("und", "Japonais"), aud("und", "VFF 5.1")]) == 1
    assert pick_french_audio([aud("und", "Français")]) == 0
    assert pick_french_audio([aud("eng"), aud("und", "French AC3")]) == 1


def test_no_french_returns_none():
    assert pick_french_audio([aud("jpn"), aud("eng")]) is None
    assert pick_french_audio([]) is None
    # "vostfr" is a subtitle tag, not a French voice
    assert pick_french_audio([aud("und", "VOSTFR")]) is None


def test_prefers_real_track_over_commentary():
    tracks = [aud("fre", "Commentaire du réalisateur"), aud("fre", "VF")]
    assert pick_french_audio(tracks) == 1
    assert pick_french_audio([aud("fre", "Audio Description")]) == 0


def test_single_track_is_not_filtered():
    assert should_filter([aud("fre")]) is None
    assert should_filter([aud("jpn"), aud("fre")]) == 1


def _multi_media(*tracks):
    m = make_media()
    m.audio = list(tracks)
    return m


def test_planner_auto_selects_french():
    m = _multi_media(aud("jpn", i=1), aud("fre", i=2))
    r = plan_from_options({"codec": "x264"}, m)
    assert r.plan.audio_stream == 1
    assert any("française" in w for w in r.warnings)


def test_planner_explicit_choice_wins():
    m = _multi_media(aud("jpn", i=1), aud("fre", i=2))
    r = plan_from_options({"codec": "x264", "audio_stream": 0}, m)
    assert r.plan.audio_stream == 0
    assert not r.warnings


def test_planner_single_audio_unchanged(media_1080):
    r = plan_from_options({"codec": "x264"}, media_1080)
    assert r.plan.audio_stream is None


def test_planner_copy_uses_selected_track_bitrate():
    a, b = aud("jpn", i=1), aud("fre", i=2)
    b.bitrate = 256_000
    r = plan_from_options({"codec": "x264", "audio": "copy"},
                          _multi_media(a, b))
    assert r.plan.audio_bitrate_kbps == 256


def test_cloud_watermark_payload_text():
    p = build_watermark_payload(
        source_task={"operation": "import/url", "url": "https://x/v.mp4"},
        output_filename="v.mp4", text="@Chan", position="br",
        opacity=0.6, font_size=40)
    wm = p["tasks"]["watermark"]
    assert wm["operation"] == "watermark" and wm["text"] == "@Chan"
    assert (wm["position_vertical"], wm["position_horizontal"]) == ("bottom", "right")
    assert wm["opacity"] == 60 and wm["font_size"] == 40
    assert p["tasks"]["export"]["input"] == "watermark"
    assert "import-logo" not in p["tasks"]


def test_cloud_watermark_payload_logo_and_empty():
    p = build_watermark_payload(
        source_task={"operation": "import/upload"}, output_filename="v.mp4",
        image_b64="QUJD", image_name="logo.png")
    assert p["tasks"]["import-logo"]["operation"] == "import/base64"
    assert p["tasks"]["watermark"]["image"] == "import-logo"
    with pytest.raises(RuntimeError):
        build_watermark_payload(source_task={}, output_filename="v.mp4")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
def test_keep_only_audio_real_remux(tmp_path):
    src, dst = str(tmp_path / "in.mkv"), str(tmp_path / "out.mkv")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=d=1:s=64x64:r=10",
         "-f", "lavfi", "-i", "sine=d=1:f=440",
         "-f", "lavfi", "-i", "sine=d=1:f=880",
         "-map", "0:v", "-map", "1:a", "-map", "2:a",
         "-metadata:s:a:0", "language=jpn", "-metadata:s:a:1", "language=fre",
         "-c:v", "libx264", "-c:a", "aac", src], check=True)
    ok = asyncio.run(keep_only_audio(src, dst, 1))
    assert ok and os.path.getsize(dst) > 0
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream_tags=language", "-of", "csv=p=0", dst],
        capture_output=True, text=True, check=True).stdout.split()
    assert out == ["fre"]


# ── FreeConvert: French-only copy is imported by upload ─────────────────
def test_fc_hardsub_payloads_use_upload_when_local():
    from bot.services import freeconvert as fc
    single = fc._create_hardsub_payload(
        video_url="", input_format="mkv", output_format="mp4",
        output_filename="o.mp4", subtitle_b64="QQ==", crf=23, speed="fast")
    assert single["tasks"]["import-video"] == {"operation": "import/upload"}
    multi = fc._create_hardsub_multi_payload(
        video_url="", input_format="mkv", output_format="mp4",
        qualities={"720p": (1280, 720)}, output_filenames={"720p": "o.mp4"},
        subtitle_b64="QQ==", crf=23, speed="fast")
    assert multi["tasks"]["import-video"] == {"operation": "import/upload"}


def test_fc_hardsub_payload_keeps_url_import():
    from bot.services import freeconvert as fc
    p = fc._create_hardsub_payload(
        video_url="https://x/v.mkv", input_format="mkv", output_format="mp4",
        output_filename="o.mp4", subtitle_b64="QQ==", crf=23, speed="fast")
    assert p["tasks"]["import-video"] == {
        "operation": "import/url", "url": "https://x/v.mkv"}


def test_post_job_with_source_uploads_file(monkeypatch, tmp_path):
    from bot.services import freeconvert as fc
    sent = {}

    async def fake_post(key, payload):
        return {"id": "J1", "tasks": []}

    async def fake_status(key, job_id):
        return {"id": job_id, "tasks": [{"name": "import-video", "result": {
            "form": {"url": "https://up", "parameters": {"a": "b"}}}}]}

    async def fake_upload(url, params, path):
        sent.update(url=url, params=params, path=path)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(fc, "_post_job", fake_post)
    monkeypatch.setattr(fc, "_job_status", fake_status)
    monkeypatch.setattr(fc, "_upload_file", fake_upload)
    monkeypatch.setattr(fc.asyncio, "sleep", no_sleep)
    f = tmp_path / "fr.mkv"
    f.write_bytes(b"x")
    asyncio.run(fc._post_job_with_source("k", {}, str(f)))
    assert sent == {"url": "https://up", "params": {"a": "b"}, "path": str(f)}
    # no local file → plain job creation, nothing uploaded
    sent.clear()
    asyncio.run(fc._post_job_with_source("k", {}, ""))
    assert sent == {}


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
def test_fc_pipeline_isolates_french_audio(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from bot.jobs import fc_pipeline

    src_mkv = str(tmp_path / "remote.mkv")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=d=1:s=64x64:r=10",
         "-f", "lavfi", "-i", "sine=d=1:f=440",
         "-f", "lavfi", "-i", "sine=d=1:f=880",
         "-map", "0:v", "-map", "1:a", "-map", "2:a",
         "-metadata:s:a:0", "language=jpn", "-metadata:s:a:1", "language=fre",
         "-c:v", "libx264", "-c:a", "aac", src_mkv], check=True)

    async def fake_download(url, dest, **kw):
        shutil.copy(src_mkv, dest)

    class Reporter:
        async def update(self, *a, **k):
            pass

    class Tok:
        cancelled = False

        def raise_if_cancelled(self):
            pass

    import bot.services.download as dl
    monkeypatch.setattr(dl, "download_url", fake_download)
    media = _multi_media(aud("jpn", i=1), aud("fre", i=2))
    media.size = 1000
    cfg = SimpleNamespace(work_dir=tmp_path, ffmpeg_path="ffmpeg",
                          ffprobe_path="ffprobe", max_input_size=10**9)
    rt = SimpleNamespace(config=cfg)
    job = SimpleNamespace(id="j1", input_name="Show.S01E01.mkv")
    work = tmp_path / "w"
    work.mkdir()
    monkeypatch.delenv("CLOUDCONVERT_API_KEYS", raising=False)   # local fallback
    path, remote, got = asyncio.run(fc_pipeline._french_audio_source(
        rt, job, "https://x/v.mkv", media, work, Tok(), Reporter(), "A"))
    assert remote == ""
    assert got is media and path.endswith("fr.mkv") and os.path.getsize(path) > 0
    langs = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
         "stream_tags=language", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True).stdout.split()
    assert langs == ["fre"]
    assert not (work / "input" / "src.mkv").exists()   # temp source removed

    # single voice → nothing to do, plain URL import
    single = make_media()
    path2, remote2, _ = asyncio.run(fc_pipeline._french_audio_source(
        rt, job, "https://x/v.mkv", single, work, Tok(), Reporter(), "A"))
    assert path2 == "" and remote2 == ""


# ── French audio kept ON CloudConvert ───────────────────────────────────
def test_keep_audio_payload_is_an_ffmpeg_stream_copy():
    from bot.services.cloudconvert import build_keep_audio_payload
    p = build_keep_audio_payload(video_url="https://x/a b.mkv",
                                 source_name="Épisode (1).MKV", audio_index=2)
    t = p["tasks"]
    assert t["import-video"] == {"operation": "import/url",
                                 "url": "https://x/a b.mkv", "filename": "in.mkv"}
    cmd = t["keep-audio"]
    assert cmd["operation"] == "command" and cmd["engine"] == "ffmpeg"
    assert "-map 0:a:2" in cmd["arguments"] and "-c copy" in cmd["arguments"]
    assert "/input/import-video/in.mkv" in cmd["arguments"]
    assert "/output/out.mkv" in cmd["arguments"]
    assert t["export"] == {"operation": "export/url", "input": "keep-audio"}
    # odd or missing extension never reaches the command line
    weird = build_keep_audio_payload(video_url="u", source_name="x.m p4;rm",
                                     audio_index=0)
    assert "in.mkv" in weird["tasks"]["keep-audio"]["arguments"]


def _fc_env(tmp_path):
    from types import SimpleNamespace

    class Reporter:
        async def update(self, *a, **k):
            pass

    class Tok:
        cancelled = False

        def raise_if_cancelled(self):
            pass

    cfg = SimpleNamespace(work_dir=tmp_path, ffmpeg_path="ffmpeg",
                          ffprobe_path="ffprobe", max_input_size=10**9)
    return (SimpleNamespace(config=cfg),
            SimpleNamespace(id="j1", input_name="Show.S01E01.mkv"),
            Tok(), Reporter())


def test_fc_pipeline_uses_cloudconvert_for_french_audio(monkeypatch, tmp_path):
    from bot.jobs import fc_pipeline
    from bot.services import cloudconvert as cc

    deleted = []

    class Copy:
        url = "https://cc.example/out.mkv"

        async def delete(self):
            deleted.append(True)

    seen = {}

    async def fake_keep(keys, **kw):
        seen.update(keys=keys, **{k: v for k, v in kw.items() if k != "process_cb"})
        return Copy()

    async def no_local(*a, **k):                     # must not be reached
        raise AssertionError("local download must not run")

    import bot.services.download as dl
    monkeypatch.setattr(cc, "keep_audio_cloud", fake_keep)
    monkeypatch.setattr(dl, "download_url", no_local)
    monkeypatch.setenv("CLOUDCONVERT_API_KEYS", "k1,k2")
    rt, job, tok, rep = _fc_env(tmp_path)
    media = _multi_media(aud("jpn", i=1), aud("fre", i=2))
    cleanups: list = []
    local, remote, got = asyncio.run(fc_pipeline._french_audio_source(
        rt, job, "https://seedr/v.mkv", media, tmp_path, tok, rep, "A", cleanups))
    assert (local, remote) == ("", "https://cc.example/out.mkv")
    assert got is media
    assert seen["audio_index"] == 1 and seen["video_url"] == "https://seedr/v.mkv"
    assert seen["keys"] == "k1,k2"
    assert len(cleanups) == 1
    asyncio.run(cleanups[0]())
    assert deleted == [True]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
def test_fc_pipeline_falls_back_to_local_when_cloudconvert_fails(monkeypatch, tmp_path):
    from bot.jobs import fc_pipeline
    from bot.services import cloudconvert as cc
    import bot.services.download as dl

    src_mkv = str(tmp_path / "remote.mkv")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=d=1:s=64x64:r=10",
         "-f", "lavfi", "-i", "sine=d=1:f=440",
         "-f", "lavfi", "-i", "sine=d=1:f=880",
         "-map", "0:v", "-map", "1:a", "-map", "2:a",
         "-c:v", "libx264", "-c:a", "aac", src_mkv], check=True)

    async def broken(*a, **k):
        raise RuntimeError("credits exhausted")

    async def fake_download(url, dest, **kw):
        shutil.copy(src_mkv, dest)

    monkeypatch.setattr(cc, "keep_audio_cloud", broken)
    monkeypatch.setattr(dl, "download_url", fake_download)
    monkeypatch.setenv("CLOUDCONVERT_API_KEYS", "k1")
    rt, job, tok, rep = _fc_env(tmp_path)
    media = _multi_media(aud("jpn", i=1), aud("fre", i=2))
    media.size = 1000
    work = tmp_path / "w"
    work.mkdir()
    local, remote, _ = asyncio.run(fc_pipeline._french_audio_source(
        rt, job, "https://seedr/v.mkv", media, work, tok, rep, "A", []))
    assert remote == "" and local.endswith("fr.mkv") and os.path.getsize(local) > 0


# ── No subtitles: French audio kept on CloudConvert, then downloaded ────
def _worker_env(tmp_path):
    from types import SimpleNamespace

    class Reporter:
        async def update(self, *a, **k):
            pass

    class Tok:
        cancelled = False

        def raise_if_cancelled(self):
            pass

    cfg = SimpleNamespace(ffprobe_path="ffprobe", max_input_size=10**9)
    rt = SimpleNamespace(config=cfg)
    job = SimpleNamespace(id="j1", input_name="Show.S01E01.mkv")
    return rt, job, Tok(), Reporter()


def test_cloud_french_copy_used_when_no_subtitles(monkeypatch, tmp_path):
    from bot.jobs import worker
    from bot.services import cloudconvert as cc

    class Copy:
        url = "https://cc/out.mkv"

    async def fake_probe(url, **kw):
        return _multi_media(aud("jpn", i=1), aud("fre", i=2))

    async def fake_keep(keys, **kw):
        assert kw["audio_index"] == 1 and kw["video_url"] == "https://seedr/v.mkv"
        return Copy()

    monkeypatch.setattr(worker, "probe_media", fake_probe)
    monkeypatch.setattr(cc, "keep_audio_cloud", fake_keep)
    monkeypatch.setenv("CLOUDCONVERT_API_KEYS", "k1")
    rt, job, tok, rep = _worker_env(tmp_path)
    got = asyncio.run(worker._cloud_french_copy(
        rt, job, "https://seedr/v.mkv", tok, rep, "A", False))
    assert isinstance(got, Copy)
    # subtitles wanted → original streams needed → untouched
    assert asyncio.run(worker._cloud_french_copy(
        rt, job, "https://seedr/v.mkv", tok, rep, "A", True)) is None
    # no key → untouched
    monkeypatch.delenv("CLOUDCONVERT_API_KEYS")
    assert asyncio.run(worker._cloud_french_copy(
        rt, job, "https://seedr/v.mkv", tok, rep, "A", False)) is None


def test_cloud_french_copy_skips_single_voice_and_failures(monkeypatch, tmp_path):
    from bot.jobs import worker
    from bot.services import cloudconvert as cc

    async def single(url, **kw):
        return make_media()

    async def multi(url, **kw):
        return _multi_media(aud("jpn", i=1), aud("fre", i=2))

    async def boom(*a, **k):
        raise RuntimeError("no credits")

    monkeypatch.setenv("CLOUDCONVERT_API_KEYS", "k1")
    rt, job, tok, rep = _worker_env(tmp_path)
    monkeypatch.setattr(worker, "probe_media", single)
    assert asyncio.run(worker._cloud_french_copy(
        rt, job, "https://x/v.mkv", tok, rep, "A", False)) is None
    monkeypatch.setattr(worker, "probe_media", multi)
    monkeypatch.setattr(cc, "keep_audio_cloud", boom)
    assert asyncio.run(worker._cloud_french_copy(
        rt, job, "https://x/v.mkv", tok, rep, "A", False)) is None


def test_download_uses_copy_url_then_deletes_job(monkeypatch, tmp_path):
    from bot.jobs import worker

    calls = {}

    class Copy:
        url = "https://cc/out.mkv"

        async def delete(self):
            calls["deleted"] = True

    async def fake_copy(*a, **k):
        return Copy()

    async def fake_dl(url, dest, **kw):
        calls["url"] = url
        return dest

    monkeypatch.setattr(worker, "_cloud_french_copy", fake_copy)
    monkeypatch.setattr(worker, "download_url", fake_dl)
    rt, job, tok, rep = _worker_env(tmp_path)
    dest = tmp_path / "input.mkv"
    got = asyncio.run(worker._download_maybe_french(
        rt, job, "https://seedr/v.mkv", dest, tok, rep, "A", False, None))
    assert got == dest
    assert calls == {"url": "https://cc/out.mkv", "deleted": True}

    # no copy possible → the original URL is downloaded
    async def none(*a, **k):
        return None
    monkeypatch.setattr(worker, "_cloud_french_copy", none)
    calls.clear()
    asyncio.run(worker._download_maybe_french(
        rt, job, "https://seedr/v.mkv", dest, tok, rep, "A", False, None))
    assert calls == {"url": "https://seedr/v.mkv"}


# ── Seedr: look a few times before declaring a file evicted ─────────────
def _seedr_fake(listing_sequence, fetch_ok_ids):
    from types import SimpleNamespace
    from bot.services.seedr import SeedrError
    calls = {"walk": 0}

    class SC:
        async def fetch_file_url(self, file_id):
            if file_id in fetch_ok_ids:
                return f"https://seedr/{file_id}"
            raise SeedrError("404")

        async def walk_folder(self, folder_id):
            i = min(calls["walk"], len(listing_sequence) - 1)
            calls["walk"] += 1
            return listing_sequence[i]

    return SC(), calls, SimpleNamespace


def test_seedr_file_found_on_a_later_try(monkeypatch):
    from types import SimpleNamespace
    from bot.jobs import worker
    f = SimpleNamespace(id=99, name="Show.S01E01.mkv", size=10)
    sc, calls, _ = _seedr_fake([[], [], [f]], fetch_ok_ids={99})

    async def no_sleep(_):
        return None
    monkeypatch.setattr(worker.asyncio, "sleep", no_sleep)
    url = asyncio.run(worker._seedr_file_url(
        sc, 1, 7, "Show.S01E01.mkv", prefer_video=True))
    assert url == "https://seedr/99" and calls["walk"] == 3


def test_seedr_really_gone_still_fails_with_clear_message(monkeypatch):
    from bot.jobs import worker
    from bot.services.seedr import SeedrError
    sc, calls, _ = _seedr_fake([[]], fetch_ok_ids=set())
    waits = []

    async def fake_sleep(t):
        waits.append(t)
    monkeypatch.setattr(worker.asyncio, "sleep", fake_sleep)
    with pytest.raises(SeedrError, match="no longer available"):
        asyncio.run(worker._seedr_file_url(
            sc, 1, 7, "Show.S01E01.mkv", prefer_video=True))
    assert calls["walk"] == worker._SEEDR_RERESOLVE_TRIES
    assert len(waits) == worker._SEEDR_RERESOLVE_TRIES - 1
