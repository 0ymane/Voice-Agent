import logging
import threading
from datetime import date
from decimal import Decimal

logger = logging.getLogger(__name__)


ACTIVE_STAY_STATUSES = ("Confirmed", "CheckedIn")
PAST_STAY_STATUSES = ("CheckedOut",)   # adjust to the statuses your table really uses
PAID = "Paid"

MONEY_FIELDS = ("balanceDue",)
MAX_FAILED_VERIFICATIONS = 3
ALLOWED_ROOM_TYPES = ("Queen Standard", "King Deluxe", "Suite")
_ROOM_TYPES_BY_LOWERCASE = {room_type.lower(): room_type for room_type in ALLOWED_ROOM_TYPES}
MAX_SPECIAL_REQUEST_LENGTH = 200
MAX_SPECIAL_REQUESTS = 10

# The assistant only gets what it needs. Never the date of birth, phone number or email.
GUEST_PREFERENCE_FIELDS = (
    "loyaltyTier", "preferredLanguage", "preferredBedType", "preferredView",
)
RESERVATION_FIELDS = (
    "reservationId", "roomNumber", "roomType", "checkInDate", "checkOutDate",
    "status", "paymentStatus", "balanceDue", "specialRequests",
)


class ToolRequestError(Exception):
    """The request can't be fulfilled. The message is safe to tell the guest."""


# ----------------------------------------------------------------------
# Hotel rules
# ----------------------------------------------------------------------

