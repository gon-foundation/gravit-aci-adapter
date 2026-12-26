# Gravit × ACI Worldwide: payment adapter (prototype)

Puts the [SAFR adapter](https://github.com/gon-foundation/gravit-safr-adapter) and the
[Gravit Verifier](https://github.com/gon-foundation/verifier) in front of ACI's Open Payment Platform (OPP).

**New here? [CHECK.md](CHECK.md) shows in one command what this does and what is not proven yet.**

| Part | What it does | Where |
|---|---|---|
| MCP guard | The agent talks to the guard, only the guard talks to ACI's MCP server. Reading passes. Refund, capture, reversal, rebill and chargeback need a signed envelope and independent evidence. | `gravit_aci/mcp_guard.py`, `mcp_server.py` |
| Payment module | Decide, authorise (PA), ask the mandate again, capture (CP) or void (RV). | `gravit_aci/module.py` |
| Observer | Decrypts ACI webhooks and reports money that moved without, or differently from, a decision. | `gravit_aci/webhook.py` |
| Evidence pack | All signed evidence on one payment, for a dispute; checked offline. | `gravit_aci/evidence.py` |

```bash
make setup PYTHON=python3.12
make check   # the same requests without and with Gravit
make test
make run     # 33 scenarios -> results/
```

## Status

- **Not connected to ACI.** ACI is simulated (`FakeOpp`). `http_transport` is written from ACI's public
  documentation and has not been tried against `eu-test.oppwa.com`. Not reviewed or endorsed by ACI.
- **Test keys and fictitious parties** (`gravit_aci/testkeys.py`).
- **Assumed, to be checked with a test account:** the names `amount` and `currency` in ACI's MCP tools and the
  shape of their answers (only `referenceId` is documented), and the path for reading one payment.
  `make probe` lists the differences (read only). Unknown tools and arguments are refused.

Built on the SAFR adapter at `d881735` (26 Dec 2026): operators sign the action itself, the mandate lists
the accounts that may be debited, and an older registry is refused. Records made for an earlier version of the SAFR adapter do not count.

## Rules added to the SAFR adapter

- The action names the payment instrument: `account` (checked against `allowed_accounts` of the mandate) and
  `instrument_sha3` (signed by the operators). A stored card is listed in the mandate by the hash of its id. A wallet
  token is new for each payment, so the mandate lists only the wallet, and the operators confirm the token.
- A person can release an escalated **amount** once, within 15 minutes, with a signature. A person cannot
  replace missing or failed evidence.
- The mandate is asked again before the capture. If it was suspended or revoked, the authorisation is voided.
  If its state is unknown (for example the registry expired), nothing is captured and nothing voided.
- An operation is written to the log before it is sent. Without an answer its state is `unknown` and it is not sent again.

## Known limits

- The journal is searched linearly and SQLite serves one host: fine for a pilot, not for ACI's volumes.
- A partly captured authorisation is not voided when the mandate ends; the rest is only not captured.
- An amount counts towards the aggregate limit even if ACI declines the payment.
- `unresolved()` lists operations with an unknown outcome; the observer reports the webhook, a person closes the case.
- The evidence pack contains the envelope and the records. Do not put personal data into trace steps.
- Refunds made outside the guard are not in its refund total. The observer reports them.

Licence: Apache-2.0
