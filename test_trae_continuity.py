import pytest

from context_builder import ConversationContextBuilder
from schemas import ChatMessage


SYSTEM = "TraeCode / TraeWork"
USER = "<user_input>private prior task</user_input>"
URL = "https://vertexaisearch.cloud.google.com/u/0/app/cid1/r/session/original"


def call(letter, name):
    return {"id": "call_" + letter * 24, "type": "function",
            "function": {"name": name, "arguments": '{"id":"document","text":"a  b"}'}}


def exchange():
    calls = [call("X", "Read"), call("Y", "Search")]
    return [
        ChatMessage(role="system", content=SYSTEM),
        ChatMessage(role="user", content=USER),
        ChatMessage(role="assistant", content="Checking", tool_calls=calls),
        ChatMessage(role="tool", tool_call_id=calls[1]["id"], content="second result"),
        ChatMessage(role="tool", tool_call_id=calls[0]["id"], content="first result"),
        ChatMessage(role="user", content="also verify"),
    ]


def seed(builder, system=SYSTEM):
    builder.record_completed_turn(
        "slot", [("user", USER)], "Checking", [call("a", "Read"), call("b", "Search")],
        system_fingerprint=system, session_url=URL, tenant_id="client:test",
    )


def test_trae_batch_and_restart(tmp_path):
    path = tmp_path / "test.sqlite3"
    b = ConversationContextBuilder(archive_path=path)
    messages = exchange()
    seed(b)
    assert not b.find_matching_slots(["slot"], messages, tenant_id="other")
    assert b.find_matching_slots(["slot"], messages, tenant_id="client:test") == ["slot"]
    b.close()
    b = ConversationContextBuilder(archive_path=path)
    try:
        assert not b.find_archived_session(messages, tenant_id="other")
        record = b.find_archived_session(messages, tenant_id="client:test")
        assert record and record.session_url == URL
        b.restore_archived_to_slot("fresh", record)
        step = b.build(messages, session_key="fresh")
        assert step.strategy_used == "smart_incremental_delta" and not step.reset_chat
        assert USER not in step.prompt
        assert all(value in step.prompt for value in ("first result", "second result", "also verify"))
        assert "call_" + "Y" * 24 in step.prompt
        b.record_completed_turn("fresh", step.normalized_history, "Next", [call("c", "Read")],
                                system_fingerprint=SYSTEM, tenant_id="client:test")
        messages.extend([
            ChatMessage(role="assistant", content="Next", tool_calls=[call("Z", "Read")]),
            ChatMessage(role="tool", tool_call_id="call_" + "Z" * 24, content="latest"),
        ])
        followup = b.build(messages, session_key="fresh")
        assert followup.strategy_used == "smart_incremental_delta"
        assert "latest" in followup.prompt and "first result" not in followup.prompt
    finally:
        b.close()


@pytest.mark.parametrize("change", [
    "other_client", "system", "task", "text", "argument_id", "name", "missing",
    "duplicate", "wrong_result", "wrong_name", "new_chat",
])
def test_trae_rejects_invalid_continuation(tmp_path, change):
    b = ConversationContextBuilder(archive_path=tmp_path / "test.sqlite3")
    m = exchange()
    if change == "other_client":
        m[0].content = "Other"
    seed(b, m[0].content)
    if change == "system":
        m[0].content += " different"
    elif change == "task":
        m[1].content += "!"
    elif change == "text":
        m[2].content += "!"
    elif change == "argument_id":
        m[2].tool_calls[0]["function"]["arguments"] = '{"id":"other","text":"a  b"}'
    elif change == "name":
        m[2].tool_calls[0]["function"]["name"] = "Write"
    elif change == "missing":
        del m[3]
    elif change == "duplicate":
        m[3].tool_call_id = m[4].tool_call_id
    elif change == "wrong_result":
        m[3].tool_call_id = "call_" + "Z" * 24
    elif change == "wrong_name":
        m[3].name = "Read"
    elif change == "new_chat":
        m[-1].content = "[NEW_CHAT] restart"
    try:
        assert not b.find_matching_slots(["slot"], m, tenant_id="client:test")
        assert not b.find_archived_session(m, tenant_id="client:test")
        assert b.build(m, session_key="slot").strategy_used != "smart_incremental_delta"
    finally:
        b.close()
