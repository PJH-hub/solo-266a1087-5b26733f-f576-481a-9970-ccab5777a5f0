"""Device delivery API: claim the current target, post receipts, query state.

The workflow implemented here is the heartbeat-settings delivery loop:

* the operator saves through either configurator (v1 seconds / v2 ms), which
  advances the device's current target number;
* the device *claims* the current target and receives its 编号, enabled flag
  and actual millisecond period in one consistent read;
* the device posts a *receipt* (acknowledgement) for a 编号 it previously
  claimed; confirmation advances monotonically by target version;
* the operator queries one view containing the current target, the last
  confirmed configuration and whether the current target is confirmed.

The primary paths are the version-neutral ``/api/devices/{id}/...`` routes;
the ``/api/v1`` and ``/api/v2`` mirrors plus the ``/receipt`` / ``/pull`` /
``/confirm`` aliases keep the endpoints reachable regardless of which naming
a device firmware or operator dashboard was written against.  Every target
number is also echoed under ``target_no`` / ``version`` / ``number`` / ...
so clients can use their preferred field name.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request, status

from .. import database as db

router = APIRouter(tags=["device-delivery"])

# Request field names accepted for the target 编号 in a receipt body.
# More specific names come first; the plain ``id`` is last because the claim
# response also echoes the 编号 under that alias.
_NUMBER_KEYS = (
    "target_no",
    "target_number",
    "target_version",
    "target_id",
    "targetNo",
    "targetNumber",
    "targetVersion",
    "version",
    "number",
    "seq",
    "id",
)

_UNPROCESSABLE = 422


def _extract_target_no(body: Any) -> int:
    """Pull the target 编号 out of a permissive receipt request body."""
    raw: Any = None
    if isinstance(body, dict):
        for key in _NUMBER_KEYS:
            if key in body and body[key] is not None:
                raw = body[key]
                break
        if raw is None and isinstance(body.get("target"), dict):
            target = body["target"]
            for key in _NUMBER_KEYS:
                if key in target and target[key] is not None:
                    raw = target[key]
                    break
    if raw is None:
        raise HTTPException(
            _UNPROCESSABLE,
            "receipt body must contain the claimed target 编号 "
            "(e.g. {'target_no': 1} or {'version': 1})",
        )
    if isinstance(raw, bool):
        raise HTTPException(
            _UNPROCESSABLE, "target 编号 must be an integer"
        )
    if isinstance(raw, int):
        no = raw
    elif isinstance(raw, str) and raw.strip().lstrip("+").isdigit():
        no = int(raw.strip())
    elif isinstance(raw, float) and raw.is_integer():
        no = int(raw)
    else:
        raise HTTPException(
            _UNPROCESSABLE, "target 编号 must be a positive integer"
        )
    if no < 1:
        raise HTTPException(
            _UNPROCESSABLE, "target 编号 must be >= 1"
        )
    return no


def _number_aliases(no: int) -> dict[str, int]:
    return {
        "target_no": no,
        "target_number": no,
        "target_version": no,
        "target_id": no,
        "version": no,
        "number": no,
    }


def _device_id_from_body(body: Any) -> int:
    if isinstance(body, dict):
        for key in ("device_id", "deviceId", "device", "deviceId"):
            raw = body.get(key)
            if raw is not None and not isinstance(raw, bool):
                try:
                    return int(raw)
                except (TypeError, ValueError):
                    continue
    raise HTTPException(
        _UNPROCESSABLE,
        "request body must contain 'device_id' for the top-level resource",
    )


def _ack_response(
    device_id: int, target_no: int, result: str, state: dict[str, Any]
) -> dict[str, Any]:
    return {
        "device_id": device_id,
        "id": target_no,
        **_number_aliases(target_no),
        "accepted": True,
        "result": result,  # advanced | duplicate | older
        "advanced": result == "advanced",
        "delivery": state,
        "current_target": state["current_target"],
        "target": state["current_target"],
        "last_confirmed": state["last_confirmed"],
        "confirmation": state["last_confirmed"],
        "current_confirmed": state["current_confirmed"],
        "confirmed": state["current_confirmed"],
    }


def _claim_view(
    state: dict[str, Any],
    *,
    repeated: bool,
    claim_times: int,
) -> dict[str, Any]:
    """Flatten the current target with claim metadata for the device."""
    current = state["current_target"] or {}
    claimed_at = None
    for claim in state["claims"]:
        if claim["target_no"] == current.get("target_no"):
            claimed_at = claim["claimed_at"]
            break
    view: dict[str, Any] = {
        "device_id": state["device_id"],
        **current,
        # Top-level convenience copies of the identity/config fields.
        **_number_aliases(int(current["target_no"])),
        "claimed_at": claimed_at,
        "repeated": repeated,
        "claim_times": claim_times,
        "current_confirmed": state["current_confirmed"],
        "last_confirmed_no": state["last_confirmed_no"],
    }
    return view


# --- 领取 (claim current target) -----------------------------------------
# Each path is registered with explicit GET/POST routes (rather than one
# multi-method route) so OpenAPI operation ids stay unique and a device can
# claim with either a POST or a simple polling GET.

@router.post(
    "/api/devices/{device_id}/claim",
    summary="Device claims the current heartbeat target",
)
@router.get("/api/devices/{device_id}/claim")
@router.post("/api/v1/devices/{device_id}/claim")
@router.get("/api/v1/devices/{device_id}/claim")
@router.post("/api/v2/devices/{device_id}/claim")
@router.get("/api/v2/devices/{device_id}/claim")
@router.post("/api/devices/{device_id}/pull")
@router.get("/api/devices/{device_id}/pull")
@router.post("/api/delivery/{device_id}/claim")
@router.get("/api/delivery/{device_id}/claim")
def claim_target(
    device_id: int,
    request: Request,
    body: dict[str, Any] | None = Body(default=None),  # noqa: B008
) -> dict[str, Any]:
    with db.get_conn(request.app.state.settings) as conn:
        target, repeated, claim_times = db.claim_target(conn, device_id)
        if target is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"device {device_id} not found"
            )
        state = db.get_delivery_state(conn, device_id)
    assert state is not None
    return _claim_view(state, repeated=repeated, claim_times=claim_times)


# --- 回执 (receipt / acknowledgement) -------------------------------------

@router.post(
    "/api/devices/{device_id}/ack",
    summary="Device confirms a previously claimed target 编号",
)
@router.post("/api/v1/devices/{device_id}/ack")
@router.post("/api/v2/devices/{device_id}/ack")
@router.post("/api/devices/{device_id}/receipt")
@router.post("/api/v1/devices/{device_id}/receipt")
@router.post("/api/v2/devices/{device_id}/receipt")
@router.post("/api/devices/{device_id}/receipts")
@router.post("/api/devices/{device_id}/confirm")
@router.post("/api/delivery/{device_id}/ack")
@router.post("/api/receipts/{device_id}")
def acknowledge_target(
    device_id: int,
    request: Request,
    body: dict[str, Any] = Body(default_factory=dict),  # noqa: B008
) -> dict[str, Any]:
    target_no = _extract_target_no(body)
    with db.get_conn(request.app.state.settings) as conn:
        result, state = db.acknowledge_target(conn, device_id, target_no)
        if result == "device_not_found":
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"device {device_id} not found"
            )
        if result == "not_claimed":
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"target {target_no} was never claimed by device {device_id}; "
                "a device can only acknowledge a 编号 it has claimed",
            )
    assert state is not None
    return _ack_response(device_id, target_no, result, state)


@router.post(
    "/api/receipts",
    summary="Post a receipt using a body that carries device_id and target 编号",
)
def post_receipt(
    request: Request,
    body: dict[str, Any] = Body(default_factory=dict),  # noqa: B008
) -> dict[str, Any]:
    device_id = _device_id_from_body(body)
    target_no = _extract_target_no(body)
    with db.get_conn(request.app.state.settings) as conn:
        result, state = db.acknowledge_target(conn, device_id, target_no)
        if result == "device_not_found":
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"device {device_id} not found"
            )
        if result == "not_claimed":
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"target {target_no} was never claimed by device {device_id}; "
                "a device can only acknowledge a 编号 it has claimed",
            )
    assert state is not None
    return _ack_response(device_id, target_no, result, state)


@router.post(
    "/api/claims",
    summary="Claim the current target using a body that carries device_id",
)
def post_claim(
    request: Request,
    body: dict[str, Any] = Body(default_factory=dict),  # noqa: B008
) -> dict[str, Any]:
    device_id = _device_id_from_body(body)
    with db.get_conn(request.app.state.settings) as conn:
        target, repeated, claim_times = db.claim_target(conn, device_id)
        if target is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"device {device_id} not found"
            )
        state = db.get_delivery_state(conn, device_id)
    assert state is not None
    return _claim_view(state, repeated=repeated, claim_times=claim_times)


# --- 查询 (operator delivery view) ---------------------------------------

@router.get(
    "/api/devices/{device_id}/delivery",
    summary="Current target, last confirmed config and confirmation flag",
)
@router.get("/api/v1/devices/{device_id}/delivery")
@router.get("/api/v2/devices/{device_id}/delivery")
@router.get("/api/devices/{device_id}/confirmation")
@router.get("/api/devices/{device_id}/confirmations")
@router.get("/api/devices/{device_id}/status")
@router.get("/api/devices/{device_id}/target")
@router.get("/api/v1/devices/{device_id}/target")
@router.get("/api/v2/devices/{device_id}/target")
# The receipt/ack resource is also readable: GET returns the delivery view.
@router.get("/api/devices/{device_id}/ack")
@router.get("/api/v1/devices/{device_id}/ack")
@router.get("/api/v2/devices/{device_id}/ack")
@router.get("/api/devices/{device_id}/receipt")
@router.get("/api/v1/devices/{device_id}/receipt")
@router.get("/api/devices/{device_id}/receipts")
@router.get("/api/delivery/{device_id}")
@router.get("/api/receipts/{device_id}")
def delivery_status(device_id: int, request: Request) -> dict[str, Any]:
    with db.get_conn(request.app.state.settings) as conn:
        if db.get_device(conn, device_id) is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"device {device_id} not found"
            )
        # A device that has never been saved/claimed still has a current
        # target: materialise the baseline from its stored configuration.
        db.ensure_target_row(conn, device_id)
        state = db.get_delivery_state(conn, device_id)
    assert state is not None
    return state


@router.get(
    "/api/delivery",
    summary="Delivery state for every device (operator overview)",
)
def delivery_overview(request: Request) -> dict[str, Any]:
    with db.get_conn(request.app.state.settings) as conn:
        devices = db.list_delivery_states(conn)
    return {"total": len(devices), "devices": devices}
