from datetime import date
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError

from my_hotel_voice_agent.front_desk.front_desk import FrontDesk, ToolRequestError, as_flag
from my_hotel_voice_agent.front_desk.hotel_books import GuestBook, ReservationBook
from my_hotel_voice_agent.front_desk.hotel_persona import HOTEL_FRONT_DESK_PERSONA
from my_hotel_voice_agent.front_desk.tool_processor import ToolProcessor


class FakeGuestTable:
    def __init__(self, guests):
        self.guests = guests

    def get_item(self, Key):
        return {"Item": self.guests.get(Key["guestName"])}


class FakeReservationTable:
    def __init__(self, reservations):
        self.items = {item["reservationId"]: item for item in reservations}
        self.query_count = 0

    def get_item(self, Key):
        return {"Item": self.items.get(Key["reservationId"])}

    def query(self, IndexName, KeyConditionExpression, ExclusiveStartKey=None):
        assert IndexName == "guest-name-index"
        self.query_count += 1
        if isinstance(KeyConditionExpression, tuple):
            key_name, guest_name = KeyConditionExpression
        else:
            key, guest_name = KeyConditionExpression.get_expression()["values"]
            key_name = key.name
        assert key_name == "guestName"
        matches = [
            item.copy()
            for item in self.items.values()
            if item["guestName"] == guest_name
        ]
        if ExclusiveStartKey is None and len(matches) > 1:
            return {
                "Items": matches[:1],
                "LastEvaluatedKey": {"reservationId": matches[0]["reservationId"]},
            }
        return {"Items": matches[1:] if ExclusiveStartKey else matches}

    def update_item(self, Key, UpdateExpression, ConditionExpression, ExpressionAttributeValues, ExpressionAttributeNames, ReturnValues):
        reservation = self.items.get(Key["reservationId"])
        status_field = ExpressionAttributeNames["#status"]
        allowed_statuses = {
            value
            for name, value in ExpressionAttributeValues.items()
            if name.startswith(":status")
        }
        if (
            reservation is None
            or reservation["guestName"] != ExpressionAttributeValues[":guest_name"]
            or reservation.get("allowVoiceAgentChanges") is not True
            or reservation.get(status_field) not in allowed_statuses
        ):
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "denied"}},
                "UpdateItem",
            )
        if (
            "size(specialRequests)" in ConditionExpression
            and len(reservation.get("specialRequests", []))
            >= ExpressionAttributeValues[":max_requests"]
        ):
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "denied"}},
                "UpdateItem",
            )

        updated = reservation.copy()
        if "roomType = :room_type" in UpdateExpression:
            updated["roomType"] = ExpressionAttributeValues[":room_type"]
        if "specialRequests = list_append" in UpdateExpression:
            updated["specialRequests"] = [
                *reservation.get("specialRequests", []),
                *ExpressionAttributeValues[":special_request"],
            ]
        self.items[Key["reservationId"]] = updated
        return {"Attributes": updated.copy()}


@pytest.fixture
def reservation_table():
    today = date.today().year + 1
    return FakeReservationTable([
        {
            "reservationId": "RES-1",
            "guestName": "Alice",
            "status": "Confirmed",
            "checkInDate": f"{today}-01-01",
            "checkOutDate": f"{today}-01-05",
            "roomNumber": "101",
            "roomType": "Queen Standard",
            "paymentStatus": "Due",
            "balanceDue": Decimal("12.50"),
            "specialRequests": [],
            "allowVoiceAgentChanges": True,
        },
        {
            "reservationId": "RES-2",
            "guestName": "Alice",
            "status": "CheckedOut",
            "checkInDate": "2020-01-01",
            "checkOutDate": "2020-01-05",
            "roomNumber": "202",
            "roomType": "Suite",
            "paymentStatus": "Paid",
            "balanceDue": Decimal("0.00"),
            "allowVoiceAgentChanges": True,
        },
        {
            "reservationId": "RES-3",
            "guestName": "Bob",
            "status": "Confirmed",
            "checkInDate": f"{today}-02-01",
            "checkOutDate": f"{today}-02-05",
            "roomNumber": "303",
            "roomType": "Queen Standard",
            "paymentStatus": "Paid",
            "balanceDue": Decimal("0.00"),
            "allowVoiceAgentChanges": True,
        },
        {
            "reservationId": "RES-4",
            "guestName": "Alice",
            "status": "Cancelled",
            "checkInDate": f"{today}-03-01",
            "checkOutDate": f"{today}-03-05",
            "roomNumber": "404",
            "roomType": "Suite",
            "paymentStatus": "Refunded",
            "balanceDue": Decimal("0.00"),
            "allowVoiceAgentChanges": True,
        },
        {
            "reservationId": "RES-5",
            "guestName": "Alice",
            "status": "Confirmed",
            "checkInDate": "2020-04-01",
            "checkOutDate": "2020-04-05",
            "roomNumber": "505",
            "roomType": "Queen Standard",
            "paymentStatus": "Paid",
            "balanceDue": Decimal("0.00"),
            "specialRequests": [],
            "allowVoiceAgentChanges": False,
        },
    ])


