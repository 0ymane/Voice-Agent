import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from my_hotel_voice_agent.assistant import nova_sonic_events as events
from my_hotel_voice_agent.assistant.assistant_session import AssistantSession


class FakeInputStream:
    def __init__(self, fail=False):
        self.sent = []
        self.closed = False
        self.fail = fail

    async def send(self, chunk):
        if self.fail:
            raise OSError("stream is gone")
        event = json.loads(chunk.value.bytes_.decode("utf-8"))
        self.sent.append(event)

    async def close(self):
        self.closed = True


class FakeReceiver:
    def __init__(self, messages, gate=None):
        self.messages = list(messages)
        self.gate = gate
        self.received = []

    async def receive(self):
        if self.gate is not None:
            await self.gate.wait()
        if not self.messages:
            return None
        message = self.messages.pop(0)
        self.received.append(message)
        return message


class FakeStream:
    def __init__(self, fail=False, messages=None, gate=None):
        self.input_stream = FakeInputStream(fail)
        self.receiver = FakeReceiver(messages or [], gate)

    async def await_output(self):
        return (None, self.receiver)


class FakeRecorder:
    def __init__(self):
        self.events = []

    def record(self, kind, **details):
        self.events.append((kind, details))


def make_session(stream=None):
    session = AssistantSession(None, None, asyncio.Queue())
    session.prompt_name = "prompt"
    session.stream = stream or FakeStream()
    session.is_open = True
    return session


def event_names(stream):
    return [next(iter(event["event"])) for event in stream.input_stream.sent]


def text_message(text):
    payload = json.dumps({"event": {"textOutput": {"content": text}}}).encode("utf-8")
    return SimpleNamespace(value=SimpleNamespace(bytes_=payload))


def test_open_checks_credentials_before_creating_a_stream(monkeypatch):
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    session = AssistantSession(None, None, asyncio.Queue())
    started = []

    async def fail_if_stream_is_created():
        started.append(True)

    monkeypatch.setattr(AssistantSession, "_open_stream", fail_if_stream_is_created)

    with pytest.raises(RuntimeError, match="AWS_ACCESS_KEY_ID"):
        asyncio.run(session.open())

    assert started == []
    assert session.stream is None


def test_close_sends_end_events_and_closes_input_stream():
    stream = FakeStream()
    session = make_session(stream)

    asyncio.run(session.close())

    assert event_names(stream) == ["promptEnd", "sessionEnd"]
    assert stream.input_stream.closed is True
    assert session.stream is None
    assert session.is_open is False


def test_send_failure_reports_session_lost_once():
    stream = FakeStream(fail=True)
    session = make_session(stream)
    session.is_hearing_caller = True
    endings = []
    session.when_session_ends(lambda: endings.append(True))

    asyncio.run(session.hear(b"caller audio"))
    asyncio.run(session.hear(b"more audio"))

    assert endings == [True]
    assert session.is_open is False


def test_close_waits_for_the_listener_and_cancels_only_after_timeout():
    async def finishes_on_its_own():
        session = make_session()
        finished = []

        async def listener():
            await asyncio.sleep(0.01)
            finished.append(True)

        session.listening_task = asyncio.create_task(listener())
        await session.close()
        assert finished == [True]
        assert session.listening_task is None

    async def cancels_after_patience():
        session = make_session()
        cancelled = []

        async def listener():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        session.listening_task = asyncio.create_task(listener())
        await asyncio.sleep(0)
        await session._let_assistant_finish(0.01)
        assert cancelled == [True]

    asyncio.run(finishes_on_its_own())
    asyncio.run(cancels_after_patience())


def test_close_waits_until_the_listener_sees_end_of_stream():
    gate = asyncio.Event()
    message = text_message("still speaking")
    stream = FakeStream(messages=[message], gate=gate)
    session = make_session(stream)

    async def run():
        session.listening_task = asyncio.create_task(session._listen_to_assistant())
        await asyncio.sleep(0)
        close_task = asyncio.create_task(session.close())
        await asyncio.sleep(0)
        assert not close_task.done()
        gate.set()
        await close_task

    asyncio.run(run())

    assert stream.receiver.received == [message]
    assert session.listening_task is None
    assert session.stream is None


def test_tool_calls_arriving_while_closing_create_no_task():
    session = make_session()
    session.is_closing = True
    tool_use = {"toolName": "lookup", "toolUseId": "id", "contentId": "content"}

    session._react_to(json.dumps({"event": {"toolUse": tool_use}}).encode("utf-8"))
    session._react_to(
        json.dumps(
            {"event": {"contentEnd": {"contentId": "content", "type": "TOOL"}}}
        ).encode("utf-8")
    )

    assert session.tool_calls_in_progress == set()


