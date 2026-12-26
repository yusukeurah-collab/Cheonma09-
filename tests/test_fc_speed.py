"""FreeConvert speed: turbo profile (fastest *accepted* setting) and
qualities downloading side by side."""
from __future__ import annotations

import asyncio
import tempfile

import pytest

from bot.services import codec_profiles, freeconvert as fc


def _enum(*values):
    return {"video_encoding_speed_h264_265":
            {"enum_values": [{"value": v} for v in values]}}


def _patch_options(monkeypatch, known):
    async def fake(input_format, output_format="mp4", api_key=None):
        return known
    monkeypatch.setattr(codec_profiles, "fetch_fc_video_options", fake)


async def test_fastest_speed_is_read_from_the_api(monkeypatch):
    _patch_options(monkeypatch, _enum("medium", "veryfast", "superfast", "ultrafast"))
    assert await codec_profiles.fastest_fc_speed("mkv") == "ultrafast"
    _patch_options(monkeypatch, _enum("medium", "fast", "veryfast"))
    assert await codec_profiles.fastest_fc_speed("mkv") == "veryfast"


async def test_fastest_speed_falls_back_when_api_unreachable(monkeypatch):
    _patch_options(monkeypatch, None)
    assert await codec_profiles.fastest_fc_speed("mkv") == "veryfast"


async def test_turbo_profile_uses_fastest_accepted_speed(monkeypatch):
    _patch_options(monkeypatch, _enum("medium", "superfast", "veryfast"))
    cfg = await fc._profile_for("k", "turbo", "mkv")
    assert cfg.key == "turbo" and cfg.speed == "superfast" and cfg.crf == 25
    other = await fc._profile_for("k", "balanced", "mkv")
    assert other.speed == "medium" and other.crf == 23     # untouched


async def test_pipeline_defaults_to_light():
    from bot.jobs import fc_pipeline
    assert fc_pipeline.FC_PROFILE == "light"


def _snapshot(names):
    tasks = []
    for n in names:
        tasks.append({"name": f"convert_{n}", "status": "finished",
                      "operation": "convert"})
        tasks.append({"name": f"export_{n}", "status": "finished",
                      "operation": "export/url",
                      "result": {"files": [{"url": f"https://x/{n}.mp4",
                                            "filename": f"{n}.mp4"}]}})
    return {"id": "J", "status": "finished", "tasks": tasks}


async def test_qualities_download_in_parallel_and_payload_is_turbo(monkeypatch):
    _patch_options(monkeypatch, _enum("medium", "ultrafast"))
    captured = {}
    started: list[str] = []
    gate = asyncio.Event()

    async def pick(keys): return "k"
    async def codec_setup(api_key, codec, cfg, input_format): return ("h264", {}, 128)

    async def post(key, payload):
        captured["payload"] = payload
        return {"id": "J", "tasks": []}

    async def wait(key, jid, cb=None, ready=None, on_poll=None):
        snap = _snapshot(["360p", "720p"])
        if on_poll:
            await on_poll(snap)
        return snap

    async def dl(url, dest, cb=None):
        started.append(url)
        if len(started) == 2:
            gate.set()
        await asyncio.wait_for(gate.wait(), timeout=3)   # sequential → timeout
        open(dest, "wb").write(b"0" * 10)
        return dest

    for name, fn in (("pick_working_key", pick), ("_codec_setup", codec_setup),
                     ("_post_job", post), ("_wait_for_job", wait),
                     ("_download_file", dl)):
        monkeypatch.setattr(fc, name, fn)

    delivered = []

    async def ready(q, path):
        delivered.append(q)

    out = await fc.hardsub_remote_url_multi(
        "k", "https://cc/out.mkv", "Show.S01E01.mkv", "", tempfile.mkdtemp(),
        qualities={"360p": (640, 360), "720p": (1280, 720)},
        quality_profile="turbo", on_ready=ready)
    assert set(out) == {"360p", "720p"} and delivered == ["360p", "720p"]
    for name, task in captured["payload"]["tasks"].items():
        if name.startswith("convert_"):
            assert task["options"]["video_encoding_speed_h264_265"] == "ultrafast"
            assert task["options"]["video_crf_h264"] == 25


