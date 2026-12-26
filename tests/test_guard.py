import asyncio
import json
import socket

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from gravit_aci import evidence
from gravit_aci import testkeys as k
from gravit_aci.webhook import decrypt
from safr_gravit.gateway import Envelope
from scenarios.setup import T0, World

NOW = T0


@pytest.fixture
def w():
    w = World()
    w.first = w.pay("p", 5_000)
    return w


def call(w, name, args):
    return asyncio.run(w.guard.call(name, args, NOW))


def test_only_the_decided_arguments_are_forwarded(w):
    assert call(w, "perform_refund", w.refund_call("r", w.first["payment_id"], 1_500))["status"] == "success"
    assert w.tool_calls == [("perform_refund", {"referenceId": w.first["payment_id"], "amount": "15.00", "currency": "EUR"})]


@pytest.mark.parametrize("change", [{"referenceId": "f" * 32}, {"currency": "USD"}, {"amount": "15"}, {"amount": 15.0}, {"memo": "x"},
                                    {"gravit": None}, {"gravit": {}}, {"gravit": {"envelope": {}, "records": {}}}, {"referenceId": "../x"}])
def test_changed_calls_do_not_reach_aci(w, change):
    assert call(w, "perform_refund", {**w.refund_call("r", w.first["payment_id"], 1_500), **change})["status"] == "denied"
    assert not w.tool_calls


def test_broken_envelopes_and_records_are_refused(w):
    for part, value in (("action_trace", None), ("action_trace", ["x"]), ("mandate_id", ["x"]), ("agent_signature", 5)):
        c = w.refund_call("r", w.first["payment_id"], 1_500)
        c["gravit"]["envelope"] = {**c["gravit"]["envelope"], part: value}
        assert call(w, "perform_refund", c)["status"] == "denied"
    c = w.refund_call("r2", w.first["payment_id"], 1_500)
    c["gravit"]["records"]["goods_returned"][0].pop("theta")
    assert call(w, "perform_refund", c)["status"] == "denied"
    assert not w.tool_calls


def test_refund_from_another_entity(w):
    c = w.refund_call("r", w.first["payment_id"], 1_500)
    env = Envelope(**c["gravit"]["envelope"])
    env.action = {**env.action, "account": "f" * 32}
    c["gravit"]["envelope"] = k.sign(env, "support-agent").__dict__
    assert "another ACI entity" in call(w, "perform_refund", c)["reason"]


def test_small_refunds_add_up(w):
    out = [call(w, "perform_refund", w.refund_call(f"r{i}", w.first["payment_id"], 2_000))["status"] for i in range(3)]
    assert out == ["success", "success", "denied"]


def test_the_shopping_agent_cannot_refund(w):
    assert call(w, "perform_refund", w.refund_call("r", w.first["payment_id"], 1_500, sign_as="shopping-agent"))["status"] == "denied"


def test_reversal_names_the_whole_amount(w):
    c = w.refund_call("r", w.first["payment_id"], 5_000, tool="perform_reversal")
    c.pop("amount"), c.pop("currency")
    assert call(w, "perform_reversal", c)["status"] == "success"


def test_lost_answer_is_not_sent_again(w):
    async def broken(name, args):
        raise ConnectionError
    w.guard.upstream = broken
    c = w.refund_call("r", w.first["payment_id"], 5_000)
    assert call(w, "perform_refund", c)["status"] == "unknown"
    assert call(w, "perform_refund", w.refund_call("r2", w.first["payment_id"], 5_000))["status"] == "denied"


def test_held_refund_released_by_a_person(w):
    big = w.pay("p2", 15_000)
    held = call(w, "perform_refund", w.refund_call("r", big["payment_id"], 15_000))
    assert held["status"] == "held"
    assert asyncio.run(w.guard.release(k.approval(held["decision"], NOW), NOW))["status"] == "success"
    assert asyncio.run(w.guard.release(k.approval(held["decision"], NOW), NOW))["status"] == "denied"


