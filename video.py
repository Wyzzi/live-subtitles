"""Batch subtitles for video files: local Whisper, Parakeet, Deepgram or Yandex SpeechKit.

Runs in a worker thread and reports through a queue of events:
    ('status', text) ('progress', 0..1 or None) ('log', text)
    ('file', index, text, ok) ('end',)
"""
import http.client
import json
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

import parakeet_local as parakeet
from engine import PARAKEET, options, stt, grpc, certifi

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

VIDEO_EXT = {".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".ts", ".m2ts",
             ".wmv", ".flv", ".mpg", ".mpeg", ".ogv",
             ".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus"}

SENTENCE_END = re.compile(r"[.!?\u2026][\"\u00bb\u201d)]?$")
SOFT_BREAK = re.compile(r"[,;:\u2014-]$")

WEAK_END = {"в", "во", "на", "с", "со", "к", "ко", "по", "из", "от", "до", "за",
            "для", "при", "у", "о", "об", "обо", "без", "под", "над", "про",
            "через", "между", "и", "а", "но", "или", "либо", "что", "чтобы",
            "как", "не", "ни", "же", "ли", "бы", "то", "это", "этот", "эта",
            "эти", "его", "её", "их", "мы", "вы", "он", "она", "они", "я", "ты"}

LOWER_AFTER_COMMA = {"и", "а", "но", "что", "как", "это", "он", "она", "они", "мы",
                     "вы", "я", "ты", "в", "на", "с", "к", "по", "из", "от", "до",
                     "за", "для", "при", "у", "о", "не", "ни", "же", "ли", "бы",
                     "то", "так", "если", "когда", "чтобы", "там", "тут"}

MODELS = {}


def find_ffmpeg():
    import os
    import shutil
    import sys
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    for d in (Path(sys.executable).parent, base, Path(__file__).resolve().parent):
        for name in ("ffmpeg.exe", "ffmpeg"):
            p = d / name
            if p.exists():
                return str(p)
    found = shutil.which("ffmpeg")
    if found:
        return found
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    if root.exists():
        for p in root.glob("Gyan.FFmpeg*/*/bin/ffmpeg.exe"):
            return str(p)
    return None


# --- cue building (same rules as the Deepgram script) ----------------------
def _bare(word):
    return word.lower().strip('.,;:!?\u2026\u2014\u2013«»"()[]')


def _word_text(w):
    return (w.get("punctuated_word") or w.get("word") or "").strip()


def _normalize(words):
    out, prev = [], ""
    for w in words:
        text = _word_text(w)
        if text[:1].isupper() and prev.endswith(",") and text.lower() in LOWER_AFTER_COMMA:
            text = text[0].lower() + text[1:]
            w = dict(w, punctuated_word=text)
        prev = text
        out.append(w)
    return out


def _cue_text(words):
    return " ".join(_word_text(w) for w in words)


def split_lines(text, max_chars, max_lines):
    if len(text) <= max_chars:
        return [text]
    if max_lines < 2:
        return None
    words = text.split()
    best, best_score = None, None
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        if len(a) > max_chars or len(b) > max_chars:
            continue
        score = abs(len(a) - len(b))
        if _bare(words[i - 1]) in WEAK_END:
            score += 30
        if SOFT_BREAK.search(words[i - 1]):
            score -= 10
        if best_score is None or score < best_score:
            best, best_score = (a, b), score
    return list(best) if best else None


