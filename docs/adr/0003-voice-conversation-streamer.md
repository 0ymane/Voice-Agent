# 0003. Voice conversation streamer

- **Status:** Accepted
- **Scope:** `my_hotel_voice_agent/conversation/` (`voice_conversation.py`, `local_loudness_interruption.py`)
- **Supersedes:** `hotel_agent.py:1040-1218` (`AudioStreamer`)

## Decision

`VoiceConversation` owns conversation state and audio devices; `LocalLoudnessInterruption` is an optional, isolated heuristic. Nova Sonic remains the source of truth for interruptions, reported through the assistant session callback registered in `main.py`.

Audio device ownership stays outside the conversation: `main.py` creates one `pyaudio.PyAudio` for the application and passes it in. The conversation opens and closes only its own microphone and speaker streams.

## Context

The legacy `AudioStreamer` coupled microphone capture, speaker playback, barge-in polling, task management and PyAudio ownership to `BedrockStreamManager`. It scheduled a coroutine per microphone buffer with `asyncio.run_coroutine_threadsafe()` and cleared queued audio by polling a `barge_in` flag that a different object set.

The replacement makes these choices:

- **Zero-coroutine audio bridge:** the PyAudio callback calls `event_loop.call_soon_threadsafe(queue.put_nowait, caller_audio)`, scheduling one function call per buffer instead of creating a coroutine and task.
- **Two background workers:** `send_caller_audio()` drains the caller queue into the session, and `play_assistant_responses()` polls the assistant queue with a 0.1 s timeout. Cancellation is required because `queue.get()` may wait forever.
- **Non-blocking playback:** `speaker.write()` blocks, so it runs in the default executor in 2048-byte slices (1024 frames of 16-bit mono). Between slices the loop checks `caller_is_interrupting()`.
- **Nova Sonic as interruption source:** `AssistantSession` parses `{"interrupted": true}` with `events.is_interruption_signal()` and calls the registered callback. `register_interruption()` only sets state; `fall_silent()` drains unplayed assistant audio and resets speaking/interruption flags. There is no `barge_in` flag and no duplicate event handler.
- **Optional local heuristic:** `LocalLoudnessInterruption` is disabled by default. It counts consecutive loud buffers while the assistant is speaking and can produce false positives from speaker bleed, so it is intended for headsets or echo-cancelled setups only.
- **Device lifecycle:** `release_audio_devices()` stops and closes the two streams and resets them to `None`; the shared `PyAudio` engine is terminated only by `main.py` at application shutdown.
- **End conditions:** `conversation_over` is an `asyncio.Event` set either by the session-end callback or by a daemon thread after `input()` returns. The blocked `input()` cannot be cancelled, so it must not run in the default executor, which `asyncio.run` waits for at exit.

## Consequences

### Positive
- Lower event-loop overhead in the microphone callback path.
- Conversation state, audio devices and the optional heuristic can be tested independently.
- One interruption source, with playback reacting to explicit state rather than a polled flag.
- The audio engine can be reused across conversations.

### Trade-offs & Prerequisites
- An in-flight `speaker.write()` finishes before playback halts, so silence begins at the next 2048-byte boundary (~43 ms at 24 kHz).
- The local loudness heuristic needs headsets or echo cancellation; it stays off by default.
- PyAudio requires a working PortAudio installation on the host.
