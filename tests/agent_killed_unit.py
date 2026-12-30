"""A killed agent call is not retried as a bad reply, and every aborted call
leaves a ledger row.

  1. a signal kill (negative return code or 128+signal) raises AgentKilled, naming it;
  2. the fill loop does not retry a kill and writes a `replies/<n>/killed` record;
  3. every aborted LLM call is ledgered as `agent_call_aborted`, cost unknown, not zero;
  4. a malformed reply is still retried;
  5. a reply the CLI writes over several messages is read whole;
  6. a reply left open is continued in the same conversation until it closes;
     a real one, recorded, too.

    uv run python tests/agent_killed_unit.py
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from octomod import agents as A  # noqa: E402
from octomod.agents import llm_backend as B  # noqa: E402
from octomod.orchestration.ledger import Ledger  # noqa: E402
from tests._record import rnd, temp_record  # noqa: E402


class _Spec(dict):
    def get(self, k, d=None):
        return dict.get(self, k, d)

    def model_for_role(self, name):
        return "test-model"

    def effort_for_role(self, name):
        return "xhigh"


def test_a_signal_kill_is_named():
    real = B.subprocess.run
    for code, name in ((-15, "SIGTERM"), (143, "SIGTERM"), (-9, "SIGKILL")):
        B.subprocess.run = lambda *a, c=code, **k: subprocess.CompletedProcess(
            a, c, "", ""
        )
        try:
            B.run_llm("p", "m", 0)
        except A.AgentKilled as e:
            assert name in str(e), str(e)
        else:
            raise AssertionError(f"return code {code} was not read as a kill")
        finally:
            B.subprocess.run = real
    print("  killed        -15, 143 and -9 are kills, named SIGTERM / SIGKILL")


def test_a_kill_is_not_retried():
    calls = []

    def fake(text, model, timeout_s, workdir=None, allowed_tools=(), effort=None):
        calls.append(1)
        raise A.AgentKilled("`claude -p` was killed by SIGTERM (model m)")

    with temp_record() as root:
        call = rnd(root, 0) / "agent_calls" / "construction"
        real, A.run_llm = A.run_llm, fake
        try:
            A._fill_from_llm(
                A.ROLES["construction"], "prompt", _Spec({"retry.agent_json": 2}), call
            )
        except A.AgentKilled as e:
            assert e.attempt == 1
        else:
            raise AssertionError("a killed call returned")
        finally:
            A.run_llm = real
        assert calls == [1], f"a killed call was retried: {len(calls)} calls"
        assert (call / "replies/1/killed").exists()
    print(
        "  no retry      one call, a replies/1/killed record, the attempt on the error"
    )


def test_every_aborted_call_is_ledgered():
    for exc, killed in (
        (A.AgentKilled("killed by SIGTERM"), True),
        (A.AgentCallError("timed out"), False),
    ):
        with temp_record() as root:
            led = Ledger(root.store)

            def fake_fill(rs, prompt, spec, call, _e=exc):
                raise _e

            real, A._fill_from_llm = A._fill_from_llm, fake_fill
            try:
                A.call_agent(
                    "construction",
                    {"intent": "q"},
                    spec=_Spec(),
                    backend="llm",
                    calls=rnd(root, 0) / "agent_calls",
                    ledger=led,
                    module="model",
                )
            except A.AgentCallError:
                pass
            else:
                raise AssertionError("an aborted call returned")
            finally:
                A._fill_from_llm = real
            rows = [r for r in led.entries() if r.get("event") == "agent_call_aborted"]
            assert (
                len(rows) == 1
                and rows[0]["killed"] is killed
                and rows[0]["cost_unknown"]
            ), rows
            assert rows[0]["cost_usd"] is None and rows[0]["prompt_bytes"] > 0, rows
            assert not [
                r for r in led.entries() if r.get("event") == "agent_call"
            ], "an aborted call counted as a call"
    print(
        "  ledgered      killed and timed-out calls leave an aborted row, cost unknown"
    )


def test_a_malformed_reply_is_still_retried():
    calls = []

    def fake(text, model, timeout_s, workdir=None, allowed_tools=(), effort=None):
        calls.append(1)
        return (
            "not json"
            if len(calls) == 1
            # a contract-shaped reply: the engine types the top-level keys
            # (`result.agent_replies.contract_failures`), so `[]` everywhere
            # would itself be a malformed reply
            else json.dumps(
                {
                    "network": {},
                    "antimony": "",
                    "parameters": [],
                    "build_report": {},
                    "consulted_sources": [],
                    "entity_glossary": {},
                }
            )
        ), {}

    with temp_record() as root:
        call = rnd(root, 0) / "agent_calls" / "construction"
        real, A.run_llm = A.run_llm, fake
        try:
            A._fill_from_llm(
                A.ROLES["construction"], "prompt", _Spec({"retry.agent_json": 2}), call
            )
        finally:
            A.run_llm = real
    assert len(calls) == 2, calls
    print("  malformed     a bad reply is still re-asked (2 calls)")


def test_a_reply_over_several_messages_is_read_whole():
    """The CLI writes every message; its summary line holds the last one only."""
    reply = json.dumps(
        {"network": {"reactions": ["A -> B"]}, "antimony": "A -> B; k*A"}
    )
    front, back = reply[:25], reply[25:]

    def said(words):
        return {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": words}]},
        }

    searched = [
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "WebSearch"}]},
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "content": "a page"}]},
        },
    ]
    summary = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": back,
        "total_cost_usd": 0.5,
    }
    cases = {
        "continued by the CLI": ([said(front), said(back), summary], 0.5),
        "after a web search": (
            [said("I search first."), *searched, said(front), said(back), summary],
            0.5,
        ),
        "no summary line from the CLI": ([said(front), said(back)], None),
    }
    real = B.subprocess.run
    try:
        for label, (events, cost) in cases.items():
            stream = "\n".join(json.dumps(event) for event in events)
            B.subprocess.run = lambda *a, s=stream, **k: subprocess.CompletedProcess(
                a, 0, s, ""
            )
            got, meta = B.run_llm("p", "m", 0)
            assert got == reply and meta.get("total_cost_usd") == cost, (
                label,
                got,
                meta,
            )
    finally:
        B.subprocess.run = real
    print(
        "  whole reply   a reply over two messages is read whole, with its cost; "
        "after a web search, only what follows it; without a summary line, too"
    )


def test_a_reply_left_open_is_continued():
    """A reply the CLI leaves open is continued in the same conversation until it
    closes; a continuation that adds nothing ends the continuing."""
    reply = json.dumps(
        {"network": {"reactions": ["A -> B"]}, "antimony": "A -> B; k*A"}
    )
    front, back = reply[:25], reply[25:]

    def output(words, cost):
        return "\n".join(
            json.dumps(event)
            for event in (
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": words}]},
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": words,
                    "session_id": "s1",
                    "total_cost_usd": cost,
                },
            )
        )

    cases = {
        # the CLI's cost of a continued conversation is its running total
        "continued until it closes": (
            [output(front, 0.5), output(back, 0.75)],
            reply,
        ),
        "a continuation adds nothing": (
            [output(front, 0.5), output("", 0.75)],
            front,
        ),
    }
    real = B.subprocess.run
    try:
        for label, (outputs, wanted) in cases.items():
            commands = []

            def answer(command, *a, outputs=outputs, commands=commands, **k):
                commands.append(command)
                return subprocess.CompletedProcess(
                    command, 0, outputs[len(commands) - 1], ""
                )

            B.subprocess.run = answer
            got, meta = B.run_llm("p", "m", 0)
            resumed = commands[-1]
            assert (
                got == wanted
                and meta.get("total_cost_usd") == 0.75
                and len(commands) == 2
                and resumed[resumed.index("--resume") + 1] == "s1"
                and resumed.index("--resume") < resumed.index("--tools")
            ), (label, got, meta, commands)
    finally:
        B.subprocess.run = real
    print(
        "  continued     a reply left open is continued in the same conversation "
        "until it closes, at the conversation's cost; a continuation that adds "
        "nothing ends it"
    )


def test_a_recorded_long_reply_is_read_whole():
    """A real reply, recorded by `tests/live_reply_check.py` (CLI 2.1.341): the
    CLI cut it into messages and ended with it open, and the engine continued it
    until it closed."""
    recorded = json.loads((REPO / "tests" / "continued_reply_streams.json").read_text())
    outputs = [
        "\n".join(json.dumps(event) for event in part) for part in recorded["parts"]
    ]
    commands = []

    def answer(command, *a, **k):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, outputs[len(commands) - 1], "")

    real = B.subprocess.run
    B.subprocess.run = answer
    try:
        got, meta = B.run_llm(recorded["prompt"], "haiku", 0)
    finally:
        B.subprocess.run = real
    last_cost = recorded["parts"][-1][-1]["total_cost_usd"]
    assert (
        B.extract_json(got) == {"numbers": list(range(1, 1501))}
        and len(commands) == len(outputs)
        and meta.get("total_cost_usd") == last_cost
    ), (got[-200:], meta, len(commands))
    print(
        f"  recorded      a real reply the CLI left open is continued "
        f"{len(outputs) - 1} times and read whole: 1 to 1500, at the "
        f"conversation's cost"
    )


if __name__ == "__main__":
    test_a_signal_kill_is_named()
    test_a_kill_is_not_retried()
    test_every_aborted_call_is_ledgered()
    test_a_malformed_reply_is_still_retried()
    test_a_reply_over_several_messages_is_read_whole()
    test_a_reply_left_open_is_continued()
    test_a_recorded_long_reply_is_read_whole()
    print(
        "\nAGENT KILLED UNIT OK — a kill stops the call, and every aborted call is on the ledger"
    )
