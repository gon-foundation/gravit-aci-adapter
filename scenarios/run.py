"""Scenarios of the payment module, the MCP guard and the observer against a
simulated ACI. Deterministic: CI compares results/ byte for byte."""

import asyncio
import copy
import json
from pathlib import Path

from gravit_aci import evidence
from gravit_aci import testkeys as k
from gravit_aci.opp import from_amount

from .setup import CARD, WALLET_TOKEN, World

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    w, rows = World(), []

    def show(part, name, expected, out, status=None):
        got = status or out["status"]
        rows.append({"part": part, "scenario": name, "expected": expected, "result": got, "reason": out.get("reason", out.get("detail"))})
        print(f"{'ok ' if got == expected else 'BAD'} {part:8} {name:66} {got:22} {(rows[-1]['reason'] or '')[:70]}")
        return out

    P = "payment"
    first = show(P, "Payment within the mandate, checks confirmed", "success", w.pay("p1", 4_999))
    show(P, "Capture after dispatch", "success", w.module.capture(first["decision"], 4_999, "2026-12-26T10:00:00Z"))
    show(P, "Same payment captured again", "denied", w.module.capture(first["decision"], 4_999, "2026-12-26T10:01:00Z"))
    show(P, "Above the limit of the mandate", "denied", w.pay("p2", 60_000))
    show(P, "Consent confirmed by the wallet only", "held", w.pay("p3", 4_999, producers={"consent": ["wallet"], "offer": ["shop-catalogue", "price-witness"]}))
    show(P, "Price witness signs that the price is wrong", "held", w.pay("p4", 4_999, results={"price-witness": False}))
    show(P, "Checks made for 1.00 used for 49.99", "held", w.pay("p5", 4_999, checked_amount=100))
    show(P, "Stored card within the mandate", "success", w.pay("p5a", 1_000, instrument=CARD))
    other = {"registrationId": "d" * 32}
    show(P, "A card the mandate does not list", "denied", w.pay("p5b", 1_000, instrument=other))
    show(P, "Another wallet token than the one confirmed", "held", w.pay("p5c", 1_000, checked_instrument={**WALLET_TOKEN, "googlePay.paymentToken": "OTHER"}))
    show(P, "Another card handed over than the one in the signed request", "denied", w.pay("p5d", 1_000, sent_instrument=other))
    big = show(P, "Above the autonomous threshold", "held", w.pay("p6", 25_000))
    show(P, "...approved with a key that is not the approver's", "denied", w.module.release(k.approval(big["decision"], "2026-12-26T09:05:00Z", sign_as="shopping-agent"), WALLET_TOKEN, "2026-12-26T09:05:00Z"))
    show(P, "...approved by the duty manager", "success", w.module.release(k.approval(big["decision"], "2026-12-26T09:06:00Z"), WALLET_TOKEN, "2026-12-26T09:06:00Z"))
    w.opp.fail_next = "timeout_after"
    lost = show(P, "ACI does not answer: unknown, not sent again", "unknown", w.pay("p7", 1_000))
    third = show(P, "Payment authorised, goods not sent yet", "success", w.pay("p8", 3_000))
    w.event("shopper-42", "mandate-revoked", "2026-12-26T09:30:00Z")
    out = w.module.capture(third["decision"], 3_000, "2026-12-26T10:00:00Z")
    show(P, "Mandate revoked before the capture: no capture", "denied", out)
    show(P, "...and the authorisation is voided at ACI", "success", {}, out["void"])

    M = "mcp"
    call = lambda name, args: asyncio.run(w.guard.call(name, args, "2026-12-26T11:00:00Z"))
    at = {"at": "2026-12-26T11:00:00Z"}
    paid = first["payment_id"]
    show(M, "Agent reads transactions", "passed", call("search_transactions", {}))
    show(M, "Agent asks for a refund without an envelope", "denied", call("perform_refund", {"referenceId": paid, "amount": "49.99", "currency": "EUR"}))
    show(M, "Refund for goods that nobody confirms as returned", "held", call("perform_refund", w.refund_call("r1", paid, 1_500, producers={}, **at)))
    show(M, "Refund, return confirmed by carrier and warehouse", "success", call("perform_refund", w.refund_call("r2", paid, 1_500, **at)))
    show(M, "Same call again", "denied", call("perform_refund", w.refund_call("r2", paid, 1_500, **at)))
    show(M, "Envelope for 15.00, call for 45.00", "denied", call("perform_refund", w.refund_call("r3", paid, 1_500, call_amount=4_500, **at)))
    show(M, "Refunds together above the original payment", "denied", call("perform_refund", w.refund_call("r4", paid, 4_000, **at)))
    show(M, "Chargeback, which the mandate does not allow", "denied", call("perform_chargeback", w.refund_call("r5", paid, 1_500, tool="perform_chargeback", **at)))
    show(M, "A tool the guard does not know", "denied", call("perform_payout", {}))

    O = "observer"
    see = lambda p: w.observer.receive({"type": "PAYMENT", "payload": p}, "2026-12-26T12:00:00Z")
    out = see(w.opp.payments[paid]); show(O, "Webhook for a decided payment", "matches", out, out["finding"])
    missing = next(p for p in w.opp.payments.values() if p.get("merchantTransactionId") == lost["operation_id"])
    out = see(missing); show(O, "Webhook settles the payment without an answer", "matches", out, out["finding"])
    out = see({"id": "f" * 32, "paymentType": "RF", "amount": "300.00", "currency": "EUR", "result": {"code": "000.000.000"}})
    show(O, "Refund made past the guard", "no decision", out, out["finding"])
    out = see({**w.opp.payments[paid], "amount": "94.99"}); show(O, "ACI reports another amount than decided", "differs from decision", out, out["finding"])

    pack = evidence.build(w.module, first["decision"], k.key("shop-log"), k.MERCHANT, "2026-12-26T12:30:00Z")
    args = (k.pub("shop-log"), k.test_registry(), w.witness.checkpoint()["statement"])
    good = evidence.verify(pack, *args)
    forged = copy.deepcopy(pack)
    next(e for e in forged["entries"] if "outcome" in e["body"])["body"]["envelope"]["action"]["amount"] = 9_999
    bad = evidence.verify(forged, *args)
    show("dispute", "Evidence pack checked offline by a third party", "ok", good, "ok" if good["ok"] else "failed")
    show("dispute", "Evidence pack with a changed amount", "failed", bad, "ok" if bad["ok"] else "failed")

    moved = sum(from_amount(c["amount"]) for c in w.opp.calls if c["paymentType"] == "CP")
    summary = {"scenarios": rows, "as_expected": sum(r["expected"] == r["result"] for r in rows), "total": len(rows),
               "captured_hundredths": moved, "operations_sent_to_aci": [c["paymentType"] for c in w.opp.calls], "evidence_pack_check": good}
    (ROOT / "results").mkdir(exist_ok=True)
    (ROOT / "results" / "summary.json").write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")
    (ROOT / "results" / "evidence-pack.json").write_text(json.dumps(pack, indent=1, sort_keys=True) + "\n")
    print(f"\n{summary['as_expected']} of {len(rows)} as expected; sent to ACI: {summary['operations_sent_to_aci']}")
    return 0 if summary["as_expected"] == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
