"""Local NVIDIA Parakeet TDT v3 inference for live captions and files."""
from functools import lru_cache

import numpy as np

RATE = 16000
MODEL = "nemo-parakeet-tdt-0.6b-v3"
LOADING = "Загрузка Parakeet v3 · при первом запуске скачивается около 660 МБ…"


@lru_cache(maxsize=1)
def load():
    import onnx_asr

    return onnx_asr.load_model(
        MODEL, quantization="int8", providers=["CPUExecutionProvider"]
    ).with_timestamps()


def recognize(model, pcm):
    # Pad very short final phrases for the feature extractor.
    samples = pcm.astype(np.float32) / 32768
    if len(samples) < RATE:
        samples = np.pad(samples, (0, RATE - len(samples)))
    return model.recognize(samples, sample_rate=RATE)


def timed_words(result, offset, duration):
    """Merge subword tokens, retaining punctuation and absolute times."""
    words = []
    boundary = True
    times = result.timestamps
    for i, token in enumerate(result.tokens):
        text = token.strip()
        if not text:
            boundary = True
            continue
        start = min(times[i], max(0, duration - .01))
        end = (result.end_timestamps[i] if result.end_timestamps else
               times[i+1] if i+1 < len(times) else duration)
        end = offset + min(duration, max(start + .01, end))
        if boundary or token[0].isspace():
            words.append(dict(word=text, start=offset + start, end=end))
        else:
            words[-1]["word"] += text
            words[-1]["end"] = end
        boundary = False
    return words


def chunks(container, stream, cancel):
    # Input is the mono 16 kHz FLAC produced by extract_flac.
    # Split near the quietest 100 ms in the last five seconds.
    buf = bytearray()
    for frame in container.decode(stream):
        if cancel.is_set():
            raise InterruptedError
        buf.extend(frame.to_ndarray().astype(np.int16, copy=False).tobytes())
        while len(buf) >= 30 * RATE * 2:
            tail = np.frombuffer(buf, np.int16, 5 * RATE, 25 * RATE * 2).astype(float)
            energy = np.mean(tail.reshape(50, -1) ** 2, axis=1)
            cut = 25 * RATE + int(energy.argmin()) * 1600 + 800
            yield np.frombuffer(buf[:cut * 2], np.int16)
            del buf[:cut * 2]
    if buf:
        yield np.frombuffer(buf, np.int16)


def transcribe(audio, progress, cancel):
    import av

    if cancel.is_set():
        raise InterruptedError
    model = load()
    words = []
    pos = 0
    with av.open(str(audio)) as container:
        stream = container.streams.audio[0]
        total = float((stream.duration or 0) * stream.time_base)
        for pcm in chunks(container, stream, cancel):
            if cancel.is_set():
                raise InterruptedError
            if len(pcm) >= 1600 and np.any(pcm):
                result = recognize(model, pcm)
                words.extend(timed_words(result, pos / RATE, len(pcm) / RATE))
            pos += len(pcm)
            if total:
                progress(min(.99, pos / RATE / total))
    if cancel.is_set():
        raise InterruptedError
    return words
