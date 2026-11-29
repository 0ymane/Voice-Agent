# Architecture Decision Record: `VoiceConversationStreamer`

- **Status:** Accepted (supersedes `AudioStremerADR.md`)
- **Scope:** `my_hotel_voice_agent/VoiceConversationStreamer/`
  - `VoiceConversation.py` (`VoiceConversation`, `stop_worker`)
  - `assistant_event_handler.py` (`AssistantEventHandler`)
  - `local_interruption_detector.py` (`LocalLoudnessInterruption`)

---

## Context

The previous `AudioStreamer` implementation and its 7-line note (`AudioStremerADR.md`) only described an earlier refactoring of microphone capture and no longer reflected the current design:

1. **Obsolete diagram:** `AudioStremerADR.md` still depicted the old `asyncio.run_coroutine_threadsafe()` + `process_mic_audio_chunk()` middleman pattern that had already been replaced.
2. **Mixed responsibilities:** Audio device ownership, stream lifecycle, Nova Sonic output parsing, and interruption detection were coupled inside a single class using low-level stream terminology (`barge_in`, `shut_up`, `output_stream`).
3. **Echo-prone interruption handling:** Relying on local microphone loudness alone causes false interruptions when assistant audio from speakers bleeds into the microphone.

The module was refactored into the `VoiceConversationStreamer` package to separate conversation orchestration, Nova Sonic event handling, and optional local interruption detection.

---

## Decisions

### 1. Package Split and Ubiquitous Domain Language

Split the streaming layer into three focused modules and standardized terminology around the conversation domain (`caller`, `assistant`, `caller audio`, `assistant audio`, `listening`, `speaking`, `interruption`, `fall silent`):

- **`VoiceConversation` (`VoiceConversation.py`):** Owns conversation state (`is_conversation_active`, `is_listening`, `is_speaking`, `caller_interrupted`), PyAudio streams (`microphone`, `speaker`), and background asyncio tasks.
- **`AssistantEventHandler` (`assistant_event_handler.py`):** Translates Nova Sonic output events into conversation reactions (`register_interruption()`).
- **`LocalLoudnessInterruption` (`local_interruption_detector.py`):** Optional, experimental RMS loudness detector, kept isolated from core state management.

### 2. Zero-Coroutine PortAudio-to-Asyncio Bridge (`call_soon_threadsafe`)

PyAudio invokes `on_caller_audio_captured()` on a PortAudio C thread roughly 15.6 times per second (`16000 Hz / 1024 frames`).

- **Before (documented in old ADR):** `asyncio.run_coroutine_threadsafe()` scheduled a coroutine (`process_mic_audio_chunk()`) on every audio buffer, creating ~16 coroutine/Task objects per second just to enqueue bytes.
- **Now:** When `self.is_listening and caller_audio`, `on_caller_audio_captured()` calls:
  ```python
  self.event_loop.call_soon_threadsafe(
      self.caller_audio_queue.put_nowait, caller_audio
  )
  ```
  This schedules `put_nowait` directly on the event loop without spawning per-chunk tasks. `self.event_loop` is captured via `asyncio.get_running_loop()` inside `start_conversation()`.

### 3. Dependency Injection and External `PyAudio` Ownership

`VoiceConversation` receives `assistant_session`, `caller_audio_queue`, `assistant_audio_queue`, `audio_engine: pyaudio.PyAudio`, and an optional `local_interruption_heuristic` via `__init__`:

- `VoiceConversation` does **not** instantiate or terminate `audio_engine`; it is owned by the application.
- `release_audio_devices()` stops and closes only this conversation's `microphone` and `speaker` streams and resets them to `None`, leaving `audio_engine` alive across conversations.

### 4. Concurrent Worker Architecture & Non-Blocking Playback

`start_conversation()` orchestrates the session lifecycle:

