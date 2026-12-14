# /// script
# requires-python = ">=3.11"
# dependencies = ["textual==8.2.8"]
# ///
"""Agents board: a full-screen view of every Claude Code session on this Mac.

Groups every session (interactive tabs and background jobs, all folders) into
Needs you > Stuck > Working > Idle > Done, with a live timer each, and jumps to
one in cmux on Enter. Same rules as the agents-board mod's hooks/classify.ts.

Run:  uv run --script board.py          (or ./board, the launcher next to it)
      uv run --script board.py --demo   (made-up sessions, to try it or take a screenshot)
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rich.console import Group as RGroup
from rich.padding import Padding
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.suggester import Suggester
from textual.widgets import Footer, Input, OptionList, Static
from textual.widgets.option_list import Option

HOME = Path.home()
CLAUDE = HOME / ".claude"
CMUX = "/Applications/cmux.app/Contents/Resources/bin/cmux"
STATE = Path(os.environ.get("AGENTS_BOARD_STATE") or CLAUDE / "agents-board")  # a separate folder for test boards
CODEX = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
CODEX_DAYS = 14          # Codex threads touched in the last 14 days are listed (pinned ones always)
CODEX_TAIL = 512_000     # bytes read from the end of a Codex transcript to find its latest turn
CODEX_SOURCES = {"vscode": "app", "cli": "cli"}   # the Codex app's threads and terminal `codex`; not `codex exec` or subagents
AGY = Path(os.environ.get("AGY_HOME") or HOME / ".gemini" / "antigravity-cli")   # Antigravity CLI (`agy`)
PI = Path(os.environ.get("PI_CODING_AGENT_DIR") or HOME / ".pi" / "agent")   # Pi coding agent (`pi`)
PI_SESSIONS = Path(os.environ.get("PI_CODING_AGENT_SESSION_DIR") or PI / "sessions")
STUCK_MS = 15 * 60_000
PARK_MS = 2 * 86_400_000
DONE_SHOWN = 8
WINDOW = 5   # sessions shown at once in a folder (or status group); arrowing past the last rolls the rest in
SELFTEST = "--selftest" in sys.argv[1:]
DEMO = "--demo" in sys.argv[1:] or SELFTEST
SELF = Path(__file__).resolve()
# Each cmux workspace can run a board of its own: its Focus set is its own too.
WORKSPACE = os.environ.get("CMUX_WORKSPACE_ID", "")
FOCUS = f"focus-{WORKSPACE}" if WORKSPACE else "focus"
SELF_MTIME = SELF.stat().st_mtime

# ── palette ────────────────────────────────────────────────────────────────
BG = "#0d1017"
PANEL = "#131821"
LINE = "#222937"
BAND = "#182030"     # header bands: a folder / section starts here
TEXT = "#e3e8f1"
SOFT = "#a3adbf"
DIM = "#6c7689"
FAINT = "#434b5a"
ACCENT = "#b39dfa"
AMBER = "#f5c35b"
ORANGE = "#ff9f5a"
RED = "#ff6b6b"
TEAL = "#5fe3c0"
SLATE = "#8c95a8"
AMBER_SOFT = "#9c8247"   # needs you, but its process has exited ("asleep")
RED_SOFT = "#a35a5a"
BLUE = "#7f9cc9"     # done: its own calm colour, not faded out
CODEX_TAG = "#6fc7d6"  # the tag on a Codex row
AGY_TAG = "#8fb8ff"    # the tag on an Antigravity row
PI_TAG = "#f0a6ca"     # the tag on a Pi row

GROUPS: dict[str, dict[str, str]] = {
    "needs": {"title": "NEEDS YOU", "color": AMBER, "glyph": "●", "chip": "need you"},
    "stuck": {"title": "STUCK", "color": RED, "glyph": "▲", "chip": "stuck"},
    "working": {"title": "WORKING", "color": TEAL, "glyph": "◆", "chip": "working"},
    "idle": {"title": "IDLE AT PROMPT", "color": SLATE, "glyph": "◇", "chip": "idle"},
    "done": {"title": "DONE · LAST 2 DAYS", "color": DIM, "glyph": "✓", "chip": "done"},
    "parked": {"title": "PARKED · NOT RUNNING, OLDER THAN 2 DAYS", "color": FAINT, "glyph": "·", "chip": "parked"},
}
ORDER = ["needs", "stuck", "working", "idle", "done", "parked"]


# ── data ───────────────────────────────────────────────────────────────────
@dataclass
class Row:
    key: str
    id: str
    session_id: str
    name: str
    cwd: str
    kind: str  # "bg" | "tab" | "codex" | "agy" | "pi"
    pid: int
    group: str
    since: float  # epoch ms the timer counts from
    note: str
    reply: str = ""
    stamp: float = 0
    state: str = ""
    status: str = ""
    asking: str = ""
    latest: str = ""
    intent: str = ""
    result: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        v = json.loads(path.read_text())
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _s(v: Any) -> str:
    return v if isinstance(v, str) else ""


def _flat(t: str) -> str:
    return " ".join(t.split())


def _iso_ms(v: Any) -> float:
    try:
        return datetime.fromisoformat(_s(v).replace("Z", "+00:00")).timestamp() * 1000
    except Exception:
        return 0


def project_dir(cwd: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in cwd)


def classify(a: dict[str, Any], job: dict[str, Any], pidf: dict[str, Any], transcript_at: float, now: float) -> Row:
    pid = a.get("pid") if isinstance(a.get("pid"), int) else 0
    live = pid > 0
    kind = "tab" if a.get("kind") == "interactive" else "bg"
    job_at = _iso_ms(job.get("updatedAt"))
    status_at = float(pidf.get("statusUpdatedAt") or 0)
    activity = max(job_at, status_at, transcript_at, float(a.get("startedAt") or 0))
    status = _s(a.get("status")) or _s(pidf.get("status"))
    state = _s(a.get("state"))
    detail = _flat(_s(job.get("detail")))
    needs = _flat(_s(job.get("needs")))
    inflight = job.get("inFlight") or {}
    tasks = inflight.get("tasks") or 0
    kinds = ", ".join(inflight.get("kinds") or [])

    def park(g: str, at: float) -> str:
        return "parked" if not live and now - at > PARK_MS else g

    since, note = activity, detail
    if status == "waiting":
        group = "needs"
        since = status_at or job_at or activity
        note = needs or detail or (_s(a.get("waitingFor")) or "waiting for you")
    elif state == "blocked":
        since = job_at or activity
        group = park("needs", since)
        note = needs or detail or "needs input"
    elif state == "failed":
        since = job_at or activity
        group = park("needs", since)
        note = f"failed · {detail}"
    elif state == "working" or (kind == "tab" and status in ("busy", "shell")):
        if not live and kind == "bg":
            group = park("stuck", activity)
            note = f"process gone while working · {detail}"
        elif tasks > 0 and job.get("tempo") == "idle":
            group = "working"
            note = f"waiting on its background {kinds or 'task'}" + (f" · {detail}" if detail else "")
        elif now - activity > STUCK_MS:
            group = "stuck"
            note = "no progress" + (" · running a shell command" if status == "shell" else "") + (f" · {detail}" if detail else "")
        else:
            group = "working"
    elif state in ("done", "stopped"):
        since = job_at or activity
        group = park("done", since)
        note = _flat(_s((job.get("output") or {}).get("result"))) or detail or state
    else:
        group = "idle"
        since = status_at or activity
        note = "interactive: ends when its tab closes  ·  k keeps it on the board"

    return Row(
        key=_s(a.get("id")) or _s(a.get("sessionId")) or str(pid),
        id=_s(a.get("id")),
        session_id=_s(a.get("sessionId")),
        name=_flat(_s(a.get("name"))) or _s(a.get("id")) or "unnamed",
        cwd=_s(a.get("cwd")),
        kind=kind,
        pid=pid if live else 0,
        group=group,
        since=since,
        note=note,
        reply=_flat(_s(job.get("suggestedReply"))),
        stamp=job_at or status_at,
        state=state,
        status=status,
        asking=needs,
        latest=detail,
        intent=_s(job.get("intent")).strip(),
        result=_flat(_s((job.get("output") or {}).get("result"))),
        extra={"waitingFor": _s(a.get("waitingFor")), "tasks": kinds if tasks else ""},
    )


def sort_rows(rows: list[Row]) -> list[Row]:
    def k(r: Row) -> tuple:
        rank = ORDER.index(r.group)
        if r.group in ("needs", "stuck"):
            return (rank, 0 if r.pid else 1, r.since)
        return (rank, 0, -r.since)

    return sorted(rows, key=k)


def demo_rows() -> list[Row]:
    """Made-up sessions across a few repos, timed relative to now."""
    now = time.time() * 1000
    m = 60_000
    H = str(HOME)

    def r(key: str, name: str, cwd: str, group: str, mins: float, note: str, **kw: Any) -> Row:
        row = Row(key=key, id=key if kw.get("kind", "bg") == "bg" else "", session_id=f"{key}-demo", name=name,
                  cwd=f"{H}/{cwd}", kind=kw.get("kind", "bg"), pid=kw.get("pid", 4242), group=group,
                  since=now - mins * m, note=note, reply=kw.get("reply", ""), state=kw.get("state", ""),
                  asking=kw.get("asking", ""), latest=kw.get("latest", ""), intent=kw.get("intent", ""),
                  result=kw.get("result", ""))
        return row

    rows = [
        r("a1f0c2d1", "migrate auth to passkeys", "code/webapp", "needs", 47,
          "Which rollout: staged by region, or everyone at once?", reply="staged by region",
          asking="Which rollout: staged by region, or everyone at once? Staged keeps password login for 2 weeks.",
          latest="Passkey enrolment flow done; 38 tests pass.", intent="Replace password login with passkeys, keep a fallback for old browsers."),
        r("b7e21a90", "flaky checkout e2e", "code/shop", "needs", 12,
          "permission · run the full e2e suite (about 18 min)?", asking="Run the full e2e suite (about 18 min)?",
          latest="Narrowed the flake to a race in the cart service.", intent="Find out why the checkout e2e test fails 1 in 10 runs."),
        r("c3d4e5f6", "q3 metrics report", "work/analytics", "needs", 60 * 5 + 20,
          "OK to email the draft to the team list?", pid=0, reply="yes, send it",
          asking="The draft is ready. OK to email it to the team list?", intent="Build the Q3 metrics report from the warehouse."),
        r("d9e8f7a6", "nightly data backfill", "code/pipeline", "stuck", 27,
          "no progress · running a shell command · backfilling 2024-03", latest="backfilling 2024-03",
          intent="Backfill the events table for 2024 after the schema change."),
        r("e1a2b3c4", "refactor billing service", "code/payments", "working", 0.2,
          "Running the test suite (412 passed so far)", latest="Running the test suite (412 passed so far)"),
        r("f5e6d7c8", "docs site redesign", "code/docs", "working", 3,
          "waiting on its background dev server · rebuilding pages", latest="rebuilding pages"),
        r("a9b8c7d6", "dependency upgrades", "code/webapp", "working", 1.5, "Bumping react-router to 7; fixing 3 type errors"),
        r("tab-01", "scratch", "code", "idle", 60 * 3, "sitting at its prompt", kind="tab", pid=5151),
        r("tab-02", "api-explorer", "code/api", "idle", 60 * 26, "sitting at its prompt", kind="tab", pid=5252),
        r("0d1e2f3a", "fix login redirect loop", "code/webapp", "done", 35, "Fixed: the session cookie path was /app. PR #482 is open.",
          result="Fixed: the session cookie path was /app. PR #482 is open."),
        r("4b5c6d7e", "write release notes", "code/webapp", "done", 60 * 2, "Release notes for 3.8 drafted in CHANGELOG.md."),
        r("8f9a0b1c", "triage new issues", "code/shop", "done", 60 * 9, "Labelled 23 issues; 4 need a decision from you."),
    ]
    rows += [r(f"p{i:07d}", f"old experiment {i}", "code/sandbox", "parked", 60 * 24 * (3 + i), "needs input", pid=0) for i in range(6)]
    for key, name, group, mins, via, state, note in (
            ("cx-app-1", "review the pricing page copy", "working", 0.5, "app", "working", "Reading the pricing page and the style guide"),
            ("cx-cli-1", "port the CSV importer", "done", 50, "cli", "done", "Ported; 14 tests pass. Ready for a look.")):
        row = r(key, name, "code/webapp", group, mins, note, kind="codex", pid=0, state=state,
                latest=note if state == "working" else "", result=note if state == "done" else "")
        row.key, row.id, row.session_id, row.extra = f"codex:{key}", key, key, {"via": via}
        rows.append(row)
    for key, name, group, mins, pid, note in (
            ("agy-1", "add the yango_id API", "working", 0.4, 6161, "Re-fetch staging CMS promotional banners"),
            ("agy-2", "check the e-shop lambdas", "done", 80, 0, "All 6 lambdas healthy; one cold start over 3s.")):
        row = r(key, name, "code/api", group, mins, note, kind="agy", pid=pid,
                state="working" if group == "working" else "done", result=note if group == "done" else "")
        row.key, row.id, row.session_id = f"agy:{key}", key, key
        rows.append(row)
    row = r("pi-1", "tidy the ETL logging", "code/pipeline", "idle", 9, "Logging now goes through one helper; 3 call sites left.",
            kind="pi", pid=7171, state="idle")
    row.key, row.id, row.session_id = "pi:pi-1", "pi-1", "pi-1"
    rows.append(row)
    return sort_rows(rows)


def load_rows() -> list[Row]:
    if DEMO:
        return demo_rows()
    # --all: finished background sessions whose process has exited are left out otherwise.
    out = subprocess.run(["claude", "agents", "--json", "--all"], capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip()[:200])
    start = out.stdout.find("[")
    agents = json.loads(out.stdout[start:]) if start >= 0 else []
    now = time.time() * 1000
    # `claude attach <id>` (a session column) shows up as an interactive session with the same
    # session id as the background one it views: it is that session, not another one.
    background = {a.get("sessionId") for a in agents if a.get("kind") == "background"}
    agents = [a for a in agents if not (a.get("kind") == "interactive" and a.get("sessionId") in background)]
    rows = []
    for a in agents:
        job = _read_json(CLAUDE / "jobs" / a["id"] / "state.json") if a.get("id") else {}
        pidf, t_at = {}, 0.0
        if isinstance(a.get("pid"), int):
            pidf = _read_json(CLAUDE / "sessions" / f"{a['pid']}.json")
            if a.get("cwd") and a.get("sessionId"):
                try:
                    t_at = (CLAUDE / "projects" / project_dir(a["cwd"]) / f"{a['sessionId']}.jsonl").stat().st_mtime * 1000
                except OSError:
                    pass
        rows.append(classify(a, job, pidf, t_at, now))
    try:
        rows += codex_rows(now)
    except Exception:  # Codex's files are its own internals: never let them take the board down
        pass
    try:
        rows += agy_rows(now)
    except Exception:  # so are Antigravity's
        pass
    try:
        rows += pi_rows(now)
    except Exception:  # and Pi's
        pass
    return sort_rows(rows)


# ── Codex ──────────────────────────────────────────────────────────────────
# Codex keeps no list of running sessions, so its threads are read from their transcripts
# (~/.codex/sessions/**/rollout-*.jsonl): the first line names the thread and its folder, and
# task_started / task_complete / turn_aborted events say whether a turn is still running.
_codex_cache: dict[str, tuple[float, int, dict[str, Any]]] = {}


def _codex_text(item: Any) -> str:
    parts = item.get("content") if isinstance(item, dict) else None
    return _flat(" ".join(_s(p.get("text")) for p in parts if isinstance(p, dict))) if isinstance(parts, list) else ""


def codex_heartbeat(text: str) -> str | None:
    """A Codex automation run answers in <heartbeat> markup. None: not one. "": one that chose
    not to notify. Otherwise its message."""
    if not text.lstrip().startswith("<heartbeat>"):
        return None
    if re.search(r"<decision>\s*DONT_NOTIFY\s*</decision>", text):
        return ""
    m = re.search(r"<message>(.*?)</message>", text, re.S)
    return _flat(m.group(1)) if m else "automation run"


def codex_scan(path: Path) -> dict[str, Any] | None:
    """One Codex transcript: thread id, folder, source, first ask, and where its latest turn stands.
    None for a thread this board doesn't list (a subagent, `codex exec`, no turn yet)."""
    st = path.stat()
    hit = _codex_cache.get(str(path))
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    info: dict[str, Any] | None = None
    with path.open("rb") as f:
        try:
            meta = json.loads(f.readline()).get("payload") or {}
        except Exception:
            meta = {}
        source = meta.get("source")
        if isinstance(source, str) and source in CODEX_SOURCES and meta.get("id"):
            intent = ""
            for _ in range(400):   # the first ask is near the top
                line = f.readline()
                if not line:
                    break
                if b'"UserMessage"' in line:
                    try:
                        intent = _codex_text(json.loads(line)["payload"]["item"])
                    except Exception:
                        pass
                    break
            start = max(0, st.st_size - CODEX_TAIL)
            f.seek(start)
            lines = f.read().split(b"\n")[1 if start else 0:]
            turn, started, ended, last, latest, aborted = None, 0.0, 0.0, "", "", False
            before: tuple = (0.0, "", "", False)
            for line in lines:
                if b'"task_' not in line and b'"turn_aborted"' not in line and b'"AgentMessage"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                p = d.get("payload") or {}
                t = p.get("type")
                if t == "task_started":
                    before = (ended, last, latest, aborted)
                    turn, started, aborted = True, _iso_ms(d.get("timestamp")), False
                elif t == "task_complete":
                    beat = codex_heartbeat(_s(p.get("last_agent_message")))
                    if beat is not None and not beat:
                        # A scheduled automation run that chose not to notify: the thread
                        # stays as its last real turn left it.
                        turn, (ended, last, latest, aborted) = False, before
                        continue
                    turn, ended, aborted = False, _iso_ms(d.get("timestamp")), False
                    last = beat or _flat(_s(p.get("last_agent_message"))) or last
                elif t == "turn_aborted":
                    turn, ended, aborted = False, _iso_ms(d.get("timestamp")), True
                elif t == "item_completed" and (p.get("item") or {}).get("type") == "AgentMessage":
                    text = _codex_text(p["item"])
                    latest = (codex_heartbeat(text) if text.startswith("<heartbeat>") else text) or latest
            if turn is None and start:
                turn = True   # one turn longer than the tail: it started before it, and hasn't ended
            if turn is False and not ended:
                turn = None   # only silent automation runs in view: nothing here for you
            if turn is not None:
                info = {"id": _s(meta["id"]), "cwd": _s(meta.get("cwd")), "via": CODEX_SOURCES[source],
                        "intent": intent, "open": turn, "started": started, "ended": ended,
                        "last": last, "latest": latest, "aborted": aborted, "at": st.st_mtime * 1000}
    _codex_cache[str(path)] = (st.st_mtime, st.st_size, info)
    return info