def test_tool_call_without_an_id_does_not_crash_or_reply():
    session = make_session()

    asyncio.run(session._carry_out_tool_call({"toolName": "lookup"}))


def test_tool_call_without_a_name_still_delivers_an_error(monkeypatch):
    class FakeProcessor:
        async def process_tool_async(self, tool_name, tool_use):
            assert tool_name == "unknown"
            raise KeyError("toolName")

    session = make_session()
    session.tool_processor = FakeProcessor()
    delivered = []

    async def record(tool_use_id, result):
        delivered.append((tool_use_id, result))

    monkeypatch.setattr(session, "_deliver_tool_result", record)

    asyncio.run(session._carry_out_tool_call({"toolUseId": "id"}))

    assert len(delivered) == 1
    assert delivered[0][0] == "id"
    assert "error" in delivered[0][1]


def test_cancelling_open_mid_send_closes_the_stream(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    persona = SimpleNamespace(tools=[], voice_id="voice", instructions="")
    session = AssistantSession(persona, None, asyncio.Queue())
    stream = FakeStream()

    async def fake_open_stream():
        session.stream = stream

    real_send = session._send

    async def cancel_on_session_start(event_json, quiet=False):
        if "sessionStart" in event_json:
            raise asyncio.CancelledError
        return await real_send(event_json, quiet=quiet)

    monkeypatch.setattr(session, "_open_stream", fake_open_stream)
    monkeypatch.setattr(session, "_send", cancel_on_session_start)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(session.open())

    assert stream.input_stream.closed is True
    assert session.stream is None


def test_hearing_does_not_start_if_the_event_was_not_sent():
    session = make_session(FakeStream(fail=True))

    asyncio.run(session.start_hearing_caller())

    assert session.is_hearing_caller is False


def test_transcript_is_hidden_unless_enabled(capsys):
    session = make_session()
    session.current_speaker_role = events.USER
    payload = json.dumps({"event": {"textOutput": {"content": "Alice 1990-01-02"}}}).encode()

    session._react_to(payload)

    assert "Alice" not in capsys.readouterr().out


def test_transcript_prints_when_enabled(capsys):
    session = make_session()
    session.current_speaker_role = events.USER
    session.show_transcript = True
    payload = json.dumps({"event": {"textOutput": {"content": "Alice 1990-01-02"}}}).encode()

    session._react_to(payload)

    assert "User: Alice 1990-01-02" in capsys.readouterr().out


def test_recorder_sees_user_assistant_interrupt_and_tool_calls(capsys):
    session = make_session()
    recorder = FakeRecorder()
    session.recorder = recorder

    class FakeProcessor:
        async def process_tool_async(self, tool_name, tool_use):
            return {
                "success": True,
                "message": "secret guest data",
                "updatedReservation": {"balanceDue": "240.50"},
            }

    session.tool_processor = FakeProcessor()
    session.current_speaker_role = events.USER
    session._react_to(json.dumps({"event": {"textOutput": {"content": "Alice"}}}).encode())

    signal = json.dumps({"interrupted": True})
    session._react_to(
        json.dumps({"event": {"textOutput": {"content": signal}}}).encode("utf-8")
    )

    session.current_speaker_role = events.ASSISTANT
    session.current_content_is_speculative = True
    session._react_to(json.dumps({"event": {"textOutput": {"content": "Hello"}}}).encode())

    asyncio.run(session._carry_out_tool_call({
        "toolName": "lookup",
        "toolUseId": "id",
    }))

    assert recorder.events == [
        ("user", {"text": "Alice"}),
        ("interruption", {}),
        ("assistant", {"text": "Hello"}),
        ("tool_call", {"name": "lookup", "failed": False}),
    ]
    assert "Alice" not in capsys.readouterr().out


def test_tool_result_serializes_values_that_are_not_json_native():
    event = json.loads(events.tool_result("prompt", "content", {"balance": Decimal("12.50")}))

    assert event["event"]["toolResult"]["content"] == '{"balance": "12.50"}'


def test_interruption_signal_is_reported_to_conversation():
    session = make_session()
    interruptions = []
    session.when_caller_interrupts(lambda: interruptions.append(True))
    signal = json.dumps({"interrupted": True})
    message = json.dumps({"event": {"textOutput": {"content": signal}}}).encode("utf-8")

    session._react_to(message)
    session._react_to(json.dumps({"event": {"textOutput": {"content": "hello"}}}).encode())

    assert interruptions == [True]
