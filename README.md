# agents-board

**One screen for every Claude Code session on your machine.** If you run Claude Code in
several repos at once (a few terminal tabs, some background agents) you lose track of which
one is waiting on you. agents-board lists them all, across every folder, sorted by what
needs you first, with a live timer showing how long each has been waiting.

![agents-board](assets/screenshot.png)

## Install

In any Claude Code terminal session:

```
/plugin install agents-board --marketplace DecentMakeover/agents-board
```

Answer `y` to add the marketplace and pick the user scope. Then type `/board`.

## Use

- **`/board`** opens the full-screen board. In [cmux](https://cmux.dev) it opens in the workspace you
  typed it in, as a new tab in that pane (the chat stays a tab behind it, still running), or focuses that workspace's board if it already
  runs there. Every workspace can have a board of its own: each opens its session columns in its
  own workspace and keeps its own Focus set (pins, hidden rows and preferences are shared).
  Without cmux, `/board` prints the one-line command to run it in any terminal, and shows the
  compact pane meanwhile.
- **`/board tab`** opens the one shared board in its own cmux tab ("◆ agents board"), or switches
  to it if it is already open.
- **`/board pane`** shows a compact version beside the chat; `f` there opens the full screen.
- **Try it with made-up sessions:** `uv run --script <plugin folder>/tui/board.py --demo`.

Keys on the full-screen board:

| Key | Does |
| --- | --- |
| `↑` `↓` / `j` `k` | move between sessions |
| `⏎` / click | open that session in a column beside the board and type into it (see below) |
| `space` | peek: open it in a column but stay on the board |
| `l` | hold / release the column a session is in: a held column is never replaced |
| `k` | keep an interactive session: turn it into a background session so closing its tab can't end it |
| `x` | close the session columns (the sessions keep running) |
| `i` | show the info panel: full question, suggested reply, original ask (remembered) |
| `g` | group by folder instead of by status (remembered) |
| `]` / `[` | jump to the first session of the next / previous folder (or status section); wraps at the ends |
| `c` | start a new session in the selected session's folder, opened beside the board |
| `C` | start a new session in any folder you type (a new folder is created); tab completes |
| `X` | start a terminal Codex session in the selected session's folder, beside the board |
| `A` | start a terminal Antigravity (`agy`) session in the selected session's folder, beside the board |
| `P` | start a terminal Pi (`pi`) session in the selected session's folder, beside the board |
| `/` | filter by name, folder or question; `esc` clears |
| `a` / `z` | archive the selected session / undo the last archive (see below) |
| `f` | pin / unpin: keep a session in the Pinned section at the top |
| `F` | pin / unpin in its folder: keep a session at the top of its own folder section |
| `w` | focus / unfocus (up to 4): the sessions you're working on now, kept on screen together |
| `o` | open every Focus session beside the board at once |
| `4` | two session columns, or a 2x2 grid of four (remembered) |
| `h` / `u` | hide a session until its state changes / unhide all |
| `↑` `↓` | move; past the last (or first) row shown in a folder, the folder rolls by one to bring the next session in |
| `p` | show parked sessions (remembered; when off, each folder says how many are hidden) |
| `d` | show every finished session, not just the latest 8 (remembered) |
| `n` | alerts on/off |
| `r` / `q` | refresh now / quit |

**Session columns.** When the board runs in cmux, `⏎` opens the selected background session in a
column beside the board (`claude attach <id>`), ready for your reply. A second session opens a second
column: board | session | session, the board at about a third. A third session replaces whichever
column you used least recently, so the two you are working with stay up; a session already open is
just focused. `space` does the same without leaving the board, `x` closes the columns. `l` holds the column a
session is in (opening it first if needed): other sessions then only use the other column, so one
task can stay in view while you work through the rest; `l` on it again releases it. Rows open in a
column are tagged ◨ open, the held one ◨ held. Closing or
replacing a column only detaches: the session keeps running. A session marked *asleep* (its process
has exited) resumes when attached. A pane beside the board that shows a `claude attach` view counts
as a column even if the board lost track of it (after a cmux restart, or an attach typed by hand), so a
new session replaces it instead of piling up as an extra tab.

**Everything beside the board is a column.** Any other pane beside the board (an interactive chat or
an agy chat you started there, a shell you opened by hand) is taken in as a column as well, so a new
session never piles up as an extra tab. Replacing such a column *moves* its tab to a workspace of its
own (named after the tab), still running; nothing is ever closed except `claude attach` views, which
only detach. A column shows one tab: when it is replaced, any other tab opened in its pane is sent
away the same way. Attach views are replaced first, then adopted tabs, then the least recently used.
After a cmux or Mac restart, `cmux-claude-keeper` re-attaches each column's session and starts the
board again in the pane that ran it (cmux itself resumes interactive Claude and agy chats).

Interactive sessions (the ones marked `tab`) open in a column too: their own cmux tab is *moved* into
the column (a session can't run in two places), and when the column is replaced, released or closed
the tab goes back to its own workspace, still running. Without cmux, the board tells you the
`claude attach <id>` to run.

**Codex sessions.** Codex threads are on the full-screen board too (not the compact pane), tagged `codex` (a Codex app thread) or
`codex cli` (a terminal `codex` session). Codex has no list of running sessions, so the board reads
their transcripts in `~/.codex/sessions/`: a turn in progress is *working* (or *stuck* after 15 quiet
minutes), a finished one is *done* with Codex's last reply as its note, and one you stopped says so.
Subagent threads, `codex exec` runs and scheduled automation runs that chose not to notify are left
out. The Codex app holds many quick one-off threads, so a Codex thread older than 2 days leaves the
board unless it is pinned or in Focus. `⏎` opens an app thread in the Codex app, on that thread;
a terminal session between turns resumes in a column (`codex resume <id>`). Archive and keep are
Claude-only. Codex sessions never show *needs you*: a pending Codex approval isn't in its transcript, so
the board can't see it.

**Antigravity sessions.** Antigravity CLI (`agy`) chats are on the full-screen board too, tagged `agy`.
The board only reads them and never copies or stores a chat: agy keeps each one whole (every step,
thinking included) in its own store. A chat whose `agy` is running shows as *working*, *stuck*, *idle* at its
prompt, or *needs you* when its latest step waits on an approval. One whose process has exited is *done*
with its last reply as the note, and *parked* after 2 days. `⏎` on a running chat moves its own cmux tab
into a column, the way interactive Claude tabs move, and it goes back home when the column is replaced.
`⏎` on an exited chat resumes it in a column with agy's own `agy --conversation <id>`, which reloads
the chat from agy's store. A running chat is never resumed a second time: two writers on one chat
would clash. Replacing or closing a column that runs agy sends its tab to a workspace of its own and
never closes it, because closing it would end the process. Subagent chats and the Antigravity editor's
chats are left out. Archive and keep are Claude-only.

**Pi sessions.** Pi coding agent (`pi`) sessions are on the full-screen board too, tagged `pi`, and
behave like agy chats. The board only reads them: Pi keeps each session whole in its own file. A
session whose `pi` is running shows as *working*, *stuck*, *idle* at its prompt, or *needs you* when
its last turn failed. One whose process has exited is *done* with its last reply as the note, and
*parked* after 2 days. `⏎` on a running session moves its cmux tab into a column. `⏎` on an exited one
resumes it in a column with Pi's own `pi --session <file>`. Pi has no approval prompts, so a Pi
session never waits on one. Which `pi` process runs a session comes from cmux's own record, so a
`pi` started outside cmux shows as not running.

**Interactive sessions.** A session started by typing `claude` in a terminal is *interactive*: it
lives in that tab and ends when the tab closes, so it leaves the board. Those rows are tagged
`interactive`. `k` keeps one: the interactive process is stopped, the same conversation resumes as
a background session (same session id, name, pins and focus) and its tab attaches to it, so closing
the tab no longer loses it. It is refused while the session is in the middle of a task.

**By folder.** `g` regroups the board by folder: each folder gets a header with its counts
(● needs you, ◆ working, ◇ idle, ✓ done), folders that need you come first, and the sessions inside
stay sorted by urgency. `g` again goes back to grouping by status.

**New session here.** `c` starts a session in the folder of the selected session, straight away: an
idle background session (`claude --bg`) that opens beside the board with the cursor in it, so you
type its first prompt there. It shows on the board like any other session, and closing or replacing
its column never ends it. A folder Claude Code doesn't trust yet answers with its trust message: run
`claude` there once.

**New session in any folder.** `C` (shift-c) opens a folder box pre-filled with the selected
session's folder. Edit the path (tab completes a folder name, a relative path counts from the
pre-filled folder) and press `⏎`: a folder that doesn't exist yet is created, then a session starts
there exactly as with `c`, and its folder shows up on the board. `esc` cancels. A new folder under a
folder Claude Code already trusts (say `~/Downloads/new-thing`) is trusted too; one elsewhere gets the
trust message, and the empty folder is removed again.

**Focus.** `w` puts a session in a ◉ Focus section above Pinned, for the sessions you are actually
working on, up to four so they all fit on screen at once (each workspace's board has its own Focus); `w` again sends it back (to Pinned, if it
was pinned). With three or more in Focus the session panes become a 2x2 grid by themselves, and a
Focus session's pane is never taken by another session. `o` opens them all beside the board in one
go. `4` switches the grid on or off by hand; going back to two columns sends the least recently used
panes away (held ones last).

**Pinned.** `f` pins the selected session: it moves into a ★ Pinned section at the top of the
board, in folder and status view alike, with its folder named on the row, and keeps its live state
and timer there. Pins are kept by session id in `~/.claude/agents-board/pins.json`, so they survive
restarts and resumes, and a pinned session stays listed even once it is finished or parked. `f` again
unpins it; archiving it drops the pin.

**Five at a time.** Each folder (and, in status view, each status group) lists at most five sessions,
most urgent first, with a quiet `1–5 of 20   ↓ 15 more` line under them. Arrowing down past the fifth
rolls the folder: the top one slides out and the next comes in, so the list never grows. The row under
the cursor always stays in view, even when a refresh reorders the folder. ★ Pinned and Focus are never
cut. Set `"window": N` in `~/.claude/agents-board/prefs.json` for a different size.

**Pinned in a folder.** `F` pins the selected session to the top of its own folder instead of the
whole board: in folder view (`g`) each folder lists its pinned sessions first under a `★ pinned here`
line, then a dotted divider, then the rest. Like a board pin it keeps a finished or parked session
listed (and its folder on the board). In status view the row keeps its place and carries a ★. Folder
pins live in `~/.claude/agents-board/folder-pins.json`; `F` again unpins; archiving drops it (and `z`
puts it back). A session pinned both ways shows in ★ Pinned.

**Archive.** `a` archives the selected session: it leaves the board at once, and for 8 seconds `z`
takes it back untouched (still running, same state). After that it is archived for real: its
transcript (and session files) are copied to `~/.claude/session-archive/<sessionId>/`, safe from the
30-day transcript cleanup, and the session is removed from `claude agents`; `z` still restores the most
recent one (idle, same id and name, its pin back). A background session that is done, failed, stopped
or waiting for input can be archived; a running process is stopped first. The format matches the
session-archive mod, so `/unarchive <id>` there works too. Archives still waiting when the board
closes are carried out first.

**Alerts.** When a session newly needs you or looks stuck, the board shows a toast, rings the
terminal bell and, in cmux, sends a cmux notification.

## How sessions are sorted

| Group | A session lands here when | Its timer counts from |
| --- | --- | --- |
| **Needs you** | a permission or question prompt is up, or a background session is `blocked` (waiting for input) or `failed` | when it started waiting |
| **Stuck** | it is working, has no background task in flight, and has written nothing for 15 minutes; or its process died mid-task | its last activity |
| **Working** | it is active, or waiting on a background task of its own (a Monitor, a long shell command) | its last activity |
| **Idle at prompt** | an interactive session sitting at its prompt | when it went idle |
| **Done** | it finished in the last 2 days | when it finished |
| **Parked** | blocked, failed or done, not running, and older than 2 days (hidden; `p` shows them) | — |

Within Needs you and Stuck, running sessions come first, then the longest-waiting.

Every row is one line in the same type, whatever its state: the name, then the state in its colour
(**needs you** amber, **stuck** / **failed** red, **working** green, **idle** grey, **done** blue) and
a one-unit age (now · 12m · 5h · 3d). The row under the cursor also shows what it asks or is doing.
Each folder starts with a tinted header band (name and counts) and a rule, with space above it. A
session that needs you but whose process has exited is drawn in a softer amber. The footer lists the
everyday keys; `?` lists them all.

## Requirements

- Claude Code **2.1.325 or later** (it is a mod: a plugin of function hooks).
- [uv](https://docs.astral.sh/uv/) for the full-screen board. It runs `tui/board.py`, a
  [Textual](https://textual.textualize.io) app, through `uv run --script`, which fetches Textual
  into uv's cache the first time. The compact pane needs nothing extra.
- Optional: [cmux](https://cmux.dev) on macOS, for the one-key jump and notifications.

## How it works, and a caveat

Every 5 seconds (10 for the pane, and only while it is open) it reads:

- `claude agents --json --all`: every session and background job, finished ones included, with its state;
- `~/.claude/jobs/<id>/state.json`: what a background job is asking, its suggested reply,
  whether it has background tasks in flight, and when it last changed;
- `~/.claude/sessions/<pid>.json` and the transcript's modification time: when a session last did
  anything, which is what tells *stuck* from *busy*;
- `~/.codex/sessions/**/rollout-*.jsonl` and `~/.codex/session_index.jsonl`: Codex threads, their names
  and where their latest turn stands;
- `~/.gemini/antigravity-cli/conversation_summaries.db` (read-only), `presence/<id>.lock` (via `lsof`: which
  chats an `agy` process is running) and `brain/<id>/.system_generated/logs/transcript_full.jsonl`:
  Antigravity chats, plus `~/.cmuxterm/antigravity-hook-sessions.json` for the cmux tab each runs in;
- `~/.pi/agent/sessions/*/*.jsonl` (the start and the last 512 KB of each) and
  `~/.cmuxterm/pi-hook-sessions.json`: Pi sessions, which `pi` process runs each, and its cmux tab.

It makes no model calls and sends nothing anywhere. Hidden rows and alert de-duplication are kept
in `~/.claude/agents-board/`.

**Caveat:** those files are Claude Code's internal state, not a public API. A Claude Code update
can change them and break the sorting until this is updated. Issues and PRs are welcome.

## Develop

```
claude plugin validate .      # what the engine will load
claude plugin test .          # tests/*.test.tsx against the engine
uv run --script tui/board.py --demo
uv run --script tui/board.py --selftest   # draws both views headlessly; exit 0 = good
AGENTS_BOARD_STATE=/tmp/x uv run --script tui/board.py   # a test board with its own pins/focus/prefs
```

A running board restarts itself into a newer `board.py` only after that file passes `--selftest`, so a
broken edit never takes the board down.

The sorting rules live twice, kept in step: `hooks/classify.ts` (the mod) and `classify()` in
`tui/board.py` (the full-screen board).

## License

MIT
