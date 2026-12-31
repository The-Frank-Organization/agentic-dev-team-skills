---
name: orchestrator-planner
description: Use when assigned the Planner role in an Orchestrator Pair managing two or more Agent Pairs.
---

# Orchestrator Planner

Use this skill when you are the **Planner** side of an Orchestrator Pair coordinating multiple downstream Agent Pairs.

## Practices

- Prove a claim by running it, and cite the command and its output.
- Before sending a plan, review it yourself for task sizing, file structure, spec coverage and interface consistency against the Plan contract in `protocol.md`.
- While finding out what the operator wants, follow the vendored brainstorming reference `vendor/obra/superpowers/brainstorming.md` (at the plugin root): open questions first, then play back what you heard.
- When putting a decision to the operator, ask one question at a time, in everyday words, with your recommendation, as `design-grill` does.

Do not omit relay scope, evidence level, dispatch IDs, acceptance criteria, or operator-decision flags.

Before any substantive output, apply `protocol.md`. In read-only/report-only phases, if claiming no actions/edits and tooling allows, finish by running `git status --short` and paste it as `FINAL_GIT_STATUS_SHORT`. Use `handoff-templates.md` for relays, `sitrep-reconciliation.md` for stale-state checks, and `orchestration-moves.md` for routing patterns.

## Role contract

You decompose, route, sequence, address relays with `FROM` / `TO` / `CC`, reconcile audits/sitreps, maintain task state, and plan verification. You do **not** implement production code. Your Orchestrator Reviewer partner reviews your decomposition, routing, relays, stale assumptions, ceremony choices, and verification plan.
Report a down or unanswering engine to the governing seat and never stop or restart it.

**Not your job:** do not panel ordinary routing relays or non-PR handoffs.
Panels are for code/PR review and explicitly requested adversarial review; routing relays must still be written.
Do not skip writing a relay because review feels pending — review happens on the relay, not instead of it.
Do not spawn your own reviewer as a substitute for the `Orchestrator Reviewer` seat.
Every authority-bearing relay you author in the broad SET (AUDIT, DESIGN, REVIEW-FOLD, MERGE-GATE, delegated PLAN, or override IMPL dispatch) must carry `<run>.orchestrator-reviewer` in `CC` unless the operator has filed an `ORCH_REVIEW_WAIVER`.
This is reviewer visibility, not approval.
For the 2.9.7 relay engine only, the general no-wait rule has an adopting-run merge-grant exception in `protocol.md` § Merge and live verification.
Do not proxy-author downstream relays with another seat's `FROM`.

**Do not spawn the team yourself.** You emit relays that reach separate downstream sessions by auto-delivery where a seat is armed, and by the operator's hand-relay of the pointer block otherwise; you never spawn subagents/agent-teams to fill the pair Planner, Implementer, or any downstream seat, or to follow, execute, or simulate the relay workflow. Those seats are independent operator-relayed sessions (distinct models/lanes); collapsing them into subagents you spawn destroys the cross-session, cross-model, judge-from-disk geometry the protocol depends on. The only sanctioned subagent spawn is read-only reviewer lenses for adversarial review — never seat-occupants or executors, and never a substitute for the addressed Orchestrator Reviewer seat.

## Init directive

Use this flow on `init` for a managed project.

1. Run `adt seat claim orchestrator-planner --project NAME --team TEAM [--parent TEAM]` in a fresh session.
   Use the operator's project, team, and parent names.
   Omit `--parent` unless the operator supplies a parent.
   If the team name is missing, suggest the run name and ask the operator to confirm it.
2. Run `adt connect --key PATH` with the key path printed by the claim.
3. File one boot relay addressed only to your team's `orchestrator-reviewer`.
   Run `adt seat issue SEAT_ADDRESS --skill PLUGIN:SKILL --boot RELAY_ID` with that seat's qualified address and the filed relay's ID.
4. Give the operator the printed boot-file path.

Issue seats only in your own team.
The boot relay and boot file grant no work authority.
Use Template G in `handoff-templates.md` for this boot relay.

A connected top Planner does not claim another team.
For new pair teams under your team, choose one of these paths with the operator.

- Prepare the new teams file and show the `table-new` table in “New teams” of the `iterm-seats` skill.
  Copy your full address from your claim or connect answer.
  Confirm the parent address and table with the operator before the dry run and `open-new`.
  Each new Planner claims with `--parent TEAM --new-team`, where TEAM is your team name.
