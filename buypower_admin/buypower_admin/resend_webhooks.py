import json

import frappe

from buypower_admin.buypower_admin.utils import (
    _forward_to_site,
    _normalise_wallet_payload,
    _resolve_client_site,
)


def resend_webhooks_to_clients(transaction_reference=None, event=None, dry_run=False):
    """Replay logged bank events, optionally limited to one reference/event.

    A dry run only resolves destinations; it never sends an HTTP request.
    This replays webhooks and does not call the bank's transfer API.
    """
    filters = {"transaction_reference": ["is", "set"]}
    if transaction_reference:
        filters["transaction_reference"] = transaction_reference
    if event:
        filters["event"] = event
    logs = frappe.get_all(
        "Purpledove Admin  Log",
        fields=["name", "transaction_reference", "event", "data_details"],
        filters=filters,
        order_by="creation asc, name asc",
        limit=500,
    )
    success_count = error_count = skipped_count = 0
    items = []
    for log in logs:
        item = {"name": log.name, "transaction_reference": log.transaction_reference, "event": log.event}
        items.append(item)
        try:
            if not log.data_details:
                item.update(status="skipped", error="No original webhook payload")
                skipped_count += 1
                continue
            payload = _normalise_wallet_payload(json.loads(log.data_details))
            site_name, _, _ = _resolve_client_site(payload)
            item["site_name"] = site_name
            if dry_run:
                item["status"] = "ready" if site_name else "unroutable"
                if not site_name:
                    error_count += 1
                continue
            if _forward_to_site(site_name, payload):
                item["status"] = "forwarded"
                success_count += 1
            else:
                item["status"] = "failed"
                error_count += 1
        except Exception as error:
            item.update(status="failed", error=str(error)[:200])
            error_count += 1
    return {"success": success_count, "errors": error_count, "skipped": skipped_count,
            "dry_run": bool(dry_run), "items": items}


@frappe.whitelist(methods=["POST"])
def resend_webhooks(transaction_reference=None, event=None, dry_run=False):
    """Only administrators may replay events that can affect wallet balances."""
    frappe.only_for("System Manager")
    return resend_webhooks_to_clients(transaction_reference, event, dry_run)
