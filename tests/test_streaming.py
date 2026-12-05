"""低配真推流（P1-8 / V4.6）：命令构建/字幕/静音兜底/音频时间线/标识门禁。"""
import os
import shutil
import tempfile
import time

import pytest

import livebrain.streaming.lowfi as lowfi
from livebrain.streaming.lowfi import LowFiStreamer, SpeechClip


def test_command_build_and_subtitles_dry_run():
    streamer = LowFiStreamer("rtmp://example.com/live/key", dry_run=True)
    cmd = streamer.build_command()
    assert "flv" in cmd and "rtmp://example.com/live/key" in cmd
    assert "pipe:0" in cmd, "音频走 stdin 管道"
    assert streamer.font, "应找到可用字体（drawtext 字幕）"
    assert any("textfile" in part for part in cmd), "字幕用 textfile+reload"
    assert "-ar" in cmd and "44100" in cmd, "RTMP/FLV 走 44.1k 常规采样率"
    gop = cmd[cmd.index("-g") + 1]
    assert gop == "50", "直播要 2s 关键帧（x264 默认 10s 会让观众黑屏等画面）"

    streamer.say("第一句话", b"\xff\xfb00")
    streamer.say("第二句话")                       # 无音频 -> 静音兜底
    with open(streamer.subtitle_path, encoding="utf-8") as fh:
        assert fh.read() == "第二句话"
    assert streamer.sent_count == 2


def test_say_returns_clip_and_dry_run_done():
    """say() 返回句级 SpeechClip；dry_run 立即视为播完（演示节奏不等待）。"""
    streamer = LowFiStreamer("rtmp://example.com/live/key", dry_run=True)
    clip = streamer.say("第一句话", b"\xff\xfb\x90\x00")
    assert isinstance(clip, SpeechClip) and clip.done.is_set()
    assert streamer.sent_count == 1


def test_mp3_seconds_parses_layer3_frames():
    """音频时间线的计量基础：帧头逐帧累计（MPEG1/MPEG2/ID3 跳过/垃圾返 0）。"""
    # MPEG1 LayerIII 128kbps 44100Hz：帧长 417B，每帧 1152/44100s
    frame1 = b"\xff\xfb\x90\x00" + b"\x00" * 413
    assert lowfi._mp3_seconds(frame1 * 100) == pytest.approx(100 * 1152 / 44100)
    # MPEG2 LayerIII 48kbps 24000Hz（edge-tts 实际档位）：帧长 144B，每帧 576/24000s
    frame2 = b"\xff\xf3\x64\x00" + b"\x00" * 140
    assert lowfi._mp3_seconds(frame2 * 50) == pytest.approx(50 * 576 / 24000)
    # ID3v2 标签在前不影响
    tagged = b"ID3\x04\x00\x00\x00\x00\x00\x00" + frame1 * 3
    assert lowfi._mp3_seconds(tagged) == pytest.approx(3 * 1152 / 44100)
    assert lowfi._mp3_seconds(b"\x00" * 500) == 0.0


def test_is_public_rtmp():
    assert lowfi.is_public_rtmp("rtmp://a.com/live")
    assert lowfi.is_public_rtmp("RTMPS://a.com/live")
    assert not lowfi.is_public_rtmp("/tmp/x.flv")
    assert not lowfi.is_public_rtmp("http://a.com/live")


def test_probe_overlay_support_cached(monkeypatch):
    """公网开播门禁的探测：按 ffmpeg 路径缓存，只探测一次。"""
    font = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "helpers.py")          # 无空格路径即可，内容不校验
    monkeypatch.setattr(lowfi, "FONT_CANDIDATES", [font])
    monkeypatch.setattr(lowfi, "_overlay_probe_cache", {})
    calls = []

    def fake_probe(bin_):
        calls.append(bin_)
        return True

    monkeypatch.setattr(lowfi, "_probe_drawtext", fake_probe)
    assert lowfi.probe_overlay_support("ffX") == (font, True)
    assert lowfi.probe_overlay_support("ffX") == (font, True)
    assert calls == ["ffX"]


def test_missing_ffmpeg_clear_error():
    try:
        LowFiStreamer("rtmp://x/y", ffmpeg_bin="no-such-ffmpeg")
    except RuntimeError as exc:
        assert "ffmpeg" in str(exc)
    else:
        raise AssertionError("缺 ffmpeg 必须报清晰错误")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_local_flv_smoke():
    """限时 FLV 落盘冒烟：真实编码/字幕/音频管道端到端。

    复刻已验证的最小路径：-t 限时 + stdin 喂静音后立即 EOF，
    ffmpeg 自然收尾落盘。直播推流（duration_s=None）为无限流，
    RTMP 场景无收尾包问题。
    """
    out = os.path.join(tempfile.mkdtemp(), "lb-smoke.flv")
    streamer = LowFiStreamer(out, duration_s=3)
    try:
        # 直接管 stdin 前先停写入线程：本测试自己控制 EOF 时机
        streamer._stopping.set()
        if streamer._writer is not None:
            streamer._writer.join(timeout=2)
        streamer._audio.write(streamer._silence() * 4)   # 追加静音音轨
        streamer._audio.close()                          # EOF：自然收尾
        streamer.proc.wait(timeout=15)
        assert streamer.proc.returncode == 0
    finally:
        streamer.stop()
    assert os.path.exists(out) and os.path.getsize(out) > 3 * 1024, \
        "FLV 应有实质内容（视频帧+音频）"