@pytest.fixture
def guest_book():
    return GuestBook(FakeGuestTable({
        "Alice": {
            "guestName": "Alice",
            "dob": "1990-01-02",
            "loyaltyTier": "Gold",
            "preferredLanguage": "en",
            "preferredBedType": "King",
            "preferredView": "Sea",
            "vipFlag": 1,
            "phoneNumber": "555-0100",
            "email": "alice@example.com",
        },
    }))


@pytest.fixture
def reservation_book(reservation_table):
    return ReservationBook(reservation_table)


@pytest.fixture
def front_desk(guest_book, reservation_book):
    return FrontDesk(guest_book, reservation_book)


def test_verification_shares_only_preferences(front_desk):
    result = front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    assert result == {
        "verified": True,
        "loyaltyTier": "Gold",
        "preferredLanguage": "en",
        "preferredBedType": "King",
        "preferredView": "Sea",
        "vipFlag": True,
    }
    assert front_desk.verified_guest() == "Alice"


def test_unknown_guest_and_wrong_birth_date_look_identical(front_desk):
    unknown = {"guestName": "Nobody", "dateOfBirth": "1990-01-02"}
    wrong_date = {"guestName": "Alice", "dateOfBirth": "2000-01-02"}

    with pytest.raises(ToolRequestError) as unknown_error:
        front_desk.check_guest_profile(unknown)
    with pytest.raises(ToolRequestError) as wrong_error:
        front_desk.check_guest_profile(wrong_date)

    assert str(unknown_error.value) == str(wrong_error.value) == "I couldn't verify that guest."


def test_three_failures_lock_the_session(front_desk):
    bad_request = {"guestName": "Alice", "dateOfBirth": "2000-01-02"}
    for _ in range(3):
        with pytest.raises(ToolRequestError, match="couldn't verify"):
            front_desk.check_guest_profile(bad_request)

    with pytest.raises(ToolRequestError, match="Too many failed attempts"):
        front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})


def test_tools_require_verification_first(front_desk):
    with pytest.raises(ToolRequestError, match="must be verified first"):
        front_desk.check_reservation_status({})
    with pytest.raises(ToolRequestError, match="must be verified first"):
        front_desk.update_reservation({"reservationId": "RES-1", "newRoomType": "Suite"})


def test_reservation_status_uses_all_pages_and_formats_money(front_desk, reservation_table):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    result = front_desk.check_reservation_status({"includePastStays": True})

    assert reservation_table.query_count == 2
    assert result["upcomingReservation"]["reservationId"] == "RES-1"
    assert result["upcomingReservation"]["balanceDue"] == "12.50"
    assert [stay["reservationId"] for stay in result["pastStays"]] == ["RES-2"]
    assert "room 101" in result["message"]


def test_update_rejects_another_guests_reservation(front_desk, reservation_table):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    with pytest.raises(ToolRequestError, match="couldn't verify that reservation"):
        front_desk.update_reservation({"reservationId": "RES-3", "newRoomType": "Suite"})

    assert reservation_table.items["RES-3"]["roomType"] == "Queen Standard"


def test_update_changes_room_and_appends_request(front_desk, reservation_table):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    result = front_desk.update_reservation({
        "reservationId": "RES-1",
        "newRoomType": "King Deluxe",
        "newSpecialRequest": "Feather-free pillows",
    })

    assert result["success"] is True
    assert reservation_table.items["RES-1"]["roomType"] == "King Deluxe"
    assert reservation_table.items["RES-1"]["specialRequests"] == ["Feather-free pillows"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [("false", False), (" false ", False), ("true", True), ("YES", True), ("1", True), (1, True)],
)
def test_as_flag_accepts_string_booleans(value, expected):
    assert as_flag(value) is expected


