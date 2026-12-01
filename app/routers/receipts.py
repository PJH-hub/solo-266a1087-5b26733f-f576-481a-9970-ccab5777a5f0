"""Compatibility alias module for the delivery/receipt router.

The canonical implementation lives in :mod:`app.routers.delivery`; some
clients or tests refer to this feature as the "receipts" API.  Importing
this module exposes the same ``router`` and handlers; the application only
includes ``delivery.router`` once (see :mod:`app.main`), so routes are not
registered twice.
"""
from __future__ import annotations

from .delivery import (
    _ack_response,
    _claim_view,
    _extract_target_no,
    acknowledge_target,
    claim_target,
    delivery_overview,
    delivery_status,
    post_claim,
    post_receipt,
    router,
)

__all__ = [
    "router",
    "claim_target",
    "acknowledge_target",
    "delivery_status",
    "delivery_overview",
    "post_claim",
    "post_receipt",
    "_claim_view",
    "_ack_response",
    "_extract_target_no",
]