def build_cues(words, max_chars=42, max_lines=2, max_dur=7.0, min_dur=1.0,
               max_gap=0.6, cps=16.0):
    words = _normalize(words)
    blocks, cur = [], []
    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        text = " ".join(_word_text(x) for x in cur)
        gap = (nxt["start"] - w["end"]) if nxt else 99.0
        sentence = bool(SENTENCE_END.search(_word_text(w)))
        weak = (_bare(_word_text(w)) in WEAK_END and len(text) < 30 and gap < 2.0)
        long_pause = gap > max_gap and (len(text) >= 8 or gap > 2.0)
        if nxt is None or (not weak and (sentence or long_pause)):
            blocks.append(cur)
            cur = []
    if cur:
        blocks.append(cur)

    cues = []
    for block in blocks:
        local, cue = [], []
        for w in block:
            trial = cue + [w]
            text = " ".join(_word_text(x) for x in trial)
            if cue and split_lines(text, max_chars, max_lines) is None:
                local.append(cue)
                cue = [w]
            else:
                cue = trial
        if cue:
            local.append(cue)

        for k in range(len(local) - 1):
            a, b = local[k], local[k + 1]

            def score(x, y):
                last, first = _word_text(x[-1]), _word_text(y[0])
                s = abs(len(_cue_text(x)) - len(_cue_text(y))) / 20.0
                if SENTENCE_END.search(last):
                    s -= 6
                elif SOFT_BREAK.search(last):
                    s -= 4
                if _bare(last) in WEAK_END:
                    s += 10
                if _bare(first) in WEAK_END:
                    s += 1.5
                if len(_bare(first)) <= 2:
                    s += 3
                return s

            best = (score(a, b), a, b)
            for delta in (-3, -2, -1, 1, 2, 3):
                if delta > 0:
                    if len(b) <= delta:
                        continue
                    na, nb = a + b[:delta], b[delta:]
                else:
                    if len(a) <= -delta:
                        continue
                    na, nb = a[:delta], a[delta:] + b
                if split_lines(_cue_text(na), max_chars, max_lines) is None:
                    continue
                if split_lines(_cue_text(nb), max_chars, max_lines) is None:
                    continue
                s = score(na, nb)
                if s < best[0] - 1e-9:
                    best = (s, na, nb)
            local[k], local[k + 1] = best[1], best[2]
        cues.extend(local)

    for i in range(len(cues) - 1):
        while len(cues[i]) > 1 and _bare(_word_text(cues[i][-1])) in WEAK_END:
            tail, nxt = cues[i][-1], cues[i + 1]
            if SENTENCE_END.search(_word_text(tail)):
                break
            if nxt[0]["start"] - tail["end"] > 0.4:
                break
            combined = " ".join(_word_text(w) for w in [tail] + nxt)
            if split_lines(combined, max_chars, max_lines) is None:
                break
            cues[i], cues[i + 1] = cues[i][:-1], [tail] + nxt

    merged = []
    for cue in cues:
        if (merged and cue[0]["start"] - merged[-1][-1]["end"] < 0.6
                and cue[0]["start"] - merged[-1][0]["start"] < 0.9):
            combined = " ".join(_word_text(w) for w in merged[-1] + cue)
            if split_lines(combined, max_chars, max_lines):
                merged[-1] = merged[-1] + cue
                continue
        merged.append(cue)
    cues = merged

    out = []
    for i, cue in enumerate(cues):
        text = re.sub(r"\s+", " ", " ".join(_word_text(w) for w in cue)).strip()
        text = re.sub(r"(?<=\d) -(?=\w)", "-", text)  # "22 -м" -> "22-м"
        if not text:
            continue
        lines = split_lines(text, max_chars, max_lines) or [text]
        start = max(0.0, cue[0]["start"] - 0.06)
        last = cue[-1]
        end = min(last["end"], last["start"] + 1.2) + 0.12
        nxt = cues[i + 1][0]["start"] if i + 1 < len(cues) else None
        if nxt is not None:
            end = min(end, nxt - 0.08)
        want = max(min_dur, len(text) / cps)
        if nxt is not None:
            want = min(want, nxt - 0.08 - start)
        end = max(end, start + want, start + 0.5)
        end = min(end, start + max(max_dur, want * 1.5))
        if nxt is not None:
            end = min(end, nxt - 0.08)
        if end <= start:
            end = start + 0.1
        out.append((start, end, lines))
    return out


def stamp(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_srt(cues, path):
    with Path(path).open("w", encoding="utf-8-sig", newline="\r\n") as fh:
        for i, (start, end, lines) in enumerate(cues, 1):
            fh.write(f"{i}\n{stamp(start)} --> {stamp(end)}\n" + "\n".join(lines) + "\n\n")


def write_txt(words, path):
    text = " ".join(_word_text(w) for w in words)
    Path(path).write_text(text + "\n", encoding="utf8")


# --- helpers ---------------------------------------------------------------
def probe_duration(src, ffmpeg):
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-i", str(src)],
                             capture_output=True, text=True, encoding="utf8",
                             errors="replace", timeout=60,
                             creationflags=CREATE_NO_WINDOW).stderr
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", out or "")
    if not m:
        return None
    h, mnt, sec = m.groups()
    return int(h) * 3600 + int(mnt) * 60 + float(sec)


