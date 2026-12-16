"""Capture Teams/Meet/Zoom audio from the speakers (WASAPI loopback) and the mic.

Energy-based segmentation: we only send a chunk to Whisper when someone has
spoken and then paused, which keeps free-tier STT usage low and lets a whole
question arrive as one segment.
"""
import ctypes
import io
import threading
import time
import wave

import warnings

import numpy as np
try:
    import soundcard as sc
except Exception:  # noqa: BLE001 - headless/Linux servers have no audio device
    sc = None

# Loopback reports harmless "data discontinuity" whenever nothing is playing.
warnings.filterwarnings("ignore", message="data discontinuity")

SR = 16000
BLOCK = SR // 4          # 0.25 s
END_SILENCE = 1.0        # seconds of quiet that ends a segment (people pause mid-question)
MAX_SEGMENT = 20.0       # flush long monologues
MIN_SPEECH = 0.6         # ignore blips shorter than this
PRE_ROLL = 2             # blocks kept before speech starts


def to_wav(samples: np.ndarray) -> bytes:
    pcm = (np.clip(samples, -1, 1) * 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


class SourceListener(threading.Thread):
    """One audio source -> callback(label, wav_bytes) per spoken segment."""

    def __init__(self, label: str, loopback: bool, on_segment, on_level=None):
        super().__init__(daemon=True)
        self.label, self.loopback, self.on_segment, self.on_level = label, loopback, on_segment, on_level
        self.running = threading.Event()
        self.error: str | None = None
        self.speaking = False        # True while a segment is being recorded (someone is mid-sentence)
        self.last_voice = 0.0        # time of the last loud block

    def _device(self):
        if sc is None:
            raise RuntimeError("Live audio capture requires running locally with soundcard.")
        if self.loopback:
            return sc.get_microphone(sc.default_speaker().name, include_loopback=True)
        return sc.default_microphone()

    def run(self):
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0)  # COM per thread for WASAPI
        except Exception:  # noqa: BLE001
            pass
        self.running.set()
        try:
            dev = self._device()
            with dev.recorder(samplerate=SR, blocksize=BLOCK) as rec:
                self._loop(rec)
        except Exception as e:  # noqa: BLE001
            self.error = f"{self.label} audio error: {e}"
            if self.on_level:
                self.on_level(self.label, -1)

    def _loop(self, rec):
        floor = 0.002
        pre, seg = [], []
        speech_t = silence_t = 0.0
        last_level = 0.0
        while self.running.is_set():
            data = rec.record(numframes=BLOCK)
            x = data.mean(axis=1) if data.ndim == 2 else data
            rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
            thr = max(0.004, floor * 3)  # catches quieter Teams voices
            loud = rms > thr
            if not loud:
                floor = 0.95 * floor + 0.05 * rms  # adapt to background noise
            now = time.time()
            if self.on_level and now - last_level > 0.25:
                self.on_level(self.label, min(1.0, rms / 0.1)); last_level = now
            dur = len(x) / SR
            if loud:
                self.last_voice = now
            self.speaking = bool(seg) or loud
            if seg:
                seg.append(x)
                if loud:
                    speech_t += dur; silence_t = 0.0
                else:
                    silence_t += dur
                total = sum(len(s) for s in seg) / SR
                if silence_t >= END_SILENCE or total >= MAX_SEGMENT:
                    if speech_t >= MIN_SPEECH:
                        audio = np.concatenate(seg)
                        threading.Thread(target=self.on_segment, args=(self.label, to_wav(audio)),
                                         daemon=True).start()
                    seg, speech_t, silence_t = [], 0.0, 0.0
            elif loud:
                seg = pre + [x]; speech_t = dur; silence_t = 0.0; pre = []
            else:
                pre = (pre + [x])[-PRE_ROLL:]

    def stop(self):
        self.running.clear()


class Listener:
    def __init__(self, on_segment, on_level=None):
        self.on_segment, self.on_level = on_segment, on_level
        self.threads: list[SourceListener] = []

    @property
    def active(self) -> bool:
        return any(t.is_alive() for t in self.threads)

    def start(self, use_mic: bool = False):
        self.stop()
        self.threads = [SourceListener("Client", True, self.on_segment, self.on_level)]
        if use_mic:
            self.threads.append(SourceListener("Our team", False, self.on_segment, self.on_level))
        for t in self.threads:
            t.start()

    def stop(self):
        for t in self.threads:
            t.stop()
        self.threads = []

    def client_speaking(self) -> bool:
        """Is the client mid-sentence (or spoke within the last 0.5 s)?"""
        return any(t.label == "Client" and (t.speaking or time.time() - t.last_voice < 0.5)
                   for t in self.threads if t.is_alive())

    def errors(self) -> list[str]:
        return [t.error for t in self.threads if t.error]
