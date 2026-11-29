# 0001. Front desk tool processing

- **Status:** Accepted
- **Scope:** `my_hotel_voice_agent/front_desk/` (`hotel_books.py`, `front_desk.py`, `tool_processor.py`, `hotel_persona.py`)
- **Supersedes:** `hotel_agent.py:73-323` (`ToolProcessor`)

## Decision

Split tool handling into four focused modules and inject every dependency:

- `hotel_books.py`: `GuestBook` and `ReservationBook` own DynamoDB access only.
- `front_desk.py`: `FrontDesk` owns hotel rules, per-conversation verification state and guest-facing wording.
- `tool_processor.py`: `ToolProcessor` is the adapter from Nova Sonic tool calls to `FrontDesk` services.
- `hotel_persona.py`: the hotel instructions and tool schemas live beside the handlers that implement them.

`main.py` is the composition root: it builds the DynamoDB tables, books, `FrontDesk`, `ToolProcessor` and persona, then passes them into the session. Nothing in `front_desk/` creates an AWS client. `ToolProcessor` serializes tool calls per conversation with an `asyncio.Lock` before offloading each one to a worker thread, because verification state and boto3 `Table` objects are shared within a conversation.

## Context

The legacy `ToolProcessor` in `hotel_agent.py:73-323` combined AWS client creation, hard-coded table names, JSON parsing, hotel business rules, DynamoDB queries and prompt generation in one class. It had four concrete problems:

1. **IDOR and impersonation:** tool calls accepted arbitrary `guestName` and `reservationId`, and reservation updates did not check ownership.
2. **Cost and latency:** reservation status used a full `table.scan()` with a filter expression, unbounded by pagination.
3. **Information leakage:** raw `boto3` exception strings were returned to the model and spoken to callers.
4. **Untestability:** clients and table names were created inside `__init__`, so domain rules could only be exercised against live AWS.

The replacement makes these choices:

- **Identity gate:** `FrontDesk.verify_guest()` requires both `guestName` and `dateOfBirth`. Unknown guests and wrong birth dates produce the same message, `I couldn't verify that guest.`, so the caller cannot enumerate guests. Three failures lock the session (`MAX_FAILED_VERIFICATIONS = 3`).
- **Per-session state:** one `FrontDesk` instance serves one conversation and stores `verified_guest_name`. Downstream tools call `verified_guest()` instead of trusting a name in the tool payload. A `threading.Lock` protects the verification counters because tools run in worker threads.
- **Indexed reads:** `GuestBook.find_guest()` uses `get_item`; `ReservationBook.reservations_of()` queries the `guest-name-index` GSI by `Key("guestName").eq(...)`, following `LastEvaluatedKey` until pagination ends.
- **Startup validation:** `main.py` calls `load()` on both DynamoDB tables before serving a call, so a wrong name or missing `DescribeTable` permission fails immediately instead of during the guest's first tool call.
- **Atomic ownership guard:** `ReservationBook.amend()` updates with `ConditionExpression="guestName = :guest_name"` and `ReturnValues="ALL_NEW"`. A reservation belonging to another guest fails in the write itself, so there is no check-then-update race. `ConditionalCheckFailedException` becomes `None`, which `FrontDesk` turns into the same safe message as a failed identity check.
- **Sanitised failures:** `ToolRequestError` carries messages that are safe to speak. Unexpected exceptions are logged with an opaque eight-character reference and replaced with a generic message.
- **Async offloading:** `ToolProcessor.process_tool_async()` uses `await asyncio.to_thread(...)` so synchronous `boto3` calls do not block the event loop.
- **Minimal disclosure:** `check_guest_profile()` returns only loyalty tier, preferences and VIP flag; never date of birth, phone number or email.
- **Exact money:** DynamoDB `Decimal` values are formatted to two decimal places for money fields and converted to numbers for other fields.

## Consequences

### Positive
- Domain rules, storage and protocol adaptation can be tested independently with fake books and tables.
- IDOR risks are removed at the database write, not by trusting the model to behave.
- GSI queries and a single-roundtrip update replace scans and two-roundtrip reads.
- Adding a hotel tool means changing its schema in `hotel_persona.py` and its handler in `front_desk.py`, in one package.
- Callers never see infrastructure details or personal data that was not requested.

### Trade-offs & Prerequisites
- The `guest-name-index` GSI must exist on `Hotel_Reservations`.
- `FrontDesk` instances must never be shared between callers, or verification state would leak between conversations.
- A failed verification reveals only that verification failed; repeated failures end the conversation rather than escalating automatically.