def codex_names() -> dict[str, str]:
    """Thread names, from Codex's own index (the latest entry for an id wins: renames)."""
    names: dict[str, str] = {}
    try:
        text = (CODEX / "session_index.jsonl").read_text(errors="replace")
    except OSError:
        return names
    for line in text.splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        if isinstance(d, dict) and d.get("id") and d.get("thread_name"):
            names[_s(d["id"])] = _flat(_s(d["thread_name"]))
    return names


def classify_codex(c: dict[str, Any], name: str, now: float) -> Row:
    activity = c["at"]
    if c["open"]:
        if now - activity > PARK_MS:
            group, note = "parked", "its turn never finished (Codex closed mid-turn?)"
        elif now - activity > STUCK_MS:
            group, note = "stuck", "no progress" + (f" · {c['latest']}" if c["latest"] else "")
        else:
            group, note = "working", c["latest"] or "working"
        since = activity
    else:
        since = c["ended"] or activity
        group = "parked" if now - since > PARK_MS else "done"
        note = "stopped by you" if c["aborted"] else (c["last"] or "turn finished")
    state = "working" if c["open"] else "stopped" if c["aborted"] else "done"
    return Row(
        key=f"codex:{c['id']}", id=c["id"], session_id=c["id"],
        name=name or (c["intent"][:60] if c["intent"] else "codex thread"),
        cwd=c["cwd"], kind="codex", pid=0, group=group, since=since, note=note,
        stamp=activity, state=state, latest=c["latest"] if c["open"] else "", intent=c["intent"],
        result=c["last"] if not c["open"] else "", extra={"via": c["via"]},
    )


def codex_rows(now: float) -> list[Row]:
    root = CODEX / "sessions"
    if not root.is_dir():
        return []
    keep = {k.removeprefix("codex:") for k in (*_marks("pins"), *_marks(FOLDER_PINS), *_marks(FOCUS))}
    names = None
    rows = []
    for path in root.glob("*/*/*/rollout-*.jsonl"):
        try:
            recent = now - path.stat().st_mtime * 1000 < CODEX_DAYS * 86_400_000
            if not recent and path.stem[-36:] not in keep:
                continue
            c = codex_scan(path)
        except OSError:
            continue
        if c is None:
            continue
        if names is None:
            names = codex_names()
        row = classify_codex(c, names.get(c["id"], ""), now)
        # The Codex app holds many quick one-off threads: an old finished one stays off the
        # board (Codex keeps it) unless it is pinned or in Focus.
        if row.group != "parked" or c["id"] in keep:
            rows.append(row)
    return rows


def open_codex(row: Row) -> str:
    """A Codex app thread opens in the Codex app, straight on that thread."""
    out = subprocess.run(["open", f"codex://threads/{row.id}"], capture_output=True, text=True, timeout=10)
    return f"Opened {row.name} in the Codex app" if out.returncode == 0 else f"Could not open the Codex app: {out.stderr.strip()[:100]}"


def codex_resumable(row: Row) -> bool:
    """A terminal Codex session between turns can be resumed in a column. One mid-turn is still
    running in its own terminal, and an app thread belongs to the Codex app: two writers on one
    thread would clash."""
    return row.kind == "codex" and row.extra.get("via") == "cli" and row.state != "working"


def codex_jump_hint(row: Row) -> str:
    if row.extra.get("via") == "app":
        return "open in the Codex app"
    return "its own terminal tab has it" if row.state == "working" else f"codex resume {row.id[:8]}…"


def codex_jump(row: Row) -> str:
    if row.extra.get("via") == "app":
        return open_codex(row)
    if row.state == "working":
        return f"{row.name} is mid-turn in its own terminal: switch to that tab"
    return f"run: {codex_resume_command(row)}"


def codex_resume_command(row: Row) -> str:
    return f"cd {shlex.quote(row.cwd or str(HOME))} && codex resume {row.id}"


# ── Antigravity (agy) ──────────────────────────────────────────────────────
# Read only, never copied: agy keeps each chat whole (every step, thinking included) in its own
# store, and opening one either moves its live tab or runs agy's own `agy --conversation <id>`,
# which loads it from there. What the board reads:
#   conversation_summaries.db  title, folder, run status, last change, per chat
#   presence/<id>.lock         held open by the agy process running that chat (lsof: which are live)
#   brain/<id>/…/transcript_full.jsonl   first ask, last reply, and a step waiting on an approval
#   ~/.cmuxterm/antigravity-hook-sessions.json   the cmux tab a live chat runs in
_agy_cache: dict[str, tuple[float, int, dict[str, Any]]] = {}
AGY_BUSY = {"CASCADE_RUN_STATUS_RUNNING", "CASCADE_RUN_STATUS_BUSY", "CASCADE_RUN_STATUS_CANCELING"}


def agy_live() -> dict[str, int]:
    """Chat id -> pid of the agy process running it, from who holds its presence lock."""
    locks = sorted((AGY / "presence").glob("*.lock"))
    if not locks:
        return {}
    out = subprocess.run(["lsof", "-Fpn", "--", *map(str, locks)], capture_output=True, text=True, timeout=10)
    live, pid = {}, 0
    for line in out.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:]) if line[1:].isdigit() else 0
        elif line.startswith("n") and pid:
            live[Path(line[1:]).stem] = pid
    return live


def _agy_text(v: Any) -> str:
    return _flat(v) if isinstance(v, str) else ""


def agy_scan(cid: str) -> dict[str, Any]:
    """First ask, last reply, latest step and whether a step waits on you, from the transcript."""
    path = AGY / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
    try:
        st = path.stat()
    except OSError:
        return {}
    hit = _agy_cache.get(cid)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    info: dict[str, Any] = {"intent": "", "last": "", "step": "", "waiting": False, "at": st.st_mtime * 1000}
    with path.open("rb") as f:
        for _ in range(50):   # the first ask is the first user step
            line = f.readline()
            if not line:
                break
            if b'"USER_INPUT"' in line:
                try:
                    info["intent"] = _agy_text(json.loads(line).get("content"))
                except Exception:
                    pass
                break
        start = max(0, st.st_size - CODEX_TAIL)
        f.seek(start)
        lines = f.read().split(b"\n")[1 if start else 0:]
    for line in lines:
        try:
            d = json.loads(line)
        except Exception:
            continue
        status = _s(d.get("status"))
        info["waiting"] = status in ("WAITING", "PENDING")   # the latest step decides
        if d.get("type") == "PLANNER_RESPONSE" and d.get("content"):
            info["last"] = _agy_text(d["content"])
        calls = d.get("tool_calls") or []
        if calls and isinstance(calls[0], dict):
            args = calls[0].get("args") or {}
            info["step"] = _agy_text(args.get("toolSummary")) or _s(calls[0].get("name"))
    _agy_cache[cid] = (st.st_mtime, st.st_size, info)
    return info


def classify_agy(s: dict[str, Any], t: dict[str, Any], pid: int, tab: dict[str, Any], now: float) -> Row:
    activity = max(_iso_ms(s["last_modified_time"]), t.get("at", 0))
    busy = s["status"] in AGY_BUSY
    if pid and t.get("waiting"):
        group, note, since = "needs", "waiting for your approval" + (f" · {t['step']}" if t.get("step") else ""), activity
    elif pid and busy:
        group = "stuck" if now - activity > STUCK_MS else "working"
        note = ("no progress · " if group == "stuck" else "") + (t.get("step") or "working")
        since = activity
    elif pid:
        group, note, since = "idle", t.get("last") or "at its prompt", activity
    else:
        since = activity
        group = "parked" if now - since > PARK_MS else "done"
        note = t.get("last") or ("its turn never finished (agy closed mid-turn?)" if busy else "turn finished")
    uris = s["workspace_uris"]
    try:
        cwd = _s((json.loads(uris) or [""])[0]).removeprefix("file://")
    except Exception:
        cwd = ""
    return Row(
        key=f"agy:{s['conversation_id']}", id=s["conversation_id"], session_id=s["conversation_id"],
        name=_flat(s["title"]) or _flat(s["preview"])[:60] or (t.get("intent") or "")[:60] or "agy chat",
        cwd=cwd or _s(tab.get("cwd")), kind="agy", pid=pid, group=group, since=since, note=note,
        stamp=activity, state="working" if busy else "idle" if pid else "done",
        latest=t.get("step", "") if busy else "", intent=t.get("intent", ""),
        result=t.get("last", "") if not busy else "",
        extra={"surface": _s(tab.get("surfaceId")), "workspace": _s(tab.get("workspaceId")), "tab_pid": tab.get("pid")},
    )


def agy_rows(now: float) -> list[Row]:
    db = AGY / "conversation_summaries.db"
    if not db.exists():
        return []
    import sqlite3
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    try:
        # Top-level terminal chats only: subagents have a parent, and the IDE app's chats
        # (app_data_dir antigravity) live in the editor.
        found = [dict(x) for x in con.execute(
            "SELECT conversation_id, title, preview, status, last_modified_time, workspace_uris "
            "FROM conversation_summaries WHERE app_data_dir = 'antigravity-cli' "
            "AND parent_conversation_id = '' AND nesting_depth = 0 AND killed = 0")]
    finally:
        con.close()
    keep = {k.removeprefix("agy:") for k in (*_marks("pins"), *_marks(FOLDER_PINS), *_marks(FOCUS))}
    live = agy_live()
    tabs = _read_json(HOME / ".cmuxterm" / "antigravity-hook-sessions.json").get("sessions") or {}
    rows = []
    for s in found:
        cid = s["conversation_id"]
        if now - _iso_ms(s["last_modified_time"]) > CODEX_DAYS * 86_400_000 and cid not in live and cid not in keep:
            continue
        pid, tab = live.get(cid, 0), tabs.get(cid) or {}
        if pid and tab.get("pid") != pid:
            tab = agy_env_tab(pid) or tab
        row = classify_agy(s, agy_scan(cid), pid, tab, now)
        if row.group != "parked" or cid in keep:
            rows.append(row)
    return rows


_agy_env: dict[int, dict[str, Any]] = {}


def agy_env_tab(pid: int) -> dict[str, Any]:
    """The cmux tab of an agy process, from its environment. cmux's own record of it is written
    on its first prompt, so a chat just resumed isn't in it yet. Cached per pid."""
    if pid not in _agy_env:
        out = subprocess.run(["ps", "-E", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        env = dict(re.findall(r"\b(CMUX_SURFACE_ID|CMUX_WORKSPACE_ID)=([0-9A-Fa-f-]{36})\b", out.stdout))
        _agy_env[pid] = ({"surfaceId": env["CMUX_SURFACE_ID"], "workspaceId": env.get("CMUX_WORKSPACE_ID", ""), "pid": pid}
                         if env.get("CMUX_SURFACE_ID") else {})
    return _agy_env[pid]


_ATTACH_RE = re.compile(r"(?:^|/)claude attach ([0-9A-Za-z_-]+)")
_SURFACE_RE = re.compile(r"\bCMUX_SURFACE_ID=([0-9A-Fa-f-]{36})\b|cmux-cli-shims/([0-9A-Fa-f-]{36})")


def attach_views() -> dict[str, str]:
    """Surface id (upper case) -> session id of every running `claude attach <id>` view.
    Claude drops the CMUX_* variables but keeps PATH, whose per-tab shim names the tab."""
    out = subprocess.run(["ps", "-A", "-E", "-ww", "-o", "command="], capture_output=True, text=True, timeout=5)
    views: dict[str, str] = {}
    for line in out.stdout.splitlines():
        m = _ATTACH_RE.search(line)
        s = _SURFACE_RE.search(line) if m else None
        if m and s:
            views[(s.group(1) or s.group(2)).upper()] = m.group(1)
    return views


def agy_resume_command(row: Row) -> str:
    return f"cd {shlex.quote(row.cwd or str(HOME))} && agy --conversation {row.id}"


# ── Pi ─────────────────────────────────────────────────────────────────────
# Read only, never copied: Pi keeps each session whole in its own file, and opening one either
# moves its live tab or runs Pi's own `pi --session <file>`, which loads it from there. A session
# file can run to gigabytes, so only its start and its last CODEX_TAIL bytes are read. What the
# board reads:
#   ~/.pi/agent/sessions/<folder>/<time>_<id>.jsonl   its folder, name, first ask, last reply
#                                                     and where its latest turn stands
#   ~/.cmuxterm/pi-hook-sessions.json                 which pi process runs it, and its cmux tab
# Pi run outside cmux has no such record, so it shows as not running.
_pi_cache: dict[str, tuple[float, int, dict[str, Any]]] = {}
PI_HEAD = 1_000_000   # bytes read from the start of a session file for its first ask and name


def _pi_text(content: Any) -> str:
    if isinstance(content, str):
        return _flat(content)
    if isinstance(content, list):
        return _flat(" ".join(_s(b.get("text")) for b in content if isinstance(b, dict) and b.get("type") == "text"))
    return ""


def _pi_step(content: Any) -> str:
    """What a reply's last tool call does: `bash: git status`."""
    calls = [b for b in content if isinstance(b, dict) and b.get("type") == "toolCall"] if isinstance(content, list) else []
    if not calls:
        return ""
    name, args = _s(calls[-1].get("name")) or "tool", calls[-1].get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    what = next((_flat(_s(args.get(k))) for k in ("command", "path", "file_path", "pattern", "query", "action")
                 if isinstance(args, dict) and _s(args.get(k))), "")
    return f"{name}: {what[:90]}" if what else name


def _pi_lines(chunk: bytes, partial_start: bool) -> list[dict[str, Any]]:
    lines = chunk.split(b"\n")
    if partial_start:
        lines = lines[1:]     # began mid-line
    out = []
    for line in lines:
        try:
            d = json.loads(line)
        except Exception:
            continue          # the cut-off last line of a head read, or a blank one
        if isinstance(d, dict):
            out.append(d)
    return out


def pi_scan(path: Path) -> dict[str, Any] | None:
    """One Pi session file: id, folder, name, first ask, last reply, latest step and how its
    latest turn ended. None for a file that isn't a session or has no ask yet."""
    try:
        st = path.stat()
    except OSError:
        return None
    hit = _pi_cache.get(str(path))
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2] or None
    with path.open("rb") as f:
        head = _pi_lines(f.read(PI_HEAD), False)
        if st.st_size <= PI_HEAD:
            tail = head   # the head read was the whole file
        else:
            start = max(0, st.st_size - CODEX_TAIL)
            f.seek(start)
            tail = _pi_lines(f.read(), start > 0)
    info: dict[str, Any] = {}
    meta = head[0] if head else {}
    if meta.get("type") == "session" and meta.get("id"):
        info = {"id": _s(meta["id"]), "cwd": _s(meta.get("cwd")), "path": str(path), "at": st.st_mtime * 1000,
                "name": "", "intent": "", "last": "", "step": "", "turn": "", "error": ""}
        for d in head:
            m = d.get("message") if d.get("type") == "message" else None
            if d.get("type") == "session_info" and _s(d.get("name")):
                info["name"] = _flat(d["name"])
            elif isinstance(m, dict) and m.get("role") == "user" and not info["intent"]:
                info["intent"] = _pi_text(m.get("content"))
        for d in tail:
            if d.get("type") == "session_info" and _s(d.get("name")):
                info["name"] = _flat(d["name"])   # the latest name wins: renames
            m = d.get("message") if d.get("type") == "message" else None
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if role == "assistant":
                stop = _s(m.get("stopReason"))
                # toolUse: a tool runs now (its result comes next); stop / aborted / error end the turn
                info["turn"] = "working" if stop == "toolUse" else stop or "stop"
                info["error"] = _flat(_s(m.get("errorMessage"))) if stop == "error" else ""
                info["last"] = _pi_text(m.get("content")) or info["last"]
                info["step"] = _pi_step(m.get("content")) or info["step"]
            elif role in ("user", "toolResult"):
                info["turn"] = "working"   # the model's turn to answer
        if not info["intent"]:
            info = {}
    _pi_cache[str(path)] = (st.st_mtime, st.st_size, info)
    return info or None


def pi_live() -> dict[str, dict[str, Any]]:
    """Session id -> cmux's record of the pi process running it. A record counts only while its
    pid is still that pi process (same start time: pids get reused), and one pi process that
    switched sessions (/new, /resume) counts for its newest record only."""
    recs = _read_json(HOME / ".cmuxterm" / "pi-hook-sessions.json").get("sessions") or {}
    newest: dict[int, tuple[str, dict[str, Any]]] = {}
    for sid, rec in recs.items():
        pid = rec.get("pid") if isinstance(rec, dict) else None
        if isinstance(pid, int) and pid > 0 and (
                pid not in newest or float(rec.get("updatedAt") or 0) > float(newest[pid][1].get("updatedAt") or 0)):
            newest[pid] = (sid, rec)
    if not newest:
        return {}
    out = subprocess.run(["ps", "-o", "pid=,lstart=,comm=", "-p", ",".join(map(str, newest))],
                         capture_output=True, text=True, timeout=5)
    live = {}
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) < 7 or not parts[0].isdigit() or int(parts[0]) not in newest:
            continue
        sid, rec = newest[int(parts[0])]
        try:
            started = time.mktime(time.strptime(" ".join(parts[1:6]), "%a %b %d %H:%M:%S %Y"))
        except ValueError:
            continue
        if Path(parts[6]).name == "pi" and abs(started - float(rec.get("pidStartSeconds") or 0)) <= 2:
            live[sid] = rec
    return live