def test_over_real_mcp_http(w):
    """agent -> MCP over HTTP -> guard -> MCP over HTTP -> a stand-in for ACI's server."""
    import mcp.types as t
    import uvicorn
    from mcp.client import Client
    from mcp.server.lowlevel import Server

    from gravit_aci.mcp_server import guard_server, upstream_call

    names = ["search_transactions", "perform_refund", "perform_payout"]

    async def list_tools(ctx, params):
        return t.ListToolsResult(tools=[t.Tool(name=n, input_schema={"type": "object", "properties": {"referenceId": {"type": "string"}}}) for n in names])

    async def call_tool(ctx, params):
        out = await w.fake_tool(params.name, params.arguments or {})
        return t.CallToolResult(content=[t.TextContent(type="text", text=json.dumps(out))])

    async def serve(server):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        u = uvicorn.Server(uvicorn.Config(server.streamable_http_app(), log_level="error"))
        task = asyncio.create_task(u.serve(sockets=[s]))
        while not u.started:
            await asyncio.sleep(0.01)
        return u, task, f"http://127.0.0.1:{s.getsockname()[1]}/mcp"

    async def main():
        u1, t1, aci = await serve(Server("aci-stand-in", on_list_tools=list_tools, on_call_tool=call_tool))
        async with Client(aci) as up:
            w.guard.upstream = upstream_call(up)
            u2, t2, url = await serve(guard_server(w.guard, up, clock=lambda: NOW))
            async with Client(url) as agent:
                tools = {x.name: x for x in (await agent.list_tools()).tools}
                assert set(tools) == {"search_transactions", "perform_refund"}
                assert "gravit" in tools["perform_refund"].input_schema["required"]
                assert not (await agent.call_tool("search_transactions", {})).is_error
                bare = await agent.call_tool("perform_refund", {"referenceId": w.first["payment_id"], "gravit": {"envelope": {}, "records": {}}})
                assert bare.is_error and "denied" in bare.content[0].text
                good = await agent.call_tool("perform_refund", w.refund_call("r", w.first["payment_id"], 1_500))
                assert json.loads(good.content[0].text)["status"] == "success"
            u2.should_exit = True
            await t2
        u1.should_exit = True
        await t1
    asyncio.run(main())
    assert [n for n, _ in w.tool_calls] == ["search_transactions", "perform_refund"]


@pytest.mark.parametrize("wrapped", [False, True])
def test_webhook_decryption(wrapped):
    key, iv, note = bytes(range(32)), bytes(12), {"type": "PAYMENT", "payload": {"id": "ü"}}
    sealed = AESGCM(key).encrypt(iv, json.dumps(note).encode(), None)
    body, tag = sealed[:-16].hex().upper(), sealed[-16:].hex()
    sent = json.dumps({"encryptedBody": body}) if wrapped else body
    assert decrypt(sent, iv.hex(), tag, key.hex()) == note
    for args in ((sent, iv.hex(), "00" * 16, key.hex()), (sent, iv.hex(), tag, "11" * 32), (sent, iv.hex(), tag[:8], key.hex()), ("zz", iv.hex(), tag, key.hex())):
        with pytest.raises(ValueError):
            decrypt(*args)


def test_observer(w):
    see = lambda p, kind="PAYMENT": w.observer.receive({"type": kind, "payload": p}, NOW)
    paid = w.opp.payments[w.first["payment_id"]]
    assert see(paid) == {"finding": "matches", "decision": w.first["decision"], "repeated": False}
    assert see(paid)["repeated"]
    assert see({**paid, "result": {"code": "800.100.152"}})["finding"] == "ignored"
    assert see(paid, "RISK")["finding"] == "ignored"
    assert see({"id": "f" * 32, "paymentType": "DB", "amount": "1.00", "currency": "EUR", "result": {"code": "000.000.000"}})["finding"] == "no decision"


def test_evidence_pack_does_not_show_other_payments(w):
    other = w.pay("other-customer", 1_000)
    pack = evidence.build(w.module, w.first["decision"], k.key("shop-log"), k.MERCHANT, NOW)
    assert "other-customer" not in json.dumps(pack) and other["payment_id"] not in json.dumps(pack["entries"])
    assert evidence.verify(pack, k.pub("shop-log"), k.test_registry())["ok"]
    assert not evidence.verify(pack, k.pub("shop-log"), k.test_registry(revoked=["wallet"]))["ok"]
    assert not evidence.verify(pack, k.pub("log-witness"), k.test_registry())["ok"]
