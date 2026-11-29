from datetime import date
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError

from my_hotel_voice_agent.front_desk.front_desk import FrontDesk, ToolRequestError
from my_hotel_voice_agent.front_desk.hotel_books import GuestBook, ReservationBook


class FakeGuestTable:
    def __init__(self, guests):
        self.guests = guests

    def get_item(self, Key):
        return {"Item": self.guests.get(Key["guestName"])}


class FakeReservationTable:
    def __init__(self, reservations):
        self.items = {item["reservationId"]: item for item in reservations}
        self.query_count = 0

    def query(self, IndexName, KeyConditionExpression, ExclusiveStartKey=None):
        assert IndexName == "guest-name-index"
        self.query_count += 1
        guest_name = KeyConditionExpression[1]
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

    def update_item(self, Key, UpdateExpression, ConditionExpression, ExpressionAttributeValues, ReturnValues):
        reservation = self.items.get(Key["reservationId"])
        if reservation is None or reservation["guestName"] != ExpressionAttributeValues[":guest_name"]:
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
            "roomType": "Standard",
            "paymentStatus": "Due",
            "balanceDue": Decimal("12.50"),
            "specialRequests": [],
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
        },
        {
            "reservationId": "RES-3",
            "guestName": "Bob",
            "status": "Confirmed",
            "checkInDate": f"{today}-02-01",
            "checkOutDate": f"{today}-02-05",
            "roomNumber": "303",
            "roomType": "Standard",
            "paymentStatus": "Paid",
            "balanceDue": Decimal("0.00"),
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

    assert reservation_table.items["RES-3"]["roomType"] == "Standard"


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
