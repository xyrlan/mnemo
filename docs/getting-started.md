# Getting started with mnemo

The deeper tour. For the pitch and the one-step install, read the
[README](../README.md) first — this page assumes you've seen it and want the
details.

## Install

### Option A — the plugin (recommended)

Inside Claude Code:

```
/plugin marketplace add xyrlan/mnemo
/plugin install mnemo@mnemo-marketplace
```

Nothing else is required: no terminal, no Python, no Node. mnemo ships as a
self-contained binary, and the plugin fetches the build for your platform on
first use into its own data directory, verifying it against a published
SHA-256 before installing it.

The download happens during your first `SessionStart` and takes a few seconds.
If it fails — offline, unsupported platform — mnemo stays quiet and does
nothing rather than interrupting the session; the next session retries.

### Option B — npm

Puts `mnemo` on your `$PATH` and wires everything into your own Claude Code
config rather than the plugin's.

```bash
npx @xyrlan/mnemo install              # prompts for global or project scope
npx @xyrlan/mnemo install --yes        # global, no prompts
npx @xyrlan/mnemo install --project --yes
npx @xyrlan/mnemo uninstall
```

It installs the Python package via whichever of `uv` / `pipx` / `pip --user`
you have. `uv` is preferred and needs nothing else — it brings its own Python.
The other two need Python 3.8+ already on `PATH`.

### Option C — pipx / uv directly

For dotfile-managed setups and CI:

```bash
pipx install mnemo-claude        # or: uv tool install mnemo-claude
mnemo init                       # global
mnemo init --project             # or: scoped to the current directory
```

`python -m mnemo` and the installed `mnemo` console script are equivalent.

### Migrating from B or C to the plugin

Installing the plugin on top of an existing `mnemo init` leaves **both** sets
of hooks live, so every session gets doubled capture, injection, and
enforcement. mnemo detects this and says so once at session start.

```bash
mnemo migrate-plugin
```

That strips the hooks the old install wrote, leaving a timestamped backup
beside each settings file. The plugin's own hooks are unaffected, and your
vault is never touched.

### Updating

```bash
mnemo update             # update in place, refresh the hooks, name what still runs the old code
mnemo update --dry-run   # say how this copy was installed and what would run, then stop
```

`mnemo update` works out how this copy was installed and runs that
installer's in-place update, which leaves the tool environment where it is,
so it goes through with Claude Code sessions open:

| installed with | `mnemo update` runs |
|---|---|
| `uv tool install` (from PyPI or git) | `uv tool upgrade mnemo-claude` |
| `pipx install` | `pipx upgrade mnemo-claude` |
| `pip install --user` | `python -m pip install --user --upgrade mnemo-claude` |
| npm (B above) | whichever of those three it installed with |
| the plugin (A above) | nothing: update the plugin with `/plugin`, and the next session fetches the binary for its version |
| an editable checkout | nothing: `git pull` in the checkout |

`uv tool upgrade` moves a git install to its branch's new head. Running the
command from the table yourself updates just as well; `mnemo update` adds
three things around it. It refreshes mnemo's hooks in
`~/.claude/settings.json` to the new version's shape (`mnemo init
--hooks-only`), so a changed matcher or timeout reaches your install. It
names the processes still on the previous version. And if the installer
fails, it says whether mnemo still imports, and how to put it back if it
does not. On Windows, a `mnemo update` typed in a terminal runs through
`~/.local/bin/mnemo.exe`, which uv would fail to overwrite. Windows lets a
running executable be renamed but not replaced, so the command moves it to
`mnemo.exe.update-<pid>.old` for the duration and the next run deletes it.

**Do not reinstall while a session is open on Windows.** Every open Claude
Code session runs mnemo's MCP server on the tool environment's own
interpreter, and Windows will not delete a running executable. Anything that
recreates the environment (`uv tool install --reinstall` or `--force`,
`pipx reinstall`, uninstall then install) deletes mnemo first and then stops
at the interpreter:

```
error: failed to remove directory `~\.local\share\uv\tools\mnemo-claude\Scripts`: Access is denied. (os error 5)
```

From then on `mnemo` and every hook in every open session fail with
`ModuleNotFoundError: No module named 'mnemo'`. To put it back, sessions
still open:

```bash
uv tool upgrade mnemo-claude     # reinstalls into the same environment
```

If that fails as well, close every Claude Code session and run the install
again (`uv tool install --reinstall mnemo-claude`, or
`git+https://github.com/xyrlan/mnemo.git` for a git install).

**What keeps running the old code.** Hooks start fresh every time, so the
next one runs the new version. An open session's MCP server and a
`pr-follow` watcher do not: each keeps the modules it loaded at start and
imports anything else from the new version when it first needs it. Where the
two do not fit, it stops on the error: the MCP server exits and its session
loses mnemo's tools, and the watcher ends. `mnemo update` lists both. Reconnect
the MCP server with `/mcp` (or restart the session). A watcher retires
within a day, and the next one starts on the new version.

## Five minutes

The shortest path from "installed" to "it remembered something I said". Four
steps, one of them typing.

**1. Correct Claude, in your own words.** In any repo, in a normal session,
say the thing you'd say anyway:

```
never use npm in this repo, always yarn
```

No special syntax. mnemo is looking for you telling Claude to stop, change,
prefer, or never/always do something — phrased however you'd phrase it.

**2. Run `mnemo learn`** (or `/mnemo:learn` inside Claude Code). This is the
same briefing-and-extraction the `SessionEnd` hook runs on its own, except in
the foreground, on this session, right now — you don't have to end the session
and wait out the debounce to see whether the correction landed.

**3. Read the output.** It is the whole feature:

```
read: ~/.claude/projects/-Users-you-github-app/3f2a….jsonl
briefing: bots/app/briefings/sessions/3f2a….md (1 correction(s))
learned: use-yarn-not-npm — Use yarn, never npm (evidence: "never use npm in this repo, always yarn")
next prompt about this will surface it — check with `mnemo why`
```

