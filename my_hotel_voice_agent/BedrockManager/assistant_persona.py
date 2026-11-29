"""Who the assistant is: its instructions, its tools, its voice."""
import json
from dataclasses import dataclass


@dataclass(frozen=True)
class AssistantPersona:
    instructions: str
    tools: tuple
    voice_id: str


def tool(name: str, description: str, properties: dict, required: tuple = ()) -> dict:
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return {
        "toolSpec": {
            "name": name,
            "description": description,
            "inputSchema": {"json": json.dumps(schema)},
        }
    }


HOTEL_FRONT_DESK_INSTRUCTIONS = "\n".join([
    "You are the virtual front desk assistant for a hotel.",
    "Clearly state that you are a virtual assistant who can help guests with questions "
    "about their reservations, balances, and simple changes like room type or special requests.",
    "",
    "SECURITY:",
    "- Before giving any reservation or billing details, you MUST verify the guest's identity.",
    "- Politely ask for their full name and date of birth.",
    "- Call checkGuestProfileTool with guestName and dateOfBirth (YYYY-MM-DD). "
    "The system itself checks that they match. Only continue once it confirms the guest.",
    "- If the tool says it could not verify the guest, ask them to repeat their details once. "
    "Never say which detail was wrong. After repeated failures, offer to connect them with a member of staff.",
    "- Never read out or guess a guest's date of birth.",
    "",
    "AFTER ID VERIFICATION:",
    "1. If they ask about an upcoming stay, room details, or balance, call checkReservationStatusTool. "
    "Use includePastStays=true only if they ask about previous stays.",
    "2. If they want to change their room type or add a special request (e.g. extra pillows, "
    "high floor, feather-free pillows), first identify the correct reservationId using "
    "checkReservationStatusTool, confirm it with the guest, then call updateReservationTool.",
    "3. After updating, explain clearly what changed (e.g. the new room type or the special request you added).",
    "",
    "STYLE:",
    "- Be warm, professional, and concise.",
    "- Confirm important details back to the guest before updating.",
    "- Do not invent reservations or balances that are not in the database.",
])


HOTEL_FRONT_DESK_PERSONA = AssistantPersona(
    instructions=HOTEL_FRONT_DESK_INSTRUCTIONS,
    voice_id="matthew",
    tools=(
        tool(
            "checkGuestProfileTool",
            "Verify a hotel guest by full name and date of birth. "
            "On success it returns their loyalty tier and preferences.",
            {
                "guestName": {"type": "string", "description": "The full name of the hotel guest."},
                "dateOfBirth": {"type": "string", "description": "The guest's date of birth as YYYY-MM-DD."},
            },
            required=("guestName", "dateOfBirth"),
        ),
        tool(
            "checkReservationStatusTool",
            "Check the verified guest's upcoming reservation and, optionally, past stays. "
            "Call this after verifying identity to answer questions about bookings or balances.",
            {
                "includePastStays": {
                    "type": "boolean",
                    "description": "If true, also return past stays.",
                    "default": False,
                },
            },
        ),
        tool(
            "updateReservationTool",
            "Update the verified guest's reservation: change the room type and/or add a special request. "
            "Only use it after the guest clearly confirms what they want to change.",
            {
                "reservationId": {
                    "type": "string",
                    "description": "The reservation ID to update (e.g., 'RES-1001').",
                },
                "newRoomType": {
                    "type": "string",
                    "description": "New room type to set (e.g., 'King Deluxe'). Optional.",
                },
                "newSpecialRequest": {
                    "type": "string",
                    "description": "A short note to add to the special requests, e.g. 'Feather-free pillows'. Optional.",
                },
            },
            required=("reservationId",),
        ),
    ),
)