TRACK_RE = re.compile(
    r"Stream #0:(\d+)(?:\[0x[0-9a-fA-F]+\])?(?:\(([\w-]+)\))?: Audio: "
    r"([^,]+), (\d+) Hz, ([^,]+)(?:, ([^,]+))?(?:, (\d+) kb/s)?")


def probe_tracks(src, ffmpeg):
    """Audio tracks of a file: [{'pos', 'stream', 'lang', 'codec', ...}]."""
    if not ffmpeg:
        return []
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-i", str(src)],
                             capture_output=True, text=True, encoding="utf8",
                             errors="replace", timeout=60,
                             creationflags=CREATE_NO_WINDOW).stderr
    except (OSError, subprocess.SubprocessError):
        return []
    tracks = []
    for line in (out or "").splitlines():
        m = TRACK_RE.search(line)
        if not m:
            continue
        stream, lang, codec, rate, layout, fmt, bitrate = m.groups()
        tracks.append({"pos": len(tracks), "stream": int(stream),
                       "lang": (lang or "").lower(), "codec": codec.strip(),
                       "rate": int(rate), "layout": layout.strip(),
                       "bitrate": int(bitrate) if bitrate else 0,
                       "default": "(default)" in line})
    return tracks


def track_label(track, number):
    bits = [f"{number}"]
    if track["lang"]:
        bits.append(track["lang"])
    bits.append(track["codec"])
    bits.append(track["layout"])
    if track["bitrate"]:
        bits.append(f"{track['bitrate']} кбит/с")
    if track["default"]:
        bits.append("по умолчанию")
    return " · ".join(bits)


def extract_flac(src, dst, ffmpeg, on_progress, cancel, track=None):
    total = probe_duration(src, ffmpeg)
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
           "-progress", "pipe:1", "-nostats", "-i", str(src),
           "-map", f"0:a:{track or 0}", "-vn", "-ac", "1", "-ar", "16000",
           "-c:a", "flac", "-sample_fmt", "s16", str(dst)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf8", errors="replace",
                            creationflags=CREATE_NO_WINDOW)
    errors = []

    def drain():
        errors.append(proc.stderr.read())

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        for line in proc.stdout:
            if cancel.is_set():
                proc.terminate()
                return False
            line = line.strip()
            if line.startswith(("out_time_us=", "out_time_ms=")) and total:
                value = line.split("=", 1)[1]
                if value.isdigit():
                    on_progress(min(0.99, int(value) / 1e6 / total))
        proc.wait()
        reader.join(2)
        if proc.returncode:
            raise RuntimeError("ffmpeg: " + (errors[0] or "").strip()[-500:])
        on_progress(1.0)
        return True
    finally:
        if proc.poll() is None:
            proc.kill()


def deepgram(audio, key, lang, on_progress, cancel):
    params = (f"model=nova-3&language={lang}&punctuate=true&utterances=true"
              f"&paragraphs=true")
    size = audio.stat().st_size
    conn = http.client.HTTPSConnection("api.deepgram.com", timeout=3600)
    try:
        conn.putrequest("POST", f"/v1/listen?{params}")
        conn.putheader("Authorization", f"Token {key}")
        conn.putheader("Content-Type", "audio/flac")
        conn.putheader("Content-Length", str(size))
        conn.endheaders()
        sent = 0
        with audio.open("rb") as fh:
            while True:
                if cancel.is_set():
                    raise InterruptedError
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                conn.send(chunk)
                sent += len(chunk)
                on_progress(min(0.99, sent / size))
        resp = conn.getresponse()
        body = resp.read()
    finally:
        conn.close()
    if resp.status != 200:
        if resp.status in (401, 403):
            raise RuntimeError("Deepgram отклонил ключ. Проверьте API-ключ.")
        if resp.status == 402:
            raise RuntimeError("Deepgram: закончился баланс.")
        raise RuntimeError(f"Deepgram HTTP {resp.status}: {body[:300].decode('utf8', 'replace')}")
    data = json.loads(body)
    out = []
    for ch in data.get("results", {}).get("channels", []):
        for w in (ch.get("alternatives") or [{}])[0].get("words") or []:
            out.append({"word": w.get("punctuated_word") or w.get("word", ""),
                        "start": w.get("start", 0.0), "end": w.get("end", 0.0)})
    out.sort(key=lambda w: w["start"])
    return out


