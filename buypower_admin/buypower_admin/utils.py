import frappe
import json
import hmac
import hashlib
import requests
from copy import deepcopy

def safe_log_error(message, title="Log"):
    """Safely log errors with proper title length limits"""
    # Ensure title doesn't exceed 130 characters
    if len(title) > 130:
        title = title[:127] + "..."
    
    # Ensure message doesn't exceed reasonable limits
    if len(str(message)) > 3000:
        message = str(message)[:3000] + "... (truncated)"
    
    try:
        frappe.log_error(message=str(message), title=title)
    except Exception:
        # If logging still fails, use print as fallback
        print(f"Log failed: {title} - {str(message)[:100]}")





def _verify_webhook_signature(raw_body):
    """
    Verify a BuyPower MFB webhook signature (HMAC-SHA256 hex over the raw body).

    If a signature header is present it MUST validate against
    `buypower_webhook_secret`; if absent, the call is treated as trusted.
    """
    try:
        headers = getattr(frappe.request, "headers", {}) or {}
        signature = headers.get("x-buypower-signature") or headers.get("x-panbox-signature")
    except Exception:
        signature = None

    if not signature:
        return True

    secret = frappe.conf.get("buypower_webhook_secret")
    if not secret:
        # No secret configured — cannot verify. Allow through and warn.
        frappe.logger().warning(
            "Webhook received with signature header but buypower_webhook_secret is not configured — "
            "treating as trusted. Set buypower_webhook_secret in site_config.json to enforce verification."
        )
        return True

    if isinstance(raw_body, str):
        raw_body = raw_body.encode("utf-8")
    computed = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed, signature)


def _webhook_object(value, label):
    if not value:
        return {}
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError(f"Webhook {label} must be an object")
    return value


def _normalise_wallet_payload(payload):
    """Support nested v2 and flat legacy fields without changing the audit payload."""
    payload = deepcopy(_webhook_object(payload, "payload"))
    event = payload.get("type") or payload.get("event")
    if not isinstance(event, str) or not event:
        raise ValueError("Webhook event is required")
    data = _webhook_object(payload.get("data"), "data")
    metadata = _webhook_object(data.get("metadata"), "metadata")
    source = _webhook_object(data.get("source"), "source")
    destination = _webhook_object(data.get("destination"), "destination")
    for nested, prefix in ((source, "source"), (destination, "destination")):
        for key in ("accountNumber", "accountName", "bankName", "bankCode"):
            flat_key = prefix + key[0].upper() + key[1:]
            if not nested.get(key) and data.get(flat_key):
                nested[key] = data[flat_key]
    is_transfer = "transfer" in event.lower() or "outflow" in event.lower()
    if is_transfer and not source.get("accountNumber") and metadata.get("source_account_number"):
        source["accountNumber"] = metadata["source_account_number"]
    if not is_transfer and not destination.get("accountNumber") and data.get("accountNumber"):
        destination["accountNumber"] = data["accountNumber"]
    if not data.get("reference") and data.get("transactionReference"):
        data["reference"] = data["transactionReference"]
    data.update(source=source, destination=destination, metadata=metadata)
    payload["data"] = data
    return payload


def _resolve_client_site(payload):
    event = payload.get("type") or payload.get("event")
    data = payload["data"]
    is_transfer = "transfer" in event.lower() or "outflow" in event.lower()
    # Legacy outgoing payloads use accountNumber for the BENEFICIARY. Only
    # the explicit source account is safe for looking up the paying wallet.
    our_account = data["source" if is_transfer else "destination"].get("accountNumber")
    site_name = data["metadata"].get("site") if is_transfer else None
    client_wallet = None
    if not site_name and our_account:
        wallets = frappe.get_all(
            "Client Wallet",
            filters={"account_number": our_account},
            fields=["name", "wallet_name", "account_number", "site_name", "wallet_status"],
            limit=1,
        )
        if wallets:
            client_wallet = wallets[0]
            site_name = client_wallet.site_name
    return site_name, client_wallet, our_account


def _forward_to_site(site_name, payload):
    """Only acknowledge forwarding after the client explicitly accepts the event."""
    data = payload.get("data", {}) or {}
    reference = data.get("reference") or data.get("transactionReference")
    event = payload.get("type") or payload.get("event")
    if not site_name:
        frappe.log_error(
            title="Webhook Not Forwarded",
            message=f"No client site for event={event!r}, reference={reference!r}; check the source wallet registration.",
        )
        return False
    url = f"https://{site_name}/api/method/purpledove_payment.utils.wallet_log"
    last_err = None
    for attempt in range(3):
        try:
            response = requests.post(url, json=payload, timeout=5)
            if response.status_code == 200:
                body = response.json()
                result = body.get("message", body) if isinstance(body, dict) else None
                if isinstance(result, dict) and result.get("success") is True:
                    return True
                detail = result.get("error") if isinstance(result, dict) else None
                last_err = f"Client did not acknowledge success: {str(detail or result)[:200]}"
            else:
                last_err = f"HTTP {response.status_code}: {response.text[:200]}"
        except Exception as error:
            last_err = str(error)[:200]
    frappe.log_error(
        title="Wallet Forwarding Failed",
        message=f"Gave up forwarding event={event!r} to {url} (reference={reference!r}) after 3 attempts: {last_err}",
    )
    return False


