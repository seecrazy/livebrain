"""低配真推流（P1-8 / V4.6）：ffmpeg 合成画面+字幕+TTS 音频 → RTMP / 本地 FLV。

目的：在接 GPU 渲染之前，用最低成本把真实直播链路跑通（编码、推流、字幕、
音频、断流）。B 站普通开播只需 RTMP 推流，无需平台开放者资质。

画面：lavfi 纯色底 + drawtext 字幕（textfile+reload=1，每句实时换字幕）。
合规：AI 标识常驻画面顶部（drawtext 固定层）；公网推流前门禁要求
``label_ready``（缺中文字体或 ffmpeg 无 drawtext 时拒绝推流，见 ConsoleRuntime）。

音频时间线（真实长推流的关键）：视频源带 -re 按墙钟出帧，音频必须同样按
墙钟供给，否则直播越久音画偏差越大（本地几秒冒烟测不出来）。做法：
- 独立写入线程**独占** ffmpeg 的 stdin：话术入队后立即写出，不说话时按墙钟
  实时补静音，使「已写音频时长 ≈ 开播以来的墙钟时长」；
- 写管道可能被 ffmpeg 的 -re 节流阻塞，所以绝不在编排器事件循环里写；
- 每句在直播里**播完**时置位 ``SpeechClip.done``，编排器据此按真实语速
  逐句推进（pipeline.playback_wait），不再以演示速度把话术灌进直播。
"""
import collections
import os
import queue
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional, Tuple

_WINDIR = os.environ.get("WINDIR", "C:/Windows").replace("\\", "/")
FONT_CANDIDATES = [
    "/System/Library/Fonts/PingFang.ttc",            # macOS（旧版）
    "/System/Library/Fonts/Supplemental/Songti.ttc", # macOS（无空格中文字体）
    "/System/Library/Fonts/Supplemental/Kailasa.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",  # Linux CI
    _WINDIR + "/Fonts/msyh.ttc",                     # Windows 微软雅黑（中文）
    _WINDIR + "/Fonts/simhei.ttf",                   # Windows 黑体（中文）
    _WINDIR + "/Fonts/simfang.ttf",                  # Windows 仿宋（兜底）
]
AI_LABEL = "AI虚拟主播"

# MPEG audio Layer III 码率表（kbps），下标为帧头 4 bit 码率序号
_BITRATES_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_BITRATES_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
_SAMPLE_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000),
                 0: (11025, 12000, 8000)}


def _mp3_seconds(data: bytes) -> float:
    """逐帧累计 MP3（Layer III）时长（秒）；解析不出有效帧返回 0。

    音频时间线靠它推进：每块写进 ffmpeg 的音频都要知道自己是多少秒。
    """
    total, frames, off, size = 0.0, 0, 0, len(data)
    if data[:3] == b"ID3" and size >= 10:            # 跳过 ID3v2 标签
        off = 10 + ((data[6] & 0x7F) << 21 | (data[7] & 0x7F) << 14
                    | (data[8] & 0x7F) << 7 | (data[9] & 0x7F))
    while off + 4 <= size:
        if data[off] != 0xFF or data[off + 1] & 0xE0 != 0xE0:
            off += 1                                 # 重同步（跳过垃圾/标签）
            continue
        version = data[off + 1] >> 3 & 0x03          # 3=MPEG1 2=MPEG2 0=MPEG2.5
        layer = data[off + 1] >> 1 & 0x03            # 1=Layer III
        bitrate_idx = data[off + 2] >> 4 & 0x0F
        rate_idx = data[off + 2] >> 2 & 0x03
        padding = data[off + 2] >> 1 & 0x01
        if version == 1 or layer != 1 or bitrate_idx in (0, 15) or rate_idx == 3:
            off += 1
            continue
        bitrate = (_BITRATES_V1_L3 if version == 3 else _BITRATES_V2_L3)[bitrate_idx]
        rate = _SAMPLE_RATES[version][rate_idx]
        if version == 3:
            samples, length = 1152, 144 * bitrate * 1000 // rate + padding
        else:
            samples, length = 576, 72 * bitrate * 1000 // rate + padding
        if off + length > size:
            break                                    # 末尾残帧
        total += samples / rate
        frames += 1
        off += length
    return total if frames else 0.0


