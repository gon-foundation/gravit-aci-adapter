"""Observer: reads ACI's webhooks and compares what ACI did with what was decided.

Outside the payment path: it can report, it cannot stop. This is the smallest
first step with a merchant, because nothing in the payment flow changes.
"""

import json
from typing import Any, Dict

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .core import Core, mismatch
from .opp import classify

MOVES_MONEY = {"PA", "DB", "CP", "CD", "RF", "RV", "RB"}


def decrypt(body: str, iv_hex: str, tag_hex: str, key_hex: str) -> Dict[str, Any]:
    """AES-256-GCM as documented by ACI; headers X-Initialization-Vector and
    X-Authentication-Tag. Accepts the raw hex body and the JSON wrapper."""
    text = body.strip()
    try:
        if text.startswith("{"):
            text = json.loads(text)["encryptedBody"]
        key, tag = bytes.fromhex(key_hex), bytes.fromhex(tag_hex)
        if len(key) != 32 or len(tag) != 16:
            raise ValueError
        plain = AESGCM(key).decrypt(bytes.fromhex(iv_hex), bytes.fromhex(text) + tag, None)
        out = json.loads(plain)
        if not isinstance(out, dict):
            raise ValueError
        return out
    except (InvalidTag, ValueError, KeyError, TypeError) as e:
        raise ValueError("webhook is not authentic or not readable") from e


class Observer(Core):
    def receive(self, notification: Dict[str, Any], now: str) -> Dict[str, Any]:
        p = notification.get("payload")
        if notification.get("type") != "PAYMENT" or not isinstance(p, dict) or p.get("paymentType") not in MOVES_MONEY:
            return {"finding": "ignored"}
        if classify(p) != "success":
            return {"finding": "ignored"}
        finding = self.compare(p)
        body = {"type": "aci-observation", "at": now, "payment_id": p.get("id"), "op": p["paymentType"],
                "amount": p.get("amount"), "currency": p.get("currency"), **finding}
        again = self.write(body, lambda: "seen" if any(
            o["payment_id"] == p.get("id") and o["finding"] == finding["finding"] for o in self.journal("aci-observation")) else None)
        return {**finding, "repeated": again is not None}  # ACI delivers a webhook again until it gets a 2xx

    def compare(self, p: Dict[str, Any]) -> Dict[str, Any]:
        requests = {r["operation_id"]: r for r in self.journal("aci-request")}
        r = requests.get(p.get("merchantTransactionId"))
        if r is None:
            op = next((x["operation_id"] for x in self.journal("aci-result") if x["payment_id"] and x["payment_id"] == p.get("id")), None)
            r = requests.get(op)
        if r is None:  # a guard request whose answer was lost carries only the reference
            r = next((x for x in requests.values() if x.get("tool") and x["reference"] == p.get("referencedId")
                      and x["op"] == p["paymentType"] and self.result(x["operation_id"]) is not None
                      and self.result(x["operation_id"])["payment_id"] is None and mismatch(x, p) is None), None)
        if r is None:
            return {"finding": "no decision", "detail": "money moved without a Gravit decision"}
        wrong = mismatch(r, p)
        if wrong:
            return {"finding": "differs from decision", "detail": wrong, "decision": r["decision"]}
        return {"finding": "matches", "decision": r["decision"]}
