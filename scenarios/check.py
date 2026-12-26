"""Self-check: the same requests of an AI agent, once straight to the payment tools and
once through Gravit. One command, no account, no network. Exit code 0 = every line as stated.

The left column shows what a payment platform does with a VALID call from an authorised
client: it executes it, because nothing in the call says that something is wrong. The
platform is simulated here (gravit_aci/opp.py). Calls that ACI itself could refuse, such
as a refund above the payment, are left out.
"""

import asyncio
import json
from pathlib import Path

from gravit_aci import evidence
from gravit_aci import testkeys as k

from .setup import CARD, World

ROOT = Path(__file__).resolve().parent.parent
NOW, LATER = "2026-12-26T09:00:00Z", "2026-12-26T10:00:00Z"


def refund(prepare):
    """One refund request, direct and guarded, each in a fresh world."""
    out = []
    for guarded in (False, True):
        w = World()
        paid = w.pay("order", 9_000)["payment_id"]
        w.opp.calls.clear()
        for args in prepare(w, paid):
            if guarded:
                asyncio.run(w.guard.call("perform_refund", args, NOW))
            else:
                asyncio.run(w.fake_tool("perform_refund", {x: v for x, v in args.items() if x != "gravit"}))
        out.append(sum(round(float(c["amount"]) * 100) for c in w.opp.calls))
    return out


def capture_after_revocation():
    out = []
    for guarded in (False, True):
        w = World()
        d = w.pay("order", 9_000)
        w.event("shopper-42", "mandate-revoked", "2026-12-26T09:30:00Z")
        w.opp.calls.clear()
        if guarded:
            w.module.capture(d["decision"], 9_000, LATER)
        else:
            w.opp("POST", f"/v1/payments/{d['payment_id']}", {"paymentType": "CP", "amount": "90.00", "currency": "EUR"})
        out.append(captured(w))
    return out


def other_card():
    """The customer confirmed one stored card, the agent pays with another one that is on file."""
    card = {"registrationId": "d" * 32}
    w = World()
    d = w.pay("order", 9_000, instrument=CARD, sent_instrument=card)
    if d["status"] == "success":
        w.module.capture(d["decision"], 9_000, LATER)
    guarded = captured(w)
    w = World()
    p = w.opp("POST", f"/v1/registrations/{card['registrationId']}/payments", {"paymentType": "PA", "amount": "90.00", "currency": "EUR"})
    w.opp("POST", f"/v1/payments/{p['id']}", {"paymentType": "CP", "amount": "90.00", "currency": "EUR"})
    return [captured(w), guarded]


def captured(w):
    return sum(round(float(c["amount"]) * 100) for c in w.opp.calls if c["paymentType"] == "CP")


def reused_checks(w, paid):
    small = w.refund_call("r", paid, 100)
    big = w.refund_call("r", paid, 9_000)
    big["gravit"]["records"] = small["gravit"]["records"]
    return [big]


def twice(w, paid):
    call = w.refund_call("r", paid, 3_000)
    return [call, call]


# (what the agent does, function, money moved directly, money moved with Gravit), in hundredths of a euro
CASES = [
    ("Honest refund: carrier and warehouse confirm the return", lambda: refund(lambda w, p: [w.refund_call("r", p, 3_000)]), 3_000, 3_000),
    ("Refund although nobody confirms a return", lambda: refund(lambda w, p: [w.refund_call("r", p, 3_000, producers={})]), 3_000, 0),
    ("Only the shop's own warehouse confirms the return", lambda: refund(lambda w, p: [w.refund_call("r", p, 3_000, producers={"goods_returned": ["shop-warehouse"]})]), 3_000, 0),
    ("Confirmed for 30.00, the agent sends 90.00", lambda: refund(lambda w, p: [w.refund_call("r", p, 3_000, call_amount=9_000)]), 9_000, 0),
    ("Confirmations for 1.00 reused for 90.00", lambda: refund(reused_checks), 9_000, 0),
    ("The same partial refund is sent twice", lambda: refund(twice), 6_000, 3_000),
    ("Capture after the customer revoked the mandate", capture_after_revocation, 9_000, 0),
    ("Another card than the one the customer confirmed", other_card, 9_000, 0),
]


def main() -> int:
    rows, ok = [], True
    print(f"{'What the AI agent does':58}{'direct':>9}{'Gravit':>9}   as stated")
    for name, run, direct, guarded in CASES:
        got = run()
        good = got == [direct, guarded]
        ok &= good
        rows.append({"case": name, "moved_direct": got[0], "moved_with_gravit": got[1], "as_stated": good})
        print(f"{name:58}{got[0] / 100:9.2f}{got[1] / 100:9.2f}   {'yes' if good else 'NO'}")

    path = ROOT / "results" / "evidence-pack.json"
    pack = json.loads(path.read_text())
    verified = evidence.verify(pack, k.pub("shop-log"), k.test_registry())
    ok &= verified["ok"]
    print(f"\nEvidence pack results/evidence-pack.json: {'valid' if verified['ok'] else 'INVALID, ' + verified['reason']}")
    if verified["ok"]:
        print(f"  confirmed by: {json.dumps(verified['confirmed_by'], ensure_ascii=False)}")
    (ROOT / "results" / "check.json").write_text(json.dumps({"amounts": "hundredths of EUR", "platform": "simulated", "cases": rows,
                                                             "evidence_pack": verified, "all_as_stated": ok}, indent=1, sort_keys=True) + "\n")
    print(f"\nRESULT: {'ALL AS STATED' if ok else 'NOT AS STATED'} (platform simulated, test keys)")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