def parse_date(text) -> date | None:
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def as_flag(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1")
    return bool(value)


def is_upcoming_stay(reservation: dict, today: date) -> bool:
    """A stay is upcoming while it is active and has not yet checked out."""
    check_out = parse_date(reservation.get("checkOutDate"))
    if check_out is None:
        logger.warning(
            f"Reservation {reservation.get('reservationId')} has a missing or malformed checkOutDate"
        )
        return False

    return reservation.get("status") in ACTIVE_STAY_STATUSES and check_out >= today


def is_past_stay(reservation: dict) -> bool:
    """Cancelled and no-show reservations are neither upcoming nor past stays."""
    return reservation.get("status") in PAST_STAY_STATUSES


def is_stale_confirmed_stay(reservation: dict, today: date) -> bool:
    check_out = parse_date(reservation.get("checkOutDate"))
    return (
        reservation.get("status") in ACTIVE_STAY_STATUSES
        and check_out is not None
        and check_out < today
    )


def is_paid(reservation: dict) -> bool:
    return reservation.get("paymentStatus") == PAID


def readable(record: dict) -> dict:
    """Return only guest-safe fields; DynamoDB Decimals become exact text where needed."""
    return {
        field: readable_value(field, record[field])
        for field in RESERVATION_FIELDS
        if field in record
    }


def readable_value(field: str, value):
    if not isinstance(value, Decimal):
        return value
    if field in MONEY_FIELDS:
        return f"{value:.2f}"
    return int(value) if value == value.to_integral_value() else float(value)


def provided(request: dict, field: str) -> str | None:
    """The trimmed value of a field. A blank value counts as not provided."""
    value = request.get(field)
    text = str(value).strip() if value is not None else ""
    return text or None


def required(request: dict, field: str) -> str:
    value = provided(request, field)
    if value is None:
        raise ToolRequestError(f"{field} is required.")
    return value


# ----------------------------------------------------------------------
# What the assistant says
# ----------------------------------------------------------------------

def announce_next_stay(stay: dict) -> str:
    announcement = (
        f"You have an upcoming stay in room {stay.get('roomNumber')} "
        f"({stay.get('roomType')}) from "
        f"{stay.get('checkInDate')} to {stay.get('checkOutDate')}."
    )
    if not is_paid(stay):
        announcement += f" Your current balance due is {stay.get('balanceDue', '0.00')}."
    return announcement


def announce_past_stays(count: int) -> str:
    return f"I also found {count} past stay(s)."


def announce_reservation_update(reservation_id, new_room_type, new_special_request) -> str:
    sentences = [f"Reservation {reservation_id} has been updated."]
    if new_room_type:
        sentences.append(f"New room type: {new_room_type}.")
    if new_special_request:
        sentences.append(f"Added special request: '{new_special_request}'.")
    return " ".join(sentences)


# ----------------------------------------------------------------------
# What the front desk can do
# ----------------------------------------------------------------------

class FrontDesk:
    """Serves ONE guest conversation.

    It remembers which guest has been verified, so the model can never ask about
    someone else by passing a different name. Create a new FrontDesk for every
    conversation, never share one between callers.
    """

    def __init__(self, guest_book, reservation_book):
        self.guest_book = guest_book
        self.reservation_book = reservation_book

        self.verified_guest_name: str | None = None
        self.failed_verifications = 0
        self._verification_lock = threading.Lock()  # tools run in worker threads

    # -- identity ------------------------------------------------------

    def verify_guest(self, guest_name: str, date_of_birth: str) -> dict:
        """Name and date of birth must both match. Unknown guest and wrong birth date look identical."""
        claimed_birth_date = parse_date(date_of_birth)
        if claimed_birth_date is None:
            raise ToolRequestError("dateOfBirth must be given as YYYY-MM-DD.")

        with self._verification_lock:
            if self.failed_verifications >= MAX_FAILED_VERIFICATIONS:
                raise ToolRequestError("Too many failed attempts. Please ask a member of staff for help.")

            guest = self.guest_book.find_guest(guest_name)
            if guest is None or parse_date(guest.get("dob")) != claimed_birth_date:
                self.failed_verifications += 1
                raise ToolRequestError("I couldn't verify that guest.")

            self.failed_verifications = 0
            return guest

    def verified_guest(self) -> str:
        if self.verified_guest_name is None:
            raise ToolRequestError(
                "The guest must be verified first. Ask for their name and date of birth."
            )
        return self.verified_guest_name

    # -- services ------------------------------------------------------

    def check_guest_profile(self, request: dict) -> dict:
        """Verify the guest by name and date of birth. Share only what the assistant needs."""
        guest_name = required(request, "guestName")
        date_of_birth = required(request, "dateOfBirth")

        guest = self.verify_guest(guest_name, date_of_birth)
        self.verified_guest_name = guest.get("guestName", guest_name)

        preferences = {field: guest.get(field) for field in GUEST_PREFERENCE_FIELDS}
        return {"verified": True, **preferences, "vipFlag": bool(guest.get("vipFlag", False))}

    def check_reservation_status(self, request: dict) -> dict:
        """The verified guest's next stay, and optionally their past stays."""
        guest_name = self.verified_guest()
        include_past_stays = as_flag(request.get("includePastStays", False))

        reservations = [readable(r) for r in self.reservation_book.reservations_of(guest_name)]
        if not reservations:
            return {"found": False, "message": "No reservations found for this guest."}

        today = date.today()
        for reservation in reservations:
            if is_stale_confirmed_stay(reservation, today):
                logger.warning(
                    f"Reservation {reservation.get('reservationId')} is still "
                    f"{reservation.get('status')} but checked out on {reservation.get('checkOutDate')}"
                )
        upcoming = sorted(
            (r for r in reservations if is_upcoming_stay(r, today)),
            key=lambda r: parse_date(r.get("checkInDate")) or date.max,
        )
        past = [r for r in reservations if is_past_stay(r)]

        next_stay = upcoming[0] if upcoming else None
        announcements = [
            announce_next_stay(next_stay) if next_stay else "You have no upcoming reservations."
        ]
        if include_past_stays and past:
            announcements.append(announce_past_stays(len(past)))

        return {
            "found": True,
            "upcomingReservation": next_stay,
            "pastStays": past if include_past_stays else [],
            "message": " ".join(announcements),
        }

    def update_reservation(self, request: dict) -> dict:
        """Change the room type and/or add a special request. A blank value means no change."""
        guest_name = self.verified_guest()
        reservation_id = required(request, "reservationId")
        new_room_type = provided(request, "newRoomType")
        new_special_request = provided(request, "newSpecialRequest")

        if new_room_type is None and new_special_request is None:
            raise ToolRequestError(
                "Nothing to update. Provide newRoomType and/or newSpecialRequest."
            )
        if new_room_type is not None:
            canonical_room_type = _ROOM_TYPES_BY_LOWERCASE.get(new_room_type.lower())
            if canonical_room_type is None:
                raise ToolRequestError(
                    "That room type isn't available. I can note it as a request instead."
                )
            new_room_type = canonical_room_type
        if new_special_request is not None and len(new_special_request) > MAX_SPECIAL_REQUEST_LENGTH:
            raise ToolRequestError(
                f"Please keep special requests under {MAX_SPECIAL_REQUEST_LENGTH} characters."
            )

        updated = self.reservation_book.amend(
            reservation_id=reservation_id,
            guest_name=guest_name,
            new_room_type=new_room_type,
            new_special_request=new_special_request,
            allowed_statuses=ACTIVE_STAY_STATUSES,
            max_special_requests=MAX_SPECIAL_REQUESTS,
        )
        if updated is None:
            reservation = self.reservation_book.find(reservation_id)
            if reservation and reservation.get("guestName") == guest_name:
                if reservation.get("allowVoiceAgentChanges") is not True:
                    raise ToolRequestError(
                        "That reservation can only be changed by a member of staff."
                    )
                if reservation.get("status") not in ACTIVE_STAY_STATUSES:
                    raise ToolRequestError("That reservation can't be changed any more.")
                raise ToolRequestError(
                    "That reservation already has the maximum number of special requests."
                )
            raise ToolRequestError("I couldn't verify that reservation.")

        updated_readable = readable(updated)
        return {
            "success": True,
            "message": announce_reservation_update(
                reservation_id,
                updated_readable.get("roomType") if new_room_type else None,
                new_special_request,
            ),
            "updatedReservation": updated_readable,
        }