def _filter_safe(path: str) -> bool:
    """路径能否安全裸拼进 ffmpeg filter 串。

    排除空格/引号/撇号；冒号只允许出现在盘符位置（``C:/``）——
    中段冒号会截断 filter 选项且无法转义。
    """
    if not path or any(c in path for c in " '\""):
        return False
    return path.count(":") == 0 or (len(path) > 1 and path[1] == ":"
                                    and path.count(":") == 1)


def _fontfile_arg(path: str) -> str:
    """路径转成 filtergraph 选项值：单引号包裹 + 盘符冒号转义。

    实测（ffmpeg 9.1 / Windows，2026-12-05）：``C\\:/x`` 裸拼在冒号处
    截断（No option name near '/x'）；只加引号 ``'C:/x'`` 同样截断；
    **引号 + ``\\:`` 转义**才有效。POSIX 路径无冒号，引号无害，统一走
    这一种写法。调用方仍需保证路径不含空格/引号（_filter_safe）。
    """
    p = path.replace("\\", "/")
    if len(p) > 1 and p[1] == ":":
        p = p[0] + "\\:" + p[2:]
    return "'%s'" % p


def _safe_subtitle_dir() -> str:
    """找一个路径无空格/引号的字幕工作目录。

    首选系统临时目录（Windows 用户名含空格时 %TEMP% 命中），依次
    回落 Windows Temp、当前目录——drawtext 的 textfile 无法安全转义
    空格路径。
    """
    candidates = [None, os.path.join(_WINDIR, "Temp"), os.path.abspath(".")]
    for base in candidates:
        try:
            d = tempfile.mkdtemp(prefix="livebrain-stream-", dir=base)
            if _filter_safe(d.replace("\\", "/")):
                return d
            shutil.rmtree(d, ignore_errors=True)
        except OSError:
            continue
    return tempfile.mkdtemp(prefix="livebrain-stream-")   # 尽力而为


def is_public_rtmp(target: str) -> bool:
    """目标是否为公网推流地址（相对本地 .flv 落盘联调）。

    公网推流受合规门禁约束：画面必须能叠加 AI 标识。
    """
    return str(target).lower().startswith(("rtmp://", "rtmps://"))


_overlay_probe_cache: Dict = {}


def probe_overlay_support(ffmpeg_bin: str = "ffmpeg") -> Tuple[Optional[str], bool]:
    """探测本机 ffmpeg 能否叠加「AI 标识 + 字幕」：(可用字体, 是否有 drawtext)。

    开播前门禁用：公网推流缺任一条件都拒绝。不启动推流进程；按 ffmpeg 路径缓存。
    """
    if ffmpeg_bin not in _overlay_probe_cache:
        font = next((f for f in FONT_CANDIDATES
                     if os.path.exists(f) and _filter_safe(f)), None)
        _overlay_probe_cache[ffmpeg_bin] = (font, _probe_drawtext(ffmpeg_bin))
    return _overlay_probe_cache[ffmpeg_bin]


def _probe_drawtext(ffmpeg_bin: str) -> bool:
    try:
        out = subprocess.run([ffmpeg_bin, "-hide_banner", "-filters"],
                             stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL,
                             timeout=5).stdout
        return b"drawtext" in out
    except Exception:
        return False


def ffmpeg_missing_hint() -> str:
    if sys.platform == "darwin":
        return "brew install ffmpeg"
    if sys.platform == "win32":
        return "winget install ffmpeg（需完整版，含 drawtext 滤镜）"
    return "apt install ffmpeg"