Line by line: the transcript it read, the briefing it wrote and how many
corrections verified against that transcript, and then one `learned:` line per
rule that reached the vault — carrying **your own sentence** back to you as the
evidence. A rule with a quote is a rule mnemo can prove you asked for. If some
pages were held back you'll also see `staged for review: N
(shared/_inbox/reference/)`; if nothing was learned you get a hint saying so
rather than silence.

**4. Type your next prompt about packages.** The rule is already live. It
arrives on the `UserPromptSubmit` hook under the reflex's own
`reflex context:` header, and `/mnemo:why` shows the arithmetic — which rules
were scored, what they scored, and why the winner beat the threshold (or why
nothing fired).

That's the loop. Everything else in this document is that loop with more
knobs.

### What `mnemo learn` does not do

- **It doesn't extract your whole vault.** Stage 2 is scoped with `only=` to
  the briefing stage 1 just wrote. Any other dirty pages — other projects'
  backlogs — wait for the normal end-of-session run rather than being swept
  into LLM calls you didn't ask for.
- **It never opens a PR and never touches the network.** No `gh`, no issues,
  no self-fix branch. The only outbound calls are the LLM calls extraction
  already makes through your existing `claude` CLI.
- **It won't run while another extraction holds the lock.** If the
  `SessionEnd` hook's pass (or another `mnemo learn`) is already running, this
  one stops and says so: *another extraction is already running — it will pick
  up this session's briefing; run `mnemo learn` again in a minute to see what
  it learned.* The condition is benign — that running pass sweeps every dirty
  file, this briefing included.

### GIF storyboard

`docs/assets/loop.gif` is recorded by `tools/demo/loop.tape` against the real
`claude` CLI in a throwaway repo (`tools/demo/README.md` has the procedure and
the log of runs). Four frames, under a minute, no cuts mid-frame (the
`/exit` between frames is not recorded):

| # | On screen | Hold |
|---|-----------|------|
| 1 | `claude` in the demo repo; the user types `never use npm in this repo, always yarn`; Claude acknowledges. | 3s |
| 2 | `/exit`, then `mnemo learn`: the `learned:` line, with `evidence: "never use npm in this repo, always yarn"` — your own sentence, carried back. | 6s |
| 3 | `claude` again; the user types `add the lodash package to the dependencies`; Claude runs `yarn add lodash`, not `npm install`. | 3s |
| 4 | `/exit`, then `mnemo why`: the top entry reads `injected  <slug>`. | 5s |

Frame 4 exists because the injection itself is invisible in the TUI
(`UserPromptSubmit` context is not rendered); what a viewer can see is
Claude's behaviour and the receipt. Frames 2 and 4 are the proof and hold
longest. A run where Claude does not reach for yarn is discarded and logged,
never edited.

## What `mnemo init` actually does

Only relevant for options B and C — the plugin declares all of this itself.

It's idempotent; running it twice is safe. On first run it will:

1. Preflight: Python version, writable vault root, `~/.claude/` accessible.
2. Scaffold the vault tree at `~/mnemo/` (or `--vault-root <path>`).
3. Inject **four** hooks into `~/.claude/settings.json` (with a backup):
   `SessionStart`, `UserPromptSubmit`, `PreToolUse` (matching
   `Bash|Read|Edit|Write|MultiEdit`), and `SessionEnd`.
4. Register the stdio MCP server in `~/.claude.json`.
5. Wire the additive status line composer, preserving any `statusLine` you
   already had.
6. Write the slash commands to `~/.claude/commands/` and the skills to
   `~/.claude/skills/` — the same `/mnemo:*` menu and the same
   `decomposing-for-dispatch` and `mnemo-loop` skills the plugin ships by
   convention. `mnemo doctor` reports a skill that is missing or that Claude
   Code would not index.
7. Mirror existing Claude Code memories from `~/.claude/projects/*/memory/`
   into `bots/<repo>/memory/`.

In `--project` mode, everything lands under `<cwd>/.claude/`, `<cwd>/.mcp.json`,
and `<cwd>/.mnemo/` instead, and both are added to `.gitignore`.

Re-running `mnemo init` reconciles drift without clobbering your edits.

## Your first session

Just use Claude Code normally.

Your per-session trail lands at `~/mnemo/bots/<repo-name>/logs/YYYY-MM-DD.md`,
with `🟢` at session start and `🔴` at session end. Anything Claude saved to
its own memory directory is mirrored into `~/mnemo/bots/<repo-name>/memory/`.

Confirm it's live:

```
/mnemo:status
```

Under the plugin, hook health reads `Hooks (plugin): 4/4`. Under an npm or
pipx install it names the settings file instead, because that's where the
hooks live.

## Where things live

```
~/mnemo/                  your vault
├── HOME.md               dashboard at the top, your notes below
├── bots/<repo>/          per-project capture (logs, memory, briefings)
├── shared/               curated rules — the project brain
│   ├── feedback/         preferences and corrections
│   ├── user/             user-profile facts
│   ├── reference/        pointers to external systems
│   ├── project/          per-repo project context
│   ├── _inbox/           staged for your review: backfilled pages, proposed rewrites
│   └── _archive/         originals kept by reclassify; never read
└── .mnemo/               internal state (indices, telemetry)
```

Edit `HOME.md`'s notes section freely — mnemo only manages the dashboard block
at the top.

## Backfill

A brand-new vault knows nothing, so mnemo has nothing to inject for the first
few weeks — which is when most people give up on it. Backfill fixes that from
history you already have: Claude Code stores every session it has ever run at
`~/.claude/projects/<encoded-cwd>/<session-id>.jsonl`, and mnemo can read them.

### What happens on your first session

Nothing is swept unless you ask. On the first session in a repo that has
harvestable transcripts, mnemo prints one line: how many past sessions are
there and, at most, what reading them would cost in Haiku calls. That line is
the invitation to run `mnemo backfill` yourself (see [Running it
yourself](#running-it-yourself) below); it is shown once per repo and never
spends a call.

If you would rather have the sweep run on its own, opt in before the first
session:

```json
{ "backfill": { "autoOnFirstSession": true } }
```

With that set, the first session after install spawns a background sweep of
**the repo you're sitting in** — newest sessions first, capped at
`backfill.installCap` (20). Each session costs one call to the `claude` CLI you
already have, using `extraction.model` (Haiku by default) and retried once if
it times out. Sessions that touched fewer than `backfill.minFileMutations`
files are skipped without a call.

What comes back is written into `bots/<repo>/memory/` — the same place live
capture writes — and the next extraction turns it into rules, staged for your
review as described next. While those staged rules are the only thing in the
vault, every session start says so — one line naming how many are waiting in
`shared/_inbox/` and what to do with them — and stops saying so the moment you
move or delete them, or any rule goes live.

That is the whole automatic budget: it runs **once per vault**, never for your
other projects, and never again. Everything beyond it is something you type.

The calls go through your existing `claude` CLI on whatever authentication it
already uses. On a Pro/Max subscription that means no per-token charge; on
API-key auth it is billed like any other Haiku call.

### Backfilled pages are always staged for review

This is a guarantee, not a default. A backfilled page is the model's
*reconstruction* of a session that ended weeks ago — not something mnemo
watched happen. So every page it produces is stamped `origin: backfill`, and
every rule extracted from one lands in `shared/_inbox/<type>/`. **Nothing of
backfill origin is ever auto-promoted into `shared/`**, whatever its source
count, and the stamp survives across extraction runs.

Review them the way you'd review a pull request:

```bash
mnemo inbox                      # what's staged for this project, oldest first
mnemo inbox --show <key>         # read one before deciding
mnemo inbox --promote <key>      # keep it: into shared/<type>/, live at once
mnemo inbox --drop <key>         # throw it away: archived, out of the queue
```

Only a promoted page takes part in injection. You do not have to remember to
run this: when pages are staged for the project you just opened, mnemo names
the oldest of them at session start, with the command beside each one.

Backfill also never overwrites an existing memory file — a page you or a live
session wrote always wins over a reconstruction of it.

### Running it yourself

```bash
mnemo backfill                      # this repo, everything not yet harvested
mnemo backfill --all                # every project on the machine
mnemo backfill --project mnemo      # one project by name
mnemo backfill --limit 10           # the 10 most recent of the selection
mnemo backfill --dry-run            # list what it would harvest, write nothing
mnemo backfill --yes                # skip the confirmation prompt
mnemo backfill --retry-failed       # un-retire transcripts that failed 3 times
```

It prints the session count, the projects involved and a rough input-token
estimate, then asks before spending anything. The estimate is measured on the
flattened text actually sent to the model, not on the bytes on disk, but it's
still an estimate: it counts sessions that the mutation threshold may skip
without a call, and it says nothing about output tokens.

**Which sessions get picked:**

- `--project NAME` and `--all` answer the same question, so passing both is an
  error rather than a silent win for one of them. `NAME` is the project name
  mnemo derives from the repo directory — the same name you see under `bots/`
  — not a path. Worktrees collapse into their main checkout.
- With neither flag, the selection is the current repo.
- `--limit` applies to whatever the above selected, newest first.
- `--limit 0` selects nothing, deliberately.

**What it survives:**

- A transcript that fails is recorded and stepped over; the sweep continues.
- Progress is written after every session, so interrupting with `Ctrl-C` and
  rerunning resumes where it stopped. Already-harvested sessions are skipped.
- Three failures retire a transcript for good, until `mnemo backfill
  --retry-failed` clears it.
- A failure of the *machine* rather than of a transcript — no `claude` CLI,
  expired auth, a rate limit — stops the sweep immediately and holds nothing
  against the transcripts it never reached.

Exit codes: `0` done, `1` finished with some sessions failed, `2` aborted on an
environment failure, `130` interrupted. Answering `n` at the prompt, or having
nothing to do, is a normal `0`.

`--dry-run` writes nothing at all — no memory files, no LLM calls, no bookkeeping
— and that holds even beside `--retry-failed`, which under a dry run reports
how many entries it *would* clear and previews the sweep as if it had.

## The loop

Everything below is on by default. To disable a piece, set it to `false` in
`~/mnemo/mnemo.config.json` — see [configuration.md](configuration.md) for the
full key reference.

### Extraction

At every `SessionEnd`, the hook checks whether there are at least
`extraction.auto.minNewMemories` new files since the last run and whether
`minIntervalMinutes` have passed. If so it spawns a detached background
extraction and returns in under 100ms — your session exits normally while
extraction runs.

Extraction shells out to the `claude` CLI you already have. Each run typically
makes 3 calls (one per cluster type) and costs a few cents on API-key auth, or
$0 on a Claude subscription.

**Output splits by source count:**

- **Single-source** pages (one source file, no clustering judgment needed) go
  straight to `shared/<type>/<slug>.md`, tagged `auto-promoted`. mnemo treats
  these as its own and rewrites them when the source changes — as long as you
  haven't edited them.
- **Multi-source** clusters (cross-agent merges, where the model made an
  editorial call) land in `shared/_inbox/<type>/<slug>.md` tagged
  `needs-review`. Review before promoting.

**Promoting is a move, and `mnemo inbox --promote <key>` is the move.** It
puts the page in `shared/<type>/`, rebuilds the indexes so the rule is live
now rather than at your next session, and tells the extractor it was promoted
— which a hand `mv` does not, leaving the next extraction to stage an update
proposal for a source that never changed. The plain `mv` still works. Leave
the `needs-review` tag alone if you like; **location** is what decides whether
a rule is a draft, not the tag. (Before v0.18 the tag also hid the page, which quietly made promotion
a no-op. See [troubleshooting.md](troubleshooting.md).)

**Your edits win.** If you edit an auto-promoted page and its source later
changes, the new output is written as `shared/_inbox/<type>/<slug>.proposed.md`
rather than overwriting your file.

### Briefings

At every `SessionEnd`, mnemo writes a per-session briefing into
`bots/<repo>/briefings/sessions/`. Briefings are the dense input that feeds the
next extraction — the difference between capturing ~1 file/day and capturing
every meaningful decision.

At the next `SessionStart` in that repo, the session gets an index of the ten
newest briefings — each one's date and `## TL;DR`, newest first — so it can
see where recent work stopped and read the one it needs in full.
`briefings.sessionStart` switches it (`index`, `last`, `none`; see
[configuration.md](configuration.md)).

### Injection

At `SessionStart`, mnemo emits a compact topic list into Claude's
`additionalContext`, telling it to call the MCP tools when a task matches a
known topic. Topics are filtered to the current project by default.

The MCP tools — `list_rules_by_topic`, `read_mnemo_rule`, `get_mnemo_topics` —
are always available; this flag only controls whether Claude is *told about*
them at session start. All three default to `scope="project"`; pass
`scope="vault"` for cross-project lookups.

### Reflex

On every prompt, mnemo runs BM25F retrieval over its rule index and injects
the most relevant rule inline — plus the runner-up when it is nearly as good —
only when it clears an absolute score floor and a term-overlap check. (A
relative-gap gate that demanded one clear winner is still configurable, but
off by default: a near-tie means two rules apply, #332.) The floor scales
with the vault's size, so the first rule you learn can fire on the next
prompt instead of waiting for the vault to grow. Fail-open: any error means
the prompt passes through untouched.

### Enforcement and enrichment

At `PreToolUse`, a `Bash` command matching a rule you marked as a guardrail is
blocked outright. When a `Read`, `Edit` or `Write` touches a file a rule's
`activates_on.path_globs` names — a repo-relative path such as
`prisma/schema.prisma` or `**/screens/HomeScreen.tsx` — that rule's body is
surfaced as context, once per rule per session. Globs that name an area
(`src/app/**`, `**/*.ts`) do not fire here: an area is what the prompt-time
reflex is for, and a note on every `.ts` file would be noise.

## Autopilot

Between sessions, mnemo keeps its own brain in shape — rebuilding indices,
sweeping dead rules, and calibrating how often rules get injected against your
own hit/miss log. Nothing runs on the prompt path, and all of it is local.

It opens GitHub issues or pull requests only if you set
`autopilot.network.enabled` to `true` — see
[configuration.md](configuration.md#autopilot--what-may-leave-the-machine).

Control it with `mnemo autopilot {status,pause,off,on}`.

## Taking your rules with you

```bash
mnemo export                      # → .claude/rules/mnemo.md
mnemo export --target claude-md   # managed block inside CLAUDE.md instead
mnemo export --host cursor        # → .cursor/rules/mnemo.mdc
mnemo export --host codex         # managed block inside AGENTS.md
mnemo export --dry-run            # print the block, touch nothing
mnemo export --limit 10           # keep the ten most-sourced rules
mnemo export --full               # whole rule bodies, not just the lead sentence
mnemo export --remove             # delete the file / strip the block
```

What goes in: `feedback` and `user` rules attributed to this repo, plus
universal ones, most-sourced first. `reference` pages stay out unless you
pass `--all-types`. Each rule is written as its lead sentence — the line
before the `**Why:**` / `**How to apply:**` sections — plus the sentence you
said as `> you said: "…"`; the block opens with a note pointing the tool at
the `read_mnemo_rule` MCP tool for the rest. That keeps a real project's
block under 3,000 tokens where the whole bodies ran to 6,000–7,000, and the
block rides on every prompt. Pass `--full` for the whole bodies. User-profile
pages (`type: user`) are included too and can carry names or emails — export
tells you when one is in the block; pass `--types feedback` to leave them
out. When the block would load more than about 4,000 tokens on every prompt,
export says so on stderr and suggests a `--limit` (or dropping `--full`).

The block sits between `<!-- mnemo:start` and `<!-- mnemo:end -->`; anything
outside the markers in CLAUDE.md or AGENTS.md is never touched, and export
refuses to write if it finds a half-deleted or duplicated block. Re-running
regenerates the block; nothing flows back from the file into the vault.

Once a rule is in `.claude/rules/mnemo.md`, the reflex still ranks it but
does not inject it again — Claude Code is already loading it — and
`mnemo why` lists it as `exported`. `mnemo status` shows
`Export: N rules → … (up to date)` or how many rules differ from the vault
since you last exported.

### Cursor and Codex

```bash
mnemo init --host cursor          # ~/.cursor/mcp.json + .cursor/rules/mnemo.mdc
mnemo init --host cursor --project   # <repo>/.cursor/mcp.json instead of the global file
mnemo init --host codex           # runs `codex mcp add mnemo …` + AGENTS.md block
mnemo uninstall --host cursor     # removes only that MCP registration
```

What you get in those tools is the two halves that do not need a hook: the
MCP tools (`list_rules_by_topic`, `read_mnemo_rule`) and the rules file
`mnemo export` writes, loaded by the tool itself. What you do not get is
learning — mnemo reads Claude Code transcripts, not Cursor's or Codex's — so
correct Claude in Claude Code, run `mnemo learn`, then
`mnemo export --host cursor` (or `codex`) to refresh the file.

Codex has no per-project MCP config, so `--project` is refused there. If the
`codex` binary is not on your PATH, `init` prints the `[mcp_servers.mnemo]`
table to paste into `~/.codex/config.toml`. `mnemo status` lists the hosts it
finds registered; `mnemo doctor` checks that each registration points at a
command that still exists.

## Syncing between your own machines

One vault, used from two machines of yours, through a private git remote you
already have. It is off until you type it: a vault that never ran
`mnemo sync init` or `mnemo sync join` behaves exactly as it did, and no hook
calls it. Once it is on, the hooks pull before a session starts and push
what a session wrote — [what they do](#what-the-hooks-do-once-sync-is-on).

```bash
# on the machine that owns the vault
mnemo sync init git@github.com:you/my-vault.git

