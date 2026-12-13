# GIF ループツール（音を鳴らす部品）
# ステップ36：再生の音を、絵と同じ瞬間に鳴らし始め、音量も変えられるようにする
#
# しくみ
#   - ffmpeg に、動画の音を「生の音のデータ（PCM：16ビット・2チャンネル・48000回/秒）」にして少しずつ出させる
#   - Windows に元からある音を鳴らす仕組み（waveOut）へ、0.1 秒ずつ渡して鳴らす
#   - 最初は「一時停止」の状態で少しためておき、絵の準備ができた瞬間に鳴らし始める（ずれないように）
#   - 音量は waveOutSetVolume で、再生中でも変えられる
# 追加の部品（ライブラリ）は使わない（ctypes：Windows の機能を Python から呼ぶ、Python に元からある道具）

import ctypes
import subprocess
import threading
import time
from ctypes import wintypes

RATE = 48000
CHANNELS = 2
BYTES_PER_FRAME = CHANNELS * 2           # 16ビット＝2バイト × 2チャンネル
CHUNK = RATE // 10 * BYTES_PER_FRAME     # 1回に渡す量：0.1 秒ぶん
QUEUE_AHEAD = 4                          # 先に渡しておく数（0.4 秒ぶん）。少ないほど止めたときすぐ止まる
WAVE_MAPPER = 0xFFFFFFFF                 # 「いつものスピーカー」を使う、という意味の番号
WHDR_DONE = 0x00000001                   # 鳴らし終わった印
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD), ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD), ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]


class WAVEHDR(ctypes.Structure):
    _fields_ = [("lpData", ctypes.c_void_p), ("dwBufferLength", wintypes.DWORD),
                ("dwBytesRecorded", wintypes.DWORD), ("dwUser", ctypes.c_size_t),
                ("dwFlags", wintypes.DWORD), ("dwLoops", wintypes.DWORD),
                ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_size_t)]


try:
    winmm = ctypes.WinDLL("winmm")
    # 渡すものの形を教えておく（大きな数や 64ビットの値を、まちがえずに渡すため）
    winmm.waveOutOpen.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.UINT, ctypes.c_void_p,
                                  ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD]
    for name in ("waveOutPrepareHeader", "waveOutUnprepareHeader", "waveOutWrite"):
        getattr(winmm, name).argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.UINT]
    for name in ("waveOutPause", "waveOutRestart", "waveOutReset", "waveOutClose"):
        getattr(winmm, name).argtypes = [wintypes.HANDLE]
    winmm.waveOutSetVolume.argtypes = [wintypes.HANDLE, wintypes.DWORD]
except OSError:  # Windows 以外では音なし
    winmm = None


class AudioPlayer:
    """動画の seconds 秒の位置から音を鳴らす。作った時点では「準備中（一時停止）」で、go() で鳴り始める"""

    def __init__(self, video_path, seconds, volume=1.0):
        self.ready = threading.Event()  # 鳴らし始められる（少したまった・音がない）ときに立つ
        self.has_sound = False          # 音のデータが届いたか（音の入っていない動画なら False のまま）
        self.stopped = False
        self.lock = threading.Lock()
        self.handle = wintypes.HANDLE()
        self.queued = []                # 渡したまま、まだ鳴らし終わっていない [WAVEHDR, データ]
        self.process = None
        if winmm is None:
            self.ready.set()
            return
        fmt = WAVEFORMATEX(1, CHANNELS, RATE, RATE * BYTES_PER_FRAME, BYTES_PER_FRAME, 16, 0)  # 1 = PCM
        if winmm.waveOutOpen(ctypes.byref(self.handle), WAVE_MAPPER, ctypes.byref(fmt), 0, 0, 0) != 0:
            self.handle = None  # スピーカーがないなど。音なしで再生する
            self.ready.set()
            return
        winmm.waveOutPause(self.handle)  # go() まで鳴らさない
        self.set_volume(volume)
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{max(0.0, seconds):.6f}",
                   "-i", str(video_path), "-vn", "-ac", str(CHANNELS), "-ar", str(RATE), "-f", "s16le", "-"]
        try:
            self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        except FileNotFoundError:
            self.ready.set()
            return
        threading.Thread(target=self.feed, daemon=True).start()

    def feed(self):
        """ffmpeg から 0.1 秒ずつ受け取り、鳴らす仕組みに渡しつづける（別のスレッドで動く）"""
        while not self.stopped:
            data = self.process.stdout.read(CHUNK)
            if not data:
                break
            self.has_sound = True
            while not self.stopped:  # 渡しすぎないよう、鳴り終わるのを待つ
                with self.lock:
                    self.clean_done()
                    if len(self.queued) < QUEUE_AHEAD:
                        break
                time.sleep(0.02)
            with self.lock:
                if self.stopped:
                    break
                buffer = ctypes.create_string_buffer(data, len(data))
                header = WAVEHDR(ctypes.cast(buffer, ctypes.c_void_p), len(data), 0, 0, 0, 0, None, 0)
                winmm.waveOutPrepareHeader(self.handle, ctypes.byref(header), ctypes.sizeof(header))
                winmm.waveOutWrite(self.handle, ctypes.byref(header), ctypes.sizeof(header))
                self.queued.append([header, buffer])
                if len(self.queued) >= 2:  # 0.2 秒ぶんたまったら、いつでも鳴らし始められる
                    self.ready.set()
        self.ready.set()  # 音のない動画・短い音でも、待たせないようにする

    def clean_done(self):
        """鳴らし終わったものを片づける（lock の中で呼ぶ）"""
        while self.queued and self.queued[0][0].dwFlags & WHDR_DONE:
            header, _ = self.queued.pop(0)
            winmm.waveOutUnprepareHeader(self.handle, ctypes.byref(header), ctypes.sizeof(header))

    def go(self):
        """鳴らし始める"""
        with self.lock:
            if self.handle and not self.stopped:
                winmm.waveOutRestart(self.handle)

    def set_volume(self, volume):
        """音量（0〜1）。左右とも同じにする。再生中でも変えられる"""
        if self.handle and not self.stopped:
            level = int(max(0.0, min(1.0, volume)) * 0xFFFF)
            winmm.waveOutSetVolume(self.handle, (level << 16) | level)

    def stop(self):
        """止めて、片づける"""
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
        with self.lock:
            if self.stopped:
                return
            self.stopped = True
            if self.handle:
                winmm.waveOutReset(self.handle)  # 鳴っている途中でもすぐ止め、全部「鳴らし終わった」扱いにする
                self.clean_done()
                winmm.waveOutClose(self.handle)
                self.handle = None
