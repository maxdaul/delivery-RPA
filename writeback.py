from time import monotonic

from execution_log import RunLog
from onec import OneC, OneCError
from orders import calculation_key
from state import Store
from tariffs import CARRIERS, Comparison


CONFIRMED = {"SAVED", "ALREADY_EXISTS", "STALE_VERSION", "ORDER_CANCELLED"}


def build_packet(snapshot: dict, result: Comparison) -> dict:
    best = result.best
    return {
        **calculation_key(snapshot),
        "order_number": snapshot["order_number"],
        "order_date": snapshot["order_date"],
        "owner": snapshot["owner"],
        "status": result.status,
        "recommendation": CARRIERS[best.carrier] if best else "",
        "amount": str(best.amount) if best else None,
        "days": best.calendar_days() if best else None,
        "explanation": result.explanation,
        "incomplete_reason": result.incomplete_reason,
        "shipment": {
            "origin": snapshot["origin_city"],
            "destination": snapshot["destination_city"],
            "mode": snapshot["mode"],
            "date": snapshot["shipping_date"],
            "places": snapshot["places"],
        },
        "rows": [row.record() for row in result.rows],
    }


def send_packet(
    store: Store, client: OneC, log: RunLog, packet: dict, *, recovery: bool = False,
) -> str:
    started = monotonic()
    calculation_id = packet["calculation_id"]
    store.save_writeback(calculation_id, packet)
    if recovery:
        code = _check_then_write(client, packet)
    else:
        code = _write(client, packet)
        if code not in CONFIRMED:
            code = _check_then_write(client, packet)
    final = code in CONFIRMED
    store.record_writeback(calculation_id, code, confirmed=final)
    log.event("ONEC_WRITE", "ok" if final else "pending", code, elapsed=monotonic() - started,
              order_id=packet["order_id"], job_id=packet["job_id"], version=packet["version"], calculation_id=calculation_id)
    return code


def _write(client: OneC, packet: dict) -> str:
    try:
        return client.write_result(packet)
    except OneCError:
        return "WRITE_UNCONFIRMED"


def _check_then_write(client: OneC, packet: dict) -> str:
    try:
        if client.history_has(packet):
            return "ALREADY_EXISTS"
        client.select_job(packet["job_id"])
    except OneCError:
        return "HISTORY_UNAVAILABLE"
    return _write(client, packet)