@frappe.whitelist(allow_guest=True)
def wallet_log():
    """
    Central BuyPower MFB webhook receiver.

    Verifies the signature, logs the event, and forwards it to the originating
    client site. Handles v2 `{type, data}` and legacy `{event, data}`:
      - static_account.transaction.created / invoice.paid -> inflow
      - transfer.pending | transfer.paid | transfer.failed -> outflow
    """
    try:
        raw = frappe.request.get_data()  # raw bytes for signature verification

        if not _verify_webhook_signature(raw):
            frappe.local.response["http_status_code"] = 401
            return {"success": False, "error": "Invalid webhook signature"}

        original_payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        payload = _normalise_wallet_payload(original_payload)

        # v2 uses "type"; legacy uses "event"
        event = payload.get("type") or payload.get("event")
        data = payload.get("data", {}) or {}

        # Normalize nested BuyPower fields (with legacy fallbacks)
        source = data.get("source", {}) or {}
        destination = data.get("destination", {}) or {}
        amount_obj = data.get("amount", {})
        amount = float(amount_obj.get("value", 0)) if isinstance(amount_obj, dict) else float(amount_obj or 0)
        metadata = data.get("metadata", {}) or {}

        # Accept any event type - no restrictions. Transfer events are checked
        # FIRST: 'transfer.paid' contains the substring 'paid', which would
        # otherwise classify the event as an inflow — that misrouted status
        # webhooks (our_account resolved to the external beneficiary, the
        # Client Wallet lookup failed, and the event was silently dropped
        # instead of forwarded to the client site).
        event_name = (event or "").lower()
        is_transfer = "transfer" in event_name or "outflow" in event_name
        is_inflow = not is_transfer and (
            "inflow" in event_name or "created" in event_name or "paid" in event_name
        )
        transaction_type = "OUTFLOW" if is_transfer else ("INFLOW" if is_inflow else "")

        # Use raw status from webhook (no mapping)
        log_status = data.get("status") or (event.split(".")[-1] if event else "")

        site_name, client_wallet_info, our_account = _resolve_client_site(payload)

        # Insert admin log (doctype name has a double space, kept as-is)
        # autoname uses transaction_reference + hash to allow reversals/refunds
        wallet_log_doc = frappe.get_doc({
            "doctype": "Purpledove Admin  Log",
            "event": event,
            "transaction_reference": data.get("reference") or data.get("transactionReference"),
            "session_id": data.get("sessionId"),
            "account_number": our_account,
            "account_type": data.get("type") or data.get("accountType"),
            "amount": amount,
            "source_account_name": source.get("accountName") or data.get("sourceAccountName"),
            "source_account_number": source.get("accountNumber") or data.get("sourceAccountNumber"),
            "source_bank_name": source.get("bankName") or data.get("sourceBankName"),
            "source_bank_code": source.get("bankCode") or data.get("sourceBankCode"),
            "destination_account_number": destination.get("accountNumber") or data.get("destinationAccountNumber"),
            "destination_account_name": destination.get("accountName") or data.get("destinationAccountName"),
            "destination_bank_name": destination.get("bankName") or data.get("destinationBankName"),
            "destination_bank_code": destination.get("bankCode") or data.get("destinationBankCode"),
            "transaction_type": transaction_type,
            "status": log_status,
            "narration": data.get("narration"),
            "metadata": json.dumps(metadata),
            "data_details": json.dumps(original_payload),
        })
        wallet_log_doc.insert(ignore_permissions=True)

        # Keep the original bank event even when delivery fails. BuyPower
        # receives a non-2xx response so it can retry the webhook, not the payment.
        frappe.db.commit()
        if not _forward_to_site(site_name, payload):
            frappe.local.response["http_status_code"] = 502 if site_name else 503
            return {
                "success": False,
                "message": "Webhook logged, but client delivery failed",
                "forwarded_to": site_name,
                "transaction_reference": data.get("reference"),
            }

        return {
            "success": True,
            "message": "Data logged successfully",
            "forwarded_to": site_name,
            "client_wallet": client_wallet_info,
        }

    except (json.JSONDecodeError, ValueError) as error:
        frappe.local.response["http_status_code"] = 400
        return {"success": False, "error": str(error)}
    except Exception as e:
        frappe.local.response["http_status_code"] = 500
        frappe.log_error(title="Wallet Log Error", message=str(e))
        return {"success": False, "error": str(e)}