def classify_pi(c: dict[str, Any], rec: dict[str, Any], now: float) -> Row:
    pid = rec.get("pid", 0) if rec else 0
    activity, turn = c["at"], c["turn"]
    busy = turn == "working"
    state = "working" if busy else "failed" if turn == "error" else "idle" if pid else "done"
    if pid and busy:
        group = "stuck" if now - activity > STUCK_MS else "working"
        note = ("no progress · " if group == "stuck" else "") + (c["step"] or "working")
    elif pid and turn == "error":
        group, note = "needs", f"its last turn failed · {c['error'] or 'error'}"
    elif pid:
        group = "idle"
        note = c["last"] or ("stopped mid-turn · at its prompt" if turn == "aborted" else "at its prompt")
    else:
        group = "parked" if now - activity > PARK_MS else "done"
        note = (c["last"] if turn == "stop" and c["last"] else
                "its turn never finished (pi closed mid-turn?)" if busy else
                f"failed · {c['error'] or 'error'}" if turn == "error" else
                "stopped mid-turn" if turn == "aborted" else c["last"] or "turn finished")
    return Row(
        key=f"pi:{c['id']}", id=c["id"], session_id=c["id"],
        name=c["name"] or c["intent"][:60] or "pi session",
        cwd=c["cwd"] or _s(rec.get("cwd") if rec else ""), kind="pi", pid=pid, group=group, since=activity,
        note=note, stamp=activity, state=state, latest=c["step"] if busy else "", intent=c["intent"],
        result=c["last"] if not busy else "",
        extra={"surface": _s(rec.get("surfaceId")) if rec else "", "workspace": _s(rec.get("workspaceId")) if rec else "",
               "tab_pid": pid, "path": c["path"]},
    )


def pi_rows(now: float) -> list[Row]:
    if not PI_SESSIONS.is_dir():
        return []
    keep = {k.removeprefix("pi:") for k in (*_marks("pins"), *_marks(FOLDER_PINS), *_marks(FOCUS))}
    live = pi_live()
    rows = []
    for path in PI_SESSIONS.glob("*/*.jsonl"):
        sid = path.stem.split("_", 1)[-1]   # <time>_<id>.jsonl
        try:
            recent = now - path.stat().st_mtime * 1000 < CODEX_DAYS * 86_400_000
        except OSError:
            continue
        if not (recent or sid in live or sid in keep):
            continue
        c = pi_scan(path)
        if c is None:
            continue
        row = classify_pi(c, live.get(c["id"]) or {}, now)
        if row.group != "parked" or c["id"] in keep:
            rows.append(row)
    return rows


def pi_resume_command(row: Row) -> str:
    return f"cd {shlex.quote(row.cwd or str(HOME))} && {cli_resume_args(row)}"


# ── agy and pi: terminal chats with a tab of their own ─────────────────────
TAB_CLIS = ("agy", "pi")
CLI_NAMES = {"agy": "Antigravity chat", "pi": "Pi session"}


def cli_resume_args(row: Row) -> str:
    """The command that resumes an exited agy chat or pi session from its own store."""
    if row.kind == "pi":
        return f"pi --session {shlex.quote(row.extra.get('path') or row.id)}"
    return f"agy --conversation {row.id}"


def cli_resume_command(row: Row) -> str:
    return pi_resume_command(row) if row.kind == "pi" else agy_resume_command(row)


def cli_tab(row: Row) -> tuple[str, str]:
    """(surface, workspace) of the cmux tab a live agy chat or pi session runs in; empty when
    cmux doesn't know it, or its record is of an earlier process (pid reused for another chat)."""
    if row.kind not in TAB_CLIS or not row.pid or row.extra.get("tab_pid") != row.pid:
        return "", ""
    return row.extra.get("surface", ""), row.extra.get("workspace", "")


def cli_jump_hint(row: Row) -> str:
    if not row.pid:
        return f"pi --session {row.id[:8]}…" if row.kind == "pi" else f"agy --conversation {row.id[:8]}…"
    return "jump to its tab" if cli_tab(row)[0] else "running in a terminal outside cmux"


