import numpy as np
SAMPLE_RATE = 16000
BLOCK_SIZE = 1600
class SpeechSegmenter:
    """Simple energy-based voice activity detector that yields speech segments."""

    def __init__(self, silence_threshold: float, min_silence_ms: int, max_segment_s: float):
        # silence_threshold is expressed on a 0-1 float scale (as a fraction
        # of full scale); push() receives int16 PCM, so convert here.
        self.silence_threshold = silence_threshold * 32768.0
        self.min_silence_blocks = max(1, int(min_silence_ms / (BLOCK_SIZE / SAMPLE_RATE * 1000)))
        self.max_segment_blocks = int(max_segment_s / (BLOCK_SIZE / SAMPLE_RATE))
        self.buffer = []
        self.silence_run = 0
        self.speaking = False

    def push(self, block: np.ndarray):
        """Feed one audio block. Returns a finished segment (np.ndarray) or None."""
        rms = float(np.sqrt(np.mean(block.astype(np.float64) ** 2)))
        is_speech = rms > self.silence_threshold

        if is_speech:
            self.buffer.append(block)
            self.speaking = True
            self.silence_run = 0
            if len(self.buffer) >= self.max_segment_blocks:
                return self._flush()
            return None

        if self.speaking:
            self.silence_run += 1
            self.buffer.append(block)
            if self.silence_run >= self.min_silence_blocks:
                return self._flush()
        return None

    def _flush(self):
        segment = np.concatenate(self.buffer) if self.buffer else None
        self.buffer = []
        self.speaking = False
        self.silence_run = 0
        return segment
