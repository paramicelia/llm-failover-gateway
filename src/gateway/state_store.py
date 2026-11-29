from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError

from gateway.models import JobRecord, JobState, StructuredAnswer


class IdempotencyConflictError(ValueError):
    """Raised when an Idempotency-Key is reused with a different request payload."""


class InvalidStateTransitionError(RuntimeError):
    """Raised when a conditional DynamoDB state transition fails."""


class JobNotFoundError(KeyError):
    """Raised when a job_id cannot be found."""


class DynamoDBStateStore:
    """Atomic idempotency and state-machine store backed by AWS DynamoDB."""

    def __init__(
        self,
        dynamodb_client: Any,
        table_name: str,
        ttl_seconds: int = 7 * 24 * 3600,
    ) -> None:
        self._ddb = dynamodb_client
        self.table_name = table_name
        self.ttl_seconds = ttl_seconds

    @staticmethod
    def _pk(idempotency_key: str) -> str:
        return f"IDEMP#{idempotency_key}"

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(UTC).isoformat()

    def claim_or_get(
        self,
        idempotency_key: str,
        payload_hash: str,
        job_id: str,
    ) -> tuple[bool, JobRecord]:
        now = self._now_iso()
        ttl = int(time.time()) + self.ttl_seconds
        item = {
            "pk": {"S": self._pk(idempotency_key)},
            "idempotency_key": {"S": idempotency_key},
            "job_id": {"S": job_id},
            "payload_hash": {"S": payload_hash},
            "state": {"S": JobState.PENDING.value},
            "attempts": {"N": "0"},
            "paid_provider_calls": {"N": "0"},
            "created_at": {"S": now},
            "updated_at": {"S": now},
            "ttl": {"N": str(ttl)},
        }
        try:
            self._ddb.put_item(
                TableName=self.table_name,
                Item=item,
                ConditionExpression="attribute_not_exists(pk)",
            )
            return True, self._from_item(item)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            existing = self.get_by_idempotency_key(idempotency_key)
            if existing is None:
                raise RuntimeError("Idempotency record vanished after conditional failure") from exc
            if existing.payload_hash != payload_hash:
                raise IdempotencyConflictError(
                    f"Idempotency-Key '{idempotency_key}' was already used with a different payload"
                ) from exc
            return False, existing

    def get_by_idempotency_key(self, idempotency_key: str) -> JobRecord | None:
        resp = self._ddb.get_item(
            TableName=self.table_name,
            Key={"pk": {"S": self._pk(idempotency_key)}},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        return self._from_item(item) if item else None

    def get_by_job_id(self, job_id: str) -> JobRecord | None:
        resp = self._ddb.query(
            TableName=self.table_name,
            IndexName="job_id-index",
            KeyConditionExpression="job_id = :jid",
            ExpressionAttributeValues={":jid": {"S": job_id}},
            Limit=1,
        )
        items = resp.get("Items", [])
        return self._from_item(items[0]) if items else None

    def transition(
        self,
        idempotency_key: str,
        expected_states: tuple[JobState, ...],
        new_state: JobState,
        *,
        increment_attempts: int = 0,
        increment_paid_calls: int = 0,
        provider_used: str | None = None,
        result: StructuredAnswer | None = None,
        s3_trace_key: str | None = None,
        error_code: str | None = None,
        reconcile_note: str | None = None,
    ) -> JobRecord:
        now = self._now_iso()
        set_clauses = ["#st = :new_state", "updated_at = :now"]
        add_clauses: list[str] = []
        expr_names: dict[str, str] = {"#st": "state"}
        expr_values: dict[str, Any] = {
            ":new_state": {"S": new_state.value},
            ":now": {"S": now},
        }

        exp_tokens: list[str] = []
        for idx, st in enumerate(expected_states):
            tok = f":exp{idx}"
            exp_tokens.append(tok)
            expr_values[tok] = {"S": st.value}

        if increment_attempts:
            add_clauses.append("attempts :inc_att")
            expr_values[":inc_att"] = {"N": str(increment_attempts)}
        if increment_paid_calls:
            add_clauses.append("paid_provider_calls :inc_paid")
            expr_values[":inc_paid"] = {"N": str(increment_paid_calls)}
        if provider_used is not None:
            set_clauses.append("provider_used = :prov")
            expr_values[":prov"] = {"S": provider_used}
        if result is not None:
            set_clauses.append("result_json = :res")
            expr_values[":res"] = {"S": result.model_dump_json()}
        if s3_trace_key is not None:
            set_clauses.append("s3_trace_key = :s3k")
            expr_values[":s3k"] = {"S": s3_trace_key}
        if error_code is not None:
            set_clauses.append("error_code = :err")
            expr_values[":err"] = {"S": error_code}
        if reconcile_note is not None:
            set_clauses.append("reconcile_note = :rnote")
            expr_values[":rnote"] = {"S": reconcile_note}

        update_expr = "SET " + ", ".join(set_clauses)
        if add_clauses:
            update_expr += " ADD " + ", ".join(add_clauses)

        cond_expr = f"#st IN ({', '.join(exp_tokens)})"
        try:
            resp = self._ddb.update_item(
                TableName=self.table_name,
                Key={"pk": {"S": self._pk(idempotency_key)}},
                UpdateExpression=update_expr,
                ConditionExpression=cond_expr,
                ExpressionAttributeNames=expr_names,
                ExpressionAttributeValues=expr_values,
                ReturnValues="ALL_NEW",
            )
            return self._from_item(resp["Attributes"])
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise InvalidStateTransitionError(
                    f"Cannot transition '{idempotency_key}' to {new_state.value}; "
                    f"expected one of {[s.value for s in expected_states]}"
                ) from exc
            raise

    @staticmethod
    def _from_item(item: dict[str, Any]) -> JobRecord:
        res_raw = item.get("result_json", {}).get("S")
        parsed_result = StructuredAnswer(**json.loads(res_raw)) if res_raw else None
        return JobRecord(
            idempotency_key=item["idempotency_key"]["S"],
            job_id=item["job_id"]["S"],
            payload_hash=item["payload_hash"]["S"],
            state=JobState(item["state"]["S"]),
            attempts=int(item.get("attempts", {}).get("N", "0")),
            paid_provider_calls=int(item.get("paid_provider_calls", {}).get("N", "0")),
            provider_used=item.get("provider_used", {}).get("S"),
            result=parsed_result,
            s3_trace_key=item.get("s3_trace_key", {}).get("S"),
            error_code=item.get("error_code", {}).get("S"),
            reconcile_note=item.get("reconcile_note", {}).get("S"),
            created_at=item["created_at"]["S"],
            updated_at=item["updated_at"]["S"],
            ttl=int(item.get("ttl", {}).get("N", "0")),
        )
