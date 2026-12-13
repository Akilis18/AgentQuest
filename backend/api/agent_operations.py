"""Process-local idempotency receipts for browser Agent turns."""

from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock

from fastapi import HTTPException

from backend.agent.models import AgentTurnResult

from .schemas import AgentStepRequest


@dataclass
class Receipt:
    request: AgentStepRequest
    result: AgentTurnResult | None = None
    indeterminate: bool = False


class AgentOperations:
    def __init__(self):
        self._lock = Lock()
        self._receipts: dict[tuple[str, str], Receipt] = {}

    def run(
        self, session_id: str, request: AgentStepRequest, execute: Callable[[], AgentTurnResult]
    ) -> AgentTurnResult:
        key = (session_id, request.operation_id)
        with self._lock:
            previous = self._receipts.get(key)
            if previous is not None:
                if previous.request != request:
                    raise HTTPException(409, "agent_operation_conflict")
                if previous.result is not None:
                    return previous.result
                if previous.indeterminate:
                    raise HTTPException(409, "agent_operation_indeterminate")
                raise HTTPException(409, "agent_operation_pending")
            receipt = self._receipts[key] = Receipt(request)

        try:
            result = execute()
        except Exception:
            # The controller might have submitted an action before the error.
            # Keep the ID reserved and require a public state refresh.
            with self._lock:
                receipt.indeterminate = True
            raise HTTPException(409, "agent_operation_indeterminate") from None

        with self._lock:
            receipt.result = result
        return result