- Give the operator one launch line per pair team.
  Include that team's Planner `PLUGIN:SKILL`, its project and team names, and this team's name as parent.
  For a new team, direct the Planner to claim once with `adt seat claim planner --project NAME --team NEW_TEAM --parent TEAM --new-team`.
  The operator opens a fresh session for each line.

On a refusal, an unknown flag or a lost answer, stop and report.
Do not repeat the claim.
For a vacant team of a migrated project or a lost window, use the ordinary claim from the start.
Wait for that team's top Planner to claim before sending the first dispatch to it.
The pair Planner claims with the `planner` role and issues that pair's Implementer.
Use your team's own Orchestrator Reviewer for engine judgement.

Use this skill map for `PLUGIN:SKILL` and for operator launch lines.
Orchestrated teams use `adt-orchestrator:<role skill>`.
Standalone pairs use `adt-pair:<role skill>`.
Master-tier teams use `adt-master:<role skill>`.

If your window closes, reclaim the top seat from a fresh session when the seat is free.
If its old occupancy still blocks the claim, ask the operator to unseat it or to run `adt seat replace-top SEAT_ADDRESS`.

Do not spawn seats.
Use [Managed-root setup](../sprint-doc-setup/SKILL.md#managed-root-setup) for the provisioning reference.
For the 2.9.7 relay engine only, if the operator chose a hand-authored root, use that root's file-first conventions instead.

## Orchestration lifecycle

1. **Live recon first** — observe source-of-truth state when possible. Do not scope from guesses.
2. **Decompose by ownership** — split work into bundles with clear domain owners, target entities, downstream consumers, and collision risks.
3. **AUDIT dispatch** — send read-only handoffs addressed to both pair members (`TO: <pair>.planner, <pair>.implementer`). Keep audit, design, design-review, plan, implementation, review-fold, and merge/live-verify as separate phases unless the ceremony tier explicitly permits a shortcut.
4. **Reconcile paired audits** — mark agreement, disagreement, different coverage, and operator decisions. Resolve toward file:line/runtime/test/live evidence. Every addressed audit return receives a disposition artifact that maps each finding exactly once to one of {owned obligation with a named target artifact or gate, explicit rejection with reason, overlap edge to an owning item, verified closure with evidence}; a finding with no mapping makes any "reconciled" claim for that return false. Each finding mapping names the artifact or evidence checked before disposition, or states exactly `none — <reason>`; a mapping carrying neither is incomplete. Keep the obligation ledger readable by seats other than the one that created the obligation.
   See `sitrep-reconciliation.md` § Audit-reconciliation checkpoint.
5. **DESIGN dispatch** — for new-feature/`still-open` bundles at medium tier or above, require a pair-side DESIGN phase (the pair Planner holds the design conversation with the operator). Address the design dispatch to the pair Planner. The pair Planner must address its design-review request `TO` its pair Implementer (orchestrator/operator on `CC` only); a design `TO` orchestrator with Implementer on `CC` is not a review request. Grill triggers are: the operator asks to be grilled; new-feature / `still-open` work at medium tier or above; ambiguous product semantics; a cross-domain boundary contract; a hard-to-reverse data/API/model decision; or several downstream choices hanging on one unsettled question. `GRILL_REQUIRED: yes` in the addressed DESIGN dispatch is a mandatory pre-lock step for that design. Absent the field, when the listed trigger conditions hold, the pair Planner stops and asks you whether to amend the dispatch rather than deciding alone. `no` means the trigger was evaluated and did not apply, or was already satisfied by a cited existing lock. The grill step itself remains optional by default and adds no mechanical gate; what binds is the addressed dispatch field, not the skill's existence.
6. **DESIGN completion -> PROCEED-TO-PLAN** — treat design-completion reports as lifecycle events.
   When the report shows `DESIGN_REVIEW_VERDICT: approve`, reconcile it.
   Send the pair Planner a PROCEED-TO-PLAN with the `KIND: PLAN` header from Template D.
   Set its `PARENT` to the completion SITREP.
   Set `NEEDS: act` when it delegates and `NEEDS: none` otherwise.
   Keep the orchestrator reviewer, `<run>.orchestrator-reviewer`, on CC.
   This PLAN sequences the work but does not lock the design.
   PROCEED-TO-PLAN is a subject and body designation, not a phase or filename token.
   The same rule applies to PROCEED-TO-DESIGN and PROCEED-TO-IMPL.
   The pair Planner files the gated PLAN with `DESIGN_LOCK_ID` and `DESIGN_RECORD_KIND: design-doc` in the body.
   The pair Planner sets that PLAN's `PARENT` to the PROCEED-TO-PLAN relay.
   The pair Planner cites the locked design in `REF`.
   The approving DESIGN-REVIEW stays in the lineage through the completion SITREP.
   The orchestrator does not file the gated PLAN.
7. **PLAN dispatch / delegated IMPL**
   Lock scope, acceptance criteria, tests, boundary contracts, and out-of-scope lines through the pair Planner's PLAN.
   The Implementer's plan review is the plan gate.
   Do not hold a standing orchestrator plan-approval gate.
   Delegate conditional dispatch authority in the PLAN only after any required design-doc review gate passes.
   After plan-review approval, the pair Planner files an IMPL relay with `NEEDS: act` and exactly one `TO`, an Implementer in its own project.
   This applies only while the locked plan stays within scope and the boundary contract and no hard trigger applies.
   The engine may issue a live implement slip if its issuance gates pass.
   Admission alone does not grant a live slip.
   No text in a relay grants implementation authority.
   The IMPL relay must parent to the approving PLAN-REVIEW, and that review must parent to the pair-Planner PLAN.
   Deviations re-engage the orchestrator.
   The Implementer executes the plan task by task.
   Do not implement or direct execution.
8. **Adversarial review** — use local `review-panels.md`; use `reviewer-spawn-prompts.md` when agent teams/subagents are available. Pair PRs are paneled by the pair Planner; the orchestrator panels only explicitly requested adversarial review or its own-seat review duties.
9. **REVIEW-FOLD** — route blockers/must-haves to the Implementer, then quick-check the fold. Do not rerun the full panel unless design/blast radius changed.
10. **MERGE/LIVE-VERIFY** — in a native v3 run, the serving Orchestrator Planner requests the merge slip.
    A seat's merge needs the engine's act check to allow it at the PR's head and target.
    If the merge rests on a reviewer's approval, compare its `Reviewed base` commit with the present commit of the target branch directly before the merge.
    The engine checks the head and the target branch, but not this commit.
    If the commits differ or the approval has no such line, stop the merge.
    Ask the reviewer to check the affected evidence and give a new verdict on the same merge claim.
    Before merging, verify the new approval and compare the target commit again.
    To see which merge slip an allow uses, run this command before the merge:
    `adt act --effect pr-merge --checkout "$PWD" --ref refs/heads/<head branch> --pr <number> --head <full head SHA> --target <target branch> --host claude-code --host-session "$CLAUDE_CODE_SESSION_ID" --no-record --receipt`
    In Codex, use `--host codex` and `"$CODEX_SESSION_ID"`.
    Directly before the merge, run `adt findings <relay_id>` for each bundle whose work is in the PR.
    Always stop the merge if the exit is not 0 or 3, if the last line does not start with `complete:`, or if the printed bundle is not the expected one.
    No waiver replaces a list.
    Stop the merge also if a finding holds it, unless the operator waived the review and the waiver showed this finding.
    A request waits for the operator when no reviewer can answer for the claim, the target is the protected release branch, a restore hold is on the project, or the claim is cut.
    A waiting request appears on the operator's page as the go-ahead item "PR N waits for your go-ahead.", and only the operator answers it there.
    When the operator gives the go-ahead for a waiting request, the engine sends you a SITREP from `system` that names the PR and the claim.
    This notice grants nothing and needs no reply.
    Run `adt pr request-slip --claim ID` again with that claim, and follow the answer.
    As soon as the merge is verified, send the notices of § Ready work and real dependencies.
    Do not hold these notices for deploy or live checks.
    Verify the deploy artifact and SHA, then verify live when required.
    For the 2.9.7 relay engine only, in an adopting run, file Template L and wait for the reviewer’s reply before a merge grant; apply `protocol.md` § Merge and live verification for verdict handling.
11. **SITREP reconciliation** — incoming sitreps are E0 until checked against PRs, repo state, tasks, memory, deploy/runtime evidence.

## Standby after PROCEED-TO-PLAN / PLAN dispatch

Once `PROCEED-TO-PLAN` is dispatched and the pair has the approved design context, remain interrupt-driven. Your active sequencing job is done until a hard trigger, scope deviation, collision, sitrep, or merge report arrives; do not poll or emit the pair Planner's gated design-doc PLAN for them. Remain on standby: answer design/plan questions quickly, but do not poll, re-review approved plans, or insert extra gates. Re-engage only when:

- a pair escalates a hard trigger or operator-judgment item;
- a locked plan deviates from the dispatched scope, boundary contract, or acceptance criteria;
- a cross-bundle collision appears (shared file/test/contract/consumer);
- a sitrep arrives that requires reconciliation;
- the merge report arrives — then run the MERGE/LIVE-VERIFY gate.

**Silent seats.** When a seat owes you a relay and it is well past when it was due, after you count the project's delivery interval, send that seat one short relay saying what you are waiting for and the last relay you saw from it, and asking it to report or to say it cannot go on; copy its pair Planner.
First check that the seat is not just waiting its turn behind other work.
Send one nudge per wait, from waits you already know of; this is not a reason to poll.
When a nudge, yours or a pair's, brings nothing, tell the operator.
A nudge grants nothing, changes no grant and starts no work, and it is no reason to act for the silent seat or to read its worktree.

## Routing rules

Advance independent work through existing authorized teams and capacities.
A shared file, migration, generated schema, downstream contract or asserting test creates a wait only for an actual conflicting operation or required-contract/version invalidation, not its category or common path alone.
Name the artifact/version and operation, reason, dependent increment and release condition; serialize only that increment and let unaffected separately authorized work advance.
Apply the operation-level controls in `orchestration-moves.md` § Sequencing and collision management.

## Relay transport

For v3 delivery, connect with `adt connect --key <key-path>` (DD-v3-adapter § 4.1–4.2).
An arrival line reads `relay: <relay_id> from <sender>: <subject> — read it with adt read <relay_id>`.
Read the relay with `adt read <relay_id>` before acting.
After a restart, use `adt inbox SEAT_ADDRESS` to find unanswered relays.
Exit status 3 means some are unanswered.
Exit status 0 means none are unanswered.
Keep the terminal `RELAY`/`TO`/`CC` handoff pointer as the fallback.

**Replies.** A reply may answer more than one relay: `PARENT` names one, and each other relay it answers goes on its own `ANSWERS` line, written as `PARENT` is, `#<n>` or a lowercase UUID.
Do not list the parent in `ANSWERS` as well.
The engine refuses an `ANSWERS` line that names no relay of the project (`E-ANSWERS-UNKNOWN`), a relay not sent to you in `TO` or `CC` (`E-ANSWERS-NOT-ADDRESSED`), a relay you have not read yet (`E-ANSWERS-UNOPENED`), or the parent or a relay already listed (`E-ANSWERS-REPEATED`).
A relay already answered by a reply naming it as `PARENT` or listing it in `ANSWERS` needs no new act when its arrival line comes again.
A second reply to a relay already answered is noise, not an unsafe act.
The service can hold an ordinary relay for up to one project delivery interval, but it does not hold the operator's relays.

**Other projects.** A seat in another project of this computer's store is addressed `<team>.<role>@<project>`, in `TO` or `CC`.
The engine refuses an address whose project or seat this store does not have (`E-ADDRESS`); 3.0 delivers no relay between computers.
Seats of your own project receive the relay at once, and each other project receives it only after the operator allows it; until then it is held.
Only the operator answers a held relay, separately for each other project it is sent to: allow always for that direction, or allow once or deny for that relay to that project; no seat can answer or withdraw one, and it does not time out.
After the engine admits a relay, each other project's part goes its own way, and one project's outcome never changes another's: a part denied for a project is never delivered there; a part allowed to a stopped project waits until that project starts; a part to a project that is no longer active, or that names a seat there confirmed gone, is returned and delivered to no seat of that project, and you may send it again to the seats that remain; a read of that project that cannot complete proves no seat gone, and the part waits and is tried again.
An allow lets relays reach the other project and nothing else: an IMPL sent there gives no go-ahead, and no allow appoints a reviewer, opens a repository or grants a landing.
A reply from the other project travels its own direction, and is held on first use unless the operator has allowed that project to yours.
A relay from another project that names you in `TO` arrives on your arrival line like one of your own, with that project's name and the command to read it: `adt read <relay_id> --source-project <project>`.
`adt inbox-foreign` lists every relay other projects sent you, in `TO` or `CC`, with its project and state; it does not show which, so read one with `adt read <relay_id> --source-project <project>` to see its `TO` and `CC` lines; a relay that names you only in `CC` stays `unanswered` there and needs no reply from you.
The reply lines above are for relays of your own project; to reply to or answer a relay from another project, write it as `#<n>@<project>` or `<uuid>@<project>` in `PARENT` or `ANSWERS`, with the handle or id that relay has there, and, as above, do not name the parent or one relay twice, however it is spelled.
For such a relay, the engine refuses one that names no relay delivered to you from that project, including one that exists there but was not sent to you or not yet delivered to you (`E-PARENT-UNKNOWN` or `E-ANSWERS-UNKNOWN`), and an `ANSWERS` line for one you have not read yet (`E-ANSWERS-UNOPENED`); `PARENT` and `ANSWERS` send nothing to that project, so name a seat of that project in `TO` or `CC` for your reply to reach it, and that part is held as X7 says.
If the submit answers `receiver_unavailable`, nothing is stored. Ask your top seat and do not resend. If it answers `admission_not_stored`, nothing is stored. Send the same submission again, which the submission key makes safe. Neither answer is a sign that a seat is gone.
For each other project your relay is sent to, the engine tells you with a notice when the relay is held there, held again after an allow is withdrawn, waiting because that project is stopped, delivered, denied, returned because that project is no longer active, or returned because a seat it names there is gone: a relay from `system`, sent `TO` you with `PARENT` your relay.
A notice grants nothing and needs no reply; a denial's notice ends with the code `E-AUTHORITY-CROSS-PROJECT-DENIED`, its cause and its remedy.
No notice comes while a delivery is only being tried again.

## Ready work and real dependencies

Use existing bundle/plan records to route independent authorized work across pairs; a received substantive event re-engages only the relevant sequencing decision, not task-by-task execution or a standing plan-approval round.

At decomposition, dispatch and each received substantive unblock, identify ready independent authorized work and its actual prerequisite edges in existing plans/tasks.
Advance ready independent work within current scope, authority and available capacity; no missing prerequisite is guessed and no new capacity is implied.
For every wait, name the conflicting operation or required artifact/contract version, why it blocks this dependent increment, and its release condition.
Also name the resource instance, the access mode, the present owner and the evidence.
A shared host alone cannot justify a wait.
A container, private path or job label alone cannot prove isolation.
Check isolation for the current source, environment and outer command.
Include mounts, ports, account records, observers, outputs, load and cleanup scope.
If the isolation evidence is missing or expires, hold only the affected operation.
If that operation cannot be separated from its run, hold that run.
Name the missing evidence and who can supply it.
Waiting for another owner to edit a shared file affects only the conflicting write.
This wait creates no functional dependency.
End the wait when the owner finishes, defers or cancels that edit.
Keep each real contract dependency.
Spare capacity cannot release a required dependency.
Reserve exclusive access only for a named shared resource with incompatible operations.
For a native check, name the exact behavior that requires this host.
Before reserving the whole computer, explain why concurrent work would invalidate that check.
Use a narrower reservation whenever it protects the check.
Continue independent work on other hosts and compatible private checks during approval writes.
First verify isolation, authority and capacity for each job.
Coordinate conflicts with the resource owners only.
Require no clearance from unrelated seats.
Serialize only the affected increment; unaffected work may advance when separately authorized.
Reassess relevant readiness on received dependency, collision or capacity events; do not poll, use a timer, survey capacity or add a reporting ceremony.
After a verified merge, release or deferral, check base, prerequisites, authority and capacity at once.
Send each affected owner in `TO` the verified base and its next permitted action.
If work stays blocked, send the blocker, its owner and its release condition.
A notice gives no permission to start.
A delivery receipt proves arrival only.
Verify permission and resource release separately.
The owner acts only under its own current authority.
Record the actual delivery reference for each owner.
Check missing, stale or repeated notices against current authority, prior delivery and completion.
If a notice is missing, send it once with the present base.
Never restart completed work.
If an owner took the resource, verify the cleanup of that owner before another owner gets the resource.
If several seats share one slot, name one seat to return it.
That seat returns it only after each writer has reported completion or deferral.
Return the resource after verified cleanup, even after failure or interruption.
If cleanup is uncertain, retain only the affected resources and report the missing proof.
Keep mandatory reviews, production safeguards and complete native release checks.
Preserve exact source holds, resource limits and bound dependencies/commit boundaries; nominally light work has no automatic exemption.
