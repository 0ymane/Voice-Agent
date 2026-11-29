# Architecture Decision Record: `ToolProcessing` Refactoring

- **Status:** Accepted
- **Scope:** 
  - **Refactored package:** `my_hotel_voice_agent/ToolProcessing/`
    - `hotel_books.py` (`GuestBook`, `ReservationBook`)
    - `front_desk.py` (`FrontDesk`, `ToolRequestError`)
    - `tool_processor.py` (`ToolProcessor`)
  - **Predecessor / Target of Comparison:** `hotel_agent.py` lines 73–323 (`ToolProcessor`)

---

## Context

In the initial implementation (`hotel_agent.py`, lines 73–323), tool execution was handled by a single monolithic `ToolProcessor` class. While functional for early prototyping, this design had several structural, security, performance, and operational deficiencies:

1. **Monolithic Responsibility:** The legacy class mixed AWS client lifecycle, DynamoDB queries, JSON argument parsing, domain business logic, currency formatting, concurrency management, and conversational prompt generation in a single 250-line class.
2. **Security Vulnerabilities (IDOR & Impersonation):** Tool invocations were completely stateless and unauthenticated. Any tool call could view or alter any guest's data simply by supplying their `guestName` or `reservationId`. Furthermore, reservation updates were performed without ownership validation.
3. **Severe DynamoDB Anti-Patterns:** Reservation status checks performed full DynamoDB table scans (`table.scan()` with a filter expression), resulting in $O(N)$ read cost scaling, high read-capacity unit (RCU) consumption, and latency degradation as the database grew.
4. **Information Leakage:** Raw Python/boto3 exceptions (`{"error": str(e)}`) were returned directly to the model and caller, exposing internal infrastructure and table details.
5. **Coupling & Untestability:** Database connections and table names were hardcoded inside `__init__`, preventing unit testing without live AWS credentials or intrusive mocking.

To resolve these issues, the tool processing subsystem was refactored into a cohesive, layered domain package under `VoiceConversationStreamer/ToolProcessing/`.

---

## Architectural Comparison

| Dimension | Legacy Monolith (`hotel_agent.py:73-323`) | Refactored Package (`ToolProcessing/`) |
| :--- | :--- | :--- |
| **Component Structure** | Single monolithic class (`ToolProcessor`) | 3-tier separation: `hotel_books` (Data Access), `front_desk` (Domain/Session), `tool_processor` (Adapter/Dispatch) |
| **Identity & Security** | Stateless, unauthenticated; accepts arbitrary `guestName`/`reservationId` | Session-authenticated `FrontDesk`; requires identity verification (DOB check); limits failed attempts |
| **Authorization / IDOR** | Unconditional updates by `reservationId` (IDOR vulnerability) | Atomic condition check in write (`ConditionExpression="guestName = :guest_name"`) |
| **DynamoDB Retrieval** | Full table scan (`table.scan(...)`), unpaginated | GSI query on `guest-name-index` (`table.query(...)`) with full pagination handling |
| **DynamoDB Mutation** | Two roundtrips (`update_item` followed by `get_item`) | Single roundtrip with atomic `ReturnValues="ALL_NEW"` |
| **Concurrency Model** | Manual `create_task` + tracking dictionary + `run_in_executor` | Idiomatic `asyncio.to_thread` with explicit `threading.Lock` on shared session state |
| **Error Handling** | Raw exception strings leaked in response payload | Typed `ToolRequestError` for safe user messages; opaque trace UUIDs for system exceptions |
| **Dependency Management** | Hardcoded `boto3` client and table names | Full dependency injection (`Table` → `Book` → `FrontDesk` → `ToolProcessor`) |

---

## Key Decisions

### 1. Layered Decomposition & Clean Domain Separation

The monolithic class is divided into three distinct layers following the Single Responsibility Principle:

1. **Data Access Layer (`hotel_books.py`):**
   - `GuestBook`: Encapsulates primary key lookups for guest profiles.
   - `ReservationBook`: Encapsulates index queries, pagination, and atomic conditional updates for reservations.
   - Completely decoupled from tool schemas, prompt phrasing, and session context.