async def test_download_failure_still_raises(monkeypatch):
    _patch_options(monkeypatch, None)

    async def pick(keys): return "k"
    async def codec_setup(api_key, codec, cfg, input_format): return ("h264", {}, 128)
    async def post(key, payload): return {"id": "J", "tasks": []}

    async def wait(key, jid, cb=None, ready=None, on_poll=None):
        snap = _snapshot(["720p"])
        if on_poll:
            await on_poll(snap)
        return snap

    async def dl(url, dest, cb=None):
        raise RuntimeError("download broke")

    async def nodel(*a, **k): return None

    for name, fn in (("pick_working_key", pick), ("_codec_setup", codec_setup),
                     ("_post_job", post), ("_wait_for_job", wait),
                     ("_download_file", dl), ("_delete_job", nodel)):
        monkeypatch.setattr(fc, name, fn)
    with pytest.raises(RuntimeError, match="download broke"):
        await fc.hardsub_remote_url_multi(
            "k", "https://x/v.mkv", "Show.S01E01.mkv", "", tempfile.mkdtemp(),
            qualities={"720p": (1280, 720)}, quality_profile="turbo")


def test_tune_options_light_profile_smaller_at_low_resolutions():
    cfg = fc.QUALITY_PROFILES["light"]

    def opts():
        return {"video_crf_h264": 27, "audio_codec": "aac",
                "audio_bitrate_aac": "128k"}
    o720, o480, o360, orig = opts(), opts(), opts(), opts()
    fc._tune_options(o720, cfg, 720)
    fc._tune_options(o480, cfg, 480)
    fc._tune_options(o360, cfg, 360)
    fc._tune_options(orig, cfg, 0)
    assert (o720["video_crf_h264"], o480["video_crf_h264"],
            o360["video_crf_h264"], orig["video_crf_h264"]) == (27, 28, 29, 27)
    assert o720["audio_bitrate_aac"] == "96k"
    low = {"video_crf_h264": 27, "audio_codec": "aac", "audio_bitrate_aac": "64k"}
    fc._tune_options(low, cfg, 720)
    assert low["audio_bitrate_aac"] == "64k"          # never raised


def test_other_profiles_are_not_tuned():
    cfg = fc.QUALITY_PROFILES["balanced"]
    o = {"video_crf_h264": 23, "audio_codec": "aac", "audio_bitrate_aac": "128k"}
    fc._tune_options(o, cfg, 360)
    assert o == {"video_crf_h264": 23, "audio_codec": "aac",
                 "audio_bitrate_aac": "128k"}


async def test_light_payload_per_quality(monkeypatch):
    _patch_options(monkeypatch, _enum("medium", "veryfast", "ultrafast"))
    captured = {}

    async def pick(keys): return "k"
    async def codec_setup(api_key, codec, cfg, input_format): return ("h264", {}, 128)

    async def post(key, payload):
        captured["payload"] = payload
        raise RuntimeError("stop here")                # the payload is all we need

    for name, fn in (("pick_working_key", pick), ("_codec_setup", codec_setup),
                     ("_post_job", post)):
        monkeypatch.setattr(fc, name, fn)
    with pytest.raises(RuntimeError):
        await fc.hardsub_remote_url_multi(
            "k", "https://x/v.mkv", "Show.S01E01.mkv", "", tempfile.mkdtemp(),
            qualities={"360p": (640, 360), "480p": (854, 480),
                       "720p": (1280, 720)}, quality_profile="light")
    tasks = {n: t["options"] for n, t in captured["payload"]["tasks"].items()
             if n.startswith("convert_")}
    assert {n: o["video_crf_h264"] for n, o in tasks.items()} == {
        "convert_360p": 29, "convert_480p": 28, "convert_720p": 27}
    assert {o["video_encoding_speed_h264_265"] for o in tasks.values()} == {"veryfast"}
    assert {o["audio_bitrate_aac"] for o in tasks.values()} == {"96k"}
