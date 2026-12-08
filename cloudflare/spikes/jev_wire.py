"""Check the pinned Jev SDK's request and response using an in-process HTTP mock."""

import asyncio
import json

import httpx2
from typesafe_sdk import AsyncTypeSafeClient, Choice, Noul

MODEL = "jev-1.13.0"


async def main():
    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == "https://api.typesafe.ai/v1/systemone"
        assert request.headers["authorization"] == "Bearer contract-test-key"
        body = json.loads(request.content)
        assert body == {
            "state": "Synthetic agent card",
            "model": MODEL,
            "questions": {
                "unsafe": {"type": "noul", "instructions": "Is this unsafe?"},
                "category": {"type": "choice", "criteria": {"tools": "A tool"}},
            },
        }
        return httpx2.Response(200, json={
            "model": MODEL,
            "answers": {
                "unsafe": {"type": "noul", "noul": 0.01},
                "category": {
                    "type": "choice",
                    "choice": "tools",
                    "confidence": 1.0,
                    "probabilities": {"tools": 1.0},
                },
            },
            "usage": {"input_tokens": 20, "output_tokens": 4},
        })

    async with AsyncTypeSafeClient(
        api_key="contract-test-key",
        base_url="https://api.typesafe.ai",
        transport=httpx2.MockTransport(handle),
    ) as client:
        result = await client.system_one("Synthetic agent card", {
            "unsafe": Noul(instructions="Is this unsafe?"),
            "category": Choice(criteria={"tools": "A tool"}),
        }, model=MODEL)
    assert result.model == MODEL
    assert result.answers["unsafe"].noul == 0.01
    assert result.answers["category"].probabilities == {"tools": 1.0}
    print("Jev request and response matched the pinned SDK using mock HTTP")


if __name__ == "__main__":
    asyncio.run(main())