# on the other machine
mnemo sync join git@github.com:you/my-vault.git

# on either, whenever you want the two to agree
mnemo sync pull
mnemo sync push
mnemo sync status          # --json for a program
```

`init` makes the vault a git work tree, records this machine as the
**primary**, and makes the first push. Running it again is safe. `join`
fetches the hub into place on another machine, which becomes a **satellite**.
A vault already there is moved to `<vault>.pre-sync-<timestamp>` — never
deleted — and the command says where it went.

### What leaves the machine, and where it goes

It goes to the remote you named, and nowhere else. mnemo runs your machine's
own `git` and stores no credential: whatever already lets you `git push` to
that remote (an SSH key, a credential helper) is what answers it. Make the
remote **private** — it will hold your rules and your session briefings.

What is committed and pushed:

- `shared/` — your live rule pages — including `shared/_inbox/`, the pages
  staged for review;
- `bots/<repo>/briefings/` — one briefing per session;
- `bots/<repo>/memory/` — mnemo's copy of Claude Code's per-project memory;
- `.mnemo/extraction-state.json` — what extraction has already read;
- `HOME.md`;
- three small files of sync's own under `.mnemo/sync/`: which machine is the
  primary, the format version, and the config seed described below.

What never is:

- `shared/_archive/`, the rest of `.mnemo/` (indexes, telemetry, measurement
  output, every `*.jsonl` log), `bots/<repo>/logs/`, `.obsidian/`;
- `mnemo.config.json`, backups (`*.bak*`) and `.errors.log`;
- anything else at the top of the vault;
- agent directories left by test runs and probes — a name starting `bg-`,
  `claude-jobs-` or `claude-tmp-`, a numeric uid followed by `--`, or
  `pytest-of-` or `scratchpad` anywhere in it. They stay on disk; nothing is
  deleted from the vault.

Claude Code's own memory and your transcripts are not in the vault and do not
travel. The hub keeps every version it was ever pushed, like any git remote.

**Nothing is pushed while it holds a secret shape.** Before every push the
files about to be published are scanned for the shapes `mnemo redact` knows
(API keys, tokens, JWTs, private keys, passwords in URLs and beside a label).
A hit refuses the whole push and names the file and the kind, never the value;
`mnemo sync status` shows it until it clears. `mnemo redact --apply` rewrites
pages and briefings. A file under `bots/<repo>/memory/` is a copy of Claude
Code's memory, redacted on the way in; one it still flags is from before that
redaction, and the next session start rewrites it.

### The config does not travel

`mnemo.config.json` names this machine's vault and may name its paths and
keys, so it is never committed. The primary publishes a **seed** instead —
every key of its config except `vaultRoot`, `sync.machineId`, any value that
is a machine path, and anything shaped like a secret. `join` writes the new
machine's config from that seed once. After that the two configs are
independent: changing one does not change the other.

### Two machines, one writer per file

A machine is the primary only while its own id matches the one the vault
records; the id is the sanitised hostname unless you set `sync.machineId`,
and `init` and `join` write the id they used into that machine's config so a
hostname that changes with the network cannot change the role. Nothing
changes the primary after `init`.

`pull` never leaves the vault conflicted and never asks you anything. When
the same file changed on both sides, **the primary's version wins on every
machine**. The version that lost is kept on the machine it came from, under
`shared/_archive/sync-losers/<timestamp>/`, and counted in `status`. A pull
that changed `shared/` rebuilds the indexes recall reads.

`push` commits what changed and pushes it; when the hub moved first it pulls
and tries again, a bounded number of times. Having nothing to push is not an
error. A hub that cannot be reached leaves the vault exactly as it was, and
the command says so.

Line endings are never converted, on any platform: a page's bytes are what
extraction hashed, and a converted page would look changed and be extracted
again. A hub written by a newer mnemo, in a format this one does not know, is
neither pulled nor pushed until you upgrade. A second `mnemo sync` while one
is running returns "busy" and touches nothing.

Every pull and push leaves one row — time, outcome, duration, and what ran
it (`cli`, `session_start`, `session_end`) — in `.mnemo/sync-log.jsonl`,
which stays on the machine.

### What the hooks do once sync is on

Nothing, while sync is off. Once a vault has run `init` or `join`:

- **SessionStart pulls before it builds what it injects.** It gives the pull
  at most 3 seconds of wall time and runs one at most once per 5 minutes per
  vault; past the bound, offline, or inside those 5 minutes, it injects from
  the vault as it is. A pull that did not finish in time completes on its
  own, in its own process, and the next session start sees it. A resume
  storm pulls once, and a dispatched child never pulls: its parent did.
- **A pull that changed `shared/` rebuilds the reflex index**, in that same
  process rather than in the hook. The first prompts of a session that
  arrived during a slow pull may be answered from the previous index; the
  pages themselves are already in place.
- **On the primary, a pull that brought briefings it had not seen schedules
  an extraction**, detached, behind the same debounce and lock SessionEnd
  uses — so a week of sessions on the satellite becomes rules the next time
  the primary starts a session.
- **The workers push when they finish writing**: the detached briefing after
  it writes the briefing, the extraction after it writes pages and state.
  SessionStart's deferred work pushes whatever an earlier run left unpushed —
  a briefing written while the machine was offline goes at the next start.
- **A sync that fails never fails a hook** and never holds one past the
  bound. An unreachable hub is an outcome, in `mnemo sync status` and the
  sync log; only an exception is logged to `.errors.log`, under the hook's
  own name (`session_start.sync_pull`, `session_start.sync_push`,
  `briefing.sync_push`, `extract.sync_push`), where `doctor` groups it with
  the hook's other errors.
- **`MNEMO_HOOKS_OFF` stops sync from the hooks** as it stops everything
  else they do.

### A satellite writes only its own briefings

The rule that keeps two machines from ever needing a merge is one writer per
path. The **primary** does everything it does today. A **satellite** reads the
whole vault and adds only its own sessions' briefings — one file per session,
so two machines never write the same one — and the primary extracts from
them. On a satellite, nothing automatic adds, changes or deletes any other
tracked file: not extraction (`mnemo extract` there says so and does
nothing), not the memory mirror, not the weekly briefing prune, not inbox
apply and expiry, not auto-retire, not a vault migration, not the install
backfill, not the `HOME.md` dashboard, and not the autopilot's hook-driven
jobs. A command you type on a satellite to change a rule — `mnemo fix`,
`mnemo inbox --promote`, `mnemo disable-rule` — still works, and a live page
it changes under `shared/` travels.

Every briefing written once sync is on says where it was written: its
frontmatter carries `machine: <id>`, the id `mnemo sync status` shows.

**A satellite cannot take anything away from the primary.** Its push carries
additions and changes only, and only its own briefings and live pages under
`shared/`: never a deletion, and never `.mnemo/extraction-state.json`,
`HOME.md`, `bots/<repo>/memory/`, `shared/_inbox/` or sync's own records. A
tracked file that went missing on a satellite, or was changed in one of
those places, comes back from the hub at its next pull (`status` counts it
as restored). The primary refuses the same things when they arrive in a
commit it did not make — a deletion, a change outside briefings and live
pages — so an older or damaged satellite cannot do it either; its next push
puts the hub right. The role itself is read from the hub's record, not the
local file, so a satellite cannot promote itself by editing one.

### How far this machine is from the hub

Sync is allowed to fall behind — a machine sleeps before its briefing worker
finishes, a pull runs out of its time, a push is refused over a secret shape
— but never silently. With sync on, `mnemo doctor` prints one row for each
thing that can be wrong, and nothing at all with sync off:

- whether the hub answers, asked once with a 3 s bound;
- this machine's role and id, and which machine is the primary;
- commits ahead and behind as of the last fetch, and how many tracked files
  are waiting to be pushed;
- when the last successful pull and push were, a warning when either is older
  than a day, and the last error if one is standing;
- pushes the secret gate refused, with the file and the kind of shape;
- conflicts resolved in the primary's favour, and the directory the losing
  versions were kept under;
- a hub written in a format this mnemo does not know.

The statusline shows one short segment in the same situations and nothing in
step: `sync 3↑` while three tracked files wait to be pushed, `sync 2 d
behind` when the last pull is older than a day, both when both. The count of
waiting files is kept for two minutes between renders and dropped by every
pull and push, so a vault just pushed reads as in step on the next render.

### The four bars

#641 set four numbers for sync to be judged by, read after 14 days on two
machines. `tools/measure_sync.py` prints each with a verdict:

```bash
PYTHONPATH=src python3 tools/measure_sync.py --cwd ~/github/app          # text
PYTHONPATH=src python3 tools/measure_sync.py --cwd ~/github/app --json   # for a program
```

1. **Parity identical.** The tool digests what SessionStart would inject for
   the repository — the topic menu and the briefing block, built by the hook's
   own code with its telemetry off — after replacing this machine's paths, and
   prints the digest next to the commit the work tree stands on. Run it on
   both machines at the same commit (`mnemo sync pull` on each, `pending
   files 0`), then pass one machine's digest to the other as
   `--other-digest`: the bar passes when they are the same. A different digest
   at the same commit means one machine injects something the other does not.
2. **Push lag p95 ≤ 5 min while the machine stays awake.** For every briefing
   this machine pushed: from the file's last write to the commit that carried
   it. The report shows the spread over all of them and over the ones a worker
   pushed; the ones whose push ran at a later SessionStart are the "waited"
   count — the machine slept, or the session ended before its worker pushed —
   and the bar is judged without them. A push row with no trigger recorded is
   counted as unknown and judged as awake.
3. **SessionStart with sync on at p50 ≤ 1.5 s and p95 ≤ 5 s.** Read from
   `tools/measure_hook_durations.py` over the transcripts since the first row
   of this machine's sync log — the same attachments and the same percentiles
   that tool reports.
4. **0 conflicts left unresolved.** Counted on disk, not assumed: unmerged
   index entries and tracked files holding conflict markers. Resolved
   conflicts are listed beside it, with the losing versions' directory.

Briefings another machine wrote are not in this machine's push lag: their
write time is only known where they were written, so run the tool on each
machine. Every report ends with the provenance #595 requires.

## Observing and debugging

```bash
mnemo status    # vault state, hook health, last auto-run, currently-running state
mnemo why       # the reflex's last decisions: what fired, what stayed silent, and why
mnemo replay    # replay your transcripts: how often an earlier session's rule would have fired
mnemo doctor    # full diagnostic: statusLine drift, stale locks, recent failures
mnemo extract   # manual extraction (also rebuilds the HOME dashboard)
mnemo fix       # reset the extraction circuit breaker after repeated failures
```

`mnemo status` and `mnemo doctor` also have slash forms under the plugin
(`/mnemo:status`, `/mnemo:doctor`); `open`, `fix` and `extract` are CLI-only.

`mnemo why` (or `/mnemo:why`) prints the reflex's last decisions with their
arithmetic — what was scored, what won, and what a silent one needed and did
not reach:

```
09:41:24  injected  mnemo-1.0-roadmap (6.84)
          ahead of  recall-degrades-with-topic-size (3.45)

