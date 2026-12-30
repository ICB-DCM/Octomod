"""Live, run by a person before a release: a long agent reply arrives whole.

The CLI holds each message to an output limit, and thinking counts toward it.
A longer reply goes on in a new message, but only for a while: the CLI can end
with the reply still open, and its summary line keeps only the last message.
The engine gives each call the model's whole message length (unless the person
set their own), reads every message, and continues a reply left open in the
same conversation. Two parts, neither with a number that depends on how long a
model thinks:

  1. what a run sends: one short call at the effort the default workflow
     declares and with the engine's message length, then one continuation of
     its conversation with the same flags. Both must succeed;
  2. continuing: a long list of numbers through the engine's own `run_llm`, at
     low effort and with the person's own limit set very low, so the CLI cuts
     the reply and ends with it open. It passes when the reply is closed, the
     engine continued it at least once, the reply is exactly the text of every
     message of every part as this check reads it from the CLI's raw output,
     and the CLI's cost rises part by part (a running total, which the engine
     relies on). It prints each part, and the places where the model left out
     or doubled characters where the CLI cut a message ("575576", "1240, ,
     1241"): the model's slips, reported, not failed. When the reply parses to
     exactly 1 to 1,500 it saves the parts as
     `tests/continued_reply_streams.json`, which the battery replays:
     only the message texts and the summaries' cost and text, nothing about the
     person's account or setup.

Not in the battery and not in GitHub CI: it calls the real `claude` and
spends a little usage on the cheapest model (about a cent).

    .venv/bin/python tests/live_reply_check.py --live
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import octomod.agents.llm_backend as B  # noqa: E402
from octomod.agents import AgentCallError  # noqa: E402
from octomod.spec import WorkflowSpec  # noqa: E402

MODEL = "haiku"
LIMIT = "CLAUDE_CODE_MAX_OUTPUT_TOKENS"
# the effort every call of a run is sent with, continuations too
EFFORT = WorkflowSpec.load(REPO / "workflows" / "default.yaml").effort_for_role(
    "construction"
)
LAST = 1500
# 1,500 numbers are about 4,800 tokens: at 1,000 tokens per message the CLI
# cuts the reply several times, and ends with it still open
OUTPUT_LIMIT = "1000"
FIXTURE = REPO / "tests" / "continued_reply_streams.json"
PROMPT = (
    "Reply with only one JSON object and nothing else: "
    f'{{"numbers": [1, 2, 3, ..., {LAST}]}}, '
    f"listing every integer from 1 to {LAST} in order, none left out and "
    "none abbreviated."
)


def _events(stdout: str) -> list[dict]:
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _texts(events: list[dict]) -> list[tuple[str, str]]:
    """(message id, text) of every text block the model wrote."""
    return [
        ((event.get("message") or {}).get("id"), block["text"])
        for event in events
        if event.get("type") == "assistant"
        for block in (event.get("message") or {}).get("content", [])
        if block.get("type") == "text"
    ]


def _kept(events: list[dict]) -> list[dict]:
    """A part without anything about the person: message texts, the summary's
    cost and text. The start line lists their setup, and the summary carries
    account details; the conversation's id is replaced."""
    kept = []
    for event in events:
        kind = event.get("type")
        message = event.get("message") or {}
        if kind in ("assistant", "user"):
            blocks = [
                (
                    {"type": "text", "text": block["text"]}
                    if block.get("type") == "text"
                    else {"type": block.get("type")}
                )
                for block in message.get("content", [])
                if isinstance(block, dict)
            ]
            kept.append(
                {"type": kind, "message": {"id": message.get("id"), "content": blocks}}
            )
        elif kind == "result":
            fields = ("type", "subtype", "is_error", "stop_reason", "num_turns")
            kept.append(
                {
                    **{k: event.get(k) for k in fields},
                    "total_cost_usd": event.get("total_cost_usd"),
                    "result": event.get("result"),
                    "session_id": "recorded",
                }
            )
    return kept


def _write(outputs: list[str], path: Path) -> None:
    parts = [_kept(_events(stdout)) for stdout in outputs]
    path.write_text(json.dumps({"prompt": PROMPT, "parts": parts}, indent=1) + "\n")


def check_what_a_run_sends() -> str | None:
    """Part 1. Why it failed, or None."""
    os.environ.pop(LIMIT, None)
    call_cwd = B._isolated_cwd()
    try:
        first, summary, version, _ = B._run_cli(
            B.argv(MODEL, effort=EFFORT),
            'Reply with only {"ok": 1}.',
            MODEL,
            300,
            call_cwd,
        )
        session = summary.get("session_id")
        if not session:
            return "the CLI named no conversation"
        again, more, _, _ = B._run_cli(
            B.argv(MODEL, effort=EFFORT, resume=session),
            'Reply with only {"again": 1}.',
            MODEL,
            300,
            call_cwd,
        )
    except AgentCallError as e:
        return f"the CLI refused: {e}"
    finally:
        shutil.rmtree(call_cwd, ignore_errors=True)
    print(
        f"  what a run sends  CLI {version}, effort {EFFORT}, message length "
        f"{B._WHOLE_MESSAGE[LIMIT]}: first {first.strip()!r}, continued "
        f"{again.strip()!r}, cost {more.get('total_cost_usd')} USD"
    )
    if summary.get("is_error") or more.get("is_error"):
        return f"the CLI reported an error: {more.get('result')}"
    return None


