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

    def amend(
        self,
        reservation_id: str,
        guest_name: str,
        new_room_type: str | None = None,
        new_special_request: str | None = None,
    ) -> dict | None:
        """Change a reservation that belongs to guest_name.

        Returns the updated reservation, or None when no such reservation exists
        for that guest. Ownership is checked inside the write itself, so there is
        no gap between checking and updating.
        """
        changes, values = [], {":guest_name": guest_name}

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

        if not changes:
            raise ValueError("amend needs at least one change")

        try:
            response = self.table.update_item(
                Key={"reservationId": reservation_id},
                UpdateExpression="SET " + ", ".join(changes),
                # Fails when the reservation is missing OR belongs to someone else
                ConditionExpression="guestName = :guest_name",
                ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise

        return response["Attributes"]