"""Check that the memory tools work with the installed Supermemory SDK.

The other tests replace the memory tools with fakes, so they cannot notice an
incompatible SDK. These use the real client with a dummy key. A mock transport
answers every request in-process, so nothing reaches the network.
"""

from __future__ import annotations

import json

import httpx
import pytest
from supermemory import Supermemory

from thelab_langchain.agent.tools import memory

RESPONSES = {
    "/v4/search": {
        "results": [
            {
                "id": "m1",
                "memory": "Likes strong coffee",
                "metadata": None,
                "similarity": 0.9,
                "updatedAt": "2026-01-01T00:00:00Z",
            }
        ],
        "timing": 1,
        "total": 1,
    },
    "/v3/documents": {"id": "d1", "status": "queued"},
    "/v4/profile": {"profile": {"static": ["Speaks French"], "dynamic": ["Building an agent"]}},
}


@pytest.fixture
def sdk(monkeypatch):
    """Return the memory tools by name, and the requests the real client sends."""
    requests: list[tuple[str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=RESPONSES[request.url.path])

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        client = Supermemory(
            api_key="dummy",
            base_url="https://supermemory.invalid",
            http_client=http_client,
            max_retries=0,
        )
        monkeypatch.setattr(memory, "_get_memory_client", lambda: client)
        yield {t.name: t for t in memory.create_memory_tools("test-user")}, requests


def test_recall_memories_works_with_installed_sdk(sdk):
    tools, requests = sdk
    assert tools["recall_memories"].invoke({"query": "coffee"}) == "- Likes strong coffee"
    assert requests == [
        ("/v4/search", {"q": "coffee", "containerTag": "test-user", "limit": 5})
    ]


def test_store_memory_works_with_installed_sdk(sdk):
    tools, requests = sdk
    assert "Successfully stored" in tools["store_memory"].invoke({"content": "Likes tea"})
    assert requests == [
        ("/v3/documents", {"content": "Likes tea", "containerTag": "test-user", "metadata": {}})
    ]


def test_get_user_profile_works_with_installed_sdk(sdk):
    tools, requests = sdk
    profile = tools["get_user_profile"].invoke({"query": "languages"})
    assert "- Speaks French" in profile
    assert "- Building an agent" in profile
    assert requests == [("/v4/profile", {"containerTag": "test-user", "q": "languages"})]
