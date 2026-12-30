"""The live backend: one headless `claude -p` subprocess per typed hole.

A subprocess, not an SDK client: the provisioned venv takes no new dependencies,
and a saved prompt plus this command line reproduces any call by hand. No session
is carried between calls, so the context is exactly the prompt; only a reply left
open is continued in its own call's conversation (`run_llm`).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from octomod.agents import AgentCallError, AgentKilled

# How a person may be logged in other than through the CLI's stored login: a
# token, or a cloud provider. These are theirs, not the calling session's.
_LOGIN_VARIABLES = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
)

# The person's own settings, which the agent calls keep: the longest message
# the CLI lets a model write.
_PERSON_SETTINGS = ("CLAUDE_CODE_MAX_OUTPUT_TOKENS",)

# The longest message, when the person set none: above every model's maximum,
# which the CLI lowers to the model's own. Thinking counts toward it, so a
# lower limit can be filled by thinking alone, and the CLI then fails the call.
_WHOLE_MESSAGE = {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "1000000"}


def _clean_env() -> dict:
    """The environment without the caller's Claude-session variables.

    A pipeline started inside a Claude Code chat would otherwise confuse the child
    CLI (nested-session detection, host-app base URLs); the child uses its own
    login. The variables a login may consist of (`_LOGIN_VARIABLES`) and the
    person's own settings (`_PERSON_SETTINGS`) are kept.
    """
    return {
        k: v
        for k, v in os.environ.items()
        if k in _LOGIN_VARIABLES
        or k in _PERSON_SETTINGS
        or not (k.startswith("CLAUDE") or k == "ANTHROPIC_BASE_URL")
    }


def login_problem() -> str | None:
    """Why the live agents cannot be called, as a sentence; None when they can.

    Asked once before a live run starts, so that a missing or expired login is
    named before anything is written, and not at the first agent call. It asks
    the CLI in the same environment the agent calls get. A check that cannot be
    made (no answer, another way of authenticating) is no refusal.
    """
    if shutil.which("claude") is None:
        return (
            "the `claude` command was not found. Install Claude Code and log in "
            "(`claude auth login`)."
        )
    if any(os.environ.get(k) for k in ("ANTHROPIC_API_KEY", *_LOGIN_VARIABLES)):
        return None
    try:
        proc = subprocess.run(
            ["claude", "auth", "status"],
            capture_output=True,
            text=True,
            timeout=30,
            env=_clean_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return (
            "Claude Code is not logged in in this terminal, or the login has "
            "expired. Run `claude auth login`, then start the run again."
        )
    return None


# Recorded in the ledger when the CLI reports them (cost/latency accounting).
# `duration_api_ms` is the CLI's own split of `duration_ms`: time inside the
# model API (thinking, generating) against the rest (its tools, its own
# work); the time account records both beside the call's wall.
# `modelUsage` is the per-model breakdown `agents.resolved_model` reads the
# resolved model id from.
_META_FIELDS = (
    "model",
    "duration_ms",
    "duration_api_ms",
    "num_turns",
    "total_cost_usd",
    "usage",
    "modelUsage",
)


# What the engine sends when the CLI ended with the reply still open: the same
# conversation is continued, so the model goes on from where it stopped.
_CONTINUE_PROMPT = (
    "Your reply was cut off by the output limit. Continue it exactly where it "
    "stopped: write only the rest, starting with the next character, and "
    "repeat nothing."
)


def _excerpt(text: str, limit: int = 200) -> str:
    """Whitespace-collapsed head of a reply, for error messages."""
    flat = " ".join(text.split())
    return flat[:limit] + ("..." if len(flat) > limit else "")


def _isolated_cwd() -> str:
    """A fresh temporary directory with no repository and no CLAUDE.md above it.

    Claude Code loads context from the ancestors of its cwd and derives its memory
    path from it, so the call runs from a random `tmp` path that names neither the
    run, the case nor the project. Raises AgentCallError if an ancestor holds
    CLAUDE.md, .claude or .git.
    """
    import tempfile

    path = Path(tempfile.mkdtemp())
    for parent in [path, *path.parents]:
        for marker in ("CLAUDE.md", ".claude", ".git"):
            if (parent / marker).exists():
                raise AgentCallError(
                    f"refusing to call an agent from {path}: {parent / marker} "
                    f"is in its ancestor chain and would be loaded as "
                    f"undeclared context"
                )
    return str(path)


def argv(
    model: str,
    allowed_tools: tuple[str, ...] = (),
    effort: str | None = None,
    resume: str | None = None,
) -> list[str]:
    """The exact CLI argv of every agent call; the live probes import it from here.

    The prompt is not in the argv (it goes on stdin). `--tools` is an allowlist
    (a denylist cannot name a tool added later): "" for offline roles, the role's
    own set for the online one. `--strict-mcp-config` with no `--mcp-config` keeps
    every user-wide MCP server out. `effort` None leaves the CLI's default.
    `resume` names the conversation of a reply left open (`run_llm`).
    """
    cmd = [
        "claude",
        "-p",
        # one JSON line per message: a long reply can come in several, and the
        # summary line at the end holds only the last (`read_stream`)
        "--output-format",
        "stream-json",
        # print mode writes the message lines only with it
        "--verbose",
        "--model",
        model,
        "--strict-mcp-config",
    ]
    if effort:
        cmd += ["--effort", str(effort)]
    if resume:
        cmd += ["--resume", resume]
    if allowed_tools:
        # `--tools` chooses the set, `--allowedTools` grants the permission:
        # headless `-p` denies a selected tool that is not pre-allowed. One
        # comma-joined value, because the flag is variadic.
        cmd += ["--allowedTools", ",".join(allowed_tools)]
    # last on purpose: `--tools` is variadic, and nothing may follow it
    cmd += ["--tools", ",".join(allowed_tools)]
    return cmd


def run_llm(
    prompt: str,
    model: str,
    timeout_s: int,
    allowed_tools: tuple[str, ...] = (),
    effort: str | None = None,
) -> tuple[str, dict]:
    """Run one agent call; return (reply_text, meta).

    When the CLI ends with the reply's JSON object still open (it cut a long
    reply and did not carry it on to the end), the same conversation is
    continued, for as long as each continuation adds text; `meta["continued"]`
    says how often. The time, turns and tokens of every part are added; the cost
    is the conversation's (`_add_counts`).

    Raises AgentCallError when no reply was obtained and AgentKilled when the CLI
    was killed by a signal; either carries the partial output as `partial_stdout`
    and `partial_stderr` where there was one.
    """
    # kept until the reply is closed: the CLI files a conversation by its folder
    call_cwd = _isolated_cwd()
    try:
        # The prompt goes on stdin: `--tools` is variadic and would swallow a
        # trailing positional prompt as a tool name.
        reply, summary, cli_version, note = _run_cli(
            argv(model, allowed_tools, effort), prompt, model, timeout_s, call_cwd
        )
        notes = [note] if note else []
        meta = {k: summary[k] for k in _META_FIELDS if k in summary}
        continued = 0
        while json_is_open(reply) and not summary.get("is_error"):
            session = summary.get("session_id")
            if not session:
                notes.append("the reply is open, and the CLI named no conversation")
                break
            part, summary, _, note = _run_cli(
                argv(model, allowed_tools, effort, resume=session),
                _CONTINUE_PROMPT,
                model,
                timeout_s,
                call_cwd,
            )
            notes += [n for n in (note, _add_counts(meta, summary)) if n]
            if not part.strip():
                notes.append("a continuation added no text: the reply stays open")
                break
            reply += part
            continued += 1
    finally:
        shutil.rmtree(call_cwd, ignore_errors=True)
    # the isolation is recorded because it is invisible in the artifacts otherwise
    meta["call_cwd_policy"] = "isolated-tempdir"
    meta["mcp_policy"] = "strict-no-config"
    meta["effort"] = effort
    meta["tools"] = ",".join(allowed_tools)
    meta["cli_version"] = cli_version
    meta["reply_note"] = "; ".join(notes) or None
    meta["continued"] = continued
    if summary.get("is_error"):
        # The CLI can exit 0 and still have failed (max turns, execution error);
        # 'result' is then its error text, which no amount of re-asking fixes.
        raise AgentCallError(
            f"`claude -p` reported {summary.get('subtype', 'an error')} "
            f"(model {model}): {_excerpt(str(summary.get('result', '')))}"
        )
    return reply, meta


def _run_cli(
    cmd: list[str], stdin: str, model: str, timeout_s: int, call_cwd: str
) -> tuple[str, dict, str | None, str | None]:
    """One CLI process of an agent call: what `read_stream` reads from its output.

    Raises AgentCallError when it timed out, was not found or exited non-zero,
    and AgentKilled when a signal killed it.
    """
    try:
        proc = subprocess.run(
            cmd,
            input=stdin,
            capture_output=True,
            text=True,
            # no limit when unset: a run may be measuring how long the model needs
            timeout=timeout_s if timeout_s else None,
            # the person's own settings come second, so they win
            env={**_WHOLE_MESSAGE, **_clean_env()},
            # an isolated temporary directory, never anything of the run's:
            # the prompt and the reply are archived in the run record
            cwd=call_cwd,
        )
    except subprocess.TimeoutExpired as e:
        # TimeoutExpired carries the output captured before the kill; it is kept
        # so a timed-out call shows how far the agent got.
        def _txt(raw) -> str:
            if raw is None:
                return ""
            return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw

        err = AgentCallError(
            f"`claude -p` timed out after {timeout_s}s (model {model})"
        )
        err.partial_stdout = _txt(e.stdout)
        err.partial_stderr = _txt(e.stderr)
        raise err from e
    except FileNotFoundError as e:
        raise AgentCallError(
            "`claude` CLI not found on PATH; the 'llm' backend requires it"
        ) from e
    killed_by = (
        -proc.returncode
        if proc.returncode < 0
        else (
            proc.returncode - 128
            if proc.returncode in (128 + 2, 128 + 9, 128 + 15)
            else None
        )
    )
    if killed_by:
        import signal as _signal

        try:
            name = _signal.Signals(killed_by).name
        except ValueError:
            name = f"signal {killed_by}"
        err = AgentKilled(
            f"`claude -p` was killed by {name} (model {model}) — stopped by a "
            f"person or the machine, not a bad reply; not retried"
        )
        err.partial_stdout = proc.stdout or ""
        err.partial_stderr = proc.stderr or ""
        raise err
    reply, summary, cli_version, note = read_stream(proc.stdout)
    if proc.returncode != 0:
        # the CLI's reason usually rides its summary line, not stderr
        reason = proc.stderr.strip()[-300:]
        if summary:
            reason = (
                f"{summary.get('subtype', 'error')}: "
                f"{_excerpt(str(summary.get('result', '')))}"
            )
        elif proc.stdout.strip():
            reason = (reason + " | stdout: " + _excerpt(proc.stdout.strip())).strip(
                " |"
            )
        raise AgentCallError(
            f"`claude -p` exited {proc.returncode} (model {model}): "
            f"{reason or '(no output — likely a transient API/network failure)'}"
        )
    return reply, summary, cli_version, note


def _add_counts(meta: dict, summary: dict) -> str | None:
    """Add a continuation's time, turns and tokens to the call's, and take its
    cost: the CLI reports the cost of a continued conversation as its running
    total (seen with CLI 2.1.341; `tests/live_reply_check.py` checks it).

    A count that one of the two lacks is unknown for the whole call. Returns a
    note when the running total went down, and the cost is then unknown.
    """
    for key in ("duration_ms", "duration_api_ms", "num_turns"):
        so_far, more = meta.get(key), summary.get(key)
        if isinstance(so_far, (int, float)) and isinstance(more, (int, float)):
            meta[key] = so_far + more
        elif key in meta or key in summary:
            meta[key] = None
    note = None
    so_far, total = meta.get("total_cost_usd"), summary.get("total_cost_usd")
    if isinstance(so_far, (int, float)) and isinstance(total, (int, float)):
        if total < so_far:
            note = "the CLI's running cost went down on a continuation: cost unknown"
            total = None
    if "total_cost_usd" in meta or "total_cost_usd" in summary:
        meta["total_cost_usd"] = total
    usage, more = meta.get("usage"), summary.get("usage")
    if isinstance(usage, dict) and isinstance(more, dict):
        meta["usage"] = {
            k: v + more[k] if isinstance(v, int) and isinstance(more.get(k), int) else v
            for k, v in usage.items()
        }
    elif "usage" in meta or "usage" in summary:
        meta["usage"] = None
    return note


def read_stream(stdout: str) -> tuple[str, dict, str | None, str | None]:
    """(reply, summary, CLI version, note) from one call's `stream-json` output.

    The CLI writes one JSON object per line: a start line, one line per
    message, and a summary line last (`type: result`: the cost, and the text of
    the last message only). A long reply can come in several messages, so the
    reply is joined from the assistant text after the last tool result; what
    an agent writes before a web search is not its answer. Lines of any other
    kind are skipped, so a new kind does not break the reader.

    The summary is `{}` when the CLI wrote none; the reply is still used, and
    its cost is then unknown. The note says what did not add up, None when
    everything did.
    """
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    if not events:
        # not a stream at all (a plain-text error page): kept as the reply, so
        # the contract check quotes what the CLI printed
        return stdout, {}, None, "the CLI's output holds no JSON line"
    summaries = [e for e in events if e.get("type") == "result"]
    summary = summaries[-1] if summaries else {}
    start = next((e for e in events if e.get("subtype") == "init"), {})
    texts: list[str] = []
    for event in events:
        message = event.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        if not isinstance(blocks, list):
            continue
        blocks = [block for block in blocks if isinstance(block, dict)]
        if event.get("type") == "user" and any(
            block.get("type") == "tool_result" for block in blocks
        ):
            texts = []
        elif event.get("type") == "assistant":
            texts += [
                block["text"]
                for block in blocks
                if block.get("type") == "text" and isinstance(block.get("text"), str)
            ]
    # nothing between the parts: a message the CLI continued goes on mid-word
    reply = "".join(texts)
    last = summary.get("result")
    note = None
    if not summary:
        note = (
            "the CLI wrote no summary line: the reply is read from its "
            "messages, and the cost is unknown"
        )
    elif isinstance(last, str) and not reply:
        # no message text could be read: the summary's text is the reply,
        # as it was before the stream was read
        reply = last
        note = "no message text read from the stream: the summary's text is the reply"
    elif isinstance(last, str) and not reply.rstrip().endswith(last.strip()):
        note = (
            "the messages and the CLI's summary end differently; the messages "
            f"are the reply. Messages end: {_excerpt(reply[-200:])} Summary "
            f"ends: {_excerpt(last[-200:])}"
        )
    return reply, summary, start.get("claude_code_version"), note


def extract_json(text: str) -> dict:
    """Parse the first balanced JSON object in a reply.

    Models wrap JSON in prose or fences, so the object is brace-matched; the scan
    is string- and escape-aware, so a brace inside a string does not close it.
    Raises AgentCallError when there is no object or it does not parse.
    """
    start = text.find("{")
    if start < 0:
        raise AgentCallError(f"reply contains no JSON object: {_excerpt(text)}")
    end = _object_end(text, start)
    if end is None:
        raise AgentCallError(
            f"reply has an unterminated JSON object (likely truncated): "
            f"{_excerpt(text[start:])}"
        )
    candidate = text[start : end + 1]
    try:
        return json.loads(candidate)
    except json.JSONDecodeError as e:
        raise AgentCallError(
            f"reply is not valid JSON ({e}): {_excerpt(candidate)}"
        ) from e


def json_is_open(text: str) -> bool:
    """Whether a reply opens a JSON object that never closes: cut, not finished."""
    start = text.find("{")
    return start >= 0 and _object_end(text, start) is None


def _object_end(text: str, start: int) -> int | None:
    """Where the JSON object that opens at `start` closes; None when it does not."""
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
    return None
