import asyncio
import contextlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pyaudio

from ..assistant.nova_sonic_events import (
    ASSISTANT_AUDIO_SAMPLE_RATE as SPEAKER_SAMPLE_RATE,
    CALLER_AUDIO_SAMPLE_RATE as MICROPHONE_SAMPLE_RATE,
)
from ..diagnostics import clock
from .local_loudness_interruption import LocalLoudnessInterruption

logger = logging.getLogger(__name__)


# --- Audio buffers ----------------------------------------------------------
FRAMES_PER_BUFFER = 1024
BYTES_PER_FRAME = 2              # 16-bit mono
SPEAKER_SLICE_SIZE = FRAMES_PER_BUFFER * BYTES_PER_FRAME
ASSISTANT_AUDIO_WAIT_SECONDS = 0.1


async def stop_worker(worker: asyncio.Task | None):
    """Cancel a background worker (if it exists) and wait until it has stopped."""
    if worker is None:
        return
    worker.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await worker


class VoiceConversation:
    """A live voice conversation between a caller and the assistant.

    VoiceConversation owns the conversation state. It does NOT decide whether
    the caller interrupted: Nova Sonic does, and the assistant session reports it
    by calling register_interruption().

    Flow:
        Microphone -> caller_audio_queue -> caller audio sender -> assistant session
        Assistant session reports interruption -> register_interruption() -> fall_silent()
        Assistant session reports it was lost -> register_session_ended() -> conversation ends

    Ubiquitous language:
      - caller:              the person talking into the microphone
      - assistant:           Nova Sonic, talking through the speaker
      - caller audio:        sound captured from the caller's microphone
      - assistant audio:     sound the assistant sends back
      - conversation active: the conversation has started and not yet ended
      - listening:           the microphone is capturing caller audio
      - speaking:            the speaker is playing assistant audio
      - interruption:        Nova Sonic reported that the caller interrupted the assistant
      - fall silent:         the assistant stops speaking and drops what it had not played yet
    """

    def __init__(
        self,
        assistant_session,
        caller_audio_queue: asyncio.Queue[bytes],
        assistant_audio_queue: asyncio.Queue[bytes],
        audio_engine: pyaudio.PyAudio,
        local_interruption_heuristic: LocalLoudnessInterruption | None = None,
    ):
        self.assistant_session = assistant_session
        self.caller_audio_queue = caller_audio_queue
        self.assistant_audio_queue = assistant_audio_queue
        self.audio_engine = audio_engine  # owned by the application, not by this class

        # Optional and experimental. None means Nova Sonic is the only interruption source.
        self.local_interruption_heuristic = local_interruption_heuristic

        self.is_conversation_active = False
        self.is_listening = False
        self.is_speaking = False
        self.caller_interrupted = False
        self.conversation_over = asyncio.Event()

        self.event_loop = None            # set when the conversation starts
        self.microphone = None
        self.speaker = None
        self.speaker_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="speaker")
        self.assistant_response_playback_worker = None
        self.caller_audio_sender_worker = None

    # ------------------------------------------------------------------
    # Conversation lifecycle
    # ------------------------------------------------------------------

    async def start_conversation(self):
        if self.is_conversation_active:
            return

        self.is_conversation_active = True
        self.event_loop = asyncio.get_running_loop()

        print("Conversation started. Speak into your microphone...")
        print("Press Enter to end the conversation...")

        try:
            await self.announce_caller_audio_start()
            self.start_listening_to_caller()
            self.start_caller_audio_sender()
            self.start_assistant_response_playback_worker()

            await self.wait_for_caller_to_hang_up()
        finally:
            await self.end_conversation()

    async def end_conversation(self):
        self.is_conversation_active = False
        self.is_listening = False

        self.fall_silent()

        await self.stop_assistant_response_playback_worker()
        await self.stop_caller_audio_sender()

        self.release_audio_devices()

    async def wait_for_caller_to_hang_up(self):
        """Wait until the caller presses Enter, or the assistant session is lost."""
        loop = asyncio.get_running_loop()

        def end_from_input_thread():
            try:
                loop.call_soon_threadsafe(self.conversation_over.set)
            except RuntimeError:
                pass

        def wait_for_enter():
            try:
                input()
            except EOFError:
                logger.info("Standard input is closed; ending the conversation")
            end_from_input_thread()

        threading.Thread(target=wait_for_enter, daemon=True).start()
        await self.conversation_over.wait()

    def register_session_ended(self):
        """Called when the assistant session was lost without us closing it."""
        print("The connection to the assistant was lost.")
        self.conversation_over.set()

    @clock
    async def announce_caller_audio_start(self):
        await self.assistant_session.start_hearing_caller()

    # ------------------------------------------------------------------
    # Listening to the caller (microphone -> caller audio queue)
    # ------------------------------------------------------------------

    def start_listening_to_caller(self):
        microphone = self.open_microphone()
        self.is_listening = True

        if not microphone.is_active():
            microphone.start_stream()

    @clock
    def open_microphone(self):
        """Open the microphone if it isn't open yet and return it."""
        if self.microphone is None:
            self.microphone = self.audio_engine.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=MICROPHONE_SAMPLE_RATE,
                input=True,
                frames_per_buffer=FRAMES_PER_BUFFER,
                stream_callback=self.on_caller_audio_captured,
                start=False,
            )
            logger.debug("Opened microphone")
        return self.microphone

    def on_caller_audio_captured(self, caller_audio, frame_count, time_info, status):
        """PyAudio callback (runs on its own thread): hand the audio to the event loop."""
        if self.is_listening and caller_audio:
            self.event_loop.call_soon_threadsafe(
                self.caller_audio_queue.put_nowait, caller_audio
            )
        return (None, pyaudio.paContinue)  # paContinue keeps the microphone streaming

    # ------------------------------------------------------------------
    # Sending caller audio (caller audio queue -> assistant session)
    # ------------------------------------------------------------------

    def start_caller_audio_sender(self):
        """Start the background worker that sends caller audio to the assistant."""
        self.caller_audio_sender_worker = asyncio.create_task(self.send_caller_audio())

    async def stop_caller_audio_sender(self):
        # Cancellation is required: the worker may be waiting forever on queue.get()
        await stop_worker(self.caller_audio_sender_worker)
        self.caller_audio_sender_worker = None

    async def send_caller_audio(self):
        """Send every buffer of caller audio to the assistant until the conversation ends."""
        while self.is_conversation_active:
            caller_audio = await self.caller_audio_queue.get()

            if self.local_interruption_heuristic is not None:
                caller_seems_to_interrupt = self.local_interruption_heuristic.inspect_caller_audio(
                    caller_audio,
                    assistant_is_speaking=self.is_speaking,
                )
                if caller_seems_to_interrupt:
                    self.register_interruption()

            await self.assistant_session.hear(caller_audio)

    # ------------------------------------------------------------------
    # Speaking to the caller (assistant audio queue -> speaker)
    # ------------------------------------------------------------------

    def start_assistant_response_playback_worker(self):
        """Start the background worker that plays assistant responses as they arrive."""
        self.assistant_response_playback_worker = asyncio.create_task(
            self.play_assistant_responses()
        )

    async def stop_assistant_response_playback_worker(self):
        await stop_worker(self.assistant_response_playback_worker)
        self.assistant_response_playback_worker = None

    async def play_assistant_responses(self):
        """Play assistant responses as they arrive until the conversation ends."""
        while self.is_conversation_active:
            if self.caller_is_interrupting():
                self.handle_caller_interruption()
                continue

            assistant_audio = await self.next_assistant_audio()  # b"" on timeout
            if assistant_audio:
                await self.speak(assistant_audio)

    async def next_assistant_audio(self) -> bytes:
        """Wait briefly for the next audio from the assistant."""
        try:
            assistant_audio = await asyncio.wait_for(
                self.assistant_audio_queue.get(), timeout=ASSISTANT_AUDIO_WAIT_SECONDS
            )
        except asyncio.TimeoutError:
            return b""

        return assistant_audio

    @clock
    def open_speaker(self):
        """Open the speaker if it isn't open yet and return it."""
        if self.speaker is None:
            self.speaker = self.audio_engine.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=SPEAKER_SAMPLE_RATE,
                output=True,
                frames_per_buffer=FRAMES_PER_BUFFER,
            )
            logger.debug("Opened speaker")
        return self.speaker

    async def speak(self, assistant_audio: bytes):
        """Play one assistant response in small slices, stopping if the caller interrupts."""
        if not assistant_audio:
            return

        speaker = self.open_speaker()
        loop = asyncio.get_running_loop()

        self.is_speaking = True
        try:
            for start in range(0, len(assistant_audio), SPEAKER_SLICE_SIZE):
                if self.caller_is_interrupting():
                    self.handle_caller_interruption()
                    return
                audio_slice = assistant_audio[start:start + SPEAKER_SLICE_SIZE]
                # speaker.write blocks, so run it on its own thread to keep the event loop free
                await loop.run_in_executor(self.speaker_thread, speaker.write, audio_slice)
        finally:
            self.is_speaking = False

    # ------------------------------------------------------------------
    # Interruptions
    # ------------------------------------------------------------------

    def register_interruption(self):
        """Called when Nova Sonic reports that the caller interrupted the assistant."""
        self.caller_interrupted = True

    def caller_is_interrupting(self) -> bool:
        return self.caller_interrupted

    def handle_caller_interruption(self):
        """The caller interrupted, so the assistant stops speaking immediately."""
        self.fall_silent()

    def fall_silent(self):
        """Make the assistant stop speaking and discard audio it had not played yet."""
        self.caller_interrupted = False
        self.is_speaking = False
        self.discard_pending_assistant_audio()

    def discard_pending_assistant_audio(self):
        """Throw away assistant audio that is queued but not yet played."""
        discarded = 0
        while True:
            try:
                self.assistant_audio_queue.get_nowait()
                discarded += 1
            except asyncio.QueueEmpty:
                break

        if discarded:
            logger.debug(f"Discarded {discarded} pending assistant audio buffers")

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def release_audio_devices(self):
        """Stop and close this conversation's streams. The audio engine stays alive."""
        self.speaker_thread.shutdown(wait=True)
        for device in (self.microphone, self.speaker):
            if device is not None:
                try:
                    device.stop_stream()
                    device.close()
                except OSError:
                    logger.debug("Audio device was already closed", exc_info=True)

        self.microphone = None
        self.speaker = None