09:30:07  silent    recall-degrades-with-topic-size led at 1.21, under the 2.00 floor
                    — nothing scored well enough to be worth saying
                    recall-degrades-with-topic-size  1.21
                    mnemo-1.0-roadmap                0.85
```

Detailed errors land in `~/mnemo/.errors.log` under `where=extract.bg.*`. If
`mnemo doctor` warns about `statusLine` drift, you hand-edited
`~/.claude/settings.json` after `mnemo init` — re-run it to reconcile.

Manual extraction flags:

```bash
mnemo extract --dry-run   # show what would run without calling the LLM
mnemo extract --force     # reprocess entries previously dismissed or promoted
```

## The dispatch loop

Once the vault holds something, the other half of mnemo is spending it: a
session fans out into background children, a queue says which child needs
you, a delivery pushes each finished one and opens its PR, and a landing
merges a contract's pieces in the order their signatures require. The
children run under the same hooks the parent does, and a worktree resolves to
the repo it was cut from, so a child sees the repo's rules exactly as you do:
what you taught mnemo in the parent is already injected into the children.

Four commands, in order: `dispatch` → `sessions` → `deliver` → `land`. Only
`dispatch` has a slash form. The other three are CLI-only, because the queue
is designed never to reach a session's context
([why](#it-never-reaches-claude)).

### Issue form

```bash
mnemo dispatch 197 198          # or /mnemo:dispatch 197 198, inside a session
mnemo dispatch 197 --dry-run    # the worktree and branch per child; nothing spawned
```

Each issue gets one background `claude` session in a fresh git worktree at
`<repo>-wt-<issue>` beside the repo, on branch `fix/issue-<issue>`:

```
#197  a41c8e2f  /Users/you/github/app-wt-197
#198  13b6f4f3  /Users/you/github/app-wt-198

  queue:  mnemo sessions
  attach: claude attach a41c8e2f