2. **Domain & Business Logic Layer (`front_desk.py`):**
   - `FrontDesk`: Encapsulates the business rules of the front desk (verifying identity, classifying active/upcoming vs. past stays, formatting dates and currency values).
   - Manages state for **one guest conversation**.
   - Generates natural, domain-specific announcements (`announce_next_stay`, `announce_reservation_update`).
3. **Adapter & Dispatch Layer (`tool_processor.py`):**
   - `ToolProcessor`: Serves as the external protocol adapter for the voice agent.
   - Dispatches incoming tool names (`checkguestprofiletool`, `checkreservationstatustool`, `updatereservationtool`) via a function map (`self.front_desk_services`), avoiding sprawling `if/elif/else` blocks.
   - Normalizes input arguments (`read_request` accepts either dict or JSON string).

### 2. State-Driven Authentication & IDOR Prevention

In voice conversation flows, an LLM could hallucinate or be prompted to inspect or update another user's reservation. The refactored architecture enforces strict access control:

- **Per-Conversation Session Scoping:** A `FrontDesk` instance is dedicated to a single conversation session and tracks `verified_guest_name`.
- **Identity Verification Gate:** `check_guest_profile` requires both `guestName` and `dateOfBirth`. Unknown guest names and mismatched birth dates produce the exact same rejection message (`"I couldn't verify that guest."`), eliminating guest enumeration vectors.
- **Brute-Force Rate Limiting:** Failed verification attempts are tracked; after 3 failed attempts (`MAX_FAILED_VERIFICATIONS = 3`), the session is locked down (`"Too many failed attempts. Please ask a member of staff for help."`).
- **Guarded Downstream Queries:** `check_reservation_status` and `update_reservation` do not accept a `guestName` from the tool payload; they call `self.verified_guest()`, ensuring tools cannot be run on behalf of an unverified or arbitrary user.
- **Atomic Ownership Guard in Database:** In `ReservationBook.amend()`, updates include:
  ```python
  ConditionExpression="guestName = :guest_name"
  ```
  If a caller supplies a `reservationId` that does not belong to the verified guest, DynamoDB rejects the write with `ConditionalCheckFailedException`. This is caught and translated to `"I couldn't verify that reservation."`, eliminating Insecure Direct Object References (IDOR) with zero race-condition window.

### 3. Database Performance & Scalability (GSI Query vs. Table Scan)

- **Legacy Scan:** In `hotel_agent.py`, finding reservations executed `self.reservation_table.scan(FilterExpression=Attr('guestName').eq(guest_name))`. On production tables, scans evaluate every item in the table, incurring prohibitive latencies and burning RCUs.
- **Indexed Query:** `ReservationBook.reservations_of()` queries a Global Secondary Index (`guest-name-index`) by partition key (`KeyConditionExpression=Key("guestName").eq(guest_name)`).
- **Pagination Safety:** Unlike the legacy code which assumed results fit in one response, `reservations_of()` loops through `ExclusiveStartKey` until pagination is exhausted.
- **Atomic Mutation Efficiency:** Rather than performing `update_item` and subsequently calling `get_item` to read updated values (2 round trips), `ReservationBook.amend()` specifies `ReturnValues="ALL_NEW"` to receive the updated record directly in the update response (1 round trip).

### 4. Concurrency & Modernized Async Offloading

- **Legacy Approach:** Maintained an unnecessary dictionary of tasks (`self.tasks[task_id] = task`) with UUID keys, manual try/finally cleanup, and `self.loop.run_in_executor(None, ...)`.
- **Refactored Approach:** Uses Python 3.9+ `await asyncio.to_thread(service, request)` in `ToolProcessor.process_tool_async()`. This offloads synchronous `boto3` network calls to the default thread pool cleanly.
- **Thread Safety:** Because `FrontDesk` verification counters are mutated across worker threads dispatched by `to_thread`, access to verification state is protected via `self._verification_lock = threading.Lock()`.