@dataclass
class SpeechClip:
    """一句待播话术：字幕文本 + 可选 TTS 音频；播完时 ``done`` 置位。"""
    text: str
    mp3: bytes = b""
    done: threading.Event = field(default_factory=threading.Event)


class LowFiStreamer:
    def __init__(self, target: str, ffmpeg_bin: str = "ffmpeg",
                 size: str = "1280x720", fps: int = 25,
                 font_path: Optional[str] = None,
                 subtitle_path: Optional[str] = None,
                 duration_s: Optional[float] = None,
                 dry_run: bool = False,
                 speech_cps: float = 4.5) -> None:
        if shutil.which(ffmpeg_bin) is None and not dry_run:
            raise RuntimeError("未找到 ffmpeg（%s）" % ffmpeg_missing_hint())
        self.target = target
        self.size = size
        self.fps = fps
        self.duration_s = duration_s          # 限时输出（测试/预录用；直播为 None）
        self.speech_cps = speech_cps          # 无 TTS 时按字数估算语速（字/秒）
        # drawtext 的 fontfile 裸拼进 filter 串：跳过无法安全转义的路径
        # （空格/引号/中段冒号，见 _filter_safe；盘符冒号可转义）
        probed_font, self.text_overlay = probe_overlay_support(ffmpeg_bin)
        self.font = probed_font
        if font_path and os.path.exists(font_path) and _filter_safe(font_path):
            self.font = font_path
        if subtitle_path and not _filter_safe(subtitle_path):
            print("警告：subtitle_path 含空格/引号/中段冒号，drawtext 无法"
                  "安全使用，已回落安全目录：%s" % subtitle_path)
            subtitle_path = None
        self.subtitle_path = subtitle_path or os.path.join(
            _safe_subtitle_dir(), "subtitle.txt")
        os.makedirs(os.path.dirname(self.subtitle_path), exist_ok=True)
        with open(self.subtitle_path, "w", encoding="utf-8") as fh:
            fh.write("直播马上开始…")
        self.proc: Optional[subprocess.Popen] = None
        self._audio = None
        self.sent_count = 0
        self.dry_run = dry_run
        self.buffered_mp3 = 0
        self.last_error = ""                  # ffmpeg stderr 末尾（崩溃原因上屏）
        self.text_overlay = dry_run or self.text_overlay
        # AI 标识门禁：公网推流必须能在画面上常驻标识（dry_run 按假定可用计）
        self.label_ready = bool(self.font and self.text_overlay)
        # 字幕/AI 标识依赖 drawtext 滤镜；缺失则降级为纯画面+音频
        # （合规注意：无 AI 标识的画面仅可用于链路验证测试间，不可公网开播）
        if not self.text_overlay:
            print("警告：ffmpeg 缺 drawtext 滤镜，字幕与 AI 标识不可用"
                  "（仅限链路验证，不可公网开播）")
        self._t0 = time.monotonic()           # 开播墙钟起点
        self._timeline = 0.0                  # 已写给 ffmpeg 的音频时长
        self._clips: "queue.Queue[Optional[SpeechClip]]" = queue.Queue()
        self._playing: List = []              # [播完时刻(单调钟), SpeechClip]
        self._stopping = threading.Event()
        self._writer: Optional[threading.Thread] = None
        if not dry_run:
            self._start()

    # ------------------------------------------------------------------
    def _drawtext_filters(self) -> List[str]:
        filters = []
        if self.font and self.text_overlay:
            font_arg = _fontfile_arg(self.font)      # 已含引号与盘符转义
            filters.append(
                "drawtext=fontfile=%s:text='%s':fontcolor=white@0.9:"
                "fontsize=22:x=(w-text_w)/2:y=28"
                % (font_arg, AI_LABEL))
            filters.append(
                "drawtext=fontfile=%s:textfile=%s:reload=1:fontcolor=white:"
                "fontsize=34:x=(w-text_w)/2:y=h-140:box=1:boxcolor=black@0.55:"
                "boxborderw=14" % (font_arg, _fontfile_arg(self.subtitle_path)))
        return filters

    def build_command(self) -> List[str]:
        vf = ",".join(self._drawtext_filters())
        return [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-re",
            "-f", "lavfi", "-i",
            "color=c=0x141B2B:s=%s:r=%d" % (self.size, self.fps),
            "-f", "mp3", "-i", "pipe:0",
            *(["-vf", vf] if vf else []),
            "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
            "-pix_fmt", "yuv420p", "-b:v", "1200k",
            # 直播标配：2 秒一个关键帧——播放器起播必须等 IDR，x264 默认
            # 250 帧(10s) 会让观众黑屏等画面（音频不用等，先出声后出画）
            "-g", str(self.fps * 2),
            # 44.1k：RTMP/FLV 的 AAC 常规采样率（直播平台转码链最稳）
            "-c:a", "aac", "-ar", "44100", "-b:a", "128k",
            *(["-t", str(self.duration_s)] if self.duration_s else []),
            "-f", "flv", self.target,
        ]

    def _start(self) -> None:
        self.proc = subprocess.Popen(
            self.build_command(), stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self._audio = self.proc.stdin                     # mp3 流走 stdin
        threading.Thread(target=self._drain_stderr, daemon=True,
                         name="livebrain-ffmpeg-stderr").start()
        # 预热：先喂一段静音，让 mp3 探测立即拿到连续帧
        silence = self._silence()
        pre_roll = _mp3_seconds(silence) * 3 if silence else 0.0
        if silence:
            try:
                self._audio.write(silence * 3)
            except (BrokenPipeError, OSError):
                pass
        self._timeline = pre_roll
        self._t0 = time.monotonic()
        self._writer = threading.Thread(target=self._audio_loop, daemon=True,
                                        name="livebrain-stream-audio")
        self._writer.start()

    def _drain_stderr(self) -> None:
        """留 ffmpeg 报错的末尾几行：串流密钥错误/连接被拒时能直接看到原因。"""
        tail: Deque[str] = collections.deque(maxlen=6)
        stream = self.proc.stderr if self.proc is not None else None
        try:
            for raw in stream or []:
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    tail.append(line)
        except (ValueError, OSError):
            pass
        finally:
            if tail:
                self.last_error = " | ".join(tail)[-400:]

    # ------------------------------------------------------------------
    def _wall(self) -> float:
        return time.monotonic() - self._t0

    def _write(self, payload: bytes) -> None:
        """写一块音频并推进时间线。只在写入线程调用（可能被 -re 节流阻塞）。"""
        if self._audio is None or not payload:
            return
        self._audio.write(payload)
        seconds = _mp3_seconds(payload)
        self._timeline += seconds if seconds > 0 else len(payload) * 8 / 48000.0
        self.buffered_mp3 += len(payload)

    def _write_subtitle(self, sentence: str) -> None:
        with open(self.subtitle_path, "w", encoding="utf-8") as fh:
            fh.write(sentence[:60])

    def _audio_loop(self) -> None:
        """独占 ffmpeg stdin：话术按序播出，空档按墙钟补静音。"""
        chunk = self._silence()
        chunk_s = _mp3_seconds(chunk)
        while not self._stopping.is_set():
            self._fire_played()
            try:
                clip = self._clips.get(timeout=0.05 if self._playing else 0.1)
            except queue.Empty:
                clip = None
            try:
                if clip is not None:
                    self._play(clip, chunk, chunk_s)
                elif chunk_s and self._timeline <= self._wall():
                    if self._wall() - self._timeline > 5:
                        # 落后太多（进程被挂起等）追不上：重新对齐墙钟，不突发补写
                        self._t0 = time.monotonic() - self._timeline
                    else:
                        self._write(chunk)             # 不说话：补一块静音
            except (BrokenPipeError, OSError, ValueError):
                break                                  # ffmpeg 已退出 / 管道已关
        self._abandon()

    def _play(self, clip: SpeechClip, chunk: bytes, chunk_s: float) -> None:
        duration = _mp3_seconds(clip.mp3)
        payload: Optional[bytes] = clip.mp3 if duration > 0 else None
        if payload is None:
            # TTS 不可用：按字数估算语速，用静音铺满（字幕照常上屏）
            duration = max(1.0, len(clip.text) / self.speech_cps)
        # 等前面的音频基本播完再切字幕、出声——字幕不跑到声音前面
        deadline = time.monotonic() + 120
        while not self._stopping.is_set() and self._timeline > self._wall() + 0.05 \
                and time.monotonic() < deadline:
            time.sleep(0.05)
        if self._stopping.is_set():
            clip.done.set()
            return
        self._write_subtitle(clip.text)
        if payload is not None:
            self._write(payload)
        else:
            need = duration
            while need > 1e-6 and chunk:
                self._write(chunk)
                need -= chunk_s
        # 走到这里 = 前面的音频已被时间线追上（上面的等待），前一句视为播完：
        # 不置位会让并发排队的句子（打断重建/积压场景）等到死线
        if self._playing:
            self._playing[1].done.set()
        self._playing = [time.monotonic() + max(0.0, self._timeline - self._wall()),
                         clip]

    def _fire_played(self) -> None:
        """当前句在直播里播完（音频时间线被墙钟追上）：放行编排器的下一句。"""
        if self._playing and time.monotonic() >= self._playing[0]:
            self._playing[1].done.set()
            self._playing = []

    def _abandon(self) -> None:
        """写入线程退出：放行所有还在等播完的句子，避免编排器卡死。"""
        while True:
            try:
                clip = self._clips.get_nowait()
            except queue.Empty:
                break
            if clip is not None:
                clip.done.set()
        if self._playing:
            self._playing[1].done.set()
            self._playing = []

    # ------------------------------------------------------------------
    def play(self, clip: SpeechClip) -> SpeechClip:
        """把一句交给写入线程（非阻塞；播完时 clip.done 置位）。"""
        self.sent_count += 1
        if self.dry_run:
            self._write_subtitle(clip.text)
            self.buffered_mp3 += len(clip.mp3 or self._silence())
            clip.done.set()
            return clip
        self._clips.put(clip)
        return clip

    def say(self, sentence: str, mp3: bytes = b"") -> SpeechClip:
        """一句话上屏（字幕）+ 入音轨（mp3 流；缺省写静音帧防音频断流）。"""
        return self.play(SpeechClip(sentence, mp3))

    def _silence(self) -> bytes:
        if not hasattr(self, "_silence_cache"):
            self._silence_cache = b""
            try:                                       # 0.2s 静音 mp3（ffmpeg 现造）
                out = subprocess.run(
                    ["ffmpeg", "-hide_banner", "-loglevel", "error",
                     "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                     "-t", "0.2", "-c:a", "libmp3lame", "-b:a", "32k",
                     "-f", "mp3", "pipe:1"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    timeout=5).stdout
                self._silence_cache = out
            except Exception:
                self._silence_cache = b""
        return self._silence_cache

    def stop(self) -> None:
        self._stopping.set()
        if self._writer is not None:
            self._writer.join(timeout=2)
            self._writer = None
        if self._audio is not None:
            try:
                self._audio.close()          # EOF -> ffmpeg 优雅收尾写 trailer
            except Exception:
                pass        # 写入线程还在写时跨线程 close 可能竞态：尽力而为
        if self.proc is not None:
            try:
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except Exception:
                    self.proc.kill()
            self.proc = None
        self._abandon()

    def healthy(self) -> bool:
        return self.proc is None or self.proc.poll() is None
