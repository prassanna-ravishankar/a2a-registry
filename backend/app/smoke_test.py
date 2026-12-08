"""
Send a real A2A `message/send` to an agent and classify the result.

Used at registration time to validate that the card actually leads to a working
A2A endpoint. Returns a category + maintainer-note-ready message.
"""

import asyncio
import time
import uuid
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlparse

import structlog
from a2a.client import ClientConfig, ClientFactory
from a2a.types import Message, Part, Role, SendMessageRequest
from a2a.utils.constants import TransportProtocol

from .utils import InsecureTransportError, guarded_httpx_client, is_https

if TYPE_CHECKING:
    from .repositories import AgentRepository

logger = structlog.get_logger()

SMOKE_TEST_TIMEOUT_SECONDS = 15
SMOKE_TEST_DEADLINE_SECONDS = 40  # whole probe; with card fetch and Jev, registration stays under the 100s gateway limit

# Bindings the registry can speak. The SDK treats an empty list as JSON-RPC only,
# which rejected valid HTTP+JSON-only agents as NO_TRANSPORTS (#187).
SUPPORTED_BINDINGS = [TransportProtocol.JSONRPC, TransportProtocol.HTTP_JSON]
SMOKE_TEST_MESSAGE = "Hello, what can you do?"

# Default UA for registration-time smoke tests. Worker uses TaskProbe UA so
# operators can distinguish recurring probes from one-shot registration checks
# in their access logs.
SMOKE_TEST_USER_AGENT = "A2A-Registry-Smoke/1.0 (+https://a2aregistry.org)"
TASK_PROBE_USER_AGENT = "A2A-Registry-TaskProbe/1.0 (+https://a2aregistry.org)"


CATEGORY_NOTES = {
    "WORKING": "Verified working at registration. Agent responds to `message/send` correctly via the A2A SDK.",
    "NO_TRANSPORTS": "Agent card does not declare any transports compatible with the A2A SDK (e.g. JSONRPC). The SDK cannot connect even though the card validates.",
    "404": "Agent card is valid but the A2A endpoint returns **404 Not Found** when sending messages. The `message/send` endpoint does not exist at the URL declared in the agent card.",
    "405": "Agent card is valid but the A2A endpoint returns **405 Method Not Allowed**. Ensure your server accepts POST requests for `message/send` at the URL in your agent card.",
    "401": "Agent endpoint returns **401 Unauthorized**. Callers need credentials, but the agent card should declare `securitySchemes` and `security` so clients know how to authenticate. See the A2A spec.",
    "403": "Agent endpoint returns **403 Forbidden** when sending messages. Either the endpoint requires authentication that's not declared in the agent card, or callers are being blocked.",
    "402": "Agent endpoint returns **402 Payment Required**. Payment-gated agents should declare this in the agent card so clients know what credentials/payment to provide.",
    "400": "Agent endpoint returns **400 Bad Request** for a standard A2A `message/send` JSON-RPC payload. The request shape may not match what the server expects, or the server may require non-standard fields.",
    "DNS": "Agent card URL fails DNS resolution. The host appears to be down or decommissioned.",
    "VERSION": "Agent declares an unsupported A2A protocol version. The SDK expects '1.0' but received a different version string.",
    "BAD_RESPONSE": "Agent responds but the response shape is missing required A2A fields. Standard A2A SDK clients cannot parse the response. Update your response format to match the A2A spec.",
    "BAD_JSON": "Agent endpoint does not return valid JSON for `message/send` requests. Ensure the endpoint returns a proper JSON-RPC response.",
    "METHOD": "Agent does not implement the `message/send` JSON-RPC method. Add support for this method per the A2A spec.",
    "PARSE": "The official A2A SDK could not parse the `message/send` response because its result does not match the declared protocol schema. For A2A v1.0, return a `SendMessageResponse` containing `task` or `message`, rather than an unwrapped Task object.",
    "AUTH_BACKEND": "Agent endpoint reachable but returns an internal authentication error from a downstream LLM provider (invalid API key on the agent's side). The agent operator needs to fix their backend credentials.",
    "BLOCKED": "The agent card points at a non-public network address (private, loopback, link-local or metadata). The registry only contacts public endpoints.",
    "INPUT": "Agent endpoint is reachable and validates its input, but rejected the registry's plain-text probe message as invalid params: it expects structured input (for example a data part). The probe cannot exercise this agent's tasks, so task verification is not shown.",
    "INTERNAL": "Agent endpoint reachable but returns an A2A `InternalError` when handling `message/send`. Check server-side error logs.",
    "INSECURE_TRANSPORT": "Not probed: the agent card or the endpoint it leads to uses plain HTTP. The registry only sends messages to agents over HTTPS, so the listing stays discoverable but is not task-verified and cannot be chatted with here.",
    "TIMEOUT": "Agent endpoint did not respond within the smoke-test timeout. Could be transient; will be re-checked by the health worker.",
    "OTHER": "Smoke test against `message/send` failed with an unrecognised error. See full message in the registry's worker logs.",
}


# Superseded registry-authored wording remains recognizable so a copy update
# cannot turn yesterday's system note into a permanently protected "human" note.
_LEGACY_SYSTEM_AUTHORED_NOTES = frozenset({
    "Agent's gRPC/protobuf response includes a field not defined in the A2A schema. "
    "Align response with the latest A2A spec.",
})

# System-generated maintainer notes the worker is allowed to keep aligned with
# task-probe categories. Anything not authored by the registry itself (i.e. a
# human-written note) is left untouched.
_SYSTEM_AUTHORED_NOTES = frozenset(CATEGORY_NOTES.values()) | _LEGACY_SYSTEM_AUTHORED_NOTES


