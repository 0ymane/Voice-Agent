# 0002. Assistant session and Nova Sonic events

- **Status:** Accepted
- **Scope:** `my_hotel_voice_agent/assistant/` (`nova_sonic_events.py`, `assistant_persona.py`, `assistant_session.py`)
- **Supersedes:** `hotel_agent.py:324-1038` (`BedrockStreamManager`)

## Decision

Replace the `BedrockStreamManager` class with three modules and use composition instead of inheritance:

- `nova_sonic_events.py` builds and parses Nova Sonic JSON events. It has no hotel or conversation dependencies.
- `assistant_persona.py` holds the `AssistantPersona` dataclass and the `tool()` schema helper. It has no hotel dependencies.
- `assistant_session.py` owns the live bidirectional stream, event routing, interruption signalling and tool-call correlation.

Hotel instructions and tool schemas live in `front_desk/hotel_persona.py`, and the conversation lives in `conversation/`. The dependency direction is: `front_desk` and `conversation` depend on `assistant`; `assistant` depends on neither. `main.py` is the only module that knows every part.

The session receives its persona, tool processor and audio queue through its constructor, and reports events through `when_caller_interrupts()` and `when_session_ends()` callbacks.

## Context

`BedrockStreamManager` (`hotel_agent.py:324-1038`) combined event templates, tool schemas, the system prompt, client construction, stream I/O, response parsing, tool bookkeeping and shutdown in one class. Subclassing it would inherit all of those decisions:

- The system prompt and tool JSON were embedded in the transport class, so a hotel change required touching streaming code.
- Events were built by interpolating values into `%s` JSON templates; quotes or newlines in content could produce invalid JSON.
- It created its own `ToolProcessor()` with hard-coded DynamoDB tables, so tests could not inject a fake.
- `toolUseId`, `toolName` and `toolUseContent` were single instance fields, so overlapping tool calls overwrote each other.
- Barge-in was detected by the literal substring `'{ "interrupted" : true }' in text_content` and exposed as a `barge_in` flag that the audio layer had to poll.
- `send_raw_event()` swallowed failures at debug level, leaving callers sending into a dead stream.
- `is_active` was toggled manually and there was no guaranteed cleanup if opening the stream failed.

The replacement makes these choices:

- **Serializable events:** `events._event()` uses `json.dumps`, so all payloads are escaped. Helpers produce session, prompt, content, audio, tool and end events. Interruption text is parsed by `events.is_interruption_signal()` rather than matched as a literal string.
- **Injected persona and processor:** `AssistantSession(persona, tool_processor, assistant_audio_queue, ...)` takes everything it needs. Tests can supply fakes.
- **Explicit lifecycle:** `open()` / `close()` are wrapped in `async with`; a failure during opening closes the partially opened stream. `close()` stops tool calls, sends `promptEnd` and `sessionEnd`, closes the input stream and waits briefly for the server to end the stream instead of cancelling the listener mid-read.
- **Failure signalling:** `_send()` reports send errors through `_lose_session()`, which invokes the `when_session_ends()` callback once. `main.py` wires it to `VoiceConversation.register_session_ended()`.
- **Event dispatch by name:** `_react_to()` looks up each event in a `_reactions` table instead of a long `if/elif` chain.
- **Interruptions as a callback:** `when_caller_interrupts()` is wired in `main.py` to `VoiceConversation.register_interruption()`, so the conversation reacts to state rather than polling a flag. There is a single interruption path; the duplicate `assistant_event_handler.py` was deleted.
- **Concurrent tools:** `toolUse` is stored by `contentId` and matched with its `contentEnd`; tasks live in a set with a done callback that logs crashes.
- **Pure timing:** `diagnostics.clock` is a decorator with no import side effects. `main.py` calls `setup_logging()` explicitly at startup, so importing the package does not reconfigure logging in tests or embedding code.
- **Single configuration:** `settings.py` holds region, model id and table names, read from the environment with defaults; empty strings fall back to defaults just like missing variables. `main.py` calls `load_dotenv()` before reading them.
- **Credentials at the source:** `check_credentials()` lives beside the resolver in `assistant_session.py` and runs in `AssistantSession.open()`. It rejects blank keys and mentions `AWS_SESSION_TOKEN`, which the resolver reads but does not require. The check stays next to the resolver so changing resolvers does not leave a stale check in `main.py`.
- **Wiring before opening:** `main.py` constructs the session and conversation, registers both callbacks, and only then enters `async with session`. A stream that fails immediately can therefore notify the conversation.
- **Pinned SDK:** `pyproject.toml` constrains `aws-sdk-bedrock-runtime` and `smithy-aws-core`, because the `EnvironmentCredentialsResolver` import path has moved between releases.

## Consequences

### Positive
- Changing the hotel persona, the wire format or the conversation each touches one package.
- No malformed JSON from interpolated content; no shared tool-call identity fields.
- Tests can construct a session with a fake stream and no AWS credentials.
- Dropped sessions and send failures reach the conversation instead of being hidden in debug logs.
- `async with` guarantees cleanup, including on failed opens.

### Trade-offs & Prerequisites
- The SDK imports are version-sensitive: newer releases rename `BedrockRuntimeClient` / `Config` to async types. Keep the pins in `pyproject.toml`; update code and pins together.
- A live smoke test still needs AWS credentials in the environment for `EnvironmentCredentialsResolver`.
- `main.py` must register both callbacks; forgetting either silently disables that reaction.
- `hotel_agent.py` remains as the predecessor reference only; nothing in `my_hotel_voice_agent` imports it.
