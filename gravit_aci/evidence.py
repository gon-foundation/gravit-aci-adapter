"""Evidence pack for one payment, for example for a chargeback dispute.

Holds the log entries of that payment in full and of every other payment only
the hash. The institution signs the list of hashes. A third party checks the
pack offline and checks the operators' signatures itself, not our word for it.

Limit: the pack shows that the entries are the ones in the signed list. That
the list is the unbroken chain can only be checked with the full log
(safr_gravit.audit.verify_export); a checkpoint of the witness fixes its end.
"""

import base64
import hashlib
from typing import Any, Dict, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from gravit_verifier import EvidenceRecord
from gravit_verifier.registry import VerifierRegistry, screen_evidence
from safr_gravit.audit import canonical
from safr_gravit.gateway import HIGH_CONFIDENCE, Envelope, step_hash

from .core import Core


def _hash(entry: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical({k: v for k, v in entry.items() if k != "entry_hash"})).hexdigest()


def build(core: Core, decision: str, key: Ed25519PrivateKey, institution: str, now: str) -> Dict[str, Any]:
    entries = core.log.entries
    operations = {e["body"]["operation_id"] for e in entries
                  if e["body"].get("type") == "aci-request" and e["body"]["decision"] == decision}
    mine = [e for e in entries if e["entry_hash"] == decision or e["body"].get("decision") == decision
            or e["body"].get("operation_id") in operations]
    statement = {"type": "gravit-aci-evidence-pack", "institution": institution, "created_at": now, "decision": decision,
                 "log": [e["entry_hash"] for e in entries]}
    return {"statement": statement, "entries": mine,
            "signature": base64.b64encode(key.sign(canonical(statement))).decode()}


def verify(pack: Dict[str, Any], institution_key: bytes, registry: VerifierRegistry,
           witness_head: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """`witness_head`: the statement of a witness checkpoint whose signature the caller has verified."""
    st = pack["statement"]
    try:
        Ed25519PublicKey.from_public_bytes(institution_key).verify(base64.b64decode(pack["signature"]), canonical(st))
    except (InvalidSignature, ValueError):
        return {"ok": False, "reason": "signature of the pack does not verify"}
    for e in pack["entries"]:
        if _hash(e) != e["entry_hash"] or not 0 <= e["seq"] < len(st["log"]) or st["log"][e["seq"]] != e["entry_hash"]:
            return {"ok": False, "reason": f"entry {e['seq']} is not the one in the signed log"}
    if witness_head is not None:
        n = witness_head["entries"]
        if n > len(st["log"]) or (n and st["log"][n - 1] != witness_head["head"]):
            return {"ok": False, "reason": "the log differs from what the witness saw"}
    decision = next((e["body"] for e in pack["entries"] if e["entry_hash"] == st["decision"]), None)
    if decision is None:
        return {"ok": False, "reason": "the decision is missing"}
    env, action = decision["envelope"], decision["envelope"]["action"]
    envelope = Envelope(**env)
    records = next((e["body"]["records"] for e in pack["entries"] if e["body"].get("type") == "aci-evidence"), {})
    checks = {}
    for s in env["action_trace"]:
        h = step_hash(envelope, s)
        bound = [r for r in (EvidenceRecord.from_json(x) for x in records.get(s["step_id"], [])) if r.integrity_hash == h]
        ok, _ = screen_evidence(registry, f"{env['envelope_id']}/{s['step_id']}", bound)
        checks[s["kind"]] = sorted({op for r, op in ok if r.result is True and r.theta >= HIGH_CONFIDENCE})
    required = decision["mandate"]["required_checks"]
    weak = [k for k in required if len(checks.get(k, [])) < 2]
    if weak:
        return {"ok": False, "reason": f"checks without two signatures of different operators: {weak}"}
    return {"ok": True, "outcome": decision["outcome"], "action": action, "agent": env["agent_id"], "confirmed_by": checks,
            "approved_by": [e["body"]["approver"] for e in pack["entries"] if e["body"].get("type") == "aci-approval"],
            "operations": [(e["body"]["operation_id"].rsplit("-", 1)[1], e["body"]["status"])
                           for e in pack["entries"] if e["body"].get("type") == "aci-result"]}
