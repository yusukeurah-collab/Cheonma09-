"""Pure-function tests for the direct torrent downloader."""
from bot.services import torrent_dl as td
from bot.utils.torrent import _encode


def _torrent(files=None):
    info = {b"name": b"Show", b"piece length": 16384, b"pieces": b"x" * 20}
    if files:
        info[b"files"] = files
    else:
        info[b"name"], info[b"length"] = b"Movie.mkv", 10
    return _encode({b"info": info})


def test_parse_aria2_progress_line():
    got = td.parse_aria2_progress(
        "[#1c0bc0 12MiB/100MiB(12%) CN:20 SD:4 DL:1.2MiB ETA:1m14s]")
    assert got["pct"] == 12 and got["conns"] == 20 and got["seeds"] == 4
    assert got["written"] == 12 * 1024 ** 2 and got["eta"] == 74


def test_progress_line_without_percent_is_ignored():
    assert td.parse_aria2_progress("[#1c0bc0 0B/0B CN:0 SD:0 DL:0B]") is None


def test_multi_file_torrent_indexes_and_paths():
    name, files = td.parse_torrent(_torrent([
        {b"length": 5, b"path": [b"cover.jpg"]},
        {b"length": 9, b"path": [b"Show - 01.mkv"]}]))
    assert [(f.index, f.is_video) for f in files] == [(1, False), (2, True)]
    assert td.local_path("/dl", name, files, files[1]) == "/dl/Show/Show - 01.mkv"


def test_single_file_torrent_path():
    name, files = td.parse_torrent(_torrent())
    assert td.local_path("/dl", name, files, files[0]) == "/dl/Movie.mkv"


def test_bad_torrent_raises_readable_error():
    try:
        td.parse_torrent(b"garbage")
    except td.TorrentError:
        return
    raise AssertionError("expected TorrentError")


def test_gpu_failure_explanations():
    from bot.services.gpu import explain_failure
    assert "libnvidia-encode" in explain_failure(
        "Cannot load libnvidia-encode.so.1", gpu_seen=True)
    assert "runtime GPU" in explain_failure("Cannot load libcuda.so.1", gpu_seen=False)