async def refresh_recovery_notes(stored, category: str, agent_repo: "AgentRepository") -> bool:
    """Keep system-generated notes aligned with the latest task-probe category.

    When a probe category changes but maintainer_notes still contains an old
    system-authored category note, replace it with the current category's note
    so displayed guidance cannot contradict task_conformance (#150, #153, #158).

    Human-authored notes are never touched. Returns True if notes were changed.
    """
    desired_note = CATEGORY_NOTES.get(category)
    if desired_note is None:
        return False
    current = (stored.maintainer_notes or "").strip()
    # Only overwrite notes the registry itself wrote. Empty notes need no change;
    # human notes must be preserved.
    if not current or current not in _SYSTEM_AUTHORED_NOTES:
        return False
    if current == desired_note:
        return False
    # Compare-and-set on the note this decision was based on, so a human note
    # written while a probe was running is never replaced.
    written = await agent_repo.replace_system_note(stored.id, stored.maintainer_notes, desired_note)
    if written:
        logger.info("system_notes_refreshed", agent_id=stored.id, category=category)
    return written


def classify_error(exc: BaseException) -> str:
    """Map a smoke-test exception to a category string."""
    # The SDK may wrap the transport's refusal; look through the chain.
    cause: BaseException | None = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, InsecureTransportError):
            return "INSECURE_TRANSPORT"
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    name = type(exc).__name__
    text = str(exc)

    if name == "VersionNotSupportedError":
        return "VERSION"
    if name == "ParseError" and "no field named" in text:
        return "PARSE"
    if name == "AgentCardResolutionError" and (
        "nodename nor servname" in text or "Network communication error" in text
    ):
        return "DNS"
    if "no compatible transports" in text:
        return "NO_TRANSPORTS"
    if name in ("ValidationError",) or "Response has neither task nor message" in text or "Either result or error should be used" in text:
        return "BAD_RESPONSE"
    if "JSON Decode Error" in text:
        return "BAD_JSON"
    if "MethodNotFoundError" in name or ("method" in text.lower() and "not found" in text.lower()):
        return "METHOD"
    if "non-public address" in text or "not publicly reachable" in text:
        return "BLOCKED"
    if "InvalidParams" in name:
        return "INPUT"
    if "InternalError" in name and "authentication_error" in text:
        return "AUTH_BACKEND"
    if "InternalError" in name:
        return "INTERNAL"
    for code in ("404", "405", "401", "402", "403", "400"):
        if f"HTTP Error: {code}" in text or f"HTTP Error {code}" in text:
            return code
    if "TimeoutError" in name or "ReadTimeout" in name:
        return "TIMEOUT"
    return "OTHER"


async def smoke_test(
    well_known_uri: str,
    user_agent: str = SMOKE_TEST_USER_AGENT,
) -> tuple[str, str, Optional[int]]:
    """
    Send a real A2A message/send to the agent and classify the result.

    Returns (category, maintainer_note, response_ms). Category is one of the
    keys in CATEGORY_NOTES; maintainer_note is the human-readable message;
    response_ms is wall-clock time from connect to last streamed event (or to
    failure), or None if no timing was captured.
    """
    if not is_https(well_known_uri):
        return "INSECURE_TRANSPORT", CATEGORY_NOTES["INSECURE_TRANSPORT"], None

    parsed = urlparse(well_known_uri)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    card_path = parsed.path or None

    start = time.monotonic()

    try:
        # httpx timeouts are per read; a slow-drip server could hold a probe
        # open indefinitely, so the whole probe also has a hard deadline.
        async with asyncio.timeout(SMOKE_TEST_DEADLINE_SECONDS):
            async with guarded_httpx_client(
                https_only=True,
                timeout=SMOKE_TEST_TIMEOUT_SECONDS,
                follow_redirects=True,
                headers={"User-Agent": user_agent},
            ) as http_client:
                factory = ClientFactory(
                    ClientConfig(
                        httpx_client=http_client, streaming=False, supported_protocol_bindings=SUPPORTED_BINDINGS,
                    ),
                )
                client = await factory.create_from_url(base_url, relative_card_path=card_path)
                message = Message(
                    message_id=str(uuid.uuid4()),
                    role=Role.ROLE_USER,
                    parts=[Part(text=SMOKE_TEST_MESSAGE)],
                )
                request = SendMessageRequest(message=message)
                saw_event = False
                async for _ in client.send_message(request):
                    saw_event = True
                response_ms = int((time.monotonic() - start) * 1000)
                if not saw_event:
                    return "BAD_RESPONSE", CATEGORY_NOTES["BAD_RESPONSE"], response_ms
                return "WORKING", CATEGORY_NOTES["WORKING"], response_ms
    except Exception as exc:
        response_ms = int((time.monotonic() - start) * 1000)
        category = classify_error(exc)
        logger.info(
            "smoke_test_failed",
            well_known_uri=well_known_uri,
            category=category,
            exc_type=type(exc).__name__,
            exc_msg=str(exc)[:200],
        )
        return category, CATEGORY_NOTES.get(category, CATEGORY_NOTES["OTHER"]), response_ms


# Categories that should hard-reject registration (operator must fix the card).
HARD_REJECT_CATEGORIES: frozenset[str] = frozenset({"NO_TRANSPORTS", "VERSION", "BLOCKED"})


def should_reject(category: str) -> bool:
    return category in HARD_REJECT_CATEGORIES


def rejection_message(category: str) -> Optional[str]:
    if category not in HARD_REJECT_CATEGORIES:
        return None
    return CATEGORY_NOTES.get(category)