def whisper_words(src, model_name, lang, on_progress, cancel):
    key = (model_name, "cpu")
    if key not in MODELS:
        from faster_whisper import WhisperModel
        # faster-whisper 1.2 passes metadata_errors=..., which PyAV 19 removed.
        import faster_whisper.audio as fwa
        if not getattr(fwa.av, "_patched_open", False):
            _real_open = fwa.av.open

            def _open(*args, **kwargs):
                kwargs.pop("metadata_errors", None)
                return _real_open(*args, **kwargs)

            fwa.av.open = _open
            fwa.av._patched_open = True
        MODELS[key] = WhisperModel(model_name, device="cpu", compute_type="int8")
    model = MODELS[key]
    segments, info = model.transcribe(str(src), language=lang, beam_size=1,
                                      condition_on_previous_text=False,
                                      vad_filter=True, word_timestamps=True,
                                      vad_parameters=dict(min_silence_duration_ms=300))
    total = info.duration or 1.0
    words = []
    for seg in segments:
        if cancel.is_set():
            raise InterruptedError
        for w in seg.words or []:
            words.append({"word": w.word.strip(), "start": w.start, "end": w.end})
        on_progress(min(0.99, seg.end / total))
    on_progress(1.0)
    return words


def yandex_words(audio, key, lang, on_progress, cancel, chunk_seconds=240):
    """Feed the FLAC file to SpeechKit v3 in chunks; timestamps stay absolute."""
    import av
    container = av.open(str(audio))
    stream = container.streams.audio[0]
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    total = float(stream.duration * stream.time_base) if stream.duration else 1.0
    chunk_bytes = chunk_seconds * 32000

    def pcm_chunks():
        buf = bytearray()
        for frame in container.decode(stream):
            if cancel.is_set():
                return
            for out in resampler.resample(frame):
                buf += bytes(out.planes[0])
                while len(buf) >= chunk_bytes:
                    yield bytes(buf[:chunk_bytes])
                    del buf[:chunk_bytes]
        if buf:
            yield bytes(buf)

    creds = grpc.ssl_channel_credentials(Path(certifi.where()).read_bytes())
    words = []
    with grpc.secure_channel("stt.api.cloud.yandex.net:443", creds,
            options=[("grpc.keepalive_time_ms", 10000),
                     ("grpc.keepalive_timeout_ms", 5000)]) as channel:
        call = channel.stream_stream(
            "/speechkit.stt.v3.Recognizer/RecognizeStreaming",
            request_serializer=stt.StreamingRequest.SerializeToString,
            response_deserializer=stt.StreamingResponse.FromString)

        position = 0.0
        for block in pcm_chunks():
            if cancel.is_set():
                return words

            def requests(block=block):
                yield yandex_options(lang)
                step = 3200
                for i in range(0, len(block), step):
                    if cancel.is_set():
                        return
                    yield stt.StreamingRequest(chunk={"data": block[i:i + step]})

            responses = call(requests(), timeout=600,
                             metadata=(("authorization", "Api-Key " + key),))
            for r in responses:
                if r.HasField("final"):
                    for a in r.final.alternatives:
                        for w in a.words:
                            words.append({"word": w.text,
                                          "start": position + w.start_time_ms / 1000,
                                          "end": position + w.end_time_ms / 1000})
            position += len(block) / 32000
            on_progress(min(0.99, position / total))
    words.sort(key=lambda w: w["start"])
    return words


def yandex_options(lang):
    req = options(lang)
    req.session_options.recognition_model.audio_processing_type = 2  # FULL_DATA
    return req


