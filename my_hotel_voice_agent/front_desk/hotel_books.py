from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

GUEST_NAME_INDEX = "guest-name-index"   


class GuestBook:
    def __init__(self, table):
        self.table = table

    def find_guest(self, guest_name: str) -> dict | None:
        return self.table.get_item(Key={"guestName": guest_name}).get("Item")


class ReservationBook:
    def __init__(self, table):
        self.table = table

    def reservations_of(self, guest_name: str) -> list[dict]:
        """Every reservation of the guest. Follows pagination so none are missed."""
        query = {
            "IndexName": GUEST_NAME_INDEX,
            "KeyConditionExpression": Key("guestName").eq(guest_name),
        }
        reservations = []

        while True:
            response = self.table.query(**query)
            reservations.extend(response.get("Items", []))

            last_evaluated_key = response.get("LastEvaluatedKey")
            if last_evaluated_key is None:
                return reservations
            query["ExclusiveStartKey"] = last_evaluated_key

    def find(self, reservation_id: str) -> dict | None:
        return self.table.get_item(Key={"reservationId": reservation_id}).get("Item")

    def amend(
        self,
        reservation_id: str,
        guest_name: str,
        new_room_type: str | None = None,
        new_special_request: str | None = None,
        allowed_statuses: tuple[str, ...] = ("Confirmed", "CheckedIn"),
        max_special_requests: int = 10,
    ) -> dict | None:
        """Change a reservation that belongs to guest_name.

        Returns the updated reservation, or None when the write conditions fail.
        Ownership, voice-agent permission, status and request count are checked
        inside the write itself, so there is no gap between checking and updating.
        """
        changes, values = [], {":guest_name": guest_name}
        status_values = {f":status{i}": status for i, status in enumerate(allowed_statuses)}
        values.update(status_values)
        conditions = [
            "guestName = :guest_name",
            f"#status IN ({', '.join(status_values)})",
        ]
        conditions.append("allowVoiceAgentChanges = :voice_allowed")
        values[":voice_allowed"] = True

        if new_room_type:
            changes.append("roomType = :room_type")
            values[":room_type"] = new_room_type

        if new_special_request:
            changes.append(
                "specialRequests = list_append("
                "if_not_exists(specialRequests, :no_requests), :special_request)"
            )
            values[":special_request"] = [new_special_request]
            values[":no_requests"] = []
            conditions.append(
                "(attribute_not_exists(specialRequests) OR "
                "size(specialRequests) < :max_requests)"
            )
            values[":max_requests"] = max_special_requests

        if not changes:
            raise ValueError("amend needs at least one change")

        try:
            response = self.table.update_item(
                Key={"reservationId": reservation_id},
                UpdateExpression="SET " + ", ".join(changes),
                ConditionExpression=" AND ".join(conditions),
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise

        return response["Attributes"]