@frappe.whitelist(allow_guest=True)
def client_wallet():
    """Handle wallet creation and update requests from client systems"""
    try:
        # Get the raw request for debugging - FIXED LINE 103
        raw_data = frappe.request.get_data(as_text=True)
        safe_log_error(f"Raw data: {raw_data[:200]}", "Client Req")

        # Get the incoming request data - handle multiple formats
        payload = None

        # Try JSON first
        try:
            payload = json.loads(raw_data)
            safe_log_error("Successfully parsed as JSON", "Req Format")
        except json.JSONDecodeError:
            # Try form data
            form_data = frappe.form_dict
            safe_log_error(f"Form data: {dict(form_data)}", "Form Data")

            if form_data.get('event') and form_data.get('data'):
                try:
                    data_value = form_data.get('data')
                    if isinstance(data_value, str):
                        parsed_data = json.loads(data_value)
                    else:
                        parsed_data = data_value

                    payload = {
                        'event': form_data.get('event'),
                        'data': parsed_data
                    }
                    safe_log_error("Successfully parsed form data", "Req Format")
                except json.JSONDecodeError as e:
                    safe_log_error(f"Form JSON error: {str(e)[:50]}", "Form Err")
                    return {"success": False, "error": "Invalid JSON in form data"}
            else:
                safe_log_error("No valid event/data in form", "Form Err")
                return {"success": False, "error": "Invalid request format - no event/data found"}

        if not payload:
            return {"success": False, "error": "Could not parse request data"}

        # Log the parsed payload safely
        log_payload = payload.copy()
        if log_payload.get("data", {}).get("bvn"):
            log_payload["data"]["bvn"] = "***masked***"
        safe_log_error(f"Payload: {json.dumps(log_payload, indent=2)[:300]}", "Parsed Payload")

        # Extract the "event" and "data" fields from the payload
        event = payload.get("event")
        transaction_data = payload.get("data", {})

        # Handle different event types
        if event == "wallet_deleted":
            return _handle_wallet_deletion(transaction_data)
        elif event == "wallet_updated":
            return _handle_wallet_update(transaction_data)
        elif event == "wallet_created":
            return _handle_wallet_creation(transaction_data)
        else:
            return _handle_wallet_creation(transaction_data)  # Default to creation for backward compatibility

    except json.JSONDecodeError as e:
        safe_log_error(f"JSON decode error: {str(e)}", "JSON Error")
        return {"success": False, "error": "Invalid JSON payload"}
    except Exception as e:
        safe_log_error(f"Error: {str(e)[:100]}", "Creation Error")
        return {"success": False, "error": str(e)}


def _handle_wallet_deletion(transaction_data):
    """Handle wallet deletion from client system"""
    try:
        wallet_name = transaction_data.get("wallet_name")
        account_number = transaction_data.get("account_number")

        if not wallet_name or not account_number:
            return {"success": False, "error": "wallet_name and account_number are required"}

        # Find and delete the Client Wallet record
        existing_wallet = frappe.db.exists("Client Wallet", {
            "account_number": account_number
        })

        if existing_wallet:
            frappe.delete_doc("Client Wallet", existing_wallet, ignore_permissions=True)
            frappe.db.commit()
            safe_log_error(f"Deleted wallet: {wallet_name}", "Deletion Success")
            return {"success": True, "message": "Wallet deleted successfully"}
        else:
            safe_log_error(f"Wallet not found: {wallet_name}", "Deletion Skip")
            return {"success": True, "message": "Wallet not found, already deleted"}

    except Exception as e:
        safe_log_error(f"Deletion error: {str(e)[:100]}", "Del Error")
        return {"success": False, "error": str(e)}


def _handle_wallet_update(transaction_data):
    """Handle wallet update from client system"""
    try:
        wallet_name = transaction_data.get("wallet_name")
        account_number = transaction_data.get("account_number")
        site_name = transaction_data.get("site_name")

        if not wallet_name or not account_number or not site_name:
            return {"success": False, "error": "wallet_name, account_number, and site_name are required"}

        # Find existing wallet by account_number (unique identifier)
        existing_wallet_name = frappe.db.get_value("Client Wallet",
            {"account_number": account_number}, "name")

        if existing_wallet_name:
            # Update existing wallet
            doc = frappe.get_doc("Client Wallet", existing_wallet_name)

            # Update all fields
            fields_to_update = ['wallet_name', 'site_name', 'currency', 'wallet_id', 'description',
                              'bvn', 'account_type', 'bank_code', 'bank_name', 'exchange_ref', 'business_id']

            for field in fields_to_update:
                if field in transaction_data:
                    setattr(doc, field, transaction_data.get(field))

            doc.save(ignore_permissions=True)
            frappe.db.commit()

            safe_log_error(f"Updated wallet: {wallet_name} (site: {site_name})", "Update Success")
            return {"success": True, "message": "Wallet updated successfully", "updated_fields": fields_to_update}
        else:
            # Wallet doesn't exist, create it
            safe_log_error(f"Wallet not found, creating new: {wallet_name}", "Update-Create")
            return _handle_wallet_creation(transaction_data)

    except Exception as e:
        safe_log_error(f"Update error: {str(e)[:100]}", "Update Error")
        return {"success": False, "error": str(e)}
        