def test_string_false_does_not_include_past_stays(front_desk):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    result = front_desk.check_reservation_status({"includePastStays": "false"})

    assert result["pastStays"] == []


def test_readable_drops_internal_fields(front_desk):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    result = front_desk.check_reservation_status({})

    assert "guestName" not in result["upcomingReservation"]
    assert result["upcomingReservation"]["roomNumber"] == "101"


def test_update_rejects_unavailable_room_types(front_desk):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    with pytest.raises(ToolRequestError, match="isn't available"):
        front_desk.update_reservation({"reservationId": "RES-1", "newRoomType": "Presidential Suite"})


def test_update_rejects_long_special_requests(front_desk):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    with pytest.raises(ToolRequestError, match="under 200 characters"):
        front_desk.update_reservation({
            "reservationId": "RES-1",
            "newSpecialRequest": "x" * 201,
        })


def test_update_rejects_checked_out_reservations(front_desk):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    with pytest.raises(ToolRequestError, match="can't be changed any more"):
        front_desk.update_reservation({"reservationId": "RES-2", "newRoomType": "Suite"})


def test_update_rejects_a_full_special_request_list(front_desk, reservation_table):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})
    reservation_table.items["RES-1"]["specialRequests"] = [f"note {i}" for i in range(10)]

    with pytest.raises(ToolRequestError, match="maximum number of special requests"):
        front_desk.update_reservation({
            "reservationId": "RES-1",
            "newSpecialRequest": "One more note",
        })


def test_every_persona_tool_has_a_handler():
    guest_book = GuestBook(FakeGuestTable({}))
    reservation_book = ReservationBook(FakeReservationTable([]))
    processor = ToolProcessor(FrontDesk(guest_book, reservation_book))

    for spec in HOTEL_FRONT_DESK_PERSONA.tools:
        assert spec["toolSpec"]["name"].lower() in processor.front_desk_services


def test_persona_instructions_cover_dates_and_error_codes():
    instructions = HOTEL_FRONT_DESK_PERSONA.instructions

    assert "4 March 1990" in instructions
    assert "Never read out error reference codes." in instructions
    assert "a date of birth stored in the system" in instructions


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("queen standard", "Queen Standard"),
        ("king deluxe", "King Deluxe"),
        ("King deluxe", "King Deluxe"),
        ("KING DELUXE", "King Deluxe"),
    ],
)
def test_room_types_are_canonicalized(front_desk, reservation_table, requested, expected):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    front_desk.update_reservation({"reservationId": "RES-1", "newRoomType": requested})

    assert reservation_table.items["RES-1"]["roomType"] == expected


def test_update_rejects_cancelled_reservations(front_desk):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    with pytest.raises(ToolRequestError, match="can't be changed any more"):
        front_desk.update_reservation({"reservationId": "RES-4", "newRoomType": "Suite"})


def test_update_explains_when_staff_must_make_the_change(front_desk):
    front_desk.check_guest_profile({"guestName": "Alice", "dateOfBirth": "1990-01-02"})

    with pytest.raises(ToolRequestError, match="only be changed by a member of staff"):
        front_desk.update_reservation({"reservationId": "RES-5", "newRoomType": "Suite"})


def test_amend_accepts_any_number_of_statuses(reservation_book, reservation_table):
    updated = reservation_book.amend(
        reservation_id="RES-1",
        guest_name="Alice",
        new_room_type="Suite",
        allowed_statuses=("Confirmed",),
    )

    assert updated is not None
    assert reservation_table.items["RES-1"]["roomType"] == "Suite"


def test_amend_refuses_reservations_without_voice_permission(reservation_book):
    updated = reservation_book.amend(
        reservation_id="RES-5",
        guest_name="Alice",
        new_room_type="Suite",
    )

    assert updated is None


def test_persona_room_types_come_from_the_shared_tuple():
    instructions = HOTEL_FRONT_DESK_PERSONA.instructions

    assert "Queen Standard, King Deluxe or Suite" in instructions
