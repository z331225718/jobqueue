"""Independent credentials for compute node requests."""

from __future__ import annotations

import hmac
import json
import logging
import os
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, HTTPException, Request

from worker.worker import valid_worker_id, valid_worker_key

from .db import DispatchConflict


def _unique_keys(pairs: list[tuple[str, str]]) -> dict[str, str]:
    keys = dict(pairs)
    if len(keys) != len(pairs):
        raise ValueError("Duplicate Worker ID")
    return keys


@lru_cache(maxsize=1)
def _load_keys(raw: str) -> dict[str, str]:
    try:
        keys = json.loads(raw, object_pairs_hook=_unique_keys)
        if (isinstance(keys, dict)
                and all(valid_worker_id(worker_id) and valid_worker_key(key) for worker_id, key in keys.items())
                and len(set(keys.values())) == len(keys)):
            return keys
    except (ValueError, RecursionError):
        pass
    logging.getLogger(__name__).error("JOBQUEUE_WORKER_KEYS must contain unique Worker IDs and unique valid keys")
    return {}


def _configured_keys() -> dict[str, str]:
    return _load_keys(os.environ.get("JOBQUEUE_WORKER_KEYS") or "{}")


def configured_worker_ids() -> frozenset[str]:
    return frozenset(_configured_keys())


def require_worker(request: Request) -> str:
    identities = request.headers.getlist("X-JobQueue-Worker-ID")
    credentials = request.headers.getlist("X-JobQueue-Worker-Key")
    if len(identities) == len(credentials) == 1:
        expected = _configured_keys().get(identities[0])
        supplied = credentials[0]
        if expected and supplied.isascii() and hmac.compare_digest(expected, supplied):
            return identities[0]
    raise HTTPException(status_code=401, detail="Valid Worker credentials are required")


def require_matching_worker(authenticated_id: str, requested_id: str) -> None:
    if authenticated_id != requested_id:
        raise HTTPException(status_code=403, detail="Worker credentials do not match the requested node")


def allow_legacy_protocol() -> bool:
    return os.environ.get("JOBQUEUE_ALLOW_LEGACY_WORKERS") == "1"


def require_protocol(protocol: int) -> None:
    if protocol < 2 and not allow_legacy_protocol():
        raise HTTPException(status_code=403, detail="Worker protocol 2 is required")


def execution_header(request: Request) -> str:
    headers = request.headers.getlist("X-JobQueue-Execution-ID")
    if len(headers) > 1 or "execution_id" in request.query_params:
        raise DispatchConflict("Use one X-JobQueue-Execution-ID header to identify the execution")
    return headers[0] if headers else ""


def require_execution(request: Request) -> str:
    execution_id = execution_header(request)
    if not execution_id and not allow_legacy_protocol():
        raise DispatchConflict("X-JobQueue-Execution-ID is required")
    return execution_id


WorkerId = Annotated[str, Depends(require_worker)]
ExecutionId = Annotated[str, Depends(require_execution)]
