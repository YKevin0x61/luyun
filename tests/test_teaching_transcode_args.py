"""转码参数构造：输出是 video.mp4.part 时必须显式指定 mp4 容器。"""

from pathlib import Path

from services.teaching.transcode import build_video_args


def test_build_video_args_selects_mp4_muxer_for_partial_output():
    args = build_video_args(Path("original.bin"), Path("video.mp4.part"), 1920, 1080)

    assert args[-1] == "video.mp4.part"
    assert args[args.index("-f") + 1] == "mp4"
    assert "scale=min(1280\\,iw):-2,format=yuv420p" in args
    assert args[args.index("-c:v") + 1] == "libx264"
    assert args[args.index("-c:a") + 1] == "aac"


def test_build_video_args_keeps_small_video_dimensions_even():
    args = build_video_args(Path("original.bin"), Path("video.mp4.part"), 720, 480)

    assert "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p" in args

class _FakeReader:
    def __init__(self, lines):
        self._lines = list(lines)

    async def readline(self):
        return self._lines.pop(0) if self._lines else b""

    async def read(self, _size):
        return self._lines.pop(0) if self._lines else b""


class _FakeProcess:
    returncode = 0

    def __init__(self):
        self.stdout = _FakeReader([b"out_time_ms=5000000\n"])
        self.stderr = _FakeReader([b""])

    async def wait(self):
        return 0


def test_run_ffmpeg_awaits_async_progress_callback(monkeypatch):
    import asyncio

    from services.teaching import transcode

    seen = []

    async def on_progress(pct):
        await asyncio.sleep(0)
        seen.append(pct)

    async def fake_exec(*_args, **_kwargs):
        return _FakeProcess()

    monkeypatch.setattr(transcode, "FFMPEG", "ffmpeg")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    asyncio.run(
        transcode._run_ffmpeg(
            ["-f", "mp4", "video.mp4.part"],
            duration_ms=10000,
            on_progress=on_progress,
        )
    )

    assert seen == [50]
