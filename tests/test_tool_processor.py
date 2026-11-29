import asyncio
import threading
import time

import pytest

from my_hotel_voice_agent.front_desk.tool_processor import ToolProcessor, read_request


class FakeFrontDesk:
    def __init__(self):
        self.active = 0
        self.max_active = 0
        self.guard = threading.Lock()

    def _work(self, request):
        with self.guard:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        time.sleep(0.01)
        with self.guard:
            self.active -= 1
        return {"ok": True}

    def check_guest_profile(self, request):
        return self._work(request)

    def check_reservation_status(self, request):
        return self._work(request)

    def update_reservation(self, request):
        return self._work(request)


def test_concurrent_tool_calls_are_serialized():
    front_desk = FakeFrontDesk()
    processor = ToolProcessor(front_desk)

    async def run():
        return await asyncio.gather(
            processor.process_tool_async("checkGuestProfileTool", {}),
            processor.process_tool_async("checkReservationStatusTool", {}),
        )

    results = asyncio.run(run())

    assert results == [{"ok": True}, {"ok": True}]
    assert front_desk.max_active == 1


@pytest.mark.parametrize(
    "content",
    [["guest"], "guest", '["guest"]', '"guest"', "not json", None],
)
def test_read_request_returns_a_dict_or_nothing(content):
    assert read_request({"content": content}) == {}
    assert read_request(content) == {}


def test_read_request_accepts_a_json_object():
    assert read_request({"content": '{"guestName": "Alice"}'}) == {"guestName": "Alice"}
