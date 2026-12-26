"""CloudConvert key rotation: an out-of-credit key hands over to the next one."""
from __future__ import annotations

import pytest

from bot.services import cloudconvert as cc


@pytest.fixture(autouse=True)
def _clear():
    cc._CC_REFUSED_UNTIL.clear()
    yield
    cc._CC_REFUSED_UNTIL.clear()


def _env(monkeypatch, dead):
    used: list[str] = []

    async def post(key, payload):
        used.append(key)
        if key in dead:
            raise cc.CCHttpError("insufficient credits", 402)
        return {"id": "J", "tasks": []}

    async def wait(key, job_id, cb=None):
        return {}

    async def delete(key, job_id):
        return None

    async def dl(url, dest, cb=None):
        open(dest, "wb").write(b"0" * 10)
        return dest

    monkeypatch.setattr(cc, "_post_job", post)
    monkeypatch.setattr(cc, "_wait_for_job", wait)
    monkeypatch.setattr(cc, "_delete_job", delete)
    monkeypatch.setattr(cc, "_export_url", lambda job: "https://x/out.mp4")
    monkeypatch.setattr(cc, "_download_file", dl)
    return used


async def test_compress_rotates_on_402(monkeypatch, tmp_path):
    used = _env(monkeypatch, dead={"k1"})
    out = await cc.compress_remote_url("k1,k2", "https://x/v.mp4", "Show.S01E01.mp4",
                                       str(tmp_path))
    assert out.endswith(".mp4") and used == ["k1", "k2"]


async def test_keep_audio_rotates_on_402(monkeypatch):
    used = _env(monkeypatch, dead={"k1"})
    copy = await cc.keep_audio_cloud("k1,k2", video_url="https://x/v.mkv",
                                     source_name="a.mkv", audio_index=1)
    assert copy.url == "https://x/out.mp4" and used == ["k1", "k2"]


async def test_watermark_rotates_on_402(monkeypatch, tmp_path):
    used = _env(monkeypatch, dead={"k1"})

    async def run_wm(api_key, payload, out_path, **kw):
        used.append("wm:" + api_key)
        if api_key == "k1":                       # job creation refused, as in _post_job
            raise cc.CCHttpError("insufficient credits", 402)
        return out_path
    monkeypatch.setattr(cc, "_run_watermark_job", run_wm)
    await cc.watermark_cloud("k1,k2", dest_dir=str(tmp_path), source_name="a.mp4",
                             video_url="https://x/v.mp4", text="@Chan")
    assert used == ["wm:k1", "wm:k2"]


async def test_exhausted_keys_clear_message(monkeypatch, tmp_path):
    _env(monkeypatch, dead={"k1", "k2"})
    with pytest.raises(RuntimeError, match="Toutes les clés CloudConvert"):
        await cc.compress_remote_url("k1,k2", "https://x/v.mp4", "a.mp4", str(tmp_path))


async def test_exhausted_key_goes_last_next_time(monkeypatch):
    used = _env(monkeypatch, dead={"k1"})
    await cc.keep_audio_cloud("k1,k2", video_url="u", source_name="a.mkv", audio_index=0)
    used.clear()
    await cc.keep_audio_cloud("k1,k2", video_url="u", source_name="a.mkv", audio_index=0)
    assert used == ["k2"]


async def test_other_errors_not_rotated(monkeypatch):
    used = _env(monkeypatch, dead=set())

    async def post(key, payload):
        used.append(key)
        raise cc.CCHttpError("bad payload", 422)
    monkeypatch.setattr(cc, "_post_job", post)
    with pytest.raises(cc.CCHttpError):
        await cc.keep_audio_cloud("k1,k2", video_url="u", source_name="a.mkv", audio_index=0)
    assert used == ["k1"]