# ── formatting ─────────────────────────────────────────────────────────────
def age(ms: float) -> str:
    sec = max(0, int(ms // 1000))
    if sec < 60:
        return f"{sec}s"
    m = sec // 60
    if m < 60:
        return f"{m}m {sec % 60:02d}s"
    h = m // 60
    if h < 48:
        return f"{h}h {m % 60:02d}m"
    return f"{h // 24}d {h % 24:02d}h"


def urgency(row: Row, ms: float) -> str:
    if row.group == "needs":
        return AMBER if ms < 30 * 60_000 else ORANGE if ms < 4 * 3600_000 else RED
    if row.group == "stuck":
        return RED
    return GROUPS[row.group]["color"] if row.group == "working" else DIM


def short_age(ms: float) -> str:
    """One unit, for the list: now · 12m · 5h · 3d."""
    sec = max(0, int(ms // 1000))
    if sec < 60:
        return "now"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h"
    return f"{sec // 86400}d"


def state_look(r: Row) -> tuple[str, str]:
    """(word, colour) for a row's state; an asleep session that needs you is softer."""
    live = bool(r.pid)
    if r.group == "needs" and r.state == "failed":
        return "failed", RED if live else RED_SOFT
    if r.group == "needs":
        return "needs you", AMBER if live else AMBER_SOFT
    if r.group == "stuck":
        return "stuck", RED if live else RED_SOFT
    return {"working": ("working", TEAL), "idle": ("idle", SLATE), "done": ("done", BLUE),
            "parked": ("parked", DIM)}[r.group]


def short_folder(cwd: str) -> str:
    rel = "~" + cwd[len(str(HOME)):] if cwd.startswith(str(HOME)) else cwd
    parts = [p for p in rel.split("/") if p]
    return rel if len(parts) <= 2 else "/".join(parts[-2:])


def tilde(path: str) -> str:
    """`/Users/me/x` -> `~/x`, for showing and pre-filling a path."""
    home = str(HOME)
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def folder_path(text: str, base: str) -> Path:
    """What was typed in the folder box, as an absolute path: `~` expands, and a relative
    path counts from `base` (the folder the box opened at)."""
    p = Path(os.path.expanduser(text.strip()))
    return Path(os.path.normpath(p if p.is_absolute() else Path(base) / p))


class FolderSuggester(Suggester):
    """Completes the last part of a typed path to an existing folder (hidden ones only
    once a `.` is typed). Shown as grey text; tab or → takes it."""

    def __init__(self) -> None:
        super().__init__(use_cache=False, case_sensitive=True)

    async def get_suggestion(self, value: str) -> str | None:
        head, slash, part = value.rpartition("/")
        if not slash or not part:
            return None
        try:
            names = sorted(e.name for e in os.scandir(os.path.expanduser(head or "/"))
                           if e.name.startswith(part) and (part.startswith(".") or not e.name.startswith("."))
                           and e.is_dir())
        except OSError:
            return None
        return f"{head}/{names[0]}/" if names else None


class FolderInput(Input):
    """The folder box: tab takes the suggested completion instead of moving focus."""

    BINDINGS = [Binding("tab", "complete", show=False)]

    def action_complete(self) -> None:
        self.cursor_position = len(self.value)
        self.action_cursor_right()


def chip(label: str, color: str, *, solid: bool = True) -> Text:
    # Styled as a span, not the Text's base style, so text appended after it stays plain.
    t = Text()
    t.append(f" {label} ", style=f"bold {BG} on {color}" if solid else f"bold {color}")
    return t


PILL_WIDTH = 11


def status_pill(r: Row) -> Text:
    """The row's state in words, in a fixed-width column. What needs you is a solid
    block (needs you / failed / stuck); what doesn't is coloured text only."""
    if r.group == "needs" and r.state == "failed":
        label, color, solid = "FAILED", RED, True
    elif r.group == "needs":
        label, color, solid = "NEEDS YOU", AMBER, True
    elif r.group == "stuck":
        label, color, solid = "STUCK", RED, True
    elif r.group == "working":
        label, color, solid = "WORKING", TEAL, False
    elif r.group == "idle":
        label, color, solid = "IDLE", SLATE, False
    elif r.group == "done":
        label, color, solid = "DONE", DIM, False
    else:
        label, color, solid = "PARKED", FAINT, False
    t = Text()
    t.append(f" {label} ", style=f"bold {BG} on {color}" if solid else f"bold {color}")
    return t


# ── persisted per-viewer marks ─────────────────────────────────────────────
def _marks(name: str) -> dict[str, float]:
    return _read_json(STATE / f"{name}.json")


def _save_marks(name: str, marks: dict[str, float]) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / f"{name}.json").write_text(json.dumps(marks))


FOLDER_PINS = "folder-pins"   # sessions pinned to the top of their own folder (F)
PIN_KINDS = ("pins", FOLDER_PINS)


def _drop_pins(sid: str) -> list[str]:
    """Unpin a session everywhere (it was archived); say which pins it had, so undo can put them back."""
    had = []
    for kind in PIN_KINDS:
        marks = _marks(kind)
        if marks.pop(sid, None) is not None:
            _save_marks(kind, marks)
            had.append(kind)
    return had


def _restore_pins(sid: str, kinds: list[str]) -> None:
    for kind in kinds:
        marks = _marks(kind)
        marks[sid] = time.time()
        _save_marks(kind, marks)


def _adopt_shared_focus() -> None:
    """Focus used to be one set for every board: the first board to start with a Focus of
    its own takes that set over (a rename, so only one board gets it)."""
    if FOCUS == "focus" or DEMO or (STATE / f"{FOCUS}.json").exists():
        return
    try:
        os.rename(STATE / "focus.json", STATE / f"{FOCUS}.json")
    except OSError:
        pass


# ── cmux jump ──────────────────────────────────────────────────────────────
def _cmux(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([CMUX, *args], capture_output=True, text=True, timeout=10, env={**os.environ, "CMUX_QUIET": "1"})


def jump(row: Row) -> str:
    if DEMO:
        return f"demo mode · this would jump to {row.name}"
    if row.kind in TAB_CLIS:
        return cli_jump(row)
    attach = f"claude attach {row.id}" if row.id else ""
    if not Path(CMUX).exists():
        return f"cmux not found · run: {attach}" if attach else f"pid {row.pid} in {row.cwd}"
    sessions = _read_json(HOME / ".cmuxterm" / "claude-hook-sessions.json").get("sessions") or {}
    own = sessions.get(row.session_id) or {}
    if own.get("surfaceId") and own.get("workspaceId") and row.pid and own.get("pid") == row.pid:
        a = _cmux("select-workspace", "--workspace", own["workspaceId"])
        b = _cmux("focus-panel", "--panel", own["surfaceId"], "--workspace", own["workspaceId"])
        return f"Jumped to {row.name}" if a.returncode == b.returncode == 0 else f"cmux: {(a.stderr or b.stderr).strip()[:120]}"
    if not row.id:
        return f"{row.name} is not in a cmux tab (pid {row.pid})"
    title = f"attach · {row.name[:32]}"
    ls = _cmux("--json", "workspace", "list")
    if ls.returncode == 0:
        try:
            spaces = json.loads(ls.stdout).get("workspaces") or []
            hit = next((w for w in spaces if w.get("custom_title") == title), None) or next(
                (w for w in spaces if w.get("title") == row.name), None
            )
            if hit and _cmux("select-workspace", "--workspace", hit["id"]).returncode == 0:
                return f"Switched to {row.name}"
        except Exception:
            pass
    made = _cmux("new-workspace", "--name", title, "--cwd", row.cwd or str(HOME), "--command", attach, "--focus", "true")
    return f"Opened {row.name} in a new tab" if made.returncode == 0 else f"cmux: {made.stderr.strip()[:120]} · run: {attach}"


def cli_jump(row: Row) -> str:
    """A live agy chat or pi session: switch to its own tab. An exited one: resume it in a tab
    of its own."""
    command = cli_resume_command(row)
    if not Path(CMUX).exists():
        return f"{row.name} runs as pid {row.pid}" if row.pid else f"run: {command}"
    if row.pid:
        tab, home = cli_tab(row)
        if not tab:
            return f"{row.name} runs outside cmux (pid {row.pid}): switch to its terminal"
        a = _cmux("select-workspace", "--workspace", home)
        b = _cmux("focus-panel", "--panel", tab, "--workspace", home)
        return f"Jumped to {row.name}" if a.returncode == b.returncode == 0 else f"cmux: {(a.stderr or b.stderr).strip()[:120]}"
    made = _cmux("new-workspace", "--name", f"{row.kind} · {row.name[:32]}", "--cwd", row.cwd or str(HOME),
                 "--command", cli_resume_args(row), "--focus", "true")
    return f"Resumed {row.name} in a new tab" if made.returncode == 0 else f"cmux: {made.stderr.strip()[:120]} · run: {command}"


def cmux_notify(title: str, body: str) -> None:
    if Path(CMUX).exists():
        try:
            _cmux("notify", "--title", title, "--body", body)
        except Exception:
            pass


def start_background(cwd: str, task: str) -> tuple[str, str]:
    """`claude --bg ["<task>"]` in `cwd`; with no task the session starts idle, waiting
    for its first prompt. Answers (job id, message); the id is empty on failure.

    Always a background session, never a plain interactive one: it shows on the board
    with its status, and closing the side pane only detaches it.
    """
    try:
        out = subprocess.run(["claude", "--bg", *([task] if task else [])], cwd=cwd, capture_output=True,
                             text=True, timeout=60, stdin=subprocess.DEVNULL)
    except Exception as err:
        return "", f"could not start claude: {err}"
    m = re.search(r"claude attach ([0-9a-f]{6,})", out.stdout)
    if out.returncode != 0 or not m:
        why = (out.stderr or out.stdout).strip().splitlines()
        return "", why[-1][:160] if why else f"claude exited {out.returncode}"
    return m.group(1), f"Started a session in {short_folder(cwd)}"


ARCHIVE = CLAUDE / "session-archive"
ARCHIVABLE = {"done", "failed", "stopped", "blocked"}


def archive_session(row: Row) -> tuple[bool, str]:
    """Archive the way the session-archive mod does, so `/unarchive` and its pane see it:
    copy the transcript (and its folder) to ~/.claude/session-archive/<sessionId>/, `claude rm`
    the session, then write meta.json. Nothing is marked archived unless `claude rm` worked.
    """
    if row.kind != "bg" or not row.id:
        return False, f"{row.name} is an interactive tab: close its tab to end it"
    if row.state not in ARCHIVABLE:
        return False, f"{row.name} is still {row.state or 'running'}: let it finish or stop it first"
    if row.pid:
        # Make the transcript final before copying it.
        subprocess.run(["claude", "stop", row.id], capture_output=True, text=True, timeout=60)
    dest = ARCHIVE / row.session_id
    dest.mkdir(parents=True, exist_ok=True)
    src = CLAUDE / "projects" / project_dir(row.cwd) / f"{row.session_id}.jsonl"
    if not src.exists():
        src = next(iter((CLAUDE / "projects").glob(f"*/{row.session_id}.jsonl")), src)
    has_transcript = src.exists()
    if has_transcript:
        try:
            shutil.copy2(src, dest / "transcript.jsonl")
            if (dest / "transcript.jsonl").stat().st_size != src.stat().st_size:
                return False, f"{row.name}: copy size mismatch, not archived"
            sibling = src.with_suffix("")
            if sibling.is_dir():
                shutil.copytree(sibling, dest / "transcript-files", dirs_exist_ok=True)
        except OSError as err:
            return False, f"{row.name}: copy failed ({err}), not archived"
    rm = subprocess.run(["claude", "rm", row.id], capture_output=True, text=True, timeout=60)
    if rm.returncode != 0:
        return False, f"{row.name}: claude rm refused: {(rm.stderr or rm.stdout).strip()[:160]}"
    job = _read_json(CLAUDE / "jobs" / row.id / "state.json")
    meta = {
        "id": row.id,
        "sessionId": row.session_id,
        "name": row.name,
        "cwd": row.cwd,
        "state": row.state,
        "detail": row.latest,
        "intent": _s(job.get("displayIntent")) or _s(job.get("intent")) or row.intent,
        "archivedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "hasTranscript": has_transcript,
        "transcriptPath": str(src) if has_transcript else "",
    }
    (dest / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    return True, f"Archived {row.name}  ·  /unarchive {row.id} brings it back"


def keep_session(row: Row) -> tuple[bool, str, str]:
    """Turn an interactive session into a background one, so closing its tab can't end it:
    stop the interactive process, `claude --bg --resume` the same conversation (same session
    id, name, pins and focus), and have its own tab attach to it. Refused mid-task.
    Answers (ok, message, new job id)."""
    if row.kind != "tab":
        return False, f"{row.name} is already a background session on the board", ""
    if row.status in ("busy", "shell"):
        return False, f"{row.name} is in the middle of something: k again once it's waiting for you", ""
    sessions = _read_json(HOME / ".cmuxterm" / "claude-hook-sessions.json").get("sessions") or {}
    own = sessions.get(row.session_id) or {}
    surface = _s(own.get("surfaceId")) if own.get("pid") == row.pid else ""
    workspace = _s(own.get("workspaceId")) if surface else ""

    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    if row.pid and alive(row.pid):
        try:
            os.kill(row.pid, signal.SIGTERM)   # Claude Code saves and exits on TERM
        except OSError:
            pass
        for _ in range(50):
            if not alive(row.pid):
                break
            time.sleep(0.2)
        if alive(row.pid):
            return False, f"{row.name} didn't stop, so it was left as it is", ""
    named = ["--name", row.name] if row.name else []
    out = subprocess.run(["claude", "--bg", "--resume", row.session_id, *named], cwd=row.cwd or str(HOME),
                         capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    m = re.search(r"claude attach ([0-9a-f]{6,})", out.stdout)
    if out.returncode != 0 or not m:
        why = (out.stderr or out.stdout).strip().splitlines()
        return False, f"{row.name} stopped but didn't resume: {(why[-1] if why else '?')[:100]} · run claude --resume {row.session_id}", ""
    job = m.group(1)
    if surface and Path(CMUX).exists():
        # The same tab carries on, now as a view of the background session.
        time.sleep(0.5)
        _cmux("send", "--surface", surface, "--workspace", workspace, f"claude attach {job}")
        _cmux("send-key", "--surface", surface, "--workspace", workspace, "enter")
    return True, f"Kept {row.name}: it's a background session now, so closing its tab won't end it", job


def restore_session(session_id: str) -> tuple[bool, str]:
    """Undo an archive the way the session-archive mod's /unarchive does: put the transcript
    back if it is gone, `claude --bg --resume` it (idle, same id and name), mark meta.json."""
    dest = ARCHIVE / session_id
    meta = _read_json(dest / "meta.json")
    if not meta:
        return False, "nothing archived to restore"
    name, cwd = _s(meta.get("name")), _s(meta.get("cwd"))
    tp = Path(_s(meta.get("transcriptPath")))
    if meta.get("hasTranscript") and _s(meta.get("transcriptPath")) and not tp.exists():
        try:
            tp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest / "transcript.jsonl", tp)
            if (dest / "transcript-files").is_dir():
                shutil.copytree(dest / "transcript-files", tp.with_suffix(""), dirs_exist_ok=True)
        except OSError as err:
            return False, f"{name}: could not put its transcript back ({err})"
    if not cwd or not Path(cwd).is_dir():
        return False, f"{name}: its folder {cwd} is gone"
    named = ["--name", name] if name and name != _s(meta.get("id")) else []
    out = subprocess.run(["claude", "--bg", "--resume", session_id, *named], cwd=cwd, capture_output=True,
                         text=True, timeout=60, stdin=subprocess.DEVNULL)
    if out.returncode != 0:
        return False, f"{name}: resume failed: {(out.stderr or out.stdout).strip()[:120]}"
    meta["restoredAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    (dest / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    return True, f"Restored {name} (idle, waiting for your next message)"


UNDO_SECONDS = 8
FOCUS_MAX = 4          # Focus sessions all fit on screen at once: the 2x2 grid


def _prefs() -> dict[str, Any]:
    return _read_json(STATE / "prefs.json")


def _save_prefs(prefs: dict[str, Any]) -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / "prefs.json").write_text(json.dumps(prefs))
    except OSError:
        pass


SLOTS = 2              # session panes beside the board by default; 4 makes a 2x2 grid
BOARD_SHARE = 0.32     # of the workspace width, once the slots are open


def _locked(fn):
    """One pane change at a time. Two quick Enters start two worker threads, and Textual's
    `exclusive` can't stop a thread that's already running: without this both read the
    same slots, one forgets the pane the other just filled, and a fifth pane gets split off."""
    def run(self, *a, **kw):
        with self.lock:
            return fn(self, *a, **kw)
    run.__name__, run.__doc__ = fn.__name__, fn.__doc__
    return run


class SideViewer:
    """Up to two session columns to the right of the board: board | slot | slot.

    Opening a session attaches it (`claude attach <id>`) in a slot. While there is
    room a new column is split off; after that the least recently used slot gets
    the session (a new tab in that pane, the old one closed), so the two sessions
    you are working with stay up. A session already showing is just focused.
    Closing an attached tab only detaches: the session keeps running. Only works
    when the board itself runs inside cmux (it splits its own tab).
    """

    def __init__(self) -> None:
        self.workspace = os.environ.get("CMUX_WORKSPACE_ID", "")
        self.board_surface = os.environ.get("CMUX_SURFACE_ID", "")
        # Each slot: {"pane", "surface", "key", "used"}; left to right.
        self.slots: list[dict[str, Any]] = []
        self.max_slots = 4 if _prefs().get("grid") else SLOTS
        self.protected: set[str] = set()   # Focus sessions: other sessions never take their pane
        self.others = 0                      # panes beside the board on screen, tracked or not
        self.lock = threading.RLock()
        self._restore()

    # The board restarts itself on update: keep the slots it opened.
    def _file(self) -> Path:
        return STATE / f"side-{self.workspace or 'none'}.json"

    def _restore(self) -> None:
        saved = _read_json(self._file())
        slots = saved.get("slots")
        if isinstance(slots, list):
            self.slots = [x for x in slots if isinstance(x, dict)]
        elif saved.get("pane") or saved.get("surface"):  # one-slot layout of earlier versions
            self.slots = [{"pane": _s(saved.get("pane")), "surface": _s(saved.get("surface")),
                           "key": _s(saved.get("key")), "used": 0}]

    def _save(self) -> None:
        # Keep each column's surface id as well as its ref: a cmux restart renumbers the refs,
        # and without the id the board would no longer know which panes are its own.
        if any(sl.get("surface") and not sl.get("surface_id") for sl in self.slots):
            ids = {}
            for p in self._panes():
                ids.update(zip(p.get("surface_refs") or [], p.get("surface_ids") or []))
            for sl in self.slots:
                if not sl.get("surface_id") and sl.get("surface") in ids:
                    sl["surface_id"] = _s(ids[sl["surface"]])
        try:
            STATE.mkdir(parents=True, exist_ok=True)
            self._file().write_text(json.dumps({"slots": self.slots}))
        except OSError:
            pass

    @property
    def available(self) -> bool:
        return bool(self.workspace and self.board_surface and Path(CMUX).exists()) and not DEMO

    @property
    def key(self) -> str:
        """The most recently used slot's session (kept for callers of the one-slot API)."""
        return max(self.slots, key=lambda x: x.get("used", 0)).get("key", "") if self.slots else ""

    def _panes(self) -> list[dict[str, Any]]:
        out = _cmux("--json", "list-panes", "--workspace", self.workspace)
        if out.returncode != 0:
            return []
        try:
            return list(json.loads(out.stdout).get("panes") or [])
        except Exception:
            return []

    def _pane_tabs(self, pane: str) -> list[dict[str, Any]]:
        """The tabs of one pane: {id, ref, title, selected}."""
        out = _cmux("--json", "list-pane-surfaces", "--workspace", self.workspace, "--pane", pane)
        if out.returncode != 0:
            return []
        try:
            return list(json.loads(out.stdout).get("surfaces") or [])
        except Exception:
            return []

    def _clear_pane(self, pane: str, keep: set[str]) -> None:
        """A column shows one session: send every other tab in its pane away. A `claude attach`
        view is closed (that only detaches); anything else goes to a workspace of its own."""
        try:
            views = attach_views()
        except Exception:
            views = {}
        for t in self._pane_tabs(pane):
            ref, sid = _s(t.get("ref")), _s(t.get("id"))
            if not ref or ref in keep or sid in keep or ref == self.board_surface or sid == self.board_surface:
                continue
            if sid.upper() in views:
                _cmux("close-surface", "--surface", ref, "--workspace", self.workspace, "--force")
            else:
                _cmux("move-tab-to-new-workspace", "--surface", ref, "--workspace", self.workspace,
                      "--title", _s(t.get("title")) or "tab", "--focus", "false")

    def _pane_of(self, surface: str, tries: int = 1) -> str:
        """The pane holding `surface`. Right after a split cmux may not list it yet: retry."""
        for attempt in range(tries):
            for p in self._panes():
                if surface in (p.get("surface_refs") or []) or surface in (p.get("surface_ids") or []):
                    return _s(p.get("ref"))
            if attempt + 1 < tries:
                time.sleep(0.25)
        return ""

    def _prune(self) -> None:
        """Keep only columns whose session tab is still on screen, each in its own pane.

        A column follows its tab if it was dragged to another pane; a column whose tab is
        gone (closed, or moved out of this workspace) is forgotten rather than pointed at
        whatever else is in that pane, and two columns never share one pane.
        """
        panes = self._panes()
        board_pane = next((_s(p.get("ref")) for p in panes
                           if self.board_surface in (p.get("surface_refs") or []) + (p.get("surface_ids") or [])), "")
        self.others = sum(1 for p in panes if _s(p.get("ref")) != board_pane)
        where: dict[str, str] = {}                 # surface ref or id -> pane ref
        ref_of: dict[str, str] = {}                # surface id -> its current ref
        id_of: dict[str, str] = {}                 # surface ref -> its id
        for p in panes:
            for ref in (p.get("surface_refs") or []) + (p.get("surface_ids") or []):
                where[ref] = _s(p.get("ref"))
            for ref, sid in zip(p.get("surface_refs") or [], p.get("surface_ids") or []):
                ref_of[_s(sid)], id_of[_s(ref)] = _s(ref), _s(sid)
        kept: list[dict[str, Any]] = []
        taken: set[str] = set()
        for slot in sorted(self.slots, key=lambda sl: -sl.get("used", 0)):   # newest wins a pane
            # A restart of cmux renumbers every ref but keeps the ids: follow the id first.
            sid = slot.get("surface_id", "")
            if sid and sid in ref_of:
                slot["surface"] = ref_of[sid]
            pane = where.get(slot.get("surface", ""))
            if not pane or pane in taken or pane == where.get(self.board_surface):
                continue
            slot["surface_id"] = id_of.get(slot["surface"], sid)
            slot["pane"] = pane
            taken.add(pane)
            kept.append(slot)
        # A pane showing a `claude attach` view is safe to reuse (replacing it only detaches),
        # so adopt it even if this board lost track of it (a cmux restart, an older state file
        # or an attach typed by hand). Least recently used, so it is replaced first.
        others = [p for p in panes if _s(p.get("ref")) not in taken and _s(p.get("ref")) != board_pane]
        if others and len(kept) < self.max_slots:
            try:
                views = attach_views()
            except Exception:
                views = {}
            for p in others:
                for ref, sid in zip(p.get("surface_refs") or [], p.get("surface_ids") or []):
                    session = views.get(_s(sid).upper())
                    if session and len(kept) < self.max_slots:
                        kept.append({"pane": _s(p.get("ref")), "surface": _s(ref), "surface_id": _s(sid),
                                     "key": session, "used": 0})
                        taken.add(_s(p.get("ref")))
                        break
        # Any other pane beside the board is a column too: an interactive chat, an agy chat or
        # a shell opened there by hand. Replacing it moves its tab to a workspace of its own,
        # never closes it (that would end what runs in it). Attach views go first (used 0),
        # these next (used 1), and anything the board opened itself after that.
        for p in others:
            pref = _s(p.get("ref"))
            if pref in taken or len(kept) >= self.max_slots:
                continue
            tabs = self._pane_tabs(pref)
            tab = next((t for t in tabs if t.get("selected")), tabs[0] if tabs else None)
            if not tab:
                continue
            kept.append({"pane": pref, "surface": _s(tab.get("ref")), "surface_id": _s(tab.get("id")),
                         "key": f"tab:{_s(tab.get('id'))}", "used": 1, "kind": "moved", "home": "",
                         "label": _s(tab.get("title")) or "tab", "adopted": True})
            taken.add(pref)
        xy ={_s(p.get("ref")): ((p.get("pixel_frame") or {}).get("x", 0), (p.get("pixel_frame") or {}).get("y", 0))
              for p in panes}
        self.slots = sorted(kept, key=lambda sl: xy.get(sl["pane"], (0, 0)))   # by column, then top to bottom

    def _columns(self) -> list[list[dict[str, Any]]]:
        """The workspace's panes grouped into columns (left to right), each top to bottom."""
        cols: dict[int, list[dict[str, Any]]] = {}
        for p in self._panes():
            f = p.get("pixel_frame") or {}
            cols.setdefault(round(f.get("x", 0) / 8), []).append(p)
        return [sorted(cols[k], key=lambda p: (p.get("pixel_frame") or {}).get("y", 0)) for k in sorted(cols)]

    def _layout(self) -> None:
        """Board about a third, the session columns sharing the rest evenly (cmux halves on
        each split). Stacked panes in a column share its width, so only columns are sized."""
        cols = self._columns()
        if len(cols) < 2:
            return
        total = sum((c[0].get("pixel_frame") or {}).get("width", 0) for c in cols)
        board_w = round(total * BOARD_SHARE) if len(cols) > 2 else round(total * 0.42)
        slot_w = (total - board_w) // (len(cols) - 1)
        # Move each column's left border so the column before it has its target width.
        for i in range(1, len(cols)):
            cols = self._columns()
            if i >= len(cols):
                return
            want = board_w if i == 1 else slot_w
            have = (cols[i - 1][0].get("pixel_frame") or {}).get("width", 0)
            delta = have - want
            if abs(delta) > 8:
                _cmux("resize-pane", "--workspace", self.workspace, "--pane", _s(cols[i][0].get("ref")),
                      "-L" if delta > 0 else "-R", "--amount", str(abs(delta)))

    def _next_split(self) -> tuple[str, str]:
        """Where a new session pane goes: the first two split off to the right; in the 2x2
        grid the third and fourth stack under whichever column has fewer."""
        frames = {_s(p.get("ref")): p.get("pixel_frame") or {} for p in self._panes()}
        by_col: dict[int, list[dict[str, Any]]] = {}
        for sl in self.slots:
            f = frames.get(sl.get("pane", ""), {})
            by_col.setdefault(round(f.get("x", 0) / 8), []).append(sl)
        if len(by_col) < 2:
            right = max(self.slots, key=lambda sl: frames.get(sl.get("pane", ""), {}).get("x", 0)) if self.slots else None
            return "right", right["surface"] if right else self.board_surface
        col = min(by_col, key=lambda k: (len(by_col[k]), k))
        top = min(by_col[col], key=lambda sl: frames.get(sl.get("pane", ""), {}).get("y", 0))
        return "down", top["surface"]

    def show(self, row: Row, focus: bool) -> str:
        return self.show_command(f"claude attach {row.id}", row.key, row.name, focus)

    @_locked
    def show_command(self, command: str, key: str, label: str, focus: bool, keep: bool = False) -> str:
        """Run `command` in a column. keep: the command is the session itself (a resumed agy chat),
        so a column replaced or closed later sends its tab to a workspace of its own instead of
        closing it, which would end the process."""
        extra = {"kind": "moved", "home": "", "label": label} if keep else {}
        self._prune()
        now = time.time()
        hit = next((sl for sl in self.slots if sl.get("key") == key and sl.get("surface")), None)
        if hit is not None:
            hit["used"] = now
            if focus:
                _cmux("focus-panel", "--panel", hit["surface"], "--workspace", self.workspace)
            self._save()
            return f"{label} is already open"
        flag = "true" if focus else "false"
        if self._room():
            # Room for another pane: split it off (right, or down in the grid).
            direction, parent = self._next_split()
            made = _cmux("new-split", direction, "--workspace", self.workspace, "--surface", parent,
                         "--command", command, "--focus", flag)
            if made.returncode != 0:
                return f"cmux: {made.stderr.strip()[:120]}"
            surface = made.stdout.split()[1] if len(made.stdout.split()) > 1 else ""
            slot = {"pane": self._pane_of(surface, tries=8), "surface": surface, "key": key, "used": now, **extra}
            self.slots.append(slot)
            self._layout()
        else:
            # Both columns busy: the least recently used one that isn't held gets this session.
            slot = self._victim()
            if slot is None and not self.slots:
                # Every pane beside the board holds tabs it didn't open (or it lost track of its
                # own, e.g. after cmux restarted): add a tab to the rightmost one, closing nothing.
                pane = self._rightmost_other()
                if not pane:
                    return self._no_victim()
                made = _cmux("new-surface", "--pane", pane, "--workspace", self.workspace,
                             "--command", command, "--focus", flag)
                if made.returncode != 0:
                    return f"cmux: {made.stderr.strip()[:120]}"
                surface = made.stdout.split()[1] if len(made.stdout.split()) > 1 else ""
                slot = {"pane": pane, "surface": surface, "key": key, "used": now, **extra}
                self.slots.append(slot)
                if focus and surface:
                    _cmux("focus-panel", "--panel", surface, "--workspace", self.workspace)
                self._save()
                return f"{label} opened as a tab in the rightmost pane"
            if slot is None:
                return self._no_victim()
            made = _cmux("new-surface", "--pane", slot["pane"], "--workspace", self.workspace,
                         "--command", command, "--focus", flag)
            if made.returncode != 0:
                return f"cmux: {made.stderr.strip()[:120]}"
            old = dict(slot)
            slot.clear()
            slot.update(pane=old["pane"], surface=made.stdout.split()[1] if len(made.stdout.split()) > 1 else "",
                        key=key, used=now, **extra)
            self._evict(old)
            self._clear_pane(old["pane"], {slot["surface"], old.get("surface", ""), old.get("surface_id", "")})
        if focus and slot.get("surface"):
            _cmux("focus-panel", "--panel", slot["surface"], "--workspace", self.workspace)
        self._save()
        return f"{label} opened in column {self.slots.index(slot) + 1} of {len(self.slots)}"

    def _evict(self, slot: dict[str, Any]) -> None:
        """Take a session out of its column without ending it: an attached view is closed (the
        session keeps running); an interactive tab moved here goes back to its own workspace."""
        surface = slot.get("surface", "")
        if not surface:
            return
        if slot.get("kind") == "moved":
            # Home is its own workspace; a tab born beside the board (home "") gets a new one.
            home = slot.get("home", "")
            back = _cmux("move-surface", "--surface", surface, "--workspace", home, "--focus", "false") if home else None
            if back is None or back.returncode != 0:
                _cmux("move-tab-to-new-workspace", "--surface", surface, "--workspace", self.workspace,
                      "--title", slot.get("label", "claude"), "--focus", "false")
        else:
            _cmux("close-surface", "--surface", surface, "--workspace", self.workspace, "--force")

    @_locked
    def show_tab(self, row: Row, focus: bool) -> str | None:
        """Bring an interactive session's own cmux tab into a column (moved, not copied: the
        session can't run twice). None when cmux doesn't know where that tab is."""
        if row.kind in TAB_CLIS:
            tab, home = cli_tab(row)
        else:
            sessions = _read_json(HOME / ".cmuxterm" / "claude-hook-sessions.json").get("sessions") or {}
            own = sessions.get(row.session_id) or {}
            tab, home = _s(own.get("surfaceId")), _s(own.get("workspaceId"))
            if own.get("pid") != row.pid:
                tab = ""
        if not tab or not row.pid:
            return None
        self._prune()
        now = time.time()
        hit = self.slot_of(row.key)
        if hit is not None and hit.get("surface"):
            hit["used"] = now
            if focus:
                _cmux("focus-panel", "--panel", hit["surface"], "--workspace", self.workspace)
            self._save()
            return f"{row.name} is already open"
        if home == self.workspace:
            home = ""  # it already lives in the board's workspace: send it to a tab of its own later
        # Already in a column's pane (an adopted tab, or one opened beside a column): that column
        # now shows it. Moving it into a column would move it onto itself and then send it away.
        where = self._pane_of(tab)
        mine = next((sl for sl in self.slots if where and sl.get("pane") == where), None)
        if mine is not None:
            if tab.upper() not in (_s(mine.get("surface")).upper(), _s(mine.get("surface_id")).upper()):
                mine.pop("surface_id", None)
                mine.update(surface=tab, kind="moved", home=home)
            mine.update(key=row.key, used=now, label=row.name)
            mine.pop("adopted", None)
            if focus:
                _cmux("focus-panel", "--panel", tab, "--workspace", self.workspace)
            self._save()
            return f"{row.name} is already open"
        flag = "true" if focus else "false"
        if self._room():
            direction, parent = self._next_split()
            made = _cmux("new-split", direction, "--workspace", self.workspace, "--surface", parent, "--focus", "false")
            if made.returncode != 0:
                return f"cmux: {made.stderr.strip()[:120]}"
            placeholder = made.stdout.split()[1] if len(made.stdout.split()) > 1 else ""
            pane = self._pane_of(placeholder, tries=8)
            moved = _cmux("move-surface", "--surface", tab, "--pane", pane, "--workspace", self.workspace, "--focus", flag)
            _cmux("close-surface", "--surface", placeholder, "--workspace", self.workspace, "--force")
            if moved.returncode != 0:
                return f"cmux could not move {row.name}: {moved.stderr.strip()[:100]}"
            slot: dict[str, Any] = {"pane": pane, "surface": tab, "key": row.key, "used": now,
                                    "kind": "moved", "home": home, "label": row.name}
            self.slots.append(slot)
            self._layout()
        else:
            slot = self._victim()
            if slot is None:
                return self._no_victim()
            moved = _cmux("move-surface", "--surface", tab, "--pane", slot["pane"], "--workspace", self.workspace, "--focus", flag)
            if moved.returncode != 0:
                return f"cmux could not move {row.name}: {moved.stderr.strip()[:100]}"
            old = dict(slot)
            slot.clear()
            slot.update(pane=old["pane"], surface=tab, key=row.key, used=now, kind="moved", home=home, label=row.name)
            self._evict(old)
            self._clear_pane(old["pane"], {tab, old.get("surface", ""), old.get("surface_id", "")})
        if focus:
            _cmux("focus-panel", "--panel", tab, "--workspace", self.workspace)
        self._save()
        return f"{row.name} moved into column {self.slots.index(slot) + 1} (it goes back to its tab when replaced)"

    def open_row(self, row: Row, focus: bool) -> str | None:
        """Open any session in a column: attach a background one, move an interactive tab,
        resume a finished terminal Codex session. None for one that can't go in a column."""
        if row.kind == "codex":
            return self.show_command(codex_resume_command(row), row.key, row.name, focus) if codex_resumable(row) else None
        if row.kind in TAB_CLIS and not row.pid:
            # Exited: agy / pi resumes it from its own store. Never while it runs: two writers on one chat.
            return self.show_command(cli_resume_command(row), row.key, row.name, focus, keep=True)
        return self.show(row, focus) if row.kind == "bg" and row.id else self.show_tab(row, focus)

    def _room(self) -> bool:
        """A new pane may be split off: the cap counts every pane beside the board, so tabs
        or splits the board didn't make still use up room (it never replaces those)."""
        return len(self.slots) < self.max_slots and self.others < self.max_slots

    def _rightmost_other(self) -> str:
        """The rightmost pane that isn't the board's (top one of its column)."""
        best, best_xy = "", (-1.0, 0.0)
        for p in self._panes():
            refs = (p.get("surface_refs") or []) + (p.get("surface_ids") or [])
            if self.board_surface in refs:
                continue
            f = p.get("pixel_frame") or {}
            xy = (f.get("x", 0), -f.get("y", 0))
            if xy > best_xy:
                best, best_xy = _s(p.get("ref")), xy
        return best

    def _no_victim(self) -> str:
        if self.slots:
            return "Every session pane is held: press l on one of them to release it"
        return f"All {self.others} panes beside the board hold tabs it didn't open: close one to make room"

    def _victim(self) -> dict[str, Any] | None:
        """The pane a new session takes when all are in use: never a held one, and a Focus
        session's only when every free pane shows one; least recently used first."""
        free = [sl for sl in self.slots if not sl.get("held")]
        if not free:
            return None
        pool = [sl for sl in free if sl.get("key") not in self.protected] or free
        return min(pool, key=lambda sl: sl.get("used", 0))

    @_locked
    def set_grid(self, grid: bool) -> str:
        """2 session panes or a 2x2 grid of 4. Going back to 2 sends the extra ones away
        (least recently used first, held ones kept as long as possible)."""
        self.max_slots = 4 if grid else SLOTS
        self._prune()
        while len(self.slots) > self.max_slots:
            victim = min(self.slots, key=lambda sl: (bool(sl.get("held")), sl.get("used", 0)))
            self._evict(victim)
            self.slots.remove(victim)
        self._save()
        self._layout()
        return "Four session panes (2x2) beside the board" if grid else "Two session columns beside the board"

    def slot_of(self, key: str) -> dict[str, Any] | None:
        return next((sl for sl in self.slots if sl.get("key") == key), None)

    @_locked
    def hold(self, row: Row) -> str:
        """Toggle holding the column that shows `row`: a held column is never replaced by
        another session. A session not open yet is opened (without leaving the board) and held."""
        self._prune()
        slot = self.slot_of(row.key)
        if slot is not None:
            slot["held"] = not slot.get("held")
            self._save()
            n = self.slots.index(slot) + 1
            return (f"Holding {row.name} in column {n}: other sessions use the other column"
                    if slot["held"] else f"Released column {n}: it takes new sessions again")
        msg = self.open_row(row, focus=False)
        if msg is None and row.kind == "codex":
            return f"{row.name}: {codex_jump_hint(row)}, it can't be held in a column"
        if msg is None and row.kind in TAB_CLIS:
            return f"{row.name}: {cli_jump_hint(row)}, it can't be held in a column"
        if msg is None:
            return f"{row.name}: cmux doesn't know which tab it runs in, so it can't be moved into a column"
        slot = self.slot_of(row.key)
        if slot is None:
            return msg
        slot["held"] = True
        self._save()
        return f"Opened and holding {row.name} in column {self.slots.index(slot) + 1}"

    @_locked
    def drop(self, key: str) -> None:
        """Take `key` out of its column (its session was archived)."""
        self._prune()
        for slot in [sl for sl in self.slots if sl.get("key") == key]:
            self._evict(slot)
            self.slots.remove(slot)
        self._save()

    @_locked
    def close(self) -> str:
        self._prune()
        if not self.slots:
            return "No session columns open"
        for slot in self.slots:
            self._evict(slot)
        n = len(self.slots)
        self.slots = []
        self._save()
        return f"Closed {n} session column{'s' if n > 1 else ''} (the sessions keep running; moved tabs went home)"


# ── app ────────────────────────────────────────────────────────────────────
class BoardList(OptionList):
    """The session list. Each folder shows WINDOW sessions at a time: the cursor moving past the
    last one (or above the first) rolls the folder by one instead of leaving it."""

    def action_cursor_down(self) -> None:
        if not self.app.window_step(1):  # type: ignore[attr-defined]
            super().action_cursor_down()

    def action_cursor_up(self) -> None:
        if not self.app.window_step(-1):  # type: ignore[attr-defined]
            super().action_cursor_up()


class Board(App[None]):
    TITLE = "agents"
    CSS = f"""
    Screen {{ background: {BG}; }}
    #top {{ height: 3; padding: 1 2 0 2; background: {BG}; }}
    #filter {{ dock: top; display: none; margin: 0 2; border: tall {LINE}; background: {PANEL}; }}
    #filter.on {{ display: block; }}
    #folder {{ dock: top; display: none; margin: 0 2; border: tall {ACCENT}; background: {PANEL}; }}
    #folder.on {{ display: block; }}
    #body {{ height: 1fr; }}
    #list {{
        width: 3fr; background: {BG}; border: none; padding: 0 1 0 2;
        scrollbar-size-vertical: 1; scrollbar-color: {LINE}; scrollbar-background: {BG};
    }}
    #list:focus {{ border: none; }}
    #list > .option-list--option {{ padding: 0 1; }}
    #top {{ height: 3; padding: 1 3 0 3; }}
    #list > .option-list--option-highlighted {{ background: #1a2130; text-style: none; }}
    #list:focus > .option-list--option-highlighted {{ background: #1f2840; text-style: none; }}
    #list > .option-list--option-disabled {{ text-style: none; color: {TEXT}; }}
    #list > .option-list--option-hover {{ background: #161c28; }}
    #side {{ width: 2fr; min-width: 44; background: {PANEL}; border-left: vkey {LINE}; padding: 1 3; }}
    #side.hidden {{ display: none; }}
    Footer {{ background: {BG}; }}
    Footer > .footer--key {{ color: {ACCENT}; background: {BG}; }}
    Footer > .footer--description {{ color: {DIM}; }}
    """

    BINDINGS = [
        # The footer shows the everyday keys; ? lists the rest.
        Binding("enter", "jump", "open", priority=False),
        Binding("c", "new_session", "new"),
        Binding("C", "new_in_folder", "new in folder"),
        Binding("X", "new_codex", "new codex", show=False),
        Binding("A", "new_agy", "new agy", show=False),
        Binding("P", "new_pi", "new pi", show=False),
        Binding("a", "archive", "archive"),
        Binding("f", "pin", "pin/unpin"),
        Binding("F", "folder_pin", "pin in folder", show=False),
        Binding("z", "undo_archive", "undo archive", show=False),
        Binding("l", "hold", "hold column", show=False),
        Binding("k", "keep", "keep interactive", show=False),
        Binding("w", "focus_toggle", "focus"),
        Binding("o", "open_focus", "open focus"),
        Binding("4", "toggle_grid", "2x2 grid", show=False),
        Binding("right_square_bracket", "next_section", "next folder"),
        Binding("left_square_bracket", "prev_section", "prev folder", show=False),
        Binding("slash", "filter", "filter"),
        Binding("question_mark", "keys", "keys"),
        Binding("space", "peek", "peek", show=False),
        Binding("x", "close_side", "close sessions", show=False),
        Binding("g", "toggle_grouping", "by folder/status", show=False),
        Binding("i", "toggle_info", "info", show=False),
        Binding("h", "hide", "hide", show=False),
        Binding("u", "unhide", "unhide all", show=False),
        Binding("p", "toggle_parked", "parked", show=False),
        Binding("d", "toggle_done", "all done", show=False),
        Binding("n", "toggle_alerts", "alerts", show=False),
        Binding("r", "reload", "refresh", show=False),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
        Binding("escape", "cancel_input", show=False),
        Binding("q", "quit", "quit", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        _adopt_shared_focus()
        self.rows: list[Row] = []
        self.loaded_at = 0.0
        self.error = ""
        self.show_parked = bool(_prefs().get("show_parked"))
        self.show_done = bool(_prefs().get("show_done"))
        self.alerts = True
        self.primed = False
        self.query_text = ""
        self.shown: list[Row] = []
        self.side = SideViewer()
        self.restart = False
        # Archives wait UNDO_SECONDS before they happen, so z can take one back untouched.
        self.pending_archive: dict[str, tuple[Row, Any, list[str]]] = {}   # key -> (row, timer, pins it had)
        self.archived: list[tuple[str, list[str]]] = []                    # (session id, pins it had), newest last
        self.testing = False
        self.rejected_mtime = 0.0
        self.by_folder = bool(_prefs().get("by_folder"))
        self._pins: set[str] = set()
        self._folder_pins: set[str] = set()
        self._focus: set[str] = set()
        self.cursor_key = ""
        self.show_info = bool(_prefs().get("show_info"))
        self.folder_base = ""   # where the folder box opened: relative paths count from here
        # Rolling windows: each folder (or status group) lists WINDOW sessions at a time.
        prefs = _prefs()
        try:
            self.window = max(2, int(prefs.get("window", WINDOW)))
        except (TypeError, ValueError):
            self.window = WINDOW
        self.win_off: dict[str, int] = {}         # section -> first session shown
        self.win_keys: dict[str, list[str]] = {}  # section -> every session in it, in order
        self.win_of: dict[str, str] = {}          # session key -> its section
        self.win_target = ""                      # the row a roll moves the cursor to

    # layout
    def compose(self) -> ComposeResult:
        yield Static(id="top")
        yield Input(placeholder="filter by name, folder or question…  (esc clears)", id="filter")
        yield FolderInput(placeholder="folder for the new session: new ones are created  ·  tab completes  ·  ⏎ start  ·  esc cancel",
                          id="folder", suggester=FolderSuggester(), select_on_focus=False)
        with Horizontal(id="body"):
            yield BoardList(id="list")
            with VerticalScroll(id="side"):
                yield Static(id="detail")
        yield Footer()

    def on_mount(self) -> None:
        self.theme = "textual-dark"
        self.query_one("#list", OptionList).focus()
        self.load()
        self.set_interval(5, self.load)
        self.set_interval(1, self.tick)
        self.set_interval(3, self.check_update)
        self.check_update()
        if os.environ.pop("AGENTS_BOARD_UPDATED", None):
            self.notify("Board updated to the latest version", timeout=6)

    def check_update(self) -> None:
        """Heartbeat for /board, and a newer board.py on disk (an update): restart into it,
        but only once the new version has passed its self-test."""
        ws = os.environ.get("CMUX_WORKSPACE_ID", "")
        if ws and not DEMO:
            try:
                STATE.mkdir(parents=True, exist_ok=True)
                (STATE / f"running-{ws}.json").write_text(json.dumps(
                    {"pid": os.getpid(), "at": time.time() * 1000, "surface": os.environ.get("CMUX_SURFACE_ID", "")}))
            except OSError:
                pass
        try:
            mtime = SELF.stat().st_mtime
        except OSError:
            return
        if mtime != SELF_MTIME and mtime != self.rejected_mtime and not self.testing:
            self.testing = True
            self.try_update(mtime)

    @work(thread=True, exclusive=True, group="update")
    def try_update(self, mtime: float) -> None:
        # Draw the new version headlessly first: one that fails stays out of the way.
        try:
            out = subprocess.run([sys.executable, str(SELF), "--selftest"], capture_output=True,
                                 text=True, timeout=90)
            ok = out.returncode == 0
            why = (out.stderr or out.stdout).strip().splitlines()[-1:] if not ok else []
        except Exception as err:  # a hung or missing interpreter counts as a failure
            ok, why = False, [str(err)]
        self.testing = False
        if ok and SELF.stat().st_mtime == mtime:
            self.restart = True
            self.call_from_thread(self.exit)
        elif not ok:
            self.rejected_mtime = mtime
            self.call_from_thread(self.notify, f"Update skipped: the new version failed its self-test ({(why or ['?'])[0][:80]})",
                                  severity="warning", timeout=8)

    def on_resize(self) -> None:
        # The detail panel is off by default (the session columns sit beside the board);
        # `i` brings it back where there is room.
        self.query_one("#side").set_class(not self.show_info or self.size.width < 110, "hidden")
        self.render_list()

    def action_toggle_info(self) -> None:
        self.show_info = not self.show_info
        prefs = _prefs()
        prefs["show_info"] = self.show_info
        _save_prefs(prefs)
        if self.show_info and self.size.width < 110:
            self.notify("Not enough room for the info panel here: widen the board", timeout=3)
        self.on_resize()

    # data
    @work(thread=True, exclusive=True, group="load")
    def load(self) -> None:
        try:
            rows = load_rows()
            self.call_from_thread(self.apply, rows, "")
        except Exception as err:  # keep the last good rows on screen
            self.call_from_thread(self.apply, None, str(err))

    def apply(self, rows: list[Row] | None, error: str) -> None:
        self.error = error
        if rows is not None:
            self.rows = rows
            self.loaded_at = time.time() * 1000
            self.alert_new(rows)
        self.render_list()

    def alert_new(self, rows: list[Row]) -> None:
        if DEMO:
            return
        hot = [r for r in rows if r.group in ("needs", "stuck")]
        seen = _marks("notified")
        fresh = [r for r in hot if seen.get(r.key) != r.since]
        _save_marks("notified", {r.key: r.since for r in hot})
        if not self.primed:
            self.primed = True
            return
        if not self.alerts or not fresh:
            return
        for r in fresh[:3]:
            what = "is stuck" if r.group == "stuck" else "needs you"
            self.notify(f"{r.note[:120]}", title=f"{r.name} {what}", severity="warning", timeout=10)
        self.bell()
        cmux_notify(
            f"Claude: {len(fresh)} session{'s' if len(fresh) > 1 else ''} need{'s' if len(fresh) == 1 else ''} you",
            "\n".join(f"{r.name} — {r.note[:80]}" for r in fresh),
        )

    def visible(self) -> list[Row]:
        hidden = _marks("hidden")
        q = self.query_text.lower()
        out = []
        for r in self.rows:
            if hidden.get(r.key) == r.stamp or r.key in self.pending_archive:
                continue
            if q and q not in f"{r.name} {r.cwd} {r.note}".lower():
                continue
            out.append(r)
        return out

    # drawing
    def row_prompt(self, r: Row, now: float) -> Table:
        # Pinned rows sit outside their folder, so they name it.
        return self._row_prompt(r, now, show_folder=not self.by_folder or self.is_pinned(r) or self.is_focus(r))

    # pins: sessions kept in their own section at the top, by session id (stable across resumes)
    def pins(self) -> set[str]:
        return set(_marks("pins"))

    def is_pinned(self, r: Row) -> bool:
        return (r.session_id or r.key) in self._pins

    # folder pins: sessions kept at the top of their own folder (F), apart from the global Pinned
    def folder_pins(self) -> set[str]:
        return set(_marks(FOLDER_PINS))

    def is_folder_pinned(self, r: Row) -> bool:
        return (r.session_id or r.key) in self._folder_pins

    def pins_of(self, r: Row) -> list[str]:
        sid = r.session_id or r.key
        return [k for k, s in (("pins", self._pins), (FOLDER_PINS, self._folder_pins)) if sid in s]

    # focus: the few sessions being worked on right now, in a section above Pinned
    def is_focus(self, r: Row) -> bool:
        return (r.session_id or r.key) in self._focus

    def focus_header_prompt(self, count: int) -> RGroup:
        return self._band(Text("◉ Focus", style=f"bold {TEAL}"), Text(f"{count}", style=SOFT))

    def pinned_header_prompt(self, count: int) -> Table:
        label = Text("★ Pinned", style=f"bold {ACCENT}")
        return self._band(label, Text(f"{count}", style=SOFT))

    def _band(self, left: Text, right: Text) -> RGroup:
        """A section's header: a tinted full-width band with a rule under it, so it is
        plain where one folder ends and the next begins."""
        grid = Table.grid(expand=True, padding=(0, 1))
        grid.add_column(no_wrap=True)
        grid.add_column(ratio=1, justify="right", no_wrap=True)
        grid.add_row(left, right)
        return RGroup(Padding(grid, (0, 0), style=f"on {BAND}", expand=True), Rule(style=LINE, characters="─"))

    def _row_prompt(self, r: Row, now: float, show_folder: bool) -> Table:
        """name · state · age on one line, the same type for every state: only the state word
        carries colour. The row under the cursor also shows what it asks or is doing."""
        ms = now - r.since
        word, color = state_look(r)
        grid = Table.grid(expand=True, padding=(0, 1))
        grid.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        grid.add_column(width=9, justify="right", no_wrap=True)
        grid.add_column(width=4, justify="right", no_wrap=True)
        name = Text(r.name, style=TEXT)
        if self.is_folder_pinned(r) and not self.is_pinned(r):
            name = Text("★ ", style=ACCENT) + name
        if show_folder:
            name.append(f"   {short_folder(r.cwd)}", style=FAINT)
        if r.kind == "tab":
            name.append("   interactive", style=ACCENT)
        elif r.kind == "codex":
            name.append("   codex" + (" cli" if r.extra.get("via") == "cli" else ""), style=CODEX_TAG)
        elif r.kind == "agy":
            name.append("   agy", style=AGY_TAG)
        elif r.kind == "pi":
            name.append("   pi", style=PI_TAG)
        slot = self.side.slot_of(r.key) if self.side.available else None
        if slot is not None:
            name.append("   ◨ held" if slot.get("held") else "   ◨ open", style=f"bold {ACCENT}" if slot.get("held") else FAINT)
        grid.add_row(name, Text(word, style=color), Text(short_age(ms), style=DIM))
        if self.cursor_key == r.key and r.note:
            note = r.note
            if r.reply and r.group in ("needs", "stuck"):
                note = f"{note}  →  {r.reply}"
            grid.add_row(Text(f"  {note}", style=DIM, overflow="ellipsis", no_wrap=True), "", "")
        return grid

    def header_prompt(self, group: str, count: int) -> Table:
        g = GROUPS[group]
        return self._band(Text(g["title"].title(), style=f"bold {g['color']}"), Text(f"{count}", style=SOFT))

    def _gap(self, options: list[Option]) -> int:
        """Air above a section: two lines between sections, one at the very top."""
        return 2 if options else 1

    def folder_header_prompt(self, cwd: str, members: list[Row]) -> Table:
        where = short_folder(cwd) or "?"
        head, _, leaf = where.rpartition("/")
        left = Text(leaf, style=f"bold {TEXT}")
        if head:
            left.append(f"   {head}/", style=FAINT)
        words = {"needs": "need you", "stuck": "stuck", "working": "working", "idle": "idle", "done": "done", "parked": "parked"}
        right = Text()
        for g in ORDER:
            n = sum(1 for r in members if r.group == g)
            if n:
                if right.plain:
                    right.append("   ")
                word, color = {"needs": (words[g], AMBER), "stuck": (words[g], RED), "working": (words[g], TEAL),
                               "idle": (words[g], SLATE), "done": (words[g], BLUE), "parked": (words[g], DIM)}[g]
                right.append(f"{n} ", style=f"bold {color}")
                right.append(word, style=SOFT)
        return self._band(left, right)

    def windowed(self, sec: str, members: list[Row], now: float) -> list[Option]:
        """WINDOW of a section's sessions, starting where the section was rolled to, and always
        including the row the cursor is on; one quiet line says what is above and below."""
        keys = [r.key for r in members]
        self.win_keys[sec] = keys
        for k in keys:
            self.win_of[k] = sec
        n, w = len(members), self.window
        off = 0
        if n > w:
            off = min(max(self.win_off.get(sec, 0), 0), n - w)
            at = self.win_target or self.cursor_key
            if at in keys:
                i = keys.index(at)
                off = i if i < off else i - w + 1 if i >= off + w else off
        self.win_off[sec] = off
        options = []
        for r in members[off:off + w]:
            options.append(Option(self.row_prompt(r, now), id=f"row:{r.key}"))
            self.shown.append(r)
        if n > w:
            above, below = off, n - off - w
            line = Text("   ")
            line.append(f"{off + 1}–{off + w} of {n}", style=SOFT)
            if above:
                line.append(f"   ↑ {above} above", style=FAINT)
            if below:
                line.append(f"   ↓ {below} more", style=FAINT)
            options.append(Option(line, id=f"win:{sec}", disabled=True))
        return options

    def window_step(self, step: int) -> bool:
        """The cursor is about to leave its section's window at the edge: roll the window by one
        and move onto the session it brings in. False when the cursor should just move."""
        r = self.current()
        sec = self.win_of.get(r.key, "") if r else ""
        keys = self.win_keys.get(sec) or []
        if not r or r.key not in keys:
            return False
        j = keys.index(r.key) + step
        off = self.win_off.get(sec, 0)
        if j < 0 or j >= len(keys) or off <= j < off + self.window:
            return False
        self.win_off[sec] = off + step
        self.win_target = keys[j]
        try:
            self.render_list()
        finally:
            self.win_target = ""
        return True

    def folder_options(self, rows: list[Row], now: float, before: list[Option] | None = None) -> list[Option]:
        """Sessions grouped by folder: folders that need you first, then the most recently active."""
        # Parked sessions are hidden unless p, but never silently: a folder that is on the board
        # counts them in its header and says how to see them.
        parked: dict[str, list[Row]] = {}
        for r in rows:
            if r.group == "parked":
                parked.setdefault(r.cwd, []).append(r)
        # Pinned in their folder: always listed, parked or not, so their folder is on the board.
        rows = [r for r in rows if r.group != "parked" or self.show_parked or self.is_folder_pinned(r)]
        for cwd in parked:
            parked[cwd] = [r for r in parked[cwd] if not self.is_folder_pinned(r)]
        folders: dict[str, list[Row]] = {}
        for r in rows:
            folders.setdefault(r.cwd, []).append(r)

        def urgency_key(item: tuple[str, list[Row]]) -> tuple:
            members = item[1]
            live = [r.since for r in members if r.group in ("needs", "stuck", "working", "idle")]
            return (min(ORDER.index(r.group) for r in members), -(max(live) if live else max(r.since for r in members)))

        options: list[Option] = []
        for cwd, members in sorted(folders.items(), key=urgency_key):
            hidden_parked = [] if self.show_parked else parked.get(cwd, [])
            options.append(Option(Padding(self.folder_header_prompt(cwd, members + hidden_parked), (self._gap((before or []) + options), 0, 0, 0)), id=f"hdr:{cwd}", disabled=True))
            pinned = [r for r in members if self.is_folder_pinned(r)]
            if pinned:
                options.append(Option(Text(f"  ★ pinned here  {len(pinned)}", style=ACCENT), id=f"fpin:{cwd}", disabled=True))
                for r in pinned:
                    options.append(Option(self.row_prompt(r, now), id=f"row:{r.key}"))
                    self.shown.append(r)
                options.append(Option(Rule(style=LINE, characters="┄"), id=f"fpinrule:{cwd}", disabled=True))
            rest = [r for r in members if not self.is_folder_pinned(r)]
            done = [r for r in rest if r.group in ("done", "parked")]
            active = [r for r in rest if r.group not in ("done", "parked")]
            limit = len(done) if self.show_done else 3
            options += self.windowed(f"f:{cwd}", active + done[:limit], now)
            if len(done) > limit:
                options.append(Option(Text(f"   + {len(done) - limit} more done  ·  d shows all", style=FAINT), id=f"more:{cwd}", disabled=True))
            if hidden_parked:
                options.append(Option(Text(f"   + {len(hidden_parked)} parked (not running, over 2 days old)  ·  p shows them", style=FAINT),
                                      id=f"parked:{cwd}", disabled=True))
        quiet = sum(len(v) for k, v in parked.items() if k not in folders) if not self.show_parked else 0
        if quiet:
            n = len([k for k in parked if k not in folders])
            options.append(Option(Padding(Text(f"   + {quiet} parked in {n} other folder{'s' if n != 1 else ''}  ·  p shows them", style=FAINT),
                                          (1, 0, 0, 0)), id="parked:other", disabled=True))
        return options

    def render_list(self) -> None:
        ol = self.query_one("#list", OptionList)
        now = time.time() * 1000
        rows = self.visible()
        keep = ol.highlighted_option.id if ol.highlighted_option is not None else None
        if self.win_target:
            keep = f"row:{self.win_target}"
        options: list[Option] = []
        self.shown = []
        self.win_keys, self.win_of = {}, {}
        self._pins = self.pins()
        self._folder_pins = self.folder_pins()
        self._focus = set(_marks(FOCUS))
        focus = [r for r in rows if self.is_focus(r)]
        self.sync_side([r for r in self.rows if self.is_focus(r)])   # all of Focus, not just what a filter shows
        rows = [r for r in rows if not self.is_focus(r)]
        if focus:
            options.append(Option(Padding(self.focus_header_prompt(len(focus)), (1, 0, 0, 0)), id="hdr:focus", disabled=True))
            for r in focus:
                options.append(Option(self.row_prompt(r, now), id=f"row:{r.key}"))
                self.shown.append(r)
        pinned = [r for r in rows if self.is_pinned(r)]
        rows = [r for r in rows if not self.is_pinned(r)]
        if pinned:
            options.append(Option(Padding(self.pinned_header_prompt(len(pinned)), (self._gap(options), 0, 0, 0)), id="hdr:pinned", disabled=True))
            for r in pinned:
                options.append(Option(self.row_prompt(r, now), id=f"row:{r.key}"))
                self.shown.append(r)
        if self.by_folder:
            options += self.folder_options(rows, now, before=options)
        groups = [] if self.by_folder else [g for g in ORDER if g != "parked" or self.show_parked]
        for g in groups:
            members = [r for r in rows if r.group == g]
            if not members and g not in ("needs",):
                continue
            options.append(Option(Padding(self.header_prompt(g, len(members)), (self._gap(options), 0, 0, 0)), id=f"hdr:{g}", disabled=True))
            if not members:
                options.append(Option(Text("   nothing is waiting on you", style=f"italic {DIM}"), id="empty:needs", disabled=True))
            limit = len(members) if (g != "done" or self.show_done) else DONE_SHOWN
            options += self.windowed(f"g:{g}", members[:limit], now)
            if len(members) > limit:
                options.append(Option(Text(f"   + {len(members) - limit} more  ·  d shows all", style=FAINT), id=f"more:{g}", disabled=True))
        n_parked = 0 if (self.by_folder or self.show_parked) else sum(1 for r in rows if r.group == "parked")
        if n_parked:
            options.append(Option(Padding(Text(f"   + {n_parked} parked (not running, over 2 days old)  ·  p shows them", style=FAINT),
                                          (self._gap(options), 0, 0, 0)), id="parked:all", disabled=True))
        # set_options scrolls to the top and re-highlighting scrolls to the row, so a refresh
        # (every 5 s) would undo the user's scrolling: put the view back where it was.
        scroll = ol.scroll_y
        ol.set_options(options)
        ids = [o.id for o in options]
        if keep in ids:
            ol.highlighted = ids.index(keep)
            ol.scroll_to(y=scroll, animate=False, immediate=True, force=True)
        elif ol.highlighted is None or (ol.highlighted < len(options) and options[ol.highlighted].disabled):
            first = next((i for i, o in enumerate(options) if not o.disabled), None)
            ol.highlighted = first
        self.render_top()
        self.render_detail()

    def tick(self) -> None:
        ol = self.query_one("#list", OptionList)
        now = time.time() * 1000
        by_key = {r.key: r for r in self.shown}
        for i in range(ol.option_count):
            opt = ol.get_option_at_index(i)
            if opt.id and opt.id.startswith("row:") and (r := by_key.get(opt.id[4:])):
                ol.replace_option_prompt_at_index(i, self.row_prompt(r, now))
        self.render_top()
        self.render_detail()

    def render_top(self) -> None:
        """◆ agents, then only the counts worth a glance; problems on the right."""
        rows = self.visible()
        count = {g: sum(1 for r in rows if r.group == g) for g in ORDER}
        grid = Table.grid(expand=True)
        grid.add_column(no_wrap=True)
        grid.add_column(ratio=1, justify="right", no_wrap=True)
        left = Text("◆ ", style=f"bold {ACCENT}")
        left.append("agents", style=f"bold {TEXT}")
        if DEMO:
            left.append("  demo", style=f"italic {DIM}")
        left.append("     ")
        if count["needs"]:
            left.append_text(chip(str(count["needs"]), AMBER))
            left.append(" need you", style=SOFT)
        else:
            left.append("nothing needs you", style=f"italic {DIM}")
        if count["stuck"]:
            left.append("     ")
            left.append_text(chip(str(count["stuck"]), RED))
            left.append(" stuck", style=SOFT)
        if count["working"]:
            left.append(f"     {count['working']}", style=f"bold {TEAL}")
            left.append(" working", style=DIM)
        right = Text()
        if self.error:
            right.append(f"⚠ {self.error[:50]}", style=RED)
        elif self.loaded_at and time.time() * 1000 - self.loaded_at > 30_000:
            right.append(f"stale · synced {short_age(time.time() * 1000 - self.loaded_at)} ago", style=RED)
        elif not self.alerts:
            right.append("alerts off", style=FAINT)
        grid.add_row(left, right)
        self.query_one("#top", Static).update(grid)

    def current(self) -> Row | None:
        ol = self.query_one("#list", OptionList)
        opt = ol.highlighted_option
        if opt is None or not opt.id or not opt.id.startswith("row:"):
            return None
        return next((r for r in self.shown if r.key == opt.id[4:]), None)

    def render_detail(self) -> None:
        r = self.current()
        box = self.query_one("#detail", Static)
        if r is None:
            box.update(Text("No session selected.", style=DIM))
            return
        g = GROUPS[r.group]
        now = time.time() * 1000
        ms = now - r.since
        verb = {"needs": "waiting", "stuck": "quiet for", "working": "active", "idle": "idle for", "done": "finished", "parked": "parked"}[r.group]
        when = datetime.fromtimestamp(r.since / 1000).strftime("%a %d %b %H:%M") if r.since else "—"

        parts: list[Any] = []
        title = Text(r.name, style=f"bold {TEXT}")
        parts.append(title)
        status = chip(g["title"].split(" ·")[0], g["color"])
        status.append(f"  {verb} ", style=SOFT)
        status.append(age(ms) + (" ago" if r.group == "done" else ""), style=f"bold {urgency(r, ms)}")
        status.append(f"   since {when}", style=FAINT)
        parts += [Text(""), status, Text("")]

        facts = Table.grid(padding=(0, 2))
        facts.add_column(style=FAINT, no_wrap=True)
        facts.add_column(style=SOFT)
        facts.add_row("folder", r.cwd.replace(str(HOME), "~"))
        if r.kind == "codex":
            app = r.extra.get("via") == "app"
            facts.add_row("session", f"Codex {'app thread' if app else 'terminal session'} {r.id}")
            facts.add_row("process", "in the Codex app · Enter opens it there" if app else
                          "mid-turn in its own terminal" if r.state == "working" else "between turns · Enter resumes it")
        elif r.kind in TAB_CLIS:
            facts.add_row("session", f"{CLI_NAMES[r.kind]} {r.id}")
            facts.add_row("process", f"running · pid {r.pid}" + (" · Enter brings its tab here" if cli_tab(r)[0] else "")
                          if r.pid else "not running · Enter resumes it ("
                          + ("pi --session" if r.kind == "pi" else "agy --conversation") + ")")
        else:
            facts.add_row("session", f"background job {r.id}" if r.kind == "bg" else "interactive tab")
            facts.add_row("process", f"running · pid {r.pid}" if r.pid else "not running · Enter resumes it")
        if r.extra.get("tasks"):
            facts.add_row("in flight", r.extra["tasks"])
        parts.append(facts)

        def section(label: str, body: Any) -> None:
            parts.append(Text(""))
            parts.append(Text(label, style=f"bold {FAINT}"))
            parts.append(body)

        if r.asking:
            section("ASKING YOU", Text(r.asking, style=TEXT))
        if r.reply:
            parts.append(Text(""))
            parts.append(Panel(Text(r.reply, style=TEXT), title="suggested reply", title_align="left", border_style=ACCENT, padding=(0, 1)))
        if r.result and r.group in ("done", "parked"):
            section("RESULT", Text(r.result, style=SOFT))
        if r.latest and r.latest not in (r.asking, r.result):
            section("LATEST", Text(r.latest, style=SOFT))
        if r.intent:
            intent = r.intent if len(r.intent) <= 420 else r.intent[:419] + "…"
            section("ORIGINAL ASK", Text(intent, style=DIM))

        parts.append(Text(""))
        hint = Text("⏎ ", style=f"bold {ACCENT}")
        if self.opens_on_side(r):
            hint.append("open on the right", style=DIM)
            hint.append("   space ", style=f"bold {ACCENT}")
            hint.append("peek", style=DIM)
        elif r.kind == "codex":
            hint.append(codex_jump_hint(r), style=DIM)
        elif r.kind in TAB_CLIS:
            hint.append(cli_jump_hint(r), style=DIM)
        else:
            hint.append("jump to its tab" if Path(CMUX).exists() else f"claude attach {r.id}", style=DIM)
        if r.kind == "bg" and r.state in ARCHIVABLE:
            hint.append("   a ", style=f"bold {ACCENT}")
            hint.append("archive", style=DIM)
        hint.append("   h ", style=f"bold {ACCENT}")
        hint.append("hide", style=DIM)
        parts.append(hint)
        box.update(RGroup(*parts))

    # events
    @on(OptionList.OptionHighlighted)
    def _highlighted(self) -> None:
        # The row under the cursor shows its second line: redraw when it moves.
        r = self.current()
        key = r.key if r else ""
        if key != self.cursor_key:
            self.cursor_key = key
            self.tick()
        self.render_detail()

    @on(OptionList.OptionSelected)
    def _selected(self) -> None:
        self.action_jump()

    @on(Input.Changed, "#filter")
    def _filter(self, e: Input.Changed) -> None:
        self.query_text = e.value.strip()
        self.render_list()

    @on(Input.Submitted, "#filter")
    def _filter_done(self) -> None:
        self.query_one("#list", OptionList).focus()

    # actions
    def action_jump(self) -> None:
        r = self.current()
        if r is not None:
            self.run_jump(r, True)

    def action_peek(self) -> None:
        r = self.current()
        if r is not None:
            self.run_jump(r, False)

    def action_close_side(self) -> None:
        self.run_close_side()

    def opens_on_side(self, r: Row) -> bool:
        if r.kind == "codex":
            return self.side.available and codex_resumable(r)
        if r.kind in TAB_CLIS:
            return self.side.available and (not r.pid or bool(cli_tab(r)[0]))
        return self.side.available and (r.kind == "bg" and bool(r.id) or r.kind == "tab" and bool(r.pid))

    @work(thread=True, exclusive=True, group="jump")
    def run_jump(self, r: Row, focus: bool) -> None:
        # Background sessions open in the split on the right; an interactive tab
        # can't be attached elsewhere, so that one still switches to its own tab.
        # A Codex app thread opens in the Codex app.
        if r.kind == "codex" and not self.opens_on_side(r):
            msg = codex_jump(r)
        else:
            msg = (self.side.open_row(r, focus) if self.opens_on_side(r) else None) or jump(r)
        self.call_from_thread(self.notify, msg, timeout=3)
        self.call_from_thread(self.tick)

    @work(thread=True, exclusive=True, group="jump")
    def run_close_side(self) -> None:
        msg = self.side.close()
        self.call_from_thread(self.notify, msg, timeout=3)

    def action_archive(self) -> None:
        r = self.current()
        if r is None:
            return
        if DEMO:
            self.notify(f"demo mode · this would archive {r.name}", timeout=3)
            return
        if r.kind == "codex":
            self.notify(f"{r.name} is a Codex thread: archive it in Codex  ·  h hides it here", severity="warning", timeout=4)
            return
        if r.kind in TAB_CLIS:
            self.notify(f"{r.name} is a{'n' if r.kind == 'agy' else ''} {CLI_NAMES[r.kind]}: {r.kind} keeps it  ·  h hides it here",
                        severity="warning", timeout=4)
            return
        if r.kind != "bg" or not r.id:
            self.notify(f"{r.name} is an interactive tab: close its tab to end it", severity="warning", timeout=4)
            return
        if r.state not in ARCHIVABLE:
            self.notify(f"{r.name} is still {r.state or 'running'}: let it finish or stop it first", severity="warning", timeout=4)
            return
        # Gone from the list now; archived for real in a few seconds unless z takes it back.
        timer = self.set_timer(UNDO_SECONDS, lambda key=r.key: self.commit_archive(key))
        self.pending_archive[r.key] = (r, timer, self.pins_of(r))
        self.notify(f"Archived {r.name}  ·  z to undo", timeout=UNDO_SECONDS)
        self.render_list()

    def commit_archive(self, key: str) -> None:
        item = self.pending_archive.get(key)
        if item is not None:
            self.run_archive(item[0], item[2])

    @work(thread=True, group="archive")
    def run_archive(self, r: Row, had_pins: list[str]) -> None:
        ok, msg = archive_session(r)

        def settle() -> None:
            self.pending_archive.pop(r.key, None)
            if ok:
                _drop_pins(r.session_id or r.key)
                self.archived.append((r.session_id, had_pins))
                self.rows = [x for x in self.rows if x.key != r.key]
            else:
                self.notify(msg, severity="warning", timeout=6)
            self.render_list()

        if ok:
            self.side.drop(r.key)
        self.call_from_thread(settle)
        self.call_from_thread(self.load)

    def sync_side(self, focus: list[Row]) -> None:
        """Focus sessions all fit on screen: with three or more the session panes become the
        2x2 grid (no pane is taken away when it drops back), and nothing else takes their pane."""
        want = 4 if (_prefs().get("grid") or len(focus) >= 3) else SLOTS
        self.side.max_slots = want
        self.side.protected = {r.key for r in focus}

    def action_focus_toggle(self) -> None:
        r = self.current()
        if r is None:
            return
        focus = _marks(FOCUS)
        sid = r.session_id or r.key
        if sid in focus:
            focus.pop(sid)
            msg = f"{r.name} left Focus" + ("  ·  back in Pinned" if self.is_pinned(r) else "")
        else:
            if len(focus) >= FOCUS_MAX:
                self.notify(f"Focus is full ({FOCUS_MAX}): w on one of them to take it out first", severity="warning", timeout=4)
                return
            focus[sid] = time.time()
            msg = f"{r.name} is in Focus  ·  o opens all of them beside the board"
        _save_marks(FOCUS, focus)
        self.notify(msg, timeout=3)
        self.render_list()

    def action_open_focus(self) -> None:
        rows = [r for r in self.rows if self.is_focus(r)]
        if not rows:
            self.notify("Nothing in Focus yet: w on a session puts it there", timeout=3)
            return
        if not self.side.available:
            self.notify("Opening sessions beside the board needs the board running in cmux", timeout=3)
            return
        self.run_open_focus(rows)

    @work(thread=True, exclusive=True, group="jump")
    def run_open_focus(self, rows: list[Row]) -> None:
        room = self.side.max_slots
        opened = []
        for r in rows[:room]:
            msg = self.side.open_row(r, focus=False)
            if msg is not None and "held" not in msg:
                opened.append(r.name)
        extra = len(rows) - room
        note = f"Opened {len(opened)} focus session{'s' if len(opened) != 1 else ''}"
        if extra > 0:
            note += f"  ·  {extra} more than fit" + ("" if room == 4 else ": 4 switches to a 2x2 grid")
        self.call_from_thread(self.notify, note, timeout=5)
        self.call_from_thread(self.tick)

    def action_toggle_grid(self) -> None:
        if not self.side.available:
            self.notify("The session grid needs the board running in cmux", timeout=3)
            return
        grid = self.side.max_slots != 4
        prefs = _prefs()
        prefs["grid"] = grid
        _save_prefs(prefs)
        self.run_grid(grid)

    @work(thread=True, exclusive=True, group="jump")
    def run_grid(self, grid: bool) -> None:
        msg = self.side.set_grid(grid)
        self.call_from_thread(self.notify, msg, timeout=3)
        self.call_from_thread(self.tick)

    def action_keep(self) -> None:
        r = self.current()
        if r is None:
            return
        if DEMO:
            self.notify(f"demo mode · this would keep {r.name} on the board", timeout=3)
            return
        if r.kind == "codex":
            self.notify(f"{r.name} is a Codex thread: Codex keeps it, closing a tab doesn't lose it", timeout=3)
            return
        if r.kind in TAB_CLIS:
            self.notify(f"{r.name} is a{'n' if r.kind == 'agy' else ''} {CLI_NAMES[r.kind]}: {r.kind} keeps it, "
                        "⏎ resumes it after its tab closes", timeout=3)
            return
        if r.kind != "tab":
            self.notify(f"{r.name} is already a background session on the board", timeout=3)
            return
        self.notify(f"Keeping {r.name}…", timeout=2)
        self.run_keep(r)

    @work(thread=True, group="keep")
    def run_keep(self, r: Row) -> None:
        ok, msg, job = keep_session(r)
        if ok:
            # A column showing the interactive tab now shows the background session.
            with self.side.lock:
                slot = self.side.slot_of(r.key)
                if slot is not None:
                    slot.update(key=job)
                    slot.pop("kind", None)
                    slot.pop("home", None)
                    self.side._save()
        self.call_from_thread(self.notify, msg, severity="information" if ok else "warning", timeout=6)
        self.call_from_thread(self.load)

    def action_hold(self) -> None:
        r = self.current()
        if r is None:
            return
        if not self.side.available:
            self.notify("Holding a column needs the board running in cmux", timeout=3)
            return
        self.run_hold(r)

    @work(thread=True, exclusive=True, group="jump")
    def run_hold(self, r: Row) -> None:
        msg = self.side.hold(r)
        self.call_from_thread(self.notify, msg, timeout=4)
        self.call_from_thread(self.tick)

    def action_undo_archive(self) -> None:
        # Still waiting: cancel it, and the session is back exactly as it was.
        if self.pending_archive:
            key = list(self.pending_archive)[-1]
            r, timer, _ = self.pending_archive.pop(key)
            timer.stop()
            self.notify(f"Kept {r.name}", timeout=3)
            self.render_list()
            return
        if not self.archived:
            self.notify("Nothing archived from this board to undo", timeout=3)
            return
        sid, had_pins = self.archived.pop()
        self.run_restore(sid, had_pins)

    @work(thread=True, group="archive")
    def run_restore(self, session_id: str, had_pins: list[str]) -> None:
        ok, msg = restore_session(session_id)
        if ok:
            _restore_pins(session_id, had_pins)
        self.call_from_thread(self.notify, msg, severity="information" if ok else "warning", timeout=6)
        self.call_from_thread(self.load)

    def finish_pending_archives(self) -> None:
        """Closing or updating the board: carry out the archives still waiting."""
        for r, timer, _ in list(self.pending_archive.values()):
            timer.stop()
            ok, _ = archive_session(r)
            if ok:
                _drop_pins(r.session_id or r.key)
        self.pending_archive.clear()

    def action_hide(self) -> None:
        r = self.current()
        if r is None:
            return
        hidden = _marks("hidden")
        hidden[r.key] = r.stamp
        _save_marks("hidden", hidden)
        self.notify(f"Hid {r.name} until it changes  ·  u unhides all", timeout=3)
        self.render_list()

    def action_unhide(self) -> None:
        _save_marks("hidden", {})
        self.render_list()

    def _remember(self, key: str, value: bool) -> None:
        prefs = _prefs()
        prefs[key] = value
        _save_prefs(prefs)

    def action_toggle_parked(self) -> None:
        self.show_parked = not self.show_parked
        self._remember("show_parked", self.show_parked)
        self.notify(f"parked sessions {'shown' if self.show_parked else 'hidden'}", timeout=2)
        self.render_list()

    def action_toggle_done(self) -> None:
        self.show_done = not self.show_done
        self._remember("show_done", self.show_done)
        self.render_list()

    def action_toggle_alerts(self) -> None:
        self.alerts = not self.alerts
        self.notify(f"alerts {'on' if self.alerts else 'off'}", timeout=2)
        self.render_top()

    def action_reload(self) -> None:
        self.load()

    def action_cursor_down(self) -> None:
        self.query_one("#list", OptionList).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#list", OptionList).action_cursor_up()

    def _jump_section(self, step: int) -> None:
        """Move to the first session of the next (step=1) or previous (step=-1) folder or section."""
        ol = self.query_one("#list", OptionList)
        n = ol.option_count
        heads = [i for i in range(n) if (ol.get_option_at_index(i).id or "").startswith("hdr:")]
        if not heads:
            return
        cur = ol.highlighted if ol.highlighted is not None else -1

        def first_row(h: int) -> int | None:
            for i in range(h + 1, n):
                o = ol.get_option_at_index(i)
                if (o.id or "").startswith("hdr:"):
                    return None
                if not o.disabled:
                    return i
            return None

        targets = [t for t in (first_row(h) for h in heads) if t is not None]
        if not targets:
            return
        if step > 0:
            later = [t for t in targets if t > cur]
            dest = later[0] if later else targets[0]          # wrap to the top
        else:
            earlier = [t for t in targets if t < cur]
            dest = earlier[-1] if earlier else targets[-1]    # wrap to the bottom
        ol.highlighted = dest
        # Put the folder at the top of the screen with its header band visible, not just its first row.
        ol.scroll_to_highlight(top=True)
        self.call_after_refresh(lambda: ol.scroll_relative(y=-4, animate=False))

    def action_next_section(self) -> None:
        self._jump_section(1)

    def action_prev_section(self) -> None:
        self._jump_section(-1)

    def action_pin(self) -> None:
        r = self.current()
        if r is None:
            return
        pins = _marks("pins")
        sid = r.session_id or r.key
        if sid in pins:
            pins.pop(sid)
            msg = f"Unpinned {r.name}"
        else:
            pins[sid] = time.time()
            msg = f"Pinned {r.name}  ·  f again unpins"
        _save_marks("pins", pins)
        self.notify(msg, timeout=3)
        self.render_list()

    def action_folder_pin(self) -> None:
        r = self.current()
        if r is None:
            return
        pins = _marks(FOLDER_PINS)
        sid = r.session_id or r.key
        where = short_folder(r.cwd).rpartition("/")[2] or "its folder"
        if sid in pins:
            pins.pop(sid)
            msg = f"Unpinned {r.name} from {where}"
        else:
            pins[sid] = time.time()
            msg = f"Pinned {r.name} to the top of {where}  ·  F again unpins"
            if self.is_pinned(r):
                msg += "  ·  it shows in ★ Pinned until f unpins it there"
        _save_marks(FOLDER_PINS, pins)
        self.notify(msg, timeout=3)
        self.render_list()

    def action_keys(self) -> None:
        self.notify(
            "⏎ open beside the board   space peek   l hold / release a pane   x close sessions\n"
            "w focus / unfocus   o open every focus session   4 two columns / 2x2 grid\n"
            "k keep an interactive session (so closing its tab can't end it)\n"
            "c new session here (opens beside the board)   C new session in any folder (creates it)\n"
            "X new Codex session here   codex rows: ⏎ opens an app thread in the Codex app\n"
            "A new Antigravity (agy) session here   agy rows: ⏎ brings its tab here, or resumes it\n"
            "P new Pi session here   pi rows: ⏎ brings its tab here, or resumes it\n"
            "a archive · z undo   f pin · unpin   F pin to the top of its folder\n"
            "h hide · u unhide\n"
            "g by folder / by status   ] next folder · [ previous   i info panel   / filter\n"
            "↑↓ past a folder's last row rolls in the next (5 shown at a time)\n"
            "p parked   d all done   n alerts   r refresh   q quit",
            title="keys", timeout=12,
        )

    def action_toggle_grouping(self) -> None:
        self.by_folder = not self.by_folder
        prefs = _prefs()
        prefs["by_folder"] = self.by_folder
        _save_prefs(prefs)
        self.notify(f"Grouped by {'folder' if self.by_folder else 'status'}", timeout=2)
        self.render_list()

    def action_new_session(self) -> None:
        """Start an idle background session in the selected session's folder, straight away,
        and open it beside the board with the cursor in it: type its first prompt there."""
        r = self.current()
        if r is None or not r.cwd:
            self.notify("Pick a session first: the new one starts in its folder", timeout=3)
            return
        self.notify(f"Starting a session in {short_folder(r.cwd)}…", timeout=2)
        self.run_new_session(r.cwd, "")

    def action_new_codex(self) -> None:
        """Start a terminal Codex session in the selected session's folder, beside the board.
        It joins the board (tagged codex cli) once its first prompt is sent."""
        r = self.current()
        if r is None or not r.cwd:
            self.notify("Pick a session first: the Codex session starts in its folder", timeout=3)
            return
        if DEMO:
            self.notify(f"demo mode · this would start Codex in {short_folder(r.cwd)}", timeout=3)
            return
        self.run_new_codex(r.cwd)

    @work(thread=True, group="new")
    def run_new_codex(self, cwd: str) -> None:
        command = f"cd {shlex.quote(cwd)} && codex"
        label = f"codex in {short_folder(cwd)}"
        if self.side.available:
            msg = self.side.show_command(command, f"codex-new:{time.time()}", label, focus=True)
            if "opened" not in msg:   # no pane beside the board: a tab of its own
                made = _cmux("new-workspace", "--name", label, "--cwd", cwd, "--command", "codex", "--focus", "true")
                msg = "Codex opened in a new tab" if made.returncode == 0 else f"{msg} · run: {command}"
        elif Path(CMUX).exists():
            made = _cmux("new-workspace", "--name", label, "--cwd", cwd, "--command", "codex", "--focus", "true")
            msg = "Codex opened in a new tab" if made.returncode == 0 else f"cmux: {made.stderr.strip()[:100]} · run: {command}"
        else:
            msg = f"run: {command}"
        self.call_from_thread(self.notify, msg + "  ·  it joins the board after its first prompt", timeout=5)

    def action_new_agy(self) -> None:
        """Start a terminal Antigravity session in the selected session's folder, beside the
        board. It joins the board (tagged agy) once its first prompt is sent."""
        r = self.current()
        if r is None or not r.cwd:
            self.notify("Pick a session first: the agy session starts in its folder", timeout=3)
            return
        if DEMO:
            self.notify(f"demo mode · this would start agy in {short_folder(r.cwd)}", timeout=3)
            return
        self.run_new_agy(r.cwd)

    @work(thread=True, group="new")
    def run_new_agy(self, cwd: str) -> None:
        command = f"cd {shlex.quote(cwd)} && agy"
        label = f"agy in {short_folder(cwd)}"
        if self.side.available:
            msg = self.side.show_command(command, f"agy-new:{time.time()}", label, focus=True, keep=True)
            if "opened" not in msg:   # no pane beside the board: a tab of its own
                made = _cmux("new-workspace", "--name", label, "--cwd", cwd, "--command", "agy", "--focus", "true")
                msg = "agy opened in a new tab" if made.returncode == 0 else f"{msg} · run: {command}"
        elif Path(CMUX).exists():
            made = _cmux("new-workspace", "--name", label, "--cwd", cwd, "--command", "agy", "--focus", "true")
            msg = "agy opened in a new tab" if made.returncode == 0 else f"cmux: {made.stderr.strip()[:100]} · run: {command}"
        else:
            msg = f"run: {command}"
        self.call_from_thread(self.notify, msg + "  ·  it joins the board after its first prompt", timeout=5)

    def action_new_pi(self) -> None:
        """Start a terminal Pi session in the selected session's folder, beside the board. It
        joins the board (tagged pi) once its first prompt is sent."""
        r = self.current()
        if r is None or not r.cwd:
            self.notify("Pick a session first: the Pi session starts in its folder", timeout=3)
            return
        if DEMO:
            self.notify(f"demo mode · this would start Pi in {short_folder(r.cwd)}", timeout=3)
            return
        self.run_new_pi(r.cwd)

    @work(thread=True, group="new")
    def run_new_pi(self, cwd: str) -> None:
        command = f"cd {shlex.quote(cwd)} && pi"
        label = f"pi in {short_folder(cwd)}"
        if self.side.available:
            msg = self.side.show_command(command, f"pi-new:{time.time()}", label, focus=True, keep=True)
            if "opened" not in msg:   # no pane beside the board: a tab of its own
                made = _cmux("new-workspace", "--name", label, "--cwd", cwd, "--command", "pi", "--focus", "true")
                msg = "Pi opened in a new tab" if made.returncode == 0 else f"{msg} · run: {command}"
        elif Path(CMUX).exists():
            made = _cmux("new-workspace", "--name", label, "--cwd", cwd, "--command", "pi", "--focus", "true")
            msg = "Pi opened in a new tab" if made.returncode == 0 else f"cmux: {made.stderr.strip()[:100]} · run: {command}"
        else:
            msg = f"run: {command}"
        self.call_from_thread(self.notify, msg + "  ·  it joins the board after its first prompt", timeout=5)

    def action_new_in_folder(self) -> None:
        """Ask for a folder (any folder, a new one is created), then start a session there."""
        r = self.current()
        self.folder_base = r.cwd if r is not None and r.cwd else os.getcwd()
        f = self.query_one("#folder", FolderInput)
        f.value = tilde(self.folder_base).rstrip("/") + "/"
        f.add_class("on")
        f.focus()
        f.cursor_position = len(f.value)

    def close_folder_input(self) -> None:
        f = self.query_one("#folder", FolderInput)
        f.value = ""
        f.remove_class("on")
        self.query_one("#list", OptionList).focus()

    @on(Input.Submitted, "#folder")
    def _folder_done(self, e: Input.Submitted) -> None:
        text, base = e.value.strip(), self.folder_base
        self.close_folder_input()
        if not text:
            return
        path = folder_path(text, base)
        if path.exists() and not path.is_dir():
            self.notify(f"{tilde(str(path))} is a file, not a folder", severity="error", timeout=5)
            return
        verb = "Starting a session in" if path.exists() else "Creating"
        self.notify(f"{verb} {tilde(str(path))}…", timeout=2)
        self.run_new_in_folder(str(path))

    @work(thread=True, group="new")
    def run_new_in_folder(self, cwd: str) -> None:
        path, created = Path(cwd), not Path(cwd).exists()
        if created:
            try:
                path.mkdir(parents=True)
            except OSError as err:
                self.call_from_thread(self.notify, f"Could not create {tilde(cwd)}: {err.strerror or err}",
                                      severity="error", timeout=6)
                return
        if not self.start_and_show(cwd, "", f"Created {tilde(cwd)} · " if created else "") and created:
            try:
                path.rmdir()   # don't leave an empty folder behind when the session didn't start
            except OSError:
                pass

    @work(thread=True, group="new")
    def run_new_session(self, cwd: str, task: str) -> None:
        self.start_and_show(cwd, task)

    def start_and_show(self, cwd: str, task: str, prefix: str = "") -> bool:
        """Start a background session in `cwd` and open it beside the board (worker thread)."""
        job, msg = start_background(cwd, task)
        msg = prefix + msg
        if not job:
            self.call_from_thread(self.notify, msg, severity="error", timeout=6)
            return False
        self.call_from_thread(self.load)
        if self.side.available:
            # With a task, watch it start without leaving the board; without one,
            # put the cursor in it so the first prompt can be typed right away.
            label = task[:40] or f"new session in {short_folder(cwd)}"
            why = self.side.show_command(f"claude attach {job}", job, label, focus=not task)
            if self.side.slot_of(job) is not None:
                msg += " · on the right" + ("" if task else ": type its first prompt there")
            else:
                # No pane beside the board for it: give it a tab of its own rather than nothing.
                made = _cmux("new-workspace", "--name", label, "--cwd", cwd,
                             "--command", f"claude attach {job}", "--focus", "true" if not task else "false")
                msg += f" · {why} · " + (f"opened in a new tab" if made.returncode == 0 else f"run: claude attach {job}")
                self.call_from_thread(self.notify, msg, severity="warning", timeout=8)
                return True
        else:
            msg += f" · claude attach {job}"
        self.call_from_thread(self.notify, msg, timeout=5)
        return True

    def action_cancel_input(self) -> None:
        if self.query_one("#folder", FolderInput).has_class("on"):
            self.close_folder_input()
            return
        self.action_clear_filter()

    def action_filter(self) -> None:
        f = self.query_one("#filter", Input)
        f.add_class("on")
        f.focus()

    def action_clear_filter(self) -> None:
        f = self.query_one("#filter", Input)
        f.value = ""
        f.remove_class("on")
        self.query_text = ""
        self.query_one("#list", OptionList).focus()
        self.render_list()


async def _selftest() -> None:
    """Draw the board headlessly on demo sessions, both views and a pinned row; raise on error."""
    app = Board()
    async with app.run_test(size=(100, 40)) as pilot:
        for _ in range(40):
            await pilot.pause(0.1)
            if app.rows:
                break
        assert app.rows, "no rows loaded"
        first = app.rows[0]
        app.pins = lambda: {first.session_id or first.key}  # type: ignore[method-assign]
        second = app.rows[1] if len(app.rows) > 1 else first
        orig_marks = _marks
        globals()["_marks"] = lambda name: {(second.session_id or second.key): 1} if name == FOCUS else orig_marks(name)
        for by_folder in (False, True):
            app.by_folder = by_folder
            app.render_list()
            app.tick()
            app.render_top()
            app.render_detail()
            await pilot.pause(0.1)
        assert app.shown, "nothing drawn"

        # Parked sessions are hidden by default but always counted, in both views.
        app.show_parked = False
        for by_folder, want in ((True, "parked:other"), (False, "parked:all")):
            app.by_folder = by_folder
            app.render_list()
            ids = [o.id for o in app.query_one("#list", OptionList)._options]
            assert want in ids, f"hidden parked sessions left no trace ({want})"
        app.show_parked = True
        app.render_list()
        ids = [o.id for o in app.query_one("#list", OptionList)._options]
        assert not any((i or "").startswith("parked:") for i in ids), "parked note shown while parked are listed"
        app.show_parked = False

        # F: a folder pin heads its own folder and stays listed while parked is hidden.
        third = next((r for r in app.rows if r.group == "parked"), app.rows[-1])
        app.folder_pins = lambda: {third.session_id or third.key}  # type: ignore[method-assign]
        app.by_folder = True
        app.render_list()
        opts = app.query_one("#list", OptionList)._options
        ids = [o.id for o in opts]
        at = ids.index(f"row:{third.key}")
        assert ids[at - 1] == f"fpin:{third.cwd}" and ids[at - 2] == f"hdr:{third.cwd}", "folder pin not at the top of its folder"
        assert ids[at + 1] == f"fpinrule:{third.cwd}", "no divider under the folder pins"
        app.by_folder = False
        app.render_list()
        app.folder_pins = lambda: set()  # type: ignore[method-assign]

        # The folder box (C): opens pre-filled, tab completes a folder, ⏎ hands over the path, esc closes.
        import tempfile
        started: list[str] = []
        app.run_new_in_folder = started.append  # type: ignore[method-assign]   # never start a real session
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "alpha").mkdir()
            await pilot.press("C")
            box = app.query_one("#folder", FolderInput)
            assert box.has_class("on") and box.has_focus and box.value.endswith("/"), "folder box did not open"
            box.value = f"{tmp}/al"
            box.cursor_position = len(box.value)
            for _ in range(20):
                await pilot.pause(0.05)
                if box._suggestion:
                    break
            await pilot.press("tab")
            assert box.value == f"{tmp}/alpha/", f"tab did not complete: {box.value!r}"
            await pilot.press("n", "e", "w", "enter")
            await pilot.pause(0.1)
            assert started == [os.path.normpath(f"{tmp}/alpha/new")], f"wrong folder: {started}"
            assert not box.has_class("on"), "folder box stayed open"
            await pilot.press("C", "escape")
            assert not box.has_class("on"), "esc did not close the folder box"
        assert folder_path("x", "/a/b") == Path("/a/b/x") and folder_path("~/y", "/a") == HOME / "y"

        # ] and [ jump to the first session of the next / previous folder, wrapping at the ends.
        app.by_folder = True
        app.render_list()
        await pilot.pause(0.1)
        ol = app.query_one("#list", OptionList)
        opts = ol._options
        firsts = []
        for h, o in enumerate(opts):
            if (o.id or "").startswith("hdr:"):
                for i in range(h + 1, len(opts)):
                    if (opts[i].id or "").startswith("hdr:"):
                        break
                    if not opts[i].disabled:
                        firsts.append(i)
                        break
        assert len(firsts) >= 2, f"demo needs two folders to test ] / [ ({firsts})"
        ol.focus()
        ol.highlighted = firsts[0]
        await pilot.press("right_square_bracket")
        assert ol.highlighted == firsts[1], f"] went to {ol.highlighted}, wanted {firsts[1]}"
        await pilot.press("left_square_bracket")
        assert ol.highlighted == firsts[0], f"[ went to {ol.highlighted}, wanted {firsts[0]}"
        await pilot.press("left_square_bracket")
        assert ol.highlighted == firsts[-1], "[ on the first folder did not wrap to the last"
        await pilot.press("right_square_bracket")
        assert ol.highlighted == firsts[0], "] on the last folder did not wrap to the first"

        # Rolling window: a folder lists `window` sessions; arrowing past the edge rolls it by one.
        app.window = 3
        app.render_list()
        await pilot.pause(0.1)
        sec, keys = next((k, v) for k, v in app.win_keys.items() if k.startswith("f:") and len(v) > 3)
        ids = lambda: [o.id for o in ol._options]   # noqa: E731
        assert f"win:{sec}" in ids() and f"row:{keys[3]}" not in ids(), "window did not hide the overflow"
        ol.highlighted = ids().index(f"row:{keys[2]}")
        await pilot.pause(0.05)
        await pilot.press("down")
        assert app.current() and app.current().key == keys[3], "down at the window's edge did not roll in the next session"
        assert app.win_off[sec] == 1 and f"row:{keys[0]}" not in ids(), "window did not roll"
        await pilot.press("up")
        assert app.current().key == keys[2] and app.win_off[sec] == 1, "up inside the window rolled it"
        await pilot.press("up", "up")
        assert app.current().key == keys[0] and app.win_off[sec] == 0, "up at the top did not roll back"
        app.cursor_key, app.win_off[sec] = keys[-1], 0     # the cursor's row is always inside the window
        app.render_list()
        assert f"row:{keys[-1]}" in ids(), "cursor row fell outside its window after a refresh"
        app.tick()
        app.window = WINDOW


if __name__ == "__main__":
    if SELFTEST:
        import asyncio
        asyncio.run(_selftest())
        sys.exit(0)
    app = Board()
    app.run()
    app.finish_pending_archives()
    if app.restart:
        os.environ["AGENTS_BOARD_UPDATED"] = "1"
        os.execv(sys.executable, [sys.executable, str(SELF), *sys.argv[1:]])