1. Marks `is_conversation_active = True` and records `self.event_loop`.
2. Sends audio content start (`announce_caller_audio_start()`).
3. Opens and starts the 16 kHz / 16-bit mono `microphone` stream (`start_listening_to_caller()`).
4. Spawns two background `asyncio.Task` workers:
   - **`caller_audio_sender_worker` (`send_caller_audio()`):** Drains `caller_audio_queue`, optionally runs `local_interruption_heuristic.inspect_caller_audio(...)`, and forwards audio via `assistant_session.send_audio_chunk(caller_audio)`.
   - **`assistant_response_playback_worker` (`play_assistant_responses()`):** Polls `assistant_audio_queue.get()` with a `0.1s` timeout (`ASSISTANT_AUDIO_WAIT_SECONDS`) and plays 24 kHz / 16-bit mono PCM in `SPEAKER_SLICE_SIZE` (`1024 * 2 = 2048` bytes) slices via `loop.run_in_executor(None, speaker.write, audio_slice)`.
5. Waits for hang-up (`wait_for_caller_to_hang_up()` via `run_in_executor(None, input)`) and calls `end_conversation()`, which triggers `fall_silent()`, cancels both workers via `stop_worker()` (suppressing `asyncio.CancelledError`), and calls `release_audio_devices()`.

Offloading `speaker.write` per slice keeps the event loop responsive to incoming mic chunks and interruption events, while the `0.1s` queue wait timeout ensures playback loops re-check `is_conversation_active` and `caller_is_interrupting()`.

### 5. Nova Sonic as Interruption Source of Truth

`VoiceConversation` does not decide when an interruption happened; it only stores and acts on the state:

- **Primary source (`AssistantEventHandler`):** `on_assistant_output_event(event)` checks `_is_interruption_event(event)` for Nova Sonic `textOutput` events whose JSON `content` contains `{"interrupted": true}`, then calls `voice_conversation.register_interruption()`.
- **Reaction (`fall_silent()`):** When `caller_is_interrupting()` is observed in `play_assistant_responses()` or between slices in `speak()`, `handle_caller_interruption()` -> `fall_silent()` resets `caller_interrupted = False`, `is_speaking = False`, and drains all unplayed buffers from `assistant_audio_queue` via `discard_pending_assistant_audio()`.
- **Optional local heuristic (`LocalLoudnessInterruption`):** Disabled by default (`is_enabled=False`, `loudness_threshold=2000` RMS, `loud_buffers_required=3` ~190 ms). It is intended only as an optional experiment when speaker echo is controlled (e.g., headsets), because speaker bleed into the mic causes false positives.

---

## Flow Overview

```text
Caller Mic (16 kHz, 16-bit mono PCM, 1024 frames/buffer)
  └─[PortAudio C-Thread]──▶ on_caller_audio_captured()
        └─ event_loop.call_soon_threadsafe(caller_audio_queue.put_nowait, caller_audio)
              └─[Event Loop]──▶ send_caller_audio()
                    ├─ (optional) local_interruption_heuristic.inspect_caller_audio()
                    └─▶ assistant_session.send_audio_chunk(caller_audio) ──▶ Nova Sonic

Nova Sonic Output Events
  ├─ textOutput {"interrupted": true}
  │     └─▶ AssistantEventHandler.on_assistant_output_event()
  │           └─▶ VoiceConversation.register_interruption()
  │                 └─▶ play_assistant_responses() / speak() ──▶ fall_silent()
  │                       └─ drains assistant_audio_queue & stops playback
  └─ assistant_audio_queue (24 kHz, 16-bit mono PCM)
        └─▶ play_assistant_responses() ──▶ speak()
              └─ 2048-byte slices via loop.run_in_executor(None, speaker.write, slice)
```

---

## Consequences

### Positive
- **Lower event-loop overhead:** Eliminates per-buffer coroutine/Task creation in the PortAudio callback path.
- **Clear separation of concerns:** Conversation state, Nova Sonic protocol parsing, and local audio heuristics can evolve and be tested independently.
- **Responsive interruption:** Slice-based `run_in_executor` playback stops at the next 2048-byte boundary (~42.7 ms at 24 kHz) and discards queued audio immediately.
- **Reusable audio engine:** Externalizing `pyaudio.PyAudio` allows multiple conversations to share one engine instance.

### Trade-offs & Current Notes
- `speak()` checks `caller_is_interrupting()` between 2048-byte slices, so an in-flight `speaker.write()` call finishes before playback halts.
- `LocalLoudnessInterruption` requires headsets or echo cancellation to avoid speaker-bleed false triggers and should remain disabled by default.

