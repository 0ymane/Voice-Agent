import asyncio
import builtins
import contextlib
import logging
import threading
import time
import types
from pathlib import Path

import pytest

from my_hotel_voice_agent import main as app_main
from my_hotel_voice_agent.assistant.assistant_session import check_credentials
from my_hotel_voice_agent.conversation.voice_conversation import VoiceConversation
from my_hotel_voice_agent.front_desk.hotel_books import GUEST_NAME_INDEX
from my_hotel_voice_agent.settings import (
    DEFAULT_GUESTS_TABLE,
    DEFAULT_MODEL_ID,
    DEFAULT_REGION,
    DEFAULT_RESERVATIONS_TABLE,
    DEFAULT_TRANSCRIPT_DIR,
    Settings,
    StartupError,
)


def usable_index(**overrides):
    index = {
        "IndexName": GUEST_NAME_INDEX,
        "IndexStatus": "ACTIVE",
        "KeySchema": [{"AttributeName": "guestName", "KeyType": "HASH"}],
        "Projection": {"ProjectionType": "ALL"},
    }
    index.update(overrides)
    return index


def test_callbacks_are_registered_before_session_opens(monkeypatch):
    events = []

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        def when_caller_interrupts(self, callback):
            events.append("interrupt")

        def when_session_ends(self, callback):
            events.append("ended")

        async def __aenter__(self):
            events.append("open")
            return self

        async def __aexit__(self, *exc_info):
            events.append("close")

    class FakeConversation:
        def __init__(self, *args):
            pass

        def register_interruption(self):
            pass

        def register_session_ended(self):
            pass

        async def start_conversation(self):
            events.append("start")

    monkeypatch.setattr(app_main, "AssistantSession", FakeSession)
    monkeypatch.setattr(app_main, "VoiceConversation", FakeConversation)
    settings = Settings("us-east-1", "guests", "reservations", "model")

    asyncio.run(app_main.serve_one_call(object(), object(), object(), settings))

    assert events == ["interrupt", "ended", "open", "start", "close"]


def test_session_loss_wakes_the_conversation(monkeypatch):
    enter_released = threading.Event()
    monkeypatch.setattr(builtins, "input", lambda: enter_released.wait(1))
    conversation = VoiceConversation(None, asyncio.Queue(), asyncio.Queue(), None)

    async def run():
        asyncio.get_running_loop().call_later(0.01, conversation.register_session_ended)
        await asyncio.wait_for(conversation.wait_for_caller_to_hang_up(), timeout=0.5)

    try:
        asyncio.run(run())
    finally:
        enter_released.set()


def test_bedrock_requires_environment_credentials(monkeypatch):
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)

    with pytest.raises(StartupError) as error:
        check_credentials()

    assert "AWS_ACCESS_KEY_ID" in str(error.value)
    assert "AWS_SESSION_TOKEN" in str(error.value)
    assert "ignores profiles, SSO" in str(error.value)


def test_credentials_pass_without_a_session_token(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)

    check_credentials()


def test_blank_credentials_are_rejected(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")

    with pytest.raises(StartupError, match="AWS_ACCESS_KEY_ID"):
        check_credentials()


def test_empty_environment_variables_use_defaults(monkeypatch):
    for name in (
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
        "HOTEL_GUESTS_TABLE",
        "HOTEL_RESERVATIONS_TABLE",
        "NOVA_MODEL_ID",
        "SHOW_TRANSCRIPT",
        "SAVE_TRANSCRIPT",
        "TRANSCRIPT_DIR",
    ):
        monkeypatch.setenv(name, "")

    assert Settings.from_env() == Settings(
        DEFAULT_REGION,
        DEFAULT_GUESTS_TABLE,
        DEFAULT_RESERVATIONS_TABLE,
        DEFAULT_MODEL_ID,
    )


def test_show_transcript_can_come_from_the_environment_or_the_cli(monkeypatch):
    monkeypatch.delenv("SHOW_TRANSCRIPT", raising=False)
    assert Settings.from_env().show_transcript is False
    assert Settings.from_env(show_transcript=True).show_transcript is True

    monkeypatch.setenv("SHOW_TRANSCRIPT", "1")
    assert Settings.from_env().show_transcript is True


def test_save_transcript_can_come_from_the_environment_or_the_cli(monkeypatch):
    monkeypatch.delenv("SAVE_TRANSCRIPT", raising=False)
    monkeypatch.delenv("TRANSCRIPT_DIR", raising=False)
    assert Settings.from_env().save_transcript is False
    assert Settings.from_env(save_transcript=True).save_transcript is True
    assert Settings.from_env().transcript_dir == DEFAULT_TRANSCRIPT_DIR

    monkeypatch.setenv("SAVE_TRANSCRIPT", "yes")
    monkeypatch.setenv("TRANSCRIPT_DIR", "call-logs")
    settings = Settings.from_env()

    assert settings.save_transcript is True
    assert settings.transcript_dir == Path("call-logs")


def test_save_transcript_wires_and_closes_a_recorder(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=app_main.logger.name)
    events = []

    class FakeRecorder:
        def __init__(self, path):
            self.path = path
            self.closed = False

        @classmethod
        def for_new_call(cls, directory):
            events.append(("created", directory))
            return cls(directory / "call.jsonl")

        def close(self):
            self.closed = True
            events.append(("closed", self))

    class FakeSession:
        def __init__(self, *args, **kwargs):
            events.append(("session", kwargs.get("recorder")))

        def when_caller_interrupts(self, callback):
            pass

        def when_session_ends(self, callback):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            pass

    class FakeConversation:
        def __init__(self, *args):
            pass

        def register_interruption(self):
            pass

        def register_session_ended(self):
            pass

        async def start_conversation(self):
            pass

    monkeypatch.setattr(app_main, "AssistantSession", FakeSession)
    monkeypatch.setattr(app_main, "VoiceConversation", FakeConversation)
    monkeypatch.setattr(app_main, "ConversationRecorder", FakeRecorder)
    settings = Settings(
        "us-east-1",
        "guests",
        "reservations",
        "model",
        save_transcript=True,
        transcript_dir=tmp_path,
    )

    asyncio.run(app_main.serve_one_call(object(), object(), object(), settings))

    assert events[0] == ("created", tmp_path)
    recorder = events[1][1]
    assert isinstance(recorder, FakeRecorder)
    assert events[-1] == ("closed", recorder)
    assert recorder.closed is True
    assert f"Saving transcript to {tmp_path.resolve() / 'call.jsonl'}" in caplog.text


def test_entry_point_reports_startup_errors(monkeypatch):
    def fail(*args, **kwargs):
        raise StartupError("missing credentials")

    monkeypatch.setattr(app_main, "main", fail)
    monkeypatch.setattr(
        app_main.argparse.ArgumentParser,
        "parse_args",
        lambda self: types.SimpleNamespace(
            show_transcript=False,
            save_transcript=False,
            debug=False,
        ),
    )

    with pytest.raises(SystemExit, match="Startup failed: missing credentials"):
        app_main.cli()


def test_table_access_is_checked_at_startup(monkeypatch):
    class FakeTable:
        name = "guests"

        def load(self):
            raise OSError("no describe permission")

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setattr(app_main, "load_dotenv", lambda: None)
    monkeypatch.setattr(app_main, "setup_logging", lambda **kwargs: None)
    monkeypatch.setattr(
        app_main.boto3,
        "resource",
        lambda *args, **kwargs: types.SimpleNamespace(Table=lambda name: FakeTable()),
        raising=False,
    )

    with pytest.raises(StartupError, match="Cannot read DynamoDB table 'guests'"):
        asyncio.run(app_main.main())


def test_main_checks_credentials_before_tables(monkeypatch):
    calls = []
    monkeypatch.setattr(app_main, "load_dotenv", lambda: calls.append("dotenv"))
    monkeypatch.setattr(app_main, "check_credentials", lambda: calls.append("credentials"))
    monkeypatch.setattr(app_main, "setup_logging", lambda **kwargs: calls.append("logging"))

    def fail_resource(*args, **kwargs):
        calls.append("resource")
        raise StartupError("stop here")

    monkeypatch.setattr(app_main.boto3, "resource", fail_resource, raising=False)

    with pytest.raises(StartupError, match="stop here"):
        asyncio.run(app_main.main())

    assert calls == ["dotenv", "credentials", "logging", "resource"]


def test_check_tables_requires_the_guest_name_index():
    class FakeTable:
        def __init__(self, name, indexes):
            self.name = name
            self.global_secondary_indexes = indexes
            self.loaded = False

        def load(self):
            self.loaded = True

    table = FakeTable("reservations", [usable_index(IndexName="other-index")])

    with pytest.raises(StartupError, match=f"has no index '{GUEST_NAME_INDEX}'"):
        app_main.check_tables(table, required_index=(table, GUEST_NAME_INDEX))

    assert table.loaded


def test_check_tables_requires_an_active_index():
    class FakeTable:
        name = "reservations"
        global_secondary_indexes = [usable_index(IndexStatus="CREATING")]

        def load(self):
            pass

    table = FakeTable()

    with pytest.raises(StartupError, match="is not active yet"):
        app_main.check_tables(table, required_index=(table, GUEST_NAME_INDEX))


def test_check_tables_requires_guest_name_partition_key():
    class FakeTable:
        name = "reservations"
        global_secondary_indexes = [
            usable_index(KeySchema=[{"AttributeName": "other", "KeyType": "HASH"}])
        ]

        def load(self):
            pass

    table = FakeTable()

    with pytest.raises(StartupError, match="must partition by 'guestName'"):
        app_main.check_tables(table, required_index=(table, GUEST_NAME_INDEX))


def test_check_tables_requires_all_index_projection():
    class FakeTable:
        name = "reservations"
        global_secondary_indexes = [usable_index(Projection={"ProjectionType": "KEYS_ONLY"})]

        def load(self):
            pass

    table = FakeTable()

    with pytest.raises(StartupError, match="must project all attributes"):
        app_main.check_tables(table, required_index=(table, GUEST_NAME_INDEX))


def test_end_conversation_waits_for_a_speaker_write_before_closing():
    write_started = threading.Event()
    write_finished = threading.Event()

    class FakeSpeaker:
        def __init__(self):
            self.closed = False

        def write(self, data):
            write_started.set()
            time.sleep(0.05)
            write_finished.set()

        def stop_stream(self):
            pass

        def close(self):
            assert write_finished.is_set()
            self.closed = True

    class FakeAudioEngine:
        def open(self, **kwargs):
            return FakeSpeaker()

    conversation = VoiceConversation(None, asyncio.Queue(), asyncio.Queue(), FakeAudioEngine())
    speaker = conversation.open_speaker()

    async def run():
        playback = asyncio.create_task(conversation.speak(b"x" * 2048))
        assert await asyncio.to_thread(write_started.wait, 1)
        playback.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await playback
        await conversation.end_conversation()

    asyncio.run(run())
    assert speaker.closed is True


def test_closed_stdin_ends_the_conversation(monkeypatch):
    def closed_input():
        raise EOFError

    monkeypatch.setattr(builtins, "input", closed_input)
    conversation = VoiceConversation(None, asyncio.Queue(), asyncio.Queue(), None)

    asyncio.run(asyncio.wait_for(conversation.wait_for_caller_to_hang_up(), timeout=0.5))
