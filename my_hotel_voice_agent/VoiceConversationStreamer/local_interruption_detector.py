import math
import sys
from array import array

PCM_SAMPLE_BYTES = 2  # 16-bit PCM


class LocalLoudnessInterruption:
    """Optional, experimental local interruption .

    Do not use this as the primary interruption signal when the caller may use
    speakers: microphone echo from the assistant can cause false interruptions.
    Nova Sonic's interruption event is the source of truth.
    """

    def __init__(
        self,
        is_enabled: bool = False,           # off unless explicitly enabled
        loudness_threshold: float = 2000,   # RMS of 16-bit samples; tune for your mic
        loud_buffers_required: int = 3,     # about 190 ms at 16 kHz / 1024 frames
    ):
        self.is_enabled = is_enabled
        self.loudness_threshold = loudness_threshold
        self.loud_buffers_required = loud_buffers_required
        self.consecutive_loud_buffers = 0

    def inspect_caller_audio(
        self,
        caller_audio: bytes,
        assistant_is_speaking: bool,
    ) -> bool:
        """Return True when the caller seems to be interrupting the assistant."""
        if not self.is_enabled:
            return False

        if not assistant_is_speaking:
            self.consecutive_loud_buffers = 0
            return False

        if self.loudness_of(caller_audio) >= self.loudness_threshold:
            self.consecutive_loud_buffers += 1
        else:
            self.consecutive_loud_buffers = 0

        if self.consecutive_loud_buffers >= self.loud_buffers_required:
            self.consecutive_loud_buffers = 0
            return True

        return False

    @staticmethod
    def loudness_of(caller_audio: bytes) -> float:
        """RMS loudness of little-endian 16-bit mono PCM. Malformed input is tolerated."""
        usable_bytes = len(caller_audio) - (len(caller_audio) % PCM_SAMPLE_BYTES)
        if usable_bytes == 0:
            return 0.0

        samples = array("h", caller_audio[:usable_bytes])
        if sys.byteorder == "big":
            samples.byteswap()  # PCM is little-endian; array uses native order

        return math.sqrt(sum(sample * sample for sample in samples) / len(samples))