class VideoJob:
    def __init__(self, engine, key, model, lang, files, folder, rate,
                 srt_dir=None, make_txt=True, track=None):
        if engine == PARAKEET:
            key, model, lang = "", parakeet.MODEL, "auto"
        self.engine, self.key, self.model, self.lang = engine, key, model, lang
        self.files, self.folder, self.rate = files, folder, rate
        self.srt_dir, self.make_txt, self.track = srt_dir, make_txt, track
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.minutes = 0.0
        self.done = 0

    def put(self, *event):
        self.events.put(event)

    def status(self, text):
        self.put("status", text)

    def progress(self, value):
        self.put("progress", value)

    def log(self, text):
        self.put("log", text)

    def run(self):
        try:
            ffmpeg = find_ffmpeg()
            for index, name in enumerate(self.files):
                if self.stop.is_set():
                    break
                src = Path(name)
                self.log(f"▶ {src.name}")
                try:
                    minutes = self.one(src, index, ffmpeg)
                    self.minutes += minutes
                    self.done += 1
                    self.put("file", index, "готово", True)
                except InterruptedError:
                    self.put("file", index, "остановлено", False)
                    break
                except grpc.RpcError as exc:
                    code = exc.code().name
                    hint = {"UNAUTHENTICATED": "Яндекс — ключ не подошёл",
                            "PERMISSION_DENIED": "Яндекс — у ключа нет прав",
                            "RESOURCE_EXHAUSTED": "Яндекс — квота исчерпана",
                            "INVALID_ARGUMENT": "Яндекс — неверные параметры"}.get(code, f"Яндекс — {code}")
                    self.log(f"   ! {hint}")
                    self.put("file", index, f"ошибка: {hint}", False)
                except Exception as exc:  # noqa: BLE001
                    msg = str(exc).replace(self.key, "***") if self.key else str(exc)
                    self.log(f"   ! {msg}")
                    self.put("file", index, f"ошибка: {msg[:120]}", False)
        finally:
            self.put("end")

    def one(self, src, index, ffmpeg):
        work = src.parent / "_subtitles"
        work.mkdir(exist_ok=True)
        engine_name = ["whisper", "deepgram", "yandex", "parakeet"][self.engine]
        track = self.track or 0
        tag = f"{src.stem}.{engine_name}.{self.model or 'nova-3'}.{self.lang}.a{track}"
        cache = work / (tag + ".json")
        if cache.exists():
            words = json.loads(cache.read_text(encoding="utf8"))
        elif self.engine == 0 and track == 0:
            self.status(f"Whisper · {src.name}")
            words = whisper_words(src, self.model, self.lang, self.progress, self.stop)
            cache.write_text(json.dumps(words, ensure_ascii=False), encoding="utf8")
        else:
            if not ffmpeg:
                raise RuntimeError("ffmpeg не найден: положите ffmpeg.exe рядом с программой")
            audio = work / f"{src.stem}.a{track}.flac"
            if not audio.exists() or audio.stat().st_size < 1000:
                self.status(f"Извлекаю звук · {src.name}")
                if not extract_flac(src, audio, ffmpeg, self.progress, self.stop, track):
                    raise InterruptedError
            if self.engine == 0:
                self.status(f"Whisper · {src.name}")
                words = whisper_words(audio, self.model, self.lang, self.progress, self.stop)
            elif self.engine == PARAKEET:
                self.status(parakeet.LOADING)
                parakeet.load()
                self.status(f"Parakeet · {src.name}")
                words = parakeet.transcribe(audio, self.progress, self.stop)
            elif self.engine == 1:
                self.status(f"Deepgram · {src.name}")
                words = deepgram(audio, self.key, self.lang, self.progress, self.stop)
            else:
                self.status(f"Яндекс · {src.name}")
                words = yandex_words(audio, self.key, self.lang, self.progress, self.stop)
            try:
                audio.unlink()
            except OSError:
                pass
            cache.write_text(json.dumps(words, ensure_ascii=False), encoding="utf8")
        if not words:
            raise RuntimeError("речь не найдена")
        self.status(f"Собираю субтитры · {src.name}")
        cues = build_cues(words)
        out_dir = Path(self.srt_dir) if self.srt_dir else src.parent
        out_dir.mkdir(parents=True, exist_ok=True)
        srt = out_dir / f"{src.stem}.{self.lang}.srt"
        write_srt(cues, srt)
        if self.make_txt:
            write_txt(words, out_dir / f"{src.stem}.{self.lang}.txt")
        minutes = (words[-1]["end"] if words else 0) / 60
        self.log(f"   → {srt.name} · {len(cues)} реплик · {minutes:.0f} мин")
        self.progress(1.0)
        return minutes
