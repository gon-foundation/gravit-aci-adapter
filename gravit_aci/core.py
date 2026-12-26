"""What the payment module and the MCP guard share: the decision before an
operation, and a journal in the SAFR audit log around it.

Journal entries (same hash chain as the decisions):
  aci-evidence   the signed records offered, so that a third party can check them again
  aci-refusal    refused before the SAFR checkpoint
  aci-approval   a person approved an escalated amount
  aci-request    written BEFORE an operation is sent to ACI
  aci-result     what came back; a request without a result has an unknown outcome
"""

import base64
import dataclasses
import re
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from gravit_verifier import EvidenceRecord
from gravit_verifier.kernel import canonical_json, parse_utc_timestamp
from gravit_verifier.mandate import mandate_state
from gravit_verifier.registry import registry_in_force
from safr_gravit.gateway import Envelope, Gateway, canonical, malformed
from safr_gravit.store import parse_time

from .opp import Unknown, classify, from_amount

PERMITS = ("Auto-Execute", "Observe")
# A person may release an amount. A person may not replace missing or failed evidence.
APPROVABLE = {"CTRL-ESCALATE-THRESHOLD", "CTRL-AGGREGATE"}
APPROVAL_SECONDS = 900


class Core:
    def __init__(self, gateway: Gateway, approvers: Optional[Dict[str, bytes]] = None) -> None:
        self.gateway = gateway
        self.log = gateway.log
        self.store = gateway.store
        self.approvers = approvers or {}

    # -- journal --------------------------------------------------------------

    def journal(self, kind: str) -> List[Dict[str, Any]]:
        return [e["body"] for e in self.log.entries if e["body"].get("type") == kind]

    def write(self, body: Dict[str, Any], check: Callable[[], Optional[str]] = lambda: None) -> Optional[str]:
        """`check` and the entry are one transaction. Returns the reason if the check refuses."""
        with self.store.transaction():
            self.log.check_against_witness()
            problem = check()
            if problem:
                return problem
            self.log.write(body)
        self.log.send_to_witness()
        return None

    # -- decision -------------------------------------------------------------

    def refuse(self, reason: str, env: Any, now: str) -> Dict[str, Any]:
        envelope_id = env.envelope_id if isinstance(env, Envelope) and isinstance(env.envelope_id, str) else None
        self.write({"type": "aci-refusal", "envelope_id": envelope_id, "reason": reason, "at": now})
        return {"status": "denied", "reason": reason}

    def decide(self, env: Envelope, records: Dict[str, List[EvidenceRecord]], now: str) -> Dict[str, Any]:
        """The SAFR checkpoint. A check counts only if it was signed for exactly
        this action (safr_gravit.gateway.step_hash)."""
        if malformed(env):
            return {"status": "denied", "reason": self.gateway.submit(env, {}, now)["body"]["basis"]}
        evidence = {k: [dataclasses.asdict(r) for r in v] for k, v in records.items()}
        try:
            canonical(evidence)
        except (TypeError, ValueError):
            return self.refuse("a record is incomplete or not representable as JSON", env, now)
        entry = self.gateway.submit(env, records, now)
        body = entry["body"]
        out = {"decision": entry["entry_hash"], "outcome": body["outcome"], "reason": body["basis"]}
        if body["outcome"] == "Deny":
            return {"status": "denied", **out}
        self.write({"type": "aci-evidence", "decision": entry["entry_hash"], "at": now,
                    "records": evidence})
        return {"status": "permitted" if body["outcome"] in PERMITS else "held", **out}

    def decision(self, decision: str) -> Optional[Dict[str, Any]]:
        return next((e["body"] for e in self.log.entries if e["entry_hash"] == decision and "outcome" in e["body"]), None)

    def mandate_problem(self, mandate_id: str, now: str) -> Optional[str]:
        """The mandate can end after a decision. Asked again before each later step."""
        m = self.gateway.mandates.get(mandate_id)
        if m is None:
            return "no applicable mandate"
        if registry_in_force(self.gateway.registry, {"evaluation_time": now}) is None:
            return "mandate is unknown: the verifier registry has expired"
        s = mandate_state(self.gateway.mandate_context(m, now), self.gateway.registry, canonical_json, parse_utc_timestamp)
        return None if s["mandate_state"] == "active" else f"mandate is {s['mandate_state']}: {s['reason']}"

    def approve(self, approval: Dict[str, Any], now: str) -> Dict[str, Any]:
        """A signed, one-time approval of one held decision."""
        body = {k: v for k, v in approval.items() if k != "signature"}
        pub = self.approvers.get(approval.get("approver"))
        try:
            if pub is None or set(body) != {"type", "decision", "approver", "at"} or body["type"] != "gravit-aci-approval":
                raise ValueError
            Ed25519PublicKey.from_public_bytes(pub).verify(base64.b64decode(approval["signature"]), canonical(body))
            age = parse_time(now) - parse_time(body["at"])
        except (InvalidSignature, ValueError, KeyError, TypeError):
            return {"status": "denied", "reason": "approval is not validly signed by a registered approver"}
        if not timedelta(0) <= age <= timedelta(seconds=APPROVAL_SECONDS):
            return {"status": "denied", "reason": "approval is too old or in the future"}
        d = self.decision(body["decision"])
        if d is None or d["outcome"] != "Escalate" or d["rules_applied"][-1] not in APPROVABLE:
            return {"status": "denied", "reason": "this decision cannot be released by a person"}
        problem = self.mandate_problem(d["mandate"]["mandate_id"], now) or self.write(
            {**approval, "type": "aci-approval", "at": now, "signed_at": body["at"]},
            lambda: "already approved" if any(a["decision"] == body["decision"] for a in self.journal("aci-approval")) else None)
        return {"status": "denied", "reason": problem} if problem else {"status": "permitted", "decision": body["decision"]}

    def may_run(self, decision: str) -> bool:
        d = self.decision(decision)
        return d is not None and (d["outcome"] in PERMITS or any(a["decision"] == decision for a in self.journal("aci-approval")))

    # -- execution ------------------------------------------------------------

    def execute(self, request: Dict[str, Any], send: Callable[[], Dict[str, Any]], now: str,
                check: Callable[[], Optional[str]]) -> Dict[str, Any]:
        """Journal, send once, journal. `check` runs in the transaction that reserves the operation."""
        problem = self.write({"type": "aci-request", "at": now, **request}, check)
        if problem:
            return {"status": "denied", "reason": problem}
        return self.finish(request, send, now)

    def finish(self, request: Dict[str, Any], send: Callable[[], Dict[str, Any]], now: str) -> Dict[str, Any]:
        try:
            response = send()
            status = classify(response)
        except Unknown as e:
            response, status = {"error": str(e)}, "unknown"
        if status == "success":
            wrong = mismatch(request, response)
            if wrong:
                status = "mismatch"
                response = {**response, "gravit_mismatch": wrong}
        self.write({"type": "aci-result", "at": now, "operation_id": request["operation_id"], "status": status,
                    "payment_id": response.get("id"), "code": (response.get("result") or {}).get("code"),
                    "detail": response.get("error") or response.get("gravit_mismatch")})
        return {"status": status, "payment_id": response.get("id"), "operation_id": request["operation_id"],
                "decision": request["decision"]}

    def result(self, operation_id: str) -> Optional[Dict[str, Any]]:
        return next((r for r in reversed(self.journal("aci-result")) if r["operation_id"] == operation_id), None)

    def unresolved(self) -> List[str]:
        """Operations to look up at ACI by hand or by query. They are never sent again."""
        done = {r["operation_id"]: r["status"] for r in self.journal("aci-result")}
        return [r["operation_id"] for r in self.journal("aci-request")
                if done.get(r["operation_id"], "unknown") in ("unknown", "pending", "review", "mismatch")]


def mismatch(request: Dict[str, Any], response: Dict[str, Any]) -> Optional[str]:
    """Did ACI do what was decided?"""
    if response.get("paymentType") != request["op"]:
        return f"paymentType {response.get('paymentType')!r}, decided {request['op']!r}"
    if request["op"] == "RV":
        return None  # a reversal voids the open amount and names none
    try:
        amount = from_amount(response.get("amount"))
    except ValueError as e:
        return str(e)
    if amount != request["amount"] or response.get("currency") != request["currency"]:
        return f"{response.get('amount')} {response.get('currency')}, decided {request['amount']} hundredths {request['currency']}"
    return None


def is_payment_id(x: Any) -> bool:
    return isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9.\-]{8,64}", x) is not None
