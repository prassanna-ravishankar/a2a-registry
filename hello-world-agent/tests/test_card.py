"""The demo card must lead an A2A SDK client to a working transport.

The registry builds its client the same way (JSON-RPC and HTTP+JSON bindings),
so a card the SDK cannot select a transport from fails registration probes
with NO_TRANSPORTS and every chat.
"""

import httpx
from a2a.client import ClientConfig, ClientFactory
from a2a.types import Message, Part, Role, SendMessageRequest
from a2a.utils.constants import TransportProtocol

import main

BASE = "http://hello.test"


async def test_card_declares_a_jsonrpc_interface():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url=BASE) as client:
        card = (await client.get("/.well-known/agent-card.json")).json()
    [interface] = card["supportedInterfaces"]
    assert interface["protocolBinding"] == "JSONRPC"
    assert interface["protocolVersion"]


async def test_sdk_selects_a_transport_and_gets_a_reply():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url=BASE) as http:
        factory = ClientFactory(ClientConfig(
            httpx_client=http, streaming=False,
            supported_protocol_bindings=[TransportProtocol.JSONRPC, TransportProtocol.HTTP_JSON],
        ))
        client = await factory.create_from_url(BASE)
        message = Message(message_id="m1", role=Role.ROLE_USER, parts=[Part(text="hi")])
        texts = []
        async for event in client.send_message(SendMessageRequest(message=message)):
            texts.append(str(event))
    assert any("Hello World" in text for text in texts)