def check_continuing() -> str | None:
    """Part 2. Why it failed, or None."""
    # the person's own setting: the engine must pass it on to the CLI
    os.environ[LIMIT] = OUTPUT_LIMIT
    outputs: list[str] = []
    real = B.subprocess.run

    def recorded(command, *a, **k):
        proc = real(command, *a, **k)
        outputs.append(proc.stdout or "")
        return proc

    B.subprocess.run = recorded
    error = None
    try:
        reply, meta = B.run_llm(PROMPT, MODEL, 900, effort="low")
    except AgentCallError as e:
        reply, meta, error = "", {}, e
    finally:
        B.subprocess.run = real
        os.environ.pop(LIMIT, None)
    reference = ""
    costs = []
    for n, stdout in enumerate(outputs):
        events = _events(stdout)
        texts = _texts(events)
        reference += "".join(text for _, text in texts)
        summary = next((e for e in events if e.get("type") == "result"), {})
        costs.append(summary.get("total_cost_usd"))
        print(
            f"  part {n}            {len(dict(texts))} message(s), cost "
            f"{summary.get('total_cost_usd')} USD, output tokens "
            f"{(summary.get('usage') or {}).get('output_tokens')}, stop "
            f"{summary.get('stop_reason')}, ends {texts[-1][1][-24:] if texts else ''!r}"
        )
    found = [int(number) for number in re.findall(r"\d+", reply)]
    slips = [
        number
        for at, number in enumerate(found)
        if number != (found[at - 1] if at else 0) + 1
    ]
    closed = not B.json_is_open(reply) and "{" in reply
    try:
        parsed = B.extract_json(reply)
        parses = "yes"
    except AgentCallError as e:
        parsed, parses = None, f"no, {e}"
    # the engine takes the last part's cost as the conversation's: the CLI
    # reports a continued conversation's cost as a running total
    running = all(
        isinstance(cost, (int, float)) and cost > before
        for before, cost in zip([0.0, *costs[:-1]], costs, strict=True)
    )
    print(
        f"  engine            continued {meta.get('continued')} time(s), cost "
        f"{meta.get('total_cost_usd')} USD, note {meta.get('reply_note')}"
    )
    print(
        f"  reply             {len(reply)} characters, closed: {closed}, the same "
        f"as every message joined: {reply == reference}"
    )
    print(f"  cost              rises part by part, a running total: {running}")
    print(
        f"  model slips       {len(slips)} place(s) where the numbers do not go "
        f"on by one: {slips[:5]}; the reply parses: {parses[:160]}"
    )
    if error is not None:
        why = f"the call failed: {error}"
    elif reply != reference:
        why = "the reply is not the text of every message: text was lost or added"
    elif not closed:
        why = "the reply is still open: continuing did not finish it"
    elif not running:
        why = (
            "the CLI's cost no longer rises part by part: it is not a running "
            "total, and `_add_counts` in the engine must change"
        )
    elif not meta.get("continued"):
        why = "the engine did not continue the reply: continuing was not tested"
    else:
        # the battery replays the recording and parses the numbers 1 to LAST,
        # so one with a slip of the model is not saved
        if parsed == {"numbers": list(range(1, LAST + 1))}:
            _write(outputs, FIXTURE)
            print(f"  saved             {FIXTURE.relative_to(REPO)}")
        else:
            print(f"  not saved         the reply does not parse to 1 to {LAST}")
        return None
    failed = Path(tempfile.mkdtemp()) / "continued_reply_streams.failed.json"
    _write(outputs, failed)
    return f"{why}. The parts it read are in {failed}"


def main(args: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--live", action="store_true", help="make the calls (they cost a little)"
    )
    if not parser.parse_args(args).live:
        print("calls the real `claude` and costs a little: add --live to run it")
        return 2
    failed = [
        f"{name}: {why}"
        for name, check in (
            ("what a run sends", check_what_a_run_sends),
            ("continuing", check_continuing),
        )
        if (why := check())
    ]
    if failed:
        print("\nLIVE REPLY CHECK FAILED —\n  " + "\n  ".join(failed))
        return 1
    print(
        "\nLIVE REPLY CHECK OK — the CLI takes what a run sends, and a long reply "
        "is continued and read whole"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
