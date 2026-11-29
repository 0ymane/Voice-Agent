import asyncio
import json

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


class FakeStream:
    def __init__(self, fail=False):
        self.input_stream = FakeInputStream(fail)


def make_session(stream=None):
    session = AssistantSession(None, None, asyncio.Queue())
    session.prompt_name = "prompt"
    session.stream = stream or FakeStream()
    session.is_open = True
    return session


def event_names(stream):
    return [next(iter(event["event"])) for event in stream.input_stream.sent]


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


def test_interruption_signal_is_reported_to_conversation():
    session = make_session()
    interruptions = []
    session.when_caller_interrupts(lambda: interruptions.append(True))
    signal = json.dumps({"interrupted": True})
    message = json.dumps({"event": {"textOutput": {"content": signal}}}).encode("utf-8")

    session._react_to(message)
    session._react_to(json.dumps({"event": {"textOutput": {"content": "hello"}}}).encode())

    assert interruptions == [True]
