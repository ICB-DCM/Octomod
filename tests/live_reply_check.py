"""Live, run by a person before a release: a long agent reply arrives whole.

The CLI holds each message to an output limit. A longer reply goes on in a
new message, but only for a while: the CLI can end with the reply still open,
and its summary line keeps only the last message. The engine reads every
message and continues a reply left open in the same conversation. This check
sets the limit very low through the person's own setting, which the engine
passes on, and asks for a long list of numbers, through the engine's own
`run_llm`:

  1. it passes when the reply is closed, the engine continued it at least
     once, the reply is exactly the text of every message of every part, in
     order, as this check reads it from the CLI's raw output, and the CLI's
     cost rises part by part (a running total, which the engine relies on);
  2. it prints each part: its messages, its cost, its output tokens and why it
     stopped; and the places where the model left out characters where the CLI
     cut a message ("575576"). Those are the model's slips, not the engine's,
     and they are reported, not failed;
  3. when it passes, it saves the parts as
     `tests/continued_reply_streams.json`, which the battery replays: only the
     message texts and the summaries' cost and text, nothing about the person's
     account or setup.

Not in the battery and not in GitHub CI: it calls the real `claude` and
spends a little usage on the cheapest model (about a cent).

    .venv/bin/python tests/live_reply_check.py --live
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import octomod.agents.llm_backend as B  # noqa: E402
from octomod.agents import AgentCallError  # noqa: E402

MODEL = "haiku"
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


def main(args: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--live", action="store_true", help="make the call (it costs a little)"
    )
    if not parser.parse_args(args).live:
        print("calls the real `claude` and costs a little: add --live to run it")
        return 2
    # the person's own setting: the engine must pass it on to the CLI
    os.environ["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = OUTPUT_LIMIT
    outputs: list[str] = []
    real = B.subprocess.run

    def recorded(*a, **k):
        proc = real(*a, **k)
        outputs.append(proc.stdout or "")
        return proc

    B.subprocess.run = recorded
    error = None
    try:
        reply, meta = B.run_llm(PROMPT, MODEL, 900)
    except AgentCallError as e:
        reply, meta, error = "", {}, e
    finally:
        B.subprocess.run = real
    reference = ""
    costs = []
    for n, stdout in enumerate(outputs):
        events = _events(stdout)
        texts = _texts(events)
        reference += "".join(text for _, text in texts)
        summary = next((e for e in events if e.get("type") == "result"), {})
        costs.append(summary.get("total_cost_usd"))
        print(
            f"  part {n}        {len(dict(texts))} message(s), cost "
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
    # the engine takes the last part's cost as the conversation's: the CLI
    # reports a continued conversation's cost as a running total
    running = all(
        isinstance(cost, (int, float)) and cost > before
        for before, cost in zip([0.0, *costs[:-1]], costs, strict=True)
    )
    print(
        f"  engine        continued {meta.get('continued')} time(s), cost "
        f"{meta.get('total_cost_usd')} USD, note {meta.get('reply_note')}"
    )
    print(
        f"  reply         {len(reply)} characters, closed: {closed}, the same as "
        f"every message joined: {reply == reference}"
    )
    print(f"  cost          rises part by part, a running total: {running}")
    print(
        f"  model slips   {len(slips)} place(s) where the numbers do not go on by "
        f"one: {slips[:5]}"
    )
    ok = (
        error is None
        and closed
        and (meta.get("continued") or 0) >= 1
        and reply == reference
        and running
    )
    if ok:
        _write(outputs, FIXTURE)
        print(
            f"\nLIVE REPLY CHECK OK — the engine continued the reply "
            f"{meta['continued']} time(s) and read it whole; the parts are saved "
            f"as {FIXTURE.relative_to(REPO)}"
        )
        return 0
    failed = Path(tempfile.mkdtemp()) / "continued_reply_streams.failed.json"
    _write(outputs, failed)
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
    else:
        why = "the engine did not continue the reply: continuing was not tested"
    print(f"\nLIVE REPLY CHECK FAILED — {why}. The parts it read are in {failed}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
