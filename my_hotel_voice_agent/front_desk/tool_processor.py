import asyncio
import json
import logging
import uuid

from .front_desk import FrontDesk, ToolRequestError

logger = logging.getLogger(__name__)


CHECK_GUEST_PROFILE_TOOL = "checkguestprofiletool"
CHECK_RESERVATION_STATUS_TOOL = "checkreservationstatustool"
UPDATE_RESERVATION_TOOL = "updatereservationtool"


def read_request(tool_content: dict) -> dict:
    """Tool arguments arrive either as a dict or as a JSON string."""
    if not isinstance(tool_content, dict):
        return {}
    content = tool_content.get("content", {})
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except json.JSONDecodeError:
            return {}
    return content if isinstance(content, dict) else {}


class ToolProcessor:
    def __init__(self, front_desk: FrontDesk):
        self._one_at_a_time = asyncio.Lock()
        self.front_desk_services = {
            CHECK_GUEST_PROFILE_TOOL: front_desk.check_guest_profile,
            CHECK_RESERVATION_STATUS_TOOL: front_desk.check_reservation_status,
            UPDATE_RESERVATION_TOOL: front_desk.update_reservation,
        }

    async def process_tool_async(self, tool_name: str, tool_content: dict) -> dict:
        service = self.front_desk_services.get(tool_name.lower())
        if service is None:
            logger.warning(f"Unsupported tool requested: {tool_name}")
            return {"error": "That isn't something the front desk can do."}

        request = read_request(tool_content)
        logger.debug(f"Processing tool: {tool_name}")

        try:
            # Serialize calls: tools share one FrontDesk and one set of boto3 Tables
            async with self._one_at_a_time:
                return await asyncio.to_thread(service, request)
        except ToolRequestError as error:
            return {"error": str(error)}
        except Exception:
            reference = uuid.uuid4().hex[:8]
            logger.exception(f"Tool {tool_name} failed [reference {reference}]")
            return {
                "error": "Something went wrong at the front desk. Please try again.",
                "reference": reference,
            }