### 5. Structured Error Handling & Information Leakage Prevention

- **Domain-Specific Errors (`ToolRequestError`):** Expected validation errors (e.g., missing fields, invalid date formats, failed verification) raise `ToolRequestError`. Their messages are safe to return to the model and speak to the guest.
- **Opaque Incident Tracing:** Unexpected runtime failures (database outages, unexpected AWS exceptions) catch `Exception`, generate an 8-character trace identifier (`reference = uuid.uuid4().hex[:8]`), log the full traceback with that reference, and return a sanitized, safe message:
  ```json
  {
    "error": "Something went wrong at the front desk. Please try again.",
    "reference": "a1b2c3d4"
  }
  ```
  This completely prevents AWS error strings, table names, or schema details from leaking to callers.

### 6. Dependency Inversion & Testability

Every dependency is passed into constructors:
- `GuestBook` and `ReservationBook` accept DynamoDB `Table` objects.
- `FrontDesk` accepts `guest_book` and `reservation_book`.
- `ToolProcessor` accepts `front_desk`.

This enables testing domain logic, verification rules, date calculations, and error handling with mock tables in unit tests without touching AWS.

---

## Component Interaction Diagram

```text
Voice Conversation / Agent Loop
        │
        ▼ (tool_name, tool_content)
┌────────────────────────────────────────────────────────┐
│ tool_processor.py: ToolProcessor                       │
│  - read_request(): parses JSON/dict                    │
│  - asyncio.to_thread() -> offloads to worker thread    │
│  - Catches ToolRequestError (sanitized message)        │
│  - Catches Exception (logs trace & returns reference)  │
└───────────────────────┬────────────────────────────────┘
                        │
                        ▼ service(request)
┌────────────────────────────────────────────────────────┐
│ front_desk.py: FrontDesk (Session-Scoped)              │
│  - verify_guest(name, dob) [Lock-guarded, max 3 tries] │
│  - verified_guest(): enforces active authentication    │
│  - is_upcoming_stay() / is_past_stay() rules           │
│  - readable(): format Decimals and currency            │
│  - announce_*(): natural language response messages    │
└───────────────┬────────────────────────┬───────────────┘
                │                        │
                ▼                        ▼
┌───────────────────────────────┐ ┌────────────────────────────────────────┐
│ hotel_books.py: GuestBook     │ │ hotel_books.py: ReservationBook        │
│  - find_guest(): get_item()   │ │  - reservations_of(): query GSI        │
│                               │ │    ("guest-name-index") with pagination│
│                               │ │  - amend(): update_item() with         │
│                               │ │    ConditionExpression="guestName = ..."│
│                               │ │    and ReturnValues="ALL_NEW"          │
└───────────────┬───────────────┘ └───────────────────┬────────────────────┘
                │                                     │
                ▼                                     ▼
        ┌──────────────────────────────────────────────────┐
        │ AWS DynamoDB Tables                              │
        │  - Hotel_Guests                                  │
        │  - Hotel_Reservations                            │
        └──────────────────────────────────────────────────┘
```

---

## Consequences

### Positive
- **Security by Design:** Eliminates IDOR risks and caller impersonation via session-based verification and DynamoDB conditional writes.
- **Scalability & Cost:** Replaces full table scans with indexed queries on `guest-name-index`, reducing latency and AWS RCU costs.
- **Maintainability & Testability:** Clean boundaries between transport, domain logic, and data access allow independent testing without AWS dependencies.
- **Operational Safety:** Sanitized error handling prevents sensitive data disclosure while providing correlation IDs for debugging.

### Trade-offs & Operational Prerequisites
- **Index Requirement:** `ReservationBook` requires a Global Secondary Index named `guest-name-index` on `Hotel_Reservations` with partition key `guestName`.
- **Session Lifecycle:** `FrontDesk` instances must be instantiated per conversation session (not shared as a singleton across multiple callers) to ensure verified guest state does not leak between calls.