def _handle_wallet_creation(transaction_data):
    """Handle wallet creation from client system"""
    try:
        # Check if required wallet data is present
        wallet_name = transaction_data.get("wallet_name")
        if not wallet_name:
            return {"success": False, "error": "wallet_name is required"}
        
        # Get site_name from transaction data, with fallback
        site_name = transaction_data.get("site_name", "")
        if not site_name:
            return {"success": False, "error": "site_name is required"}
        
        # Handle BVN validation more gracefully
        bvn = transaction_data.get("bvn")
        bvn_to_save = None
        bvn_warning = None
        
        if bvn:
            # Remove any spaces or special characters
            bvn_clean = ''.join(filter(str.isdigit, str(bvn)))
            
            # Check if BVN is exactly 11 digits
            if len(bvn_clean) == 11:
                bvn_to_save = bvn_clean
                safe_log_error(f"Valid BVN for wallet: {wallet_name}", "BVN Valid")
            else:
                # Option 1: Skip BVN and continue (more graceful)
                bvn_warning = f"Invalid BVN provided ({len(bvn_clean)} digits), wallet created without BVN"
                safe_log_error(bvn_warning, "BVN Warning")
                
                # Option 2: Return error (stricter approach)
                # return {"success": False, "error": "BVN must be exactly 11 digits"}
        
        safe_log_error(f"Processing wallet: {wallet_name} for site: {site_name}", "Processing")
        
        # Check if a wallet with the same name already exists for this site
        existing_wallet = frappe.db.exists("Client Wallet", {
            "wallet_name": wallet_name,
            "site_name": site_name
        })
        
        if existing_wallet:
            # Get existing wallet details for logging
            existing_doc = frappe.get_doc("Client Wallet", existing_wallet)
            safe_log_error(f"Replacing existing wallet: {wallet_name}", "Replacing")
            
            # Delete the existing record
            frappe.delete_doc("Client Wallet", existing_wallet, ignore_permissions=True)
            frappe.db.commit()
        
        # Create a new record in the Client Wallet Doctype
        wallet_data = {
            "doctype": "Client Wallet",
            "site_name": site_name,
            "wallet_name": wallet_name,
            "currency": transaction_data.get("currency", "NGN"),
            "wallet_id": transaction_data.get("wallet_id"),
            "description": transaction_data.get("description"),
            "account_number": transaction_data.get("account_number"),
            "exchange_ref": transaction_data.get("exchange_ref"),
            "business_id": transaction_data.get("business_id"),
            "account_type": transaction_data.get("account_type", "Wallet"),
            "bank_code": transaction_data.get("bank_code"),
            "bank_name": transaction_data.get("bank_name")
        }
        
        # Only add BVN if it's valid
        if bvn_to_save:
            wallet_data["bvn"] = bvn_to_save
        
        client_wallet_doc = frappe.get_doc(wallet_data)
        
        # Save the document
        client_wallet_doc.save(ignore_permissions=True)
        frappe.db.commit()
        
        # Log successful creation
        safe_log_error(f"Successfully created Client Wallet: {wallet_name}", "Success")

        response = {
            "success": True, 
            "message": "Wallet created successfully",
            "wallet_data": client_wallet_doc.as_dict()
        }
        
        # Add warning if BVN was invalid
        if bvn_warning:
            response["warning"] = bvn_warning
        
        return response

    except json.JSONDecodeError as e:
        safe_log_error(f"JSON decode error: {str(e)}", "JSON Error")
        return {"success": False, "error": "Invalid JSON payload"}
    except frappe.ValidationError as e:
        # Handle Frappe validation errors specifically - FIXED LINE 249
        error_msg = str(e)
        safe_log_error(f"Validation error: {error_msg[:100]}", "Val Error")
        return {"success": False, "error": error_msg}
    except Exception as e:
        error_msg = str(e)
        safe_log_error(f"Error: {error_msg[:100]}", "Creation Error")
        return {"success": False, "error": error_msg}