The missing outgoing payment was received by the admin webhook at
2026-12-14 15:12:55 with reference
`PDP-bajcu8o06s-20261214151219-2154`, event `transfer.paid`, amount NGN 100,
and status `CONFIRMED`.

The payload uses legacy flat fields. `accountNumber` identifies the beneficiary;
`sourceAccountNumber` identifies Lassod HR's paying wallet. The previous router
ignored `sourceAccountNumber` and looked up the beneficiary as a Client Wallet.
This prevented the outgoing event from reaching demo3. The admin audit row's
`source_account_number` is correct, while its `account_number` contains the
beneficiary account. The original payload remains preserved in `data_details`.

Deploy the updated `buypower_admin` app on the production admin bench, then
restart its Python workers. This change requires no schema migration.

First preview delivery of this specific event:

```bash
bench --site lassod.purpledove.net execute buypower_admin.buypower_admin.resend_webhooks.resend_webhooks_to_clients --kwargs '{"transaction_reference":"PDP-bajcu8o06s-20261214151219-2154","event":"transfer.paid","dry_run":True}'
```

Verify that the preview shows `status: ready` and
`site_name: demo3.purpledove.net`. If it shows `unroutable`, check that the source
account is registered to demo3 in Client Wallet. No webhook is sent by the preview.

After confirming that destination, replay only this confirmed bank event:

```bash
bench --site lassod.purpledove.net execute buypower_admin.buypower_admin.resend_webhooks.resend_webhooks_to_clients --kwargs '{"transaction_reference":"PDP-bajcu8o06s-20261214151219-2154","event":"transfer.paid","dry_run":False}'
```

Expected result: `success: 1`, `errors: 0`, and the item reports `forwarded`.
Then refresh the Lassod HR wallet statement on demo3 and check for the NGN 100
debit with that reference. This is a webhook replay, not a bank transfer request.
It does not call BuyPower's transfer API or initiate another payment. A paid
event updates Transaction History and the client log; it does not debit the
wallet a second time. Replays of other event types can affect balances, so this
command is intentionally restricted to this `transfer.paid` reference.

Verification:

```bash
python -m unittest buypower_admin.tests.test_wallet_webhooks
```

The tests cover legacy and nested payloads, incoming routing, client response
validation, missing destinations, signature rejection, dry-run replay, and the
client receiver's paid-event behavior. All network calls in the tests are mocked.
