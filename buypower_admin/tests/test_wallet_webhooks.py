import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from buypower_admin.buypower_admin import resend_webhooks as replay
from buypower_admin.buypower_admin import utils


def flat_transfer():
    # Production payload shape: accountNumber is the beneficiary, not the wallet.
    return {"event": "transfer.paid", "data": {
        "transactionReference": "PDP-test-payment", "accountNumber": "2000000002",
        "sourceAccountNumber": "1000000001", "sourceAccountName": "HR Wallet",
        "destinationAccountNumber": "2000000002", "destinationAccountName": "Payee",
        "amount": 100, "type": "OUTFLOW", "status": "CONFIRMED", "metadata": {},
    }}


class TestWalletWebhooks(TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch.object(frappe.local, "flags", frappe._dict(in_test=False), create=True).start()
        self.response = {}
        patch.object(frappe.local, "response", self.response, create=True).start()
        self.payload = flat_transfer()
        patch.object(frappe, "request", SimpleNamespace(
            headers={}, get_data=lambda: json.dumps(self.payload).encode()
        ), create=True).start()
        self.wallet = frappe._dict(name="HR Wallet", wallet_name="HR Wallet", account_number="1000000001",
                                  site_name="demo3.example.test", wallet_status="Active")
        self.get_all = patch.object(frappe, "get_all", return_value=[self.wallet]).start()
        self.get_doc = patch.object(frappe, "get_doc").start()
        self.db = SimpleNamespace(commit=Mock())
        patch.object(frappe, "db", self.db).start()
        self.log_error = patch.object(frappe, "log_error").start()
        self.post = patch.object(utils.requests, "post", return_value=self.ack()).start()

    @staticmethod
    def ack(body=None, code=200):
        return SimpleNamespace(status_code=code, text="response", json=lambda: (
            {"message": {"success": True}} if body is None else body
        ))

    def test_actual_legacy_shape_routes_by_source_not_beneficiary(self):
        result = utils.wallet_log()
        self.assertTrue(result["success"])
        self.assertEqual(self.get_all.call_args.kwargs["filters"], {"account_number": "1000000001"})
        values = self.get_doc.call_args.args[0]
        self.assertEqual(values["account_number"], "1000000001")
        self.assertEqual(values["transaction_type"], "OUTFLOW")
        self.assertEqual(json.loads(values["data_details"]), self.payload)
        self.assertEqual(self.post.call_args.args[0],
                         "https://demo3.example.test/api/method/purpledove_payment.utils.wallet_log")
        data = self.post.call_args.kwargs["json"]["data"]
        self.assertEqual(data["source"]["accountNumber"], "1000000001")
        self.assertEqual(data["reference"], "PDP-test-payment")
        self.assertNotIn("source", self.payload["data"])

    def test_nested_v2_payload_still_uses_originating_site(self):
        self.payload = {"type": "transfer.paid", "data": {
            "reference": "v2-ref", "source": {"accountNumber": "1000000001"},
            "destination": {"accountNumber": "2000000002"},
            "amount": {"value": 100}, "metadata": {"site": "origin.example.test"},
        }}
        self.assertTrue(utils.wallet_log()["success"])
        self.get_all.assert_not_called()
        self.assertTrue(self.post.call_args.args[0].startswith("https://origin.example.test/"))

    def test_string_metadata_and_metadata_source_account_are_supported(self):
        del self.payload["data"]["sourceAccountNumber"]
        self.payload["data"]["metadata"] = json.dumps({"source_account_number": "1000000001"})
        self.assertTrue(utils.wallet_log()["success"])
        self.assertEqual(self.get_all.call_args.kwargs["filters"], {"account_number": "1000000001"})

    def test_no_source_never_looks_up_beneficiary_as_paying_wallet(self):
        del self.payload["data"]["sourceAccountNumber"]
        self.assertFalse(utils.wallet_log()["success"])
        self.get_all.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual(self.response["http_status_code"], 503)

    def test_unregistered_source_keeps_audit_log_and_returns_retryable_failure(self):
        self.get_all.return_value = []
        self.assertFalse(utils.wallet_log()["success"])
        self.get_doc.return_value.insert.assert_called_once_with(ignore_permissions=True)
        self.db.commit.assert_called_once_with()
        self.post.assert_not_called()
        self.assertEqual(self.response["http_status_code"], 503)
        self.assertEqual(self.log_error.call_args.kwargs["title"], "Webhook Not Forwarded")

    def test_http_200_with_client_failure_is_retried_and_not_acknowledged(self):
        self.post.return_value = self.ack({"message": {"success": False, "error": "Failed to insert log"}})
        self.assertFalse(utils.wallet_log()["success"])
        self.assertEqual(self.post.call_count, 3)
        self.assertEqual(self.response["http_status_code"], 502)
        self.assertEqual(self.log_error.call_args.kwargs["title"], "Wallet Forwarding Failed")

    def test_http_200_without_explicit_client_success_is_not_acknowledged(self):
        self.post.return_value = self.ack({"message": "login page"})
        self.assertFalse(utils.wallet_log()["success"])
        self.assertEqual(self.post.call_count, 3)

    def test_client_can_acknowledge_without_frappe_message_envelope(self):
        self.post.return_value = self.ack({"success": True})
        self.assertTrue(utils.wallet_log()["success"])
        self.assertEqual(self.post.call_count, 1)

    def test_transient_network_failure_then_client_success(self):
        self.post.side_effect = [utils.requests.Timeout("timeout"), self.ack()]
        self.assertTrue(utils.wallet_log()["success"])
        self.assertEqual(self.post.call_count, 2)

    def test_audit_is_committed_before_remote_delivery(self):
        def deliver(*args, **kwargs):
            self.db.commit.assert_called_once_with()
            return self.ack()
        self.post.side_effect = deliver
        self.assertTrue(utils.wallet_log()["success"])

    def test_incoming_legacy_event_still_routes_to_credited_wallet(self):
        self.payload = {"event": "static_account.transaction.created", "data": {
            "accountNumber": "1000000001", "sourceAccountNumber": "2000000002",
            "transactionReference": "inflow", "amount": 100,
        }}
        self.assertTrue(utils.wallet_log()["success"])
        self.assertEqual(self.get_all.call_args.kwargs["filters"], {"account_number": "1000000001"})
        self.assertEqual(self.get_doc.call_args.args[0]["transaction_type"], "INFLOW")
        self.assertEqual(self.post.call_args.kwargs["json"]["data"]["destination"]["accountNumber"], "1000000001")

    def test_invalid_signature_never_logs_or_forwards(self):
        with patch.object(utils, "_verify_webhook_signature", return_value=False):
            self.assertFalse(utils.wallet_log()["success"])
        self.get_doc.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual(self.response["http_status_code"], 401)

    def test_invalid_payload_is_rejected(self):
        self.payload = {"data": {}}
        self.assertFalse(utils.wallet_log()["success"])
        self.get_doc.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual(self.response["http_status_code"], 400)

    def test_normalised_paid_event_is_logged_and_updates_client_without_moving_money(self):
        from purpledove_payment import utils as client
        from purpledove_payment.purpledove_payment.doctype.transaction_history.transaction_history import TransactionHistory

        canonical = utils._normalise_wallet_payload(self.payload)
        self.db.exists = Mock(return_value=False)
        with patch.object(frappe, "request", SimpleNamespace(
            headers={}, get_data=lambda: json.dumps(canonical).encode()
        )), patch.object(TransactionHistory, "update_status") as update, \
                patch.object(client, "_reverse_failed_transfer") as reverse, \
                patch.object(client, "_handle_inflow") as inflow:
            result = client.wallet_log()

        self.assertTrue(result["success"])
        values = self.get_doc.call_args.args[0]
        self.assertEqual(values["doctype"], "Purpledove Payment Log")
        self.assertEqual(values["account_number"], "1000000001")
        self.assertEqual(values["source_account_number"], "1000000001")
        self.assertEqual(values["event"], "transfer.paid")
        self.assertEqual(values["amount"], 100)
        update.assert_called_once_with("PDP-test-payment", "Successful", canonical["data"])
        reverse.assert_not_called()
        inflow.assert_not_called()

    def replay_log(self):
        log = frappe._dict(name="bank-log", transaction_reference="PDP-test-payment",
                           event="transfer.paid", data_details=json.dumps(self.payload))
        self.get_all.side_effect = [[log], [self.wallet]]

    def test_targeted_replay_uses_same_source_routing_and_acknowledgement(self):
        self.replay_log()
        result = replay.resend_webhooks_to_clients("PDP-test-payment", "transfer.paid")
        self.assertEqual(result["success"], 1)
        self.assertEqual(self.get_all.call_args_list[0].kwargs["filters"],
                         {"transaction_reference": "PDP-test-payment", "event": "transfer.paid"})
        self.assertEqual(result["items"][0]["site_name"], "demo3.example.test")
        self.assertEqual(self.post.call_args.kwargs["json"]["data"]["source"]["accountNumber"], "1000000001")

    def test_targeted_replay_dry_run_never_delivers(self):
        self.replay_log()
        result = replay.resend_webhooks_to_clients("PDP-test-payment", "transfer.paid", dry_run=True)
        self.post.assert_not_called()
        self.assertEqual(result["items"][0]["status"], "ready")
        self.assertTrue(result["dry_run"])

    def test_targeted_replay_does_not_claim_success_on_client_failure(self):
        self.replay_log()
        self.post.return_value = self.ack({"message": {"success": False}})
        result = replay.resend_webhooks_to_clients("PDP-test-payment", "transfer.paid")
        self.assertEqual(result["success"], 0)
        self.assertEqual(result["errors"], 1)

    def test_http_replay_requires_system_manager(self):
        with patch.object(frappe, "only_for", side_effect=frappe.PermissionError), \
                patch.object(replay, "resend_webhooks_to_clients") as resend:
            with self.assertRaises(frappe.PermissionError):
                replay.resend_webhooks("PDP-test-payment")
        resend.assert_not_called()
