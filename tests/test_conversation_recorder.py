import json

from my_hotel_voice_agent.assistant.conversation_recorder import ConversationRecorder


def test_recorder_writes_one_json_line_per_event(tmp_path, caplog):
    path = tmp_path / "nested" / "call.jsonl"
    recorder = ConversationRecorder(path)

    recorder.record("user", text="مرحبا, café")
    recorder.record("tool_call", name="lookup", failed=False)
    recorder.close()
    recorder.record("user", text="after close")

    lines = path.read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in lines]

    assert len(events) == 2
    assert [event["kind"] for event in events] == ["user", "tool_call"]
    assert events[0]["text"] == "مرحبا, café"
    assert events[1]["name"] == "lookup"
    assert events[1]["failed"] is False
    assert all("time" in event for event in events)
    assert "Could not write to the transcript file" in caplog.text


def test_for_new_call_uses_the_given_directory(tmp_path):
    recorder = ConversationRecorder.for_new_call(tmp_path)
    path = recorder.path
    recorder.close()

    assert path.parent == tmp_path
    assert path.name.endswith(".jsonl")
