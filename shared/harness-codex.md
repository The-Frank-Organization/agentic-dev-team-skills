# Codex harness notes

Read this when your harness is OpenAI Codex (CLI, IDE extension, or cloud).
Claude Code is this kit's default harness and has no such file.

## Skill loading

- Codex discovers skills from `.agents/skills` (project) or `~/.agents/skills` (user); `~/.codex/skills` still resolves but is deprecated.
- There is no Skill tool on this host; invoke a skill explicitly with `$<skill-name>` or by reading its `SKILL.md` directly.
- Frontmatter beyond `name` and `description` is inert on this host: `allowed-tools` and skill-local hook metadata are not enforced here, so every gate they would back binds behaviorally instead.

## Subagents and review panels

- Current Codex releases enable subagent workflows by default; the control is `agents.enabled` in `~/.codex/config.toml`, default `true`.
- When delegation is disabled or unavailable on this host, run review panels inline and sequentially, one lens at a time.

## Git and sandbox realities

- A workspace-write Codex sandbox can block `.git` writes; when that happens `git status --short` cannot run and the protocol's `unavailable — <reason>` form applies.
- Sandboxed wrapper tooling on this host can mask byte diffs; prefer `/usr/bin/git`, `cmp`, `sha256sum`, or direct file reads for evidence-grade comparison.
- Detached HEAD in a managed Codex sandbox means branch/push/PR are unavailable; commit the work and report, so the operator can finish through the host's own controls.

## Relay lint

In Codex 0.173.0 or later, if the active `PreToolUse` hook does not start, times out or gives no usable answer, Codex refuses that tool call.
You then see only `PreToolUse hook failed. This hook is configured to block continuation on failure.`
This text does not name the plugin, the cause or the state of earlier jobs.
A refusal by a kit rule is different: it names a reason code.
Earlier jobs can still run.
Keep their records and check each job by its own result before you repeat work.
Before a new attempt, ask the operator to check `/hooks` and to give you the error line of this hook run, without commands, credentials, private paths or session IDs.
Codex before 0.173.0 does not have this rule, so do not rely on the refusal there.
A hook that was never approved or is disabled is not active and does no check, but another hook can still refuse the call.
Input to an existing shell through `write_stdin` does not trigger `PreToolUse` again.
Git hooks still run for marked commits and pushes when installed and invoked by Git.
See `protocol.md` § Authority for v3 acts for the binding points and guide.

- Plugin-route installs ship the relay-write adapter through `hooks/hooks.json`; Codex asks to approve the hook when it or its script bytes are first encountered and again whenever they change, which includes every kit update.
- For v3, file with `adt submit DRAFT`. The engine validates the draft even when a host hook is unavailable.

## Instructions files

- `AGENTS.md` is this host's default project-instructions file, concatenated root-downward with closer files refining earlier ones; `CLAUDE.md` is not read unless configured via `project_doc_fallback_filenames`.

## Relay delivery

The v3 connection contract is DD-v3-adapter § 4.1–4.2; these steps describe that contract for the v3 release.

- In a boot pane, run the boot file's connect line exactly as written.
  Do not add a flag or connect a second time.
  Start monitor calls or inbox checks only after the boot file's last check passes.
  If a boot check fails, follow the boot stop instructions.
  Start nothing else.
- Before the first connect outside a boot pane:
  Look at the list of tools you have before you connect.
  If it has no monitor tool, run adt connect --key PATH --without-monitor-tool.
  Otherwise run adt connect --key PATH.
- Do not register or replace a resumed seat.
- A window with no connection says `not connected — ask for your seat name and key` and rings for nothing.
- Connecting another window as the same seat moves delivery; the old window reports `relay: replaced by another window`.
  Only the operator changes seats in a connected window, with `--switch`.
  The hooks refuse it when an agent runs it.
  The previous seat keeps its engine delivery position.
- Every ring prints at most 20 `TO` relays, oldest first.
  Use `adt connect --list` for the rest.
  CC supplies visibility and never rings.
- On Codex the window identity is `CODEX_THREAD_ID`.
  `startup`, `clear` and `fork` require connect in the new thread; `resume` and `compact` continue while the doorbell holds the window's lifetime lock.
- The Codex fork's `monitor` tool runs the doorbell.
  If adt connect or adt connect --doorbell prints monitor instructions, follow them.
  Check existing watches before starting another.
  Stock Codex uses the operator's handoff pointer fallback.
- After a resume or a compaction:
  Run adt connect --doorbell and do what it prints.
  Then run adt inbox <seat address> and read with adt read <relay_id> each relay you have not acted on.
  Never use adt connect --list to check the doorbell: it marks relays delivered.
  Check with adt inbox when you begin each new task, until your next arrival line shows that notices reach this chat.
- An idle Codex seat whose doorbell stops notices nothing until its next turn.
  The operator's pointer block stays the fallback.
- The SessionStart hook disconnects a fresh conversation; it never connects a seat.
  The Stop drain checks undelivered `TO` rows using per-row claims; it does not watch between turns.
  Receipt parsing and the PostToolUse binding hook are removed by this contract; filing a relay does not connect or switch a seat.
- New or changed hooks require trust again: run `/hooks` after installing or upgrading and approve the shipped entries.
  On Codex, hook processes receive `session_id` on stdin; a monitor instruction supplies its session explicitly.
- Keep the terminal handoff pointer after every filing, including when delivery is unavailable.
  Follow the status and recovery instructions that adt connect prints.
  If a command tells you to follow the reconnect section, follow Reconnect in protocol.md.
