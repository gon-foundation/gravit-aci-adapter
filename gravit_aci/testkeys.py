"""TEST keys and fictitious parties. Never use outside this demonstration."""

import base64

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: F401  (type of key())
from gravit_verifier import EvidenceRecord
from gravit_verifier.registry import key_id_for, signing_message
from safr_gravit.audit import canonical
from safr_gravit.gateway import Envelope, step_hash
from safr_gravit.testkeys import key, mandate_event, pub, registry

MERCHANT = "Example Shop AG"
WALLET = "Example Wallet Ltd"
OPERATORS = {
    "wallet": f"{WALLET} (consent service)",
    "credential-provider": "Example Credential Provider GmbH",
    "shop-catalogue": f"{MERCHANT} (order system)",
    "price-witness": "Example Price Witness Pte Ltd",
    "carrier": "Example Parcel Carrier AG",
    "shop-warehouse": f"{MERCHANT} (warehouse)",
    "wallet-mandates": f"{WALLET} (mandates)",
    "shop-mandates": f"{MERCHANT} (finance)",
}
CONTROL_GROUPS = {op: op.split(" (")[0] for op in OPERATORS.values()}


def test_registry(revoked=(), **kw):
    return registry({n: (op, None) for n, op in OPERATORS.items()}, revoked, **kw)


def record(producer, artifact, step_hash, at, result=True):
    r = EvidenceRecord(record_id=f"{producer}:{artifact}", theta=0.95, result=result, verifier_id=producer, timestamp=at,
                       provenance=OPERATORS.get(producer, "unregistered"), integrity_hash=step_hash, key_id=key_id_for(pub(producer)))
    r.signature = base64.b64encode(key(producer).sign(signing_message(artifact, r))).decode()
    return r


def envelope(eid, agent, mandate, action, kinds, sign_as=None):
    env = Envelope(envelope_id=eid, agent_id=agent, session_id="sess-1", mandate_id=mandate, action=action, context={},
                   action_trace=[{"step_id": k, "kind": k, "subject": action["counterparty"]} for k in kinds])
    return sign(env, sign_as or agent)


def sign(env, name):
    env.agent_signature = base64.b64encode(key(name).sign(canonical(env.body()))).decode()
    return env


def records(env, producers, at, results=None):
    out = {}
    for s in env.action_trace:
        art, h = f"{env.envelope_id}/{s['step_id']}", step_hash(env, s)
        out[s["step_id"]] = [record(p, art, h, at, (results or {}).get(p, True)) for p in producers.get(s["kind"], [])]
    return out


def approval(decision, at, approver="duty-manager", sign_as=None):
    a = {"type": "gravit-aci-approval", "decision": decision, "approver": approver, "at": at}
    return {**a, "signature": base64.b64encode(key(sign_as or approver).sign(canonical(a))).decode()}


def event(mandate, issuer_key, kind, at, **kw):
    return mandate_event(mandate, kind, at, sign_as=issuer_key, issuer=OPERATORS[issuer_key], **kw)