```

Run from inside a session (`/mnemo:dispatch`, or the model calling `mnemo
dispatch` itself), the output ends with a note addressed to that session: the
children are detached, so it reports the ids and stops instead of polling
them. The queue is yours.

When a child exits, mnemo posts a notice into the session that dispatched it,
if that session is still open (`dispatch.notifyParent`, on by default). The
notice is a report card, read from git, `gh` and the child's transcript at the
moment it stops:

```
<mnemo-child-finished id="a41c8e2f" state="ci-running">
a41c8e2f finished (app#197). mnemo is reporting a dispatched child's exit; this is not your user speaking.
- PR #212 open, ready for review, +140 −12 in 4 files — https://github.com/you/app/pull/212
- checks: 3 pass, 6 pending; mnemo will post again when they settle (watching up to 30 min)
- tree: clean, pushed
- closing report, the child's own words (mnemo did not check them):
  > …
```

`state` is one of `ready` (open, not a draft, every check passed), `ci-red`,
`ci-running`, `draft`, `unpublished` (the tree holds work the PR lacks, or
there is no PR for commits that exist), `no-change`, `merged`, `closed` or
`unknown` — a name for the facts, never a verdict on the change. While checks
are running a detached reporter polls them every 30 s and posts once more when
they settle, naming any that failed; it stops early if the session exits, and
gives up after `dispatch.watchChecksMinutes` (30; `0` sends the card alone).
Each notice is logged to `.mnemo/child-reports.jsonl`, and so is each one
that was not delivered, with `delivered: false`, a `reason` and an entry in
`.errors.log`, so a quiet parent can be told apart from a lost report. Nothing reaches the
session when a child *blocks*: that is still the queue's to show.

A child's PR can still need something after the child has stopped: a check
goes red, a reviewer comments, the base moves and the PR conflicts. For a
child granted `push`, mnemo follows its PR (`dispatch.followPR`, on by
default) and, when one of those happens, wakes the child in its own session
with a note naming the event — `claude --bg --resume`, the same channel that
wakes a rate-limited child. The child keeps its conversation, its tree and its
opening prompt, which is still the only thing that says what it may publish;
the note grants nothing, and tells it never to force-push and to bring the
base in with a merge. A review counts only from an owner, member or
collaborator, and only once it was written after the child stopped. mnemo
leaves the PR alone, and posts a `follow-stopped` notice to the dispatching
session instead, when the branch on GitHub has commits the child's tree does
not (somebody else pushed), when the tree is gone or dirty, or when the child
is still running or blocked — a rate-limited child is `mnemo resume`'s. It
wakes a child at most `dispatch.followPR.attempts` times (2) within
`dispatch.followPR.hours` of its first stop (24); a PR still red after that
comes back to you the same way. Every wake is also a notice to the parent and
a line in the day log, and the ledger is `.mnemo/pr-follow.json`.

The same watcher can merge the PR, in the repositories you name. It is off
until you list them in mnemo's config:

```json
{ "dispatch": { "autoMerge": { "repos": ["you/app"] } } }
```

With that, a followed child's PR is merged on the first poll (every five
minutes) that finds it open, not a draft, `MERGEABLE` and with every reported
check passed — at least one, read check by check; a skipped, cancelled or
pending check is not a pass, and a repository with no CI gets no automatic
merge. mnemo reads the PR once more right before merging and runs
`gh pr merge --squash --match-head-commit <the head it read>`, the method
`mnemo land` defaults to, never with `--admin` or `--auto`. If `gh` refuses —
branch protection, a race — the dispatching session gets a
`follow-merge-refused` notice with `gh`'s own words, and that head is not
tried again. After a merge the PR is read again, and the `follow-merged`
notice says "merged" only when GitHub says `MERGED`.

It never merges a twin's PR, or any PR while another open PR targets the same
issue; a contract piece (`mnemo land` owns the order); a PR whose head is not
the child's `HEAD`, or whose tree is dirty or gone; a PR with a comment or an
asking review from an owner, member or collaborator that the child has not
answered, or with changes still requested; or a PR whose child is running or
blocked. Each of those is a `follow-merge-held` notice, once, and the PR stays
followed. Red checks and conflicts still wake the child first, inside the same
bounds.

The switch is yours alone. It is read from mnemo's config file on every pass,
never from a config inside a dispatched worktree (the branch being merged
could carry one), and no `mnemo dispatch` flag sets it: `--may merge` is still
refused, the child's prompt still says "Do not merge", and `--may none` or
`--read-only` still withholds everything — a child that may not push is not
followed, so nothing of its is merged. `mnemo sessions` lists the PRs mnemo
will merge and the ones it merged; the ledger records `merged_by`, so a merge
mnemo made is told apart from one you made, and
`tools/measure_merge_wait.py` reports the wait and who merged per repository.

This is not a merge queue. Two PRs that are each green on their own can break
together, and nothing here tests the combination: the base branch's own CI
run after the merge is where that shows. Make the checks you rely on
*required* on the base branch, so GitHub itself refuses a merge they have not
passed.

Once a child's PR has merged, mnemo removes its worktree and deletes its
branch (`dispatch.removeMergedTrees`, on by default). A session start spawns
the sweep in the background, at most every half hour per repo, so it works for
any child, whether or not it was granted `push` or its SessionEnd ran. The
tree must pass these checks first. The child must be `stopped` and quiet for
15 minutes, never `working`, `done` or blocked. No process may be working in
the tree. The tree must be clean, with nothing unpushed and nothing the merged
PR lacks. The branch goes with `git branch -d`, never `-D`. A tree that still
holds work is kept, and the day log and the dispatching session are told why,
once. A losing twin has no PR, so its tree is left for you. Run
`mnemo tree-sweep` in a repo to sweep it now and see what happened to each
tree.

That note corrects one seam. The rest of the loop — which verbs a session may
run itself, which are yours, what a socket message from another session is
worth, and that the SessionStart briefing is the last session and not a task —
is in the `mnemo-loop` skill, which any session loads on demand ("how does
mnemo's loop work for me?"). It is a skill and not injected context precisely
so it costs nothing on the sessions that never dispatch anything.

The child's opening prompt is the issue body, the worktree, and three scope
limits: no merge or push without asking, no files outside what the issue
needs, the full suite before claiming done. It carries no preferred solution,
deliberately — a prompt that prescribes an approach can override a correct
refusal, and the one time a child here was handed one it refused and was right
(#187). Write the issue, not the instructions.

A worktree that already exists is refused rather than reused, because it may
hold another session's uncommitted work; anything dispatch created is removed
if a later step fails, so a bad issue number never strands the others. The
queue labels each child by its issue, recovered from the worktree path.

### Contract form

A feature is not issues yet, and nobody files four issues to build one. Ask
any session to "decompose this for dispatch": the `decomposing-for-dispatch`
skill (shipped by the plugin and by `mnemo init` alike) reads the conversation
and writes a **contract** to `docs/superpowers/contracts/<date>-<feature>.md` —
the pieces, the files each may change, the literal signatures each `exposes`,
and the ones it `consumes` from other pieces. Then it stops; dispatching is
your decision.

```bash
mnemo dispatch --contract --example                        # the format, commented and parseable
mnemo dispatch --contract docs/superpowers/contracts/f.md --dry-run
mnemo dispatch --contract docs/superpowers/contracts/f.md
```

```
label-column  feat/queue-followups/label-column  /Users/you/github/app-wt-c-label-column
sessions-docs  feat/queue-followups/sessions-docs  /Users/you/github/app-wt-c-sessions-docs
```

One child per piece, at `<repo>-wt-c-<slug>` on `feat/<feature>/<slug>`. A
piece's prompt is its boundary — the files it may touch, the signatures it
must deliver, the signatures it may assume exist — and nothing about how. A
`consumes` may name something that does not exist yet, because the piece
delivering it is being written at the same moment: the child writes against
the signature and the merge resolves it. That is why `exposes` must be a
literal signature, and why dispatch is a flat fan-out and not a scheduler.

`verdict: sequential` is a real answer — the work does not divide — and it is
refused rather than dispatched. So is a contract naming an unknown piece, a
duplicate or unaddressable slug, a piece with no files, or a piece consuming
from itself, all before any worktree exists.

### Choosing the model

A child runs on whatever `~/.claude/settings.json` resolves to unless you say
otherwise. That is one price for every kind of work: the child that designs a
decomposition and the child that sweeps an encoding fix across 44 call sites
cost the same.

```bash
mnemo dispatch 255 246 --model haiku     # both children, one model
mnemo dispatch 244 --model opus          # this one needs the judgement
```

The flag takes what `claude --model` takes — an alias (`haiku`, `sonnet`,
`opus`) or a full id. mnemo does not keep a list of valid models: Claude Code
owns that vocabulary, and an unknown id fails in the child's own startup where
the error names the real one.

A contract piece may carry its own, which wins over the flag — the contract
was written and reviewed knowing what each piece is, and a blanket from the
command line should not silently re-price it:

```markdown
## storage

- **files:** src/app/storage.py, tests/unit/test_storage.py
- **exposes:** `load(key) -> Record | None`
- **model:** haiku
```

`--dry-run` prints what each child would get, per piece, before anything is
spent. Afterwards `mnemo session <short_id>` names the model a child is on,
and `mnemo sessions` ends with one line naming the models in play across the
whole queue — a footer rather than a column, because the same id repeated on
every row would cost 20 characters of width to say nothing.

### Choosing the effort

`--effort` sets how hard every child reasons, independently of the model:

```bash
mnemo dispatch 255 --effort low             # mechanical sweep
mnemo dispatch 244 --model opus --effort max
```

Unlike models, the levels are a closed list — `low`, `medium`, `high`,
`xhigh`, `max` — and mnemo checks it before anything is spawned. That is on
purpose: Claude Code does not fail on an unknown level, it warns and runs the
default, so a typo would quietly give you a child on the effort you did not
ask for. Omit the flag and no `--effort` is sent at all; the child runs at its
default.

A contract piece may name its own with `- **effort:** high`, which wins over
the flag exactly as `model:` does. `mnemo session <short_id>` shows
`esforço <level>` for a child that was given one, `mnemo sessions` adds an
`esforço:` footer once any child in the queue has one, and
`mnemo sessions --json` carries an `effort` field. `null` there means the
child runs at the default, not that the value could not be read: Claude Code
records an effort only when one was passed.

mnemo does not choose the effort for you. Whether effort changes what a child
delivers has not been measured yet, and a wrong heuristic here costs money on
every child.

### Giving children an advisor

Claude Code's advisor tool lets a session on one model consult a stronger one
mid-turn. `--advisor` gives it to every child of a dispatch, and it is off
unless you name it:

```bash
mnemo dispatch 255 --model sonnet --advisor opus
```

What it sends: `--advisor opus` on the child's `claude --bg` command line,
right after `--model`, and a paragraph in the child's prompt that says when
to consult it. Leave the flag off and the command, the child's settings file
and its prompt are byte for byte what they were.

The paragraph is there because a child left to decide does not call: the
first four advised children (#818) had the tool and Claude Code's own advice
on it, and none of them made a single call. So the prompt names three
checkpoints:

- before settling its plan: after exploring, before its first edit;
- after hitting the same error twice;
- before declaring the work done: on the finished diff, once committed, before
  its closing report.

The call takes no input — the advisor reads the whole conversation — so the
child is told to write out first what it decided and why, what it ruled out,
and the evidence. If the advisor disagrees, the child resolves that before
going on. Its closing report ends on a paragraph starting `Advisor:` that
says how many times it consulted and what changed because of it: the advice
itself comes back encrypted, so the transcript shows that a call was made and
what it cost (an `advisor_message` entry under the response's
`usage.iterations`), never what the advisor said. A read-only child is given
the same checkpoints for a finding.

What it costs: each call sends the child's whole conversation to the
advisor, uncached, at the advisor's price. A lean child's first call reads
about 52,000 tokens, and each later call reads everything since, so a call
late in a long session costs more than an early one. Measured on #832's
check: a Sonnet child with an Opus advisor on a small issue (13 minutes)
consulted once, on its finished diff. That call read 65,752 tokens and wrote
8,670, which is $0.44 at list price and 53% of the child's $0.83. The
paragraph asks for calls but cannot force one. That child skipped the
checkpoint before its first edit, and said so in its `Advisor:` paragraph.
Nothing caps the calls; the paragraph asks for these points and "not after
every step". The advisor is an experimental Claude Code feature and
Anthropic-API only.

The value is one model token — an alias (`opus`, `fable`, `sonnet`) or a full
id — and the advisor must rank at or above the child's model. Claude Code
does not refuse a weaker one: it starts the child without the advisor and
says nothing. So mnemo refuses the pairs it can prove are inverted, the
aliases in the wrong order (`--model opus --advisor sonnet`), before anything
spawns. A full id is not ranked, because the pairing table has exceptions
(an Opus 4.8 child takes a Sonnet 5.5 advisor; an Opus 5.5 child does not). A
Grok child has no advisor, so `--advisor` with `--agent grok` is refused.

A contract piece may name its own with `- **advisor:** opus`, which wins over
the flag the way `model:` does. `--dry-run` shows each child's pairing as
`[sonnet, advisor opus]`. `mnemo session <short_id>` shows `advisor opus`,
and `mnemo sessions --json` has an `advisor` field. That field holds what the
child was given, which is not always what it used: a child whose advisor was
dropped still lists the flag.

mnemo does not recommend an advisor yet. The case for one is cost: a Sonnet
child consulting Opus might deliver what an Opus child delivers for less. That
is measured, not assumed. `--twins` with `--advisor` runs one issue as two
blind arms: one twin on `--model` consulting the advisor, and one on the
advisor's model alone. Their prompts differ by the advisor's paragraph and
by nothing else, and each arm's prompt sha256 is recorded with the pair. So
the arms differ by model, advisor and that paragraph. `mnemo twins show` cuts
the `Advisor:` account, and any other line that names the advisor, from both
twins' closing reports alike, since it would tell you which arm you are
reading; the diffs are shown as they are.

```bash
mnemo dispatch 812 --twins --model sonnet --advisor opus
mnemo twins show <pair>            # read both blind
mnemo twins prefer <pair> A|B|tie  # then the arms are revealed
PYTHONPATH=src python3 tools/measure_advisor_pairs.py
```

The readout prints, per pair and in total, which arm you preferred, each
arm's tokens and API-price cost (the advisor's calls priced at its own rate),
its wall-clock time, how many advisor calls the advised twin made, and what
share of that twin's cost they were. It then gives a verdict against a bar
written down before the first pair: the advised arm preferred or tied in at
least 70% of at least six pairs, then better on cost or speed and no more
than 15% worse on the other. A pair whose advised twin never called its
advisor is listed apart, because it measured the cheaper model alone; #818's
first four pairs are there, marked as dispatched before the paragraph
existed. So is a twin that stopped on a rate limit, which is left out of the
speed figures because that time measures the account.

One thing to keep out of the way while the pairs run: `/advisor` saves your
choice as `advisorModel` in your user settings, and a child of a session in
bypass mode reads user settings, because Claude Code requires it for bypass
(see "A child runs in your session's permission class" below). A twin's own
`--advisor` wins over that setting, but the twin meant to run alone would
inherit it. The readout flags such a pair ("the alone twin called an advisor
too"). Clear the setting with `/advisor off` before dispatching the pairs.

### Saying up front what a child may publish

Ungranted, a child that finishes stops to ask "may I push / open a PR?", and
an answer sent later through `SendMessage` or mnemo-desktop cannot approve it:
Claude Code frames every such message as another session's, never as yours.
The one message a child reads as yours is the prompt `mnemo dispatch` wrote,
so that is where the permission goes:

```bash
mnemo dispatch 255 --may push      # push its branch once the suite passes
mnemo dispatch 246 --may pr        # push, and open the pull request itself
mnemo dispatch 244 --may none      # publish nothing; `mnemo deliver` does it
```

`pr` implies `push`. The child is told it may do exactly that once its full
suite passes, on its own branch, never force-pushing — and not to ask again.
`merge` is refused: a child never merges. You do, `mnemo land` does, or — where
you turned `dispatch.autoMerge` on — mnemo's own watcher does (see above).

`--may` defaults to `pr`. Use `--may none` for work that should not become a
branch at all — an exploratory spike, or anything you want to read before it
is published. That restores the prompt dispatch always sent, word for word,
and `mnemo deliver` publishes instead. The default is the command line's
alone: every library entry point still grants nothing when it is told nothing.

A contract piece may carry its own `- **may:** pr`, which wins over the flag
the way `model:` does; `- **may:** none` withholds from that piece what the
flag gave the rest. `--dry-run` prints each child's grant, `mnemo sessions`
ends with a `publicam sem perguntar:` line naming the running children that
hold one, and `mnemo sessions --json` carries it on every row as `may`
(`["push", "pr"]`, or `[]`).

### How a child ends

A child ends itself: it writes its closing report, asks `git` whether there
is anything to publish — a clean tree on its own branch, at least one commit
ahead of the base — publishes it when there is, and then stops. The order is
the point. The report reaches the transcript before the stop, and the stop
matters beyond tidiness: only a stopped session fires `SessionEnd`, and that
is where the child's briefing is written. A child left running holds a few
hundred megabytes and leaves no memory behind.

The grant decides only how it publishes. With `--may pr` it pushes and opens
the pull request; with `--may push` it pushes and leaves the PR to you; with
`--may none` it says in its report that there is something to deliver and
leaves it for `mnemo deliver`. The report and the stop do not depend on the
grant — a child that refused the task has nothing to publish and its
reasoning is the most valuable briefing in the system, because no diff
carries it.

If a child finishes without stopping itself, `mnemo deliver --stop-done`
stops every finished child in this repo's dispatch worktrees, whether or not
it delivered anything:

```bash
mnemo deliver --stop-done
```

It publishes nothing and approves nothing, so it is not an `--all` in
disguise; naming ids or `--review` alongside it is refused, because each of
those is a different command.

### A child runs below your CPU priority

On Windows a dispatched child lowers its own session to below-normal CPU
priority as it starts, and again when it is woken. Every process it starts
afterwards inherits that priority: its test suites, builds and dev servers.
A suite that runs one worker per core then takes the CPU only when you leave
it idle, and the desktop you dispatch and message from stays responsive. The
`claude` daemon and its pty host are left at normal priority, because your
own `claude --bg` sessions share them.

The session is found by its id in Claude Code's own registry
(`~/.claude/sessions/`), and only a background session is lowered.
Interactive sessions are never touched, and that includes one where you
`claude --resume` a child yourself.

To run children at your own priority, set `dispatch.childPriority` to
`"normal"` in `mnemo.config.json`. The hook reads it each time, so the
setting also holds for children dispatched before you changed it, the next
time they are woken. A failure to lower is logged to the vault's
`.errors.log` as `child_priority.lower` and does not pause the hooks.
`tools/measure_child_priority.py` checks the whole path on one throwaway
background session.
macOS, Linux and Grok children are not lowered yet. Priority does not cover
disk I/O, so a disk-heavy build can still slow the machine.

### A child runs in your session's permission class

If you dispatch from a session running `bypassPermissions`, its children are
started with `--permission-mode bypassPermissions` too. Claude Code then
accepts a child's finish notice as a turn in your session without asking
first, and you no longer need `"crossSessionInbound": "accept"` for that.
If you dispatch from any other mode, or from a plain terminal, the child runs
`auto`, which is `claude --bg`'s default. An unattended child in `default`
would stop at its first permission prompt with nobody there to answer it.

The class, not the mode, is what passes to the child: `--may` still decides
what a child may publish, and a `--read-only` child still has no Edit, Write
or NotebookEdit. A woken child keeps the mode it was dispatched with. If a
settings file mnemo can read sets
`permissions.disableBypassPermissionsMode: "disable"`, the child runs `auto`
and the dispatch report's `mode:` line says why. Set `dispatch.childMode` to
`"auto"` in `mnemo.config.json` to start every child in `auto`, as before.

### What a child already knows about your repo

A child is handed the issue, a worktree and its scope limits — never an
approach. But there is a third thing it needs and the issue never says: how
work is *run* here. Run the suite how? Where do changelog entries go? That is
not an approach, it is a boundary, and a child that has to work it out pays
for it every time.

mnemo adds no file format for this, because Claude Code already has one.
**Put it in the repo's `CLAUDE.md`.** A child opens in a worktree of your
repo, so it gets that file exactly as you do, lean profile and all.

The difference that makes is measurable, and
`tools/measure_child_procedures.py` counts it over every dispatch child on
disk (182 of them on 2026-09-19, across four real repos — plus a
rehearsal fixture and a nested tree the table leaves out):

| repo | channel | what happened |
| --- | --- | --- |
| repo-a | `CLAUDE.md`, 20/20 children | the flag it states was on **24 of 24** suite runs |
| repo-a | nothing states the heap size | **13 of 14** children ran out of it |
| mnemo | no `CLAUDE.md` at the time | 12 children rediscovered `PYTHONPATH=src` mid-run, **2 never did** |
| mnemo-desktop | no `CLAUDE.md`, no memory | **33 of 35** children missed the build's environment; 10 hit `Text file busy` |

The first two rows are the same repo, the same children, often the *same
command*: `npm test -- --runInBand` carries the flag `CLAUDE.md` names and
omits the one it does not. Only the channel differs.

The failure is quiet, which is why it is worth the file. A bare `pytest` in a
mnemo worktree imports the *main* checkout's `src` and prints `83 passed` —
a green suite that proves nothing about the change under test. Nothing in the
transcript looks wrong, so no child goes looking for a skill or a rule to
correct it.

Keep it to boundaries and keep it short. Every session that opens in the repo
pays for every line, and anything that tells a child *how to solve* the issue
re-creates the failure `mnemo dispatch` exists to avoid: the #187 child was
handed an approach, refused it, and was right.

#### `mnemo procedures` — the line you have not written yet

Writing that file by hand only covers what you already know children get
wrong. `mnemo procedures` reads the transcripts instead and lists what two or
more children of a repo worked out *for themselves*: a command shape they ran
bare, then re-ran with an environment variable in front, and kept.

```sh
mnemo procedures                  # candidates for the repo you are standing in
mnemo procedures --show cargo-test
mnemo procedures --accept cargo-test   # appends that section; nothing else is touched
```

It proposes only environment, never flags, and the reason is a count: on the
184 children on disk on 2026-09-19 the same bar over flags would have proposed
`cargo test --nocapture` to twelve children's credit — a way of reading
output, not a boundary. So a procedure that lives in a flag (repo-a's
`--runInBand`) is one this cannot find, and
`tools/measure_rediscovered_procedures.py --rejected` prints the whole
rejected half rather than leaving the limit to be discovered later. `doctor`
carries the same count as a row, because a command you have to know about is
one nobody runs.

And because `doctor` is a command you have to know about too, an undecided
candidate is put in front of you at session start — one bullet, in the repo it
is about, carrying the `--accept` that ends it:

```
[mnemo procedure candidate — repo=mnemo, 1 undecided]
• claude — `MNEMO_HOOKS_OFF=1 claude` (2 of 18 children ran it the hard way
  first) · accept: mnemo procedures --accept claude
[/mnemo procedures]
```

Nothing is written without you, it never appears inside a dispatch worktree
(the child paid for the line; it does not get to write it), and it shares one
slot with the `[mnemo staged for review]` offer so only one of the two can ever
ride on a prompt. Finding candidates means reading every dispatch transcript,
which the session-start path must not pay for, so the scan runs detached once a
day and the block reads its cache — `mnemo procedures --refresh` rebuilds it
now, and `mnemo procedures --stats` says whether being shown a candidate is
what gets it decided. The bounds live under `procedures` in the config;
`offerOnSessionStart: false` silences the block and leaves the command.

Accepting writes one seven-line section to the end of the repo's `CLAUDE.md`,
and never rewrites a byte you wrote. The reason a line exists is yours to add
— the tool can only say how many children paid for not having it.

### Watching, and answering

`mnemo sessions` is the queue; the [next section](#watching-background-sessions)
reads it line by line. The short version: blocked children first, then the
running ones with what each is doing, then the finished ones with their PRs,
then the abandoned. `claude attach <short_id>` gets you inside a blocked one.

What you say to a blocked child is a correction, and mnemo learns from it the
way it learns from any other. When the session-end sweep finds a child that
was blocked and then answered, it records a marker; the `SessionEnd` hook
runs the consumer in the background, and you can run it by hand to see the
result:

```bash
mnemo sessions --consume-unblocks
```

```
consumed: 1 unblocked session(s)
learned: hint-owner-is-the-queue — The attach hint belongs to the queue, not the session
```

It ignores `--all` and the current directory, since an unblocked session is
worth learning from wherever it ran. A marker whose transcript cannot be
resolved is reported as `skipped:`; a transient failure is `deferred:` and
retried on the next pass.

### Delivering

```bash
mnemo deliver --review        # every dispatch worktree, and whether it is deliverable
mnemo deliver 7c1e            # by short id, issue number or piece slug
mnemo deliver 205 206         # several — each approved by being named
mnemo deliver --stop-done     # stop every finished child, delivered or not
```

```
READY (1)
  #205  fix/issue-205
      3 commits ahead of master, 4 files changed, 118 insertions(+), 9 deletions(-)

NOT READY (2)
  #206  fix/issue-206
      uncommitted changes — commit them or discard them first
  #207  fix/issue-207
      no commits ahead of master — nothing to deliver

FINISHED, NOT STOPPED (1)
  #207  9f2ab410
      no briefing until stopped: mnemo deliver --stop-done

  deliver: mnemo deliver 205
```

The third group is the one children usually land in when they finish with
nothing to publish: finished, still running, and — until they are stopped —
with no briefing written. It is printed across both of the groups above it,
because the child with nothing to deliver is the one most worth stopping.

`deliver` pushes the child's branch and opens its pull request with
`gh pr create --fill` — the commits are the description — and appends
`Closes #N` for an issue child so the merge closes the issue. Its one
invariant is that naming an id **is** the approval: there is no `--all`, and
each refusal (not ahead of `master`, a dirty tree, a push git rejects) is
printed against the name you typed. A PR that is already open, such as one a
child granted `--may pr` opened itself, is never opened twice. It counts as
delivered once it holds the whole branch. Commits the child made after
opening it are pushed to it first, never with a force, and `--review` says
how many there are on that PR's row. Then the PR is printed, given the
`Closes #N` trailer if it lacks one, and the finished child is stopped. If
git rejects that push, the id is not delivered: deliver exits 1 and leaves
the child running with its commits. A delivered child prints its PR:

```
#205: https://github.com/you/app/pull/199
```

### Landing a contract

A contract's pieces were written against each other's signatures, and the
merge is where those assumptions become real. `mnemo land <contract>` is
read-only: every piece in **landing order** — a stable topological sort by
`consumes`, owners before consumers, ties in contract order — with its PR and
state, the ref that carries it, and whether each `exposes` is actually defined
in the piece's files on that ref: `✓` present, `✗` missing, `?` for a
signature that names no identifier, such as a CLI shape.

```bash
mnemo land design/contracts/2026-09-13-dispatch-last-metre.md
```

```
contract dispatch-last-metre (3 pieces, in landing order)
  1. delivery            feat/dispatch-last-metre/delivery  [origin/feat/dispatch-last-metre/delivery]
       PR: https://github.com/xyrlan/mnemo/pull/219 (MERGED)
       exposes  ✓ `ready(worktree, *, repo_root) -> Readiness`
       exposes  ✓ `pr_for(branch, *, repo_root) -> str | None`
  2. contract-discovery  feat/dispatch-last-metre/contract-discovery  [origin/feat/dispatch-last-metre/contract-discovery]
       PR: https://github.com/xyrlan/mnemo/pull/220 (MERGED)
  3. watch-modes         feat/dispatch-last-metre/watch-modes  [origin/feat/dispatch-last-metre/watch-modes]
       PR: https://github.com/xyrlan/mnemo/pull/221 (MERGED)

  all landed — nothing to do
```

Presence is a name check, not a string check: `consumes` and `exposes` are
hand-written and differ cosmetically, and a name survives a renamed argument
while still catching a function that was never written. A merged piece whose
branch is gone is checked on `master`. A cycle has no landing order and is
refused by name.

A piece that would otherwise land is checked against its pull request's CI,
and a failing check refuses it — `✗ CI red on <check>` against that piece,
and the piece named under `CANNOT LAND`. The verdict is read check by check
(`gh pr checks --json name,bucket`), not from the run's conclusion or the
PR's rollup: a repository may mark a job non-blocking, and such a job fails
while both aggregates still report success. Pending is not failure, and an
unreadable answer — no `gh`, no checks on the PR — refuses nothing: the gate
stands on evidence, never on its absence.

```bash
mnemo land <contract> --merge                       # rehearse, then gh pr merge in order
mnemo land <contract> --merge --suite "npm test"    # default: python -m pytest -q
mnemo land <contract> --merge --method merge        # squash (default), merge, rebase
```

`--merge` runs in two phases, and the irreversible one starts only after the
reversible one passed in full. First a **rehearsal** in a throwaway worktree
under the system temp dir: each open piece is merged in order, its `exposes`
are checked in the merged tree, every `consumes` is checked against the
owner's files there — the first moment the consumed signature either exists
or does not — and the suite runs. The first conflict, missing name or red
suite stops it with the piece and the step named, and nothing anywhere has
changed. Only then are the PRs merged with `gh pr merge`, in the same order,
stopping at the first refusal; a rerun skips whatever `gh` reports as merged.

A verb of its own rather than a mode of `deliver`, because `deliver`'s
invariant is per-child approval by name and a landing is inherently every
piece of the contract — that approval already happened when each piece was
delivered. Not a scheduler: dispatch stays a flat fan-out, and `land` runs
after it has landed.

## Watching background sessions

Claude Code can run sessions in the background, and once there are six of them
the bottleneck stops being the machine and becomes you: every one of them may
or may not be waiting for an answer, and the only way to find out used to be
attaching to each in turn.

Most of them get there through `mnemo dispatch`; the [dispatch loop](#the-dispatch-loop)
above is the whole sequence. This section is the queue itself.

```bash
mnemo sessions
```

```
WAITING ON YOU (1)
  a41c8e2f  #196 queue liveness                   4m  Which of the two should own the hint?

WORKING (2)
  13b6f4f3  #207 sessions docs                 Read docs/getting-started.md (+31)    9k
  3a14bdd9  #206 label column                  Bash pytest -q (+12) ↻                7k

DONE (1)
  7c1e9a04  #205 unblock consumer              #199                                 22k

  attach: claude attach a41c8e2f
```

Four buckets, and the order is the point. **WAITING ON YOU** is a session blocked
on a human, and it comes first because it is the only bucket where nothing
happens until you act. **WORKING** is running, **DONE** has finished
(the column shows the PRs it opened), and **ABANDONED** asked for a human and
then died before getting one — listed rather than hidden, because whether a
dead session still matters is your call, not mnemo's. A session only lands
there when its process is *provably* gone; when mnemo cannot tell, the session
stays in the waiting bucket, on the grounds that a question wrongly written off
is worse than one listed twice.

Within the waiting bucket, newest first. That looks backwards until you know
what the timestamp means: a blocked session's clock stops when its process
stops writing, so the *stalest* entry is the likeliest corpse rather than the
most urgent question. The freshest one is the one actually waiting on you, so
it gets the top line and the `attach:` hint. The abandoned bucket sorts the
other way — oldest first — because there the stalest really is the one to
clear, and it gets its own `remove:` hint.

### What the activity column tells you

A session sitting at "working" for twenty minutes reads identically whether it
is making progress, stuck on one thing, or going in circles — and those call
for three different responses. So the working bucket shows the last tool it
used, what it used it on, `(+N)` for how many tool uses came before it in the
window just read, and `↻` when the previous tool use had the same tool and the
same target:

- **rising count, changing target** — progress, leave it alone
- **frozen count** — stalled
- **rising count, unchanged target, `↻`** — a loop, which without the mark
  reads exactly like progress

The column is budgeted, and when it runs out of room it cuts the *target*
rather than the `(+N)` and `↻` that carry the signal.

The label beside it is budgeted the same way, and for the same reason. Where it
has to cut, it keeps the head — the issue number, or the contract piece — and
trims the inferred title after it, because the identifier is what you are
tracking across a dispatch and the title is the expendable half.

Only the working bucket gets it. A blocked session's claim on you is the
question it is asking, and burying that under a tool name would invert the
ordering the queue exists to provide.

### Looking closer at one session

When a queue line looks wrong, the next question is *wrong how*:

```bash
mnemo session 3a14
mnemo session 3a14 --limit 40    # default is 15
```

That prints the session's recent actions oldest-first with timestamps, so a
loop becomes visible as a shape rather than a single mark. A unique prefix of
the short id is enough; an ambiguous prefix refuses rather than guessing, on
the grounds that showing you the wrong session's actions is worse than asking
for another character.

The `↻` here is deliberately broader than the queue's: the queue marks a
back-to-back repeat, while this view marks any tool and target that comes back
anywhere in the window you are looking at. A grep run four times with other
work in between is a loop too, and it is invisible to a consecutive-repeat
test.

There is no `--follow`. You look, you decide, and `claude attach <short_id>`
is how you get inside — that is Claude Code's job, not mnemo's.

### What a child spent before its first edit

A dispatched child starts out knowing the vault, and still pays to find its way
around a repo the parent already knew. The DONE rows end with that price, and
a line under the table sums it across the finished children:

```
DONE (2)
  934f353f  #247 dispatch orphan namespace     #262                  64k  32u/+107k
  aafd88e7  c-format format share-rules piece  #259                  33k  9u/+41k

  before first edit (u/+tokens): 41 uses, +148k across 2 done sessions
```

`32u/+107k` is 32 tool uses before the child first changed its working tree,
and 107k tokens of context added to the window in that time — on top of the
first turn's baseline (system prompt, skills, hooks, the task, whatever reflex
injected), which `mnemo session <short_id>` prints alongside how many reflex
rules the opening prompt carried. `≥` in front means the child never edited,
so the count is a floor.

"Changed its tree" is not "called `Edit`": a child that writes with
`cat >> tests/…` or a Python heredoc has edited, and a `Write` to a memory note
outside the repo has not. The Bash half reads command text, so it can be wrong;
`tools/measure_exploration.py --list` prints the edit it picked for every
dispatch transcript on disk, and splits the numbers by how many reflex rules
each child got — correlation over what happened, not a controlled test.

### What fills a child's context

A working or finished row ends with `Bash 46%` when one tool's results fill at
least 40% of that session's context. MCP tools count per server
(`mcp:claude-in-chrome`). Every other row prints nothing extra. Dispatched
children lean on Bash, with a median around 31%, so a lower bar would put a
suffix on most rows. `mnemo sessions --json` carries the whole breakdown as
`context_breakdown: {tool: tokens}`.

These numbers will not match `/context`'s "Read results using …" line, which
is not wrong in the same way. `/context` sizes each block at its JSON length / 4
and shows it as a share of the whole window. That counts a screenshot's base64
as text: one session read "Read 207%" while its whole context was 818k. mnemo
counts result text at 2.25 characters per token, measured from how much the
context really grew. An image counts at its pixels / 750, and each turn's total
is capped at that turn's real growth. A tool's call (the content a `Write`
sends) is output, not a result, and is not counted.

### Flags

```bash
mnemo sessions --all               # every repo, not just the one you're in
mnemo sessions --stale             # also list finished children whose worktree is gone
mnemo sessions --watch             # redraw every 2s until Ctrl-C
mnemo sessions --json              # machine-readable; --watch is ignored
mnemo sessions --consume-unblocks  # learn from sessions answered while blocked
```

`--watch` clears the screen only on a terminal; redirected to a file it appends
each redraw instead of writing escape codes into your log.

A finished child whose worktree was removed (its PR merged, the dispatcher
cleaned up) is hidden from the queue and from `--json`: Claude Code keeps its
job record until `claude rm`, so without this they pile up under DONE for
days. A footer counts what was hidden; `--stale` lists them again, and
`mnemo doctor` prints the `claude rm` line that clears them. A blocked session
is never hidden, whatever happened to its tree.

#### Writing a script against `--json`

Branch on the derived booleans, never on the raw `state` string:

```bash
mnemo sessions --all --json | jq -r '.[] | select(.is_waiting) | .short_id'
```

| Field | Means |
|---|---|
| `is_waiting` | **Blocked and its process is still alive** — a real claim on you. This is the one you want. |
| `is_blocked` | Blocked on disk, alive or not. |
| `is_abandoned` | Blocked, but the process is provably gone. Nothing to answer. |
| `is_done` | Finished, by process phase (`done` *or* `stopped`). |
| `is_stale` | Finished, and its `cwd` no longer exists. Only ever `true` under `--stale`. |

The raw fields are still there, and the two enumerations are worth stating
because guessing at them is what breaks scripts:

- `state` — the process phase: `working`, `blocked`, `done`, `stopped`
- `tempo` — whether a human is needed: `active`, `idle`, `blocked`

They **overlap**: `state` has its own `blocked`, so the axes are not
orthogonal and a filter written against `state` can look right and be wrong.
`is_waiting` in particular is not a one-liner — it is an interaction between
`tempo` and liveness — so read it rather than rebuilding it.

`parent_session` is the full session id of whoever ran `mnemo dispatch` for
this child, or `null` when it was run from a plain terminal or the child was
not dispatched at all. It still answers after the child's worktree has been
removed, so summing children's `tokens` onto their parent works for finished
children too:

```bash
mnemo sessions --all --json | jq 'map(select(.parent_session)) | group_by(.parent_session)
  | map({parent: .[0].parent_session, tokens: (map(.tokens // 0) | add)})'
```

`--consume-unblocks` is the one that is not about looking. When you answer a
blocked session, that moment is a correction worth learning from, and mnemo
records a marker for it; this redeems the markers and prints what it learned.
The marker comes from the session's transcript, not from catching `tempo`
mid-flip: every `mnemo sessions` and every `SessionEnd` reads each background
session's transcript forward from where the last one stopped, and any answer
it finds there is recorded however long ago it landed. The `SessionEnd` hook
then runs the consumer for you in the background — running it by hand is for
when you want to see the result. It ignores `--all` and the current directory,
because an unblocked session is worth learning from wherever it ran.

### It never reaches Claude

Both commands are human-only by design: no hook and no MCP tool exposes either
one, and nothing about the queue is written into any session's context. The
parent session's context is the scarce resource this whole feature exists to
protect — a queue that spent it to describe itself would be defeating its own
purpose. What Claude Code does surface is the count, in the status line
(`N esperando`), if you installed it.

## Working on mnemo itself

`CLAUDE.md` at the repo root is the short version: how to run the suite from
a worktree, the Python floor CI still builds, where changelog entries go. It
is what a dispatched child reads too — see [what a child already knows about
your repo](#what-a-child-already-knows-about-your-repo).

The repo is also the plugin, so it ships a `.mcp.json`. Under a plugin
install Claude Code sets `CLAUDE_PLUGIN_ROOT` and the entry resolves to the
plugin's own `bin/launch`. Opened as a project that variable is unset, so the
entry falls back to `./bin/launch` (relative to the directory you launched
`claude` from — start it at the repo root) and the launcher runs your
editable install (`pip install -e .`) as `python3 -m mnemo` instead of
fetching a release binary. It recognises a dev tree by the gitignored
`src/mnemo_claude.egg-info` that `pip install -e .` leaves behind, or by
`MNEMO_DEV=1`; set `MNEMO_PYTHON` to pick the interpreter. The version it
reports comes from that egg-info, so re-run `pip install -e .` after a
version bump.

The entry is `bash bin/launch`, not `bin/mnemo.cmd`, because Claude Code
spawns stdio MCP servers directly (no shell) and the polyglot `.cmd` has no
shebang. Nested defaults such as `${CLAUDE_PLUGIN_ROOT:-${CLAUDE_PROJECT_DIR}}`
are not expanded by Claude Code, hence the plain `.` fallback.

If you would rather keep using your global `mnemo` registration inside the
repo, add `"disabledMcpjsonServers": ["mnemo"]` to
`.claude/settings.local.json`. The user-vs-project "conflicting scopes"
notice from `claude mcp list` is expected while both exist.

## Uninstalling

Plugin: `/plugin uninstall mnemo`.

npm: `npx @xyrlan/mnemo uninstall` (also removes the Python package).

pipx/uv: `mnemo uninstall`, then `pipx uninstall mnemo-claude`.

All of them remove hooks, the MCP registration, and the status line composer.
**Your vault is never deleted** — `rm -rf ~/mnemo` is a separate, conscious
step.
