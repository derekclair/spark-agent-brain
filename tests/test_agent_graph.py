"""Tests for the LangGraph agent brain: routing and memory injection.

These are pure-logic tests. All external services (Supermemory and the LLM) are
mocked, so the suite needs no network access, API keys, GPU, or audio libraries.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.graph import END

from thelab_langchain.agent import graph
from thelab_langchain.agent.graph import _should_continue
from thelab_langchain.agent.state import AgentState


def _state(*messages) -> AgentState:
    return AgentState(user_id="test-user", messages=list(messages))


# --- _should_continue -------------------------------------------------------


def test_should_continue_routes_to_tools_when_tool_calls_present():
    ai = AIMessage(
        content="",
        tool_calls=[
            {"name": "recall_memories", "args": {"query": "hi"}, "id": "call-1", "type": "tool_call"}
        ],
    )
    assert _should_continue(_state(HumanMessage(content="hi"), ai)) == "execute_tools"


def test_should_continue_ends_when_no_tool_calls():
    ai = AIMessage(content="all done, nothing to look up")
    assert _should_continue(_state(HumanMessage(content="hi"), ai)) == END


def test_should_continue_ends_on_non_ai_message():
    # A HumanMessage as the last message must not be routed to tools.
    assert _should_continue(_state(HumanMessage(content="still my turn"))) == END


# --- _memory_injection ------------------------------------------------------


class _FakeTool:
    """Stand-in for a bound Supermemory LangChain tool."""

    def __init__(self, name: str, result: str) -> None:
        self.name = name
        self._result = result
        self.calls: list = []

    def invoke(self, arg):
        self.calls.append(arg)
        return self._result


def test_memory_injection_sets_long_term_context_without_summarization_llm(monkeypatch):
    profile_tool = _FakeTool("get_user_profile", "## User Profile\n- Likes strong coffee")
    recall_tool = _FakeTool("recall_memories", "- Talked about the DGX Spark voice agent")
    store_tool = _FakeTool("store_memory", "")

    monkeypatch.setattr(
        graph, "create_memory_tools", lambda user_id: [recall_tool, store_tool, profile_tool]
    )

    # If the node ever tried to summarize memory via an LLM round-trip, this fires.
    llm_factory = MagicMock()
    monkeypatch.setattr(graph, "get_chat_model", llm_factory)

    state = _state(HumanMessage(content="What do you know about my project?"))
    result = graph._memory_injection(state)

    # Only the context field is updated. The conversation is left alone.
    assert set(result) == {"long_term_context"}
    context = result["long_term_context"]
    assert "User Context (from long-term memory)" in context
    assert "Likes strong coffee" in context
    assert "DGX Spark voice agent" in context

    # The node fetched from Supermemory (profile + recall).
    assert profile_tool.calls
    assert recall_tool.calls

    # Latency design point: NO extra summarization LLM round-trip per voice turn.
    llm_factory.assert_not_called()


def test_memory_injection_clears_context_when_nothing_recalled(monkeypatch):
    empty_profile = _FakeTool("get_user_profile", "")
    empty_recall = _FakeTool("recall_memories", "")
    monkeypatch.setattr(graph, "create_memory_tools", lambda user_id: [empty_recall, empty_profile])

    llm_factory = MagicMock()
    monkeypatch.setattr(graph, "get_chat_model", llm_factory)

    result = graph._memory_injection(_state(HumanMessage(content="hello")))

    assert result == {"long_term_context": ""}
    llm_factory.assert_not_called()


# --- compiled graph: what the model actually receives -----------------------
#
# Calling the node directly skips the `add_messages` reducer, so message order
# can only be checked by running the compiled graph.


class _FakeChatModel:
    """Records every message list it is given and replies from a script."""

    def __init__(self, *replies: AIMessage) -> None:
        self._replies = list(replies)
        self.received: list[list] = []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.received.append(list(messages))
        return self._replies.pop(0)


def _fake_memory_tools(user_id: str) -> list:
    @tool
    def get_user_profile(query: str | None = None) -> str:
        """Fake profile."""
        return f"profile for: {query}"

    @tool
    def recall_memories(query: str, limit: int = 5) -> str:
        """Fake recall."""
        return f"memory for: {query}"

    return [get_user_profile, recall_memories]


def _compiled_agent(monkeypatch, *replies: AIMessage):
    model = _FakeChatModel(*replies)
    monkeypatch.setattr(graph, "create_memory_tools", _fake_memory_tools)
    monkeypatch.setattr(graph, "get_chat_model", lambda: model)
    return graph.get_agent("test-user"), model


def _types(messages) -> list[str]:
    return [m.type for m in messages]


def test_compiled_graph_puts_one_fresh_memory_block_first_on_every_turn(monkeypatch):
    agent, model = _compiled_agent(
        monkeypatch, AIMessage(content="first answer"), AIMessage(content="second answer")
    )

    first = agent.invoke({"user_id": "test-user", "messages": [HumanMessage(content="question one")]})
    # The caller owns the session, so it passes the returned history back in.
    second = agent.invoke({
        "user_id": "test-user",
        "messages": [*first["messages"], HumanMessage(content="question two")],
    })

    assert [_types(received) for received in model.received] == [
        ["system", "human"],
        ["system", "human", "ai", "human"],
    ]
    assert "memory for: question one" in model.received[0][0].content
    assert "memory for: question two" in model.received[1][0].content
    assert "question one" not in model.received[1][0].content

    # Memory is prompt context, not conversation history.
    assert _types(first["messages"]) == ["human", "ai"]
    assert _types(second["messages"]) == ["human", "ai", "human", "ai"]


def test_compiled_graph_keeps_memory_first_through_tool_loop(monkeypatch):
    tool_request = AIMessage(
        content="",
        tool_calls=[
            {"name": "recall_memories", "args": {"query": "deeper"}, "id": "call-1", "type": "tool_call"}
        ],
    )
    agent, model = _compiled_agent(monkeypatch, tool_request, AIMessage(content="done"))

    result = agent.invoke({"user_id": "test-user", "messages": [HumanMessage(content="question")]})

    assert [_types(received) for received in model.received] == [
        ["system", "human"],
        ["system", "human", "ai", "tool"],
    ]
    assert model.received[1][0].content == model.received[0][0].content
    assert _types(result["messages"]) == ["human", "ai", "tool", "ai"]


def test_compiled_graph_does_not_reuse_stale_memory_when_nothing_is_recalled(monkeypatch):
    agent, model = _compiled_agent(monkeypatch, AIMessage(content="answer"))
    monkeypatch.setattr(graph, "create_memory_tools", lambda user_id: [])

    agent.invoke({
        "user_id": "test-user",
        "messages": [HumanMessage(content="question")],
        "long_term_context": "left over from an earlier turn",
    })

    assert _types(model.received[0]) == ["human"]
