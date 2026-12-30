"""B-2: shipped reviewer instructions and their packaging contract."""

import ast
import re

from test_kit_stage_a import KitTreeCase, PLUGINS, ROOT, _generator, _section

REVIEWERS = {
    "orchestrator-reviewer": ("adt-orchestrator", "adt-master"),
    "master-reviewer": ("adt-master",),
}
ASSETS = ("review-panels.md", "reviewer-spawn-prompts.md")
VERIFICATION_RULE = [
    "Re-running a claim's own checks never verifies it alone.",
    "For text, run a probe with a control against the behaviour the sentence states.",
    "For tests, run a mutant the tests should catch.",
    "File the outputs and name them in the review.",
]
REMOVED = (
    "become questions or are dropped",
    "Findings without evidence",
    "Convert weak claims into questions",
    "Convert E0-only findings into questions",
    "Review those relays on your own cadence",
)
PLAN_CLAIMS = "Every codebase claim in a plan carries its search or probe; the reviewer re-runs at least the ones the plan's correctness rests on, and for each completeness claim also derives its own search with a control."
RELEASE = "At release only, for the kit repository's own release, run `python3 tools/release-check.py full --out <dir under $HOME>`."
AUTHORITY = "For each claim, use `CLAIM_KINDS` and `CLAIM_CHECKS` in `tools/relay_engine/claims.py` and follow the verification rule above."
QUESTION = "Ask for an operator decision with a `KIND: QUESTION` relay addressed to `operator` (DD-v3-engine § 3)."
PLAIN = "Write every operator question in plain language: explain the decision and its consequences without requiring knowledge of relay internals."


DUTIES = {
    "orchestrator-reviewer": "Your addressed duties are the engine's verification requests and the final review of completed work immediately before merge.",
    "master-reviewer": "Your addressed duties are the engine's verification requests, the review of governance locks and, where the merge route assigns it to you, the final review of completed work immediately before merge.",
}
COPIED_RULINGS = (
    "Watch copied orchestrator rulings and authority-bearing relays passively for decomposition, routing, sequencing, stale state, scope or boundary, and verification risks.",
    "File a concrete risk as an advisory finding under your standing reviewer role without waiting for an addressed request.",
)
GOVERNANCE = "A governance lock is not citable before your parented `DESIGN-REVIEW` approves it, so review such a request when it arrives."


def expected_verification(role):
    """Independent wording for the complete section, including the timing override."""
    if role == "master-reviewer":
        advisory = "When you see a concrete risk, send one advisory finding to the seat that can correct it, and keep the Master Planner informed."
        locks = GOVERNANCE + "\nIf another approved lock names an earlier check by this seat, complete that named check."
        review = "Where the merge route assigns the final review to you, review the completed work actively and independently before that merge."
        route = "Where the route assigns an Orchestrator Reviewer, send that seat your open findings and add no second approval."
    else:
        advisory = "When you see a concrete risk, send one advisory finding to the seat that can correct it, and keep the Orchestrator Planner informed."
        locks = "If an approved lock names an earlier check by this seat, complete that named check."
        review = "Review completed work actively and independently before each merge."
        route = (
            "Answer the engine's merge claim with `KIND: REVIEW`, and an addressed gate review with its own envelope below.\n"
            "An approval of a merge claim carries one more header line: `MERGE_CLAIM: <claim> <repository> <PR> <head> <target branch>`.\n"
            "Set `PARENT` to the engine's merge claim.\n"
            "Its relay ID is the claim, and its body gives the repository ID.\n"
            "Take the PR, the full head and the target branch from the work that you reviewed, and compare them with the merge claim before you file.\n"
            "The engine refuses an approval without this line or with a value that differs from the claim, and it records no verdict.\n"
            "After such a refusal check `PARENT` first.\n"
            "Do not copy the values of the merge claim only to pass the check.\n"
            "Write the full commit of the target branch that your combined result used into the body, as `Reviewed base: <commit>`.\n"
            "The engine does not compare this commit.\n"
            "Only an approval carries the `MERGE_CLAIM` line.\n"
            "If you approved the wrong merge claim, correct the verdict on that claim with the same `PARENT`.\n"
            "The latest verdict for that claim counts.\n"
            "If you have not reviewed that claim, file `must-revise` at once and say that the approval was a mistake.\n"
            "Review the intended merge claim separately before you answer it.\n"
            "Only the reviewer that the merge route assigns gives this verdict, and nobody adds a second approval."
        )
    return f"""
{DUTIES[role]}
In a native v3 run, three parts govern the timing of each review duty in this file and in the adjacent guides: "During development", "Verification that cannot wait" and "Immediately before merge".
The last part, "Rules for each verification", says how to do a verification, not when.
For the 2.9.7 relay engine only, the addressed checkpoints keep their own rules.

### During development

Oversee the work passively.
Read the relays, changes and evidence that reach you, and note what the final review must check.
{advisory}
Name the affected work, the evidence and the smallest useful correction.
An advisory finding stops no work and needs no reply.
Do not start routine checks, test runs or review panels, and do not ask for replies, approvals or waits.
This holds for designs, plans, work in progress, corrections, test preparation and interim reports.
Keep each open finding, hold and operator decision in force.
This timing changes no other role's duties.

### Verification that cannot wait

The engine can hold an act until you answer its verification request.
If the engine marks a request as deferred, take no action on it until the final review.
Otherwise, verify only that claim and answer when the request arrives, also during development.
If the engine has no such mark, no request is deferred.
{locks}
These are the only early checks, and any other review request before completion gets advice at most.
For each early check, report to the responsible planner that the work depends on it.
Never approve automatically, and never treat passive oversight as a waiver.

### Immediately before merge

{review}
Confirm the exact head, the target revision and the combined result.
Compare the changes with the approved scope and the acceptance criteria.
Inspect the test records, the omissions, the required checks and every open finding, your own advisory findings included.
For each bundle whose work is in the PR, run `adt findings <relay_id>` and compare the printed bundle name.
For the bundle of the merge claim, use the relay ID of that claim.
For each other bundle, use a relay ID that the Planner named, and compare the named bundles with the changes in the PR.
The merge check covers only the bundle of the merge slip, so check the findings of each other bundle yourself.
For each other bundle, also check that its implementation report exists and that its verification has the answer approve.
Count a list only if it names the expected bundle and its last line starts with `complete:`.
Only exit 0 or 3 is a result.
A finding that the list marks as holding the merge counts as open here, also after a fix that nobody accepted yet.
Run the command again directly before your verdict, and name the bundle, the totals and the `read through` number in it.
A complete list grants nothing.
Answer each open deferred request for this work that is assigned to you, under its original request and with its own evidence.
Do not take over a request that is assigned to another reviewer.
Give an explicit verdict for this head, target revision and combined result, and name the evidence.
Withhold approval while evidence is missing or a blocking finding is open.
If the head, the target revision or the combined result changes, your verdict no longer counts.
Check the affected evidence again and give a new verdict.
Silence approves nothing.
{route}
This review grants no merge right and no waiver.

### Rules for each verification

Run the checks the claim rests on and follow the adjacent `review-panels.md` § Verification rule.
{AUTHORITY}
{RELEASE}
The release runner's planned subcommands are `consumers`, `frank`, `docs` and `all` (DD-v3-tests § 3.2); each must exist at the release head.
Cite each command's output file.
`CC` is visibility only; it is not a verification request or a reply obligation.
"""


def lines(text):
    return text.splitlines()


class TestReviewRules(KitTreeCase):
    def shared_copies(self, name):
        return {f"shared/{name}": self.canonical_text(f"shared/{name}"), **self.installed_shared_copies(name)}

    def test_advisory_template_has_no_brackets(self):
        for where, text in self.shared_copies("review-panels.md").items():
            with self.subTest(where=where):
                header = _section(text, "## Reviewer output").split("In the review body:", 1)[0]
                finding_lines = [line for line in text.splitlines() if line.startswith("FINDING:")]
                self.assertTrue(finding_lines)
                self.assertFalse(any("[" in line or "]" in line for line in finding_lines))
                self.assertIn("FINDING: advisory <summary>", header.splitlines())
                self.assertIn("FINDING: advisory <check-REF-index> <summary>", header.splitlines())

    def role_copies(self):
        for role, tiers in REVIEWERS.items():
            rel = f"skills/{role}/SKILL.md"
            copies = self.installed_texts(rel)
            self.assertEqual(set(copies), set(tiers))
            yield role, rel, self.canonical_text(rel)
            for tier, text in copies.items():
                yield role, f"plugins/{tier}/{rel}", text

    def test_reviewer_names_addressed_duties(self):
        for role, where, text in self.role_copies():
            with self.subTest(where=where):
                self.assertIn(DUTIES[role], _section(text, "## Verification requests").splitlines())

    def check_timing(self, role, body):
        self.assertEqual(body, expected_verification(role))

    def test_review_timing_text(self):
        for role, where, text in self.role_copies():
            with self.subTest(where=where):
                self.check_timing(role, _section(text, "## Verification requests"))

    def test_merge_base_text(self):
        expected = (
            "    A seat's merge needs the engine's act check to allow it at the PR's head and target.\n"
            "    If the merge rests on a reviewer's approval, compare its `Reviewed base` commit with the present commit of the target branch directly before the merge.\n"
            "    The engine checks the head and the target branch, but not this commit.\n"
            "    If the commits differ or the approval has no such line, stop the merge.\n"
            "    Ask the reviewer to check the affected evidence and give a new verdict on the same merge claim.\n"
            "    Before merging, verify the new approval and compare the target commit again.\n"
        )
        skill = "skills/orchestrator-planner/SKILL.md"
        for path in (ROOT / skill, PLUGINS / "adt-master" / skill, PLUGINS / "adt-orchestrator" / skill):
            with self.subTest(path=path):
                self.assertIn(expected, path.read_text(encoding="utf-8"))

    def test_review_timing_controls(self):
        for role in REVIEWERS:
            body = expected_verification(role)
            self.check_timing(role, body)
            entries = body.splitlines(keepends=True)

            def unique(fragment):
                line, = [entry for entry in entries if fragment in entry]
                return line

            deferred = unique("If the engine marks")
            immediate = unique("Otherwise, verify only")
            expiry = unique("your verdict no longer counts")
            changes = [
                (unique("Do not start routine checks"), ""),
                ("Oversee the work passively.\n", "Oversee the work passively.\nCheck each update.\n"),
                (immediate, ""),
                (unique("These are the only early checks"), ""),
                (unique("Never approve automatically"), ""),
                (unique("Give an explicit verdict"), ""),
                *[(expiry, expiry.replace(field, "")) for field in ("head", "target revision", "combined result")],
                (unique("second approval"), ""),
                (unique("This review grants no merge right"), ""),
                (deferred, ""),
                (unique("If the engine has no such mark"), ""),
                (unique("Answer each open deferred request"), ""),
                (unique("In a native v3 run, three parts govern"), ""),
                (deferred + immediate, immediate + deferred),
                (unique("Do not take over a request"), ""),
            ]
            self.assertEqual(len(changes), 17)
            for number, (before, after) in enumerate(changes, 1):
                with self.subTest(role=role, control=number):
                    self.assertEqual(body.count(before), 1)
                    changed = body.replace(before, after)
                    self.assertNotEqual(body, changed)
                    with self.assertRaises(AssertionError):
                        self.check_timing(role, changed)

    def test_review_timing_only_in_two_roles(self):
        targets = {where for _, where, _ in self.role_copies()}
        shipped = self.shipped_text_files()
        for marker in (
            "### During development",
            "### Verification that cannot wait",
            "### Immediately before merge",
            "### Rules for each verification",
            "Oversee the work passively.",
        ):
            with self.subTest(marker=marker):
                self.assertEqual({path for path, text in shipped.items() if marker in text.splitlines()}, targets)

    def test_governance_lock_review_stays(self):
        for role, where, text in self.role_copies():
            with self.subTest(where=where):
                self.assertEqual(GOVERNANCE in text.splitlines(), role == "master-reviewer")

    def test_audit_round_timing(self):
        # Pin the complete 2.9.7 instructions and envelopes without requiring a Git checkout.
        planner_legacy = """
After appending an audit-disposing round to `RECONCILE.md`, file one request to exactly the Orchestrator Reviewer naming that round's section range in `RECONCILE_RANGE`, for example `R16-R17`.
Use the request and reply envelopes below, with a new handoff id for each; the reply parents to the request.
The request can parent to the last disposed audit return of the round; the round itself need not have a relay.
The reviewer replies once per round with `DISPUTED: none` or the disputed item ids and a reason for each.
An item unlisted in that one reply has no objection; absence of the reply is not completion.
The reply is obliged and blocks nothing; answer disputes in a later reconcile round.
No lint rule watches this checkpoint in 2.9.7.

```text
KIND: RECONCILE
TO: <run>.orchestrator-reviewer
NEEDS: review
SUBJECT: <summary>
PARENT: <relay_id>

## Audit round — REVIEW REQUEST
Ceremony tier: <tiny | small | medium | large | production-risk>
Evidence target: <E1 | E2 | E3 | E4>
Operator decision required: no — round review
RECONCILE_RANGE: <section range>
ACTIONS_GIT_REF: none — read-only round-review request
FINAL_GIT_STATUS_SHORT: <paste exact output or unavailable — reason>
Record: <path to RECONCILE.md and supporting audit relays>
```

```text
KIND: RECONCILE
TO: <run>.orchestrator-planner
NEEDS: none
SUBJECT: <summary>
PARENT: <relay_id>

## Audit round — REVIEW REPLY
Ceremony tier: <tiny | small | medium | large | production-risk>
Evidence target: <E1 | E2 | E3 | E4>
Operator decision required: <yes — decision needed | no — review only>
DISPUTED: <none | disputed item ids>
Reasons: <one reason and evidence per disputed item, or none>
ACTIONS_GIT_REF: none — read-only review
FINAL_GIT_STATUS_SHORT: <paste exact output or unavailable — reason>
```
"""
        reviewer_legacy = """
A gate review request in `TO` obliges a reply on your review cadence using the reply envelope in `protocol.md` § Merge and live verification and Template L in the Orchestrator Planner's `handoff-templates.md`.
Include one `GATE_REVIEW_VERDICT`, `REVIEWED_HEAD` and `REVIEWED_BASE`.
For this field the closed set is `approve | must-revise | human-decision-required`; the general verdicts `reroute` and `reject-or-defer` are not values of `GATE_REVIEW_VERDICT`.
An approval that leaves a merge condition open uses `human-decision-required`.
Review exactly `GATE_HEAD`; if the PR has moved, reply `must-revise` and say so.
A reconcile review request in `TO` obliges one reply using the local envelope projection below.
The full rule home remains the Orchestrator Planner's `sitrep-reconciliation.md` § Audit-reconciliation checkpoint.
Address the reply to exactly the Orchestrator Planner, parent it to the request, and give one `DISPUTED: none | <item ids>` with a reason per disputed id.
These replies grant no merge or implementation authority.

Reconcile reply envelope projection:

```text
KIND: RECONCILE
TO: <run>.orchestrator-planner
NEEDS: none
SUBJECT: <summary>
PARENT: <relay_id>

Ceremony tier: <tiny | small | medium | large | production-risk>
Evidence target: <E1 | E2 | E3 | E4>
Operator decision required: <yes — decision needed | no — review only>
DISPUTED: <none | disputed item ids>
Reasons: <one reason and evidence per disputed item, or none>
ACTIONS_GIT_REF: none — read-only review
FINAL_GIT_STATUS_SHORT: <paste exact output or unavailable — reason>
```
"""
        planner = """
In a native v3 run, file no request for an audit round and wait for no reply.
Keep the round visible to the Orchestrator Reviewer: put that seat in `CC` of each relay that disposes a part of the round.
For the 2.9.7 relay engine only, use the request and the reply below.
""" + planner_legacy
        reviewer = reviewer_legacy.replace(
            "A reconcile review request in `TO` obliges one reply using the local envelope projection below.",
            "In a native v3 run, an audit round obliges no reply from you, and its record is part of your passive oversight.\n"
            "For the 2.9.7 relay engine only, a reconcile review request in `TO` obliges one reply using the local envelope projection below.",
        )
        for rel, heading, expected in (
            ("skills/orchestrator-planner/sitrep-reconciliation.md", "## Audit-reconciliation checkpoint", planner),
            ("skills/orchestrator-reviewer/SKILL.md", "## Addressed checkpoint duties", reviewer),
        ):
            copies = self.installed_texts(rel)
            self.assertEqual(set(copies), set(REVIEWERS["orchestrator-reviewer"]))
            for where, text in {rel: self.canonical_text(rel), **copies}.items():
                with self.subTest(rel=rel, where=where):
                    if heading == "## Audit-reconciliation checkpoint":
                        # Both example envelopes contain their own level-two headings.
                        self.assertEqual(text.splitlines().count(heading), 1)
                        self.assertEqual(text.splitlines().count("## Persistence rule"), 1)
                        tail = text.split(f"\n{heading}\n", 1)[1]
                        actual, boundary, _ = tail.partition("\n## Persistence rule\n")
                        self.assertTrue(boundary)
                    else:
                        actual = _section(text, heading)
                    self.assertEqual(actual, expected)

    def test_blocking_finding_needs_check(self):
        wanted = {
            "review-panels.md": [
                "FINDING: blocking <check-REF-index> <summary>",
                "FINDING: advisory <summary>",
                "FINDING: advisory <check-REF-index> <summary>",
                "Put `FINDING` lines in the relay's header block; `<check-REF-index>` is the 1-based position of a `REF` line in that header.",
                "A blocking finding's `REF` names the executed check's output.",
                "A finding from reading alone is `advisory`.",
                "The finding syntax is decided by `_findings` in `tools/relay_engine/header.py`; the status set is `_FINDING_STATUS` in `tools/relay_engine/schema.py`.",
                "No round cap applies; the loop signal is in DD-v3-engine § 8 and the round count in § 9.",
            ],
            "reviewer-spawn-prompts.md": [
                "- In the relay's header block, use `FINDING: blocking <check-REF-index> <summary>`; its `REF` names the executed check's output.",
                "- `<check-REF-index>` is the 1-based position of a `REF` line in that header; use `FINDING: advisory [<check-REF-index>] <summary>` for advisories.",
                "- A finding from reading alone is `advisory`.",
            ],
        }
        for name in ASSETS:
            for where, text in self.shared_copies(name).items():
                with self.subTest(where=where):
                    body = _section(text, "## Reviewer output" if name == ASSETS[0] else "## Shared review context")
                    for line in wanted[name]:
                        self.assertIn(line, lines(body))
                    for gone in REMOVED:
                        self.assertNotIn(gone, text)
                    if name == ASSETS[0]:
                        consolidation = lines(_section(text, "## Consolidation rules"))
                        self.assertIn("- A blocking finding blocks until `fix-accepted` or `withdrawn`; only the raiser or the orchestrator resolves it (DD-v3-engine § 8).", consolidation)
                        self.assertIn("- Panel verdicts `block` and `must-fix` map to `blocking` findings; `optional` maps to `advisory`.", consolidation)
                        self.assertIn("- Preserve reading-only findings as advisory observations.", consolidation)

    def test_reviewer_verification_rule(self):
        for where, text in self.shared_copies("review-panels.md").items():
            with self.subTest(where=where):
                self.assertEqual([line for line in lines(_section(text, "## Verification rule")) if line.strip()], VERIFICATION_RULE)
        for role, tiers in REVIEWERS.items():
            paths = [ROOT / "skills" / role / "SKILL.md"]
            paths += [PLUGINS / tier / "skills" / role / "SKILL.md" for tier in tiers]
            for path in paths:
                with self.subTest(path=path):
                    text = path.read_text(encoding="utf-8")
                    body = lines(_section(text, "## Verification requests"))
                    for line in (DUTIES[role], "Run the checks the claim rests on and follow the adjacent `review-panels.md` § Verification rule.", AUTHORITY, RELEASE, "The release runner's planned subcommands are `consumers`, `frank`, `docs` and `all` (DD-v3-tests § 3.2); each must exist at the release head.", "Cite each command's output file.", "`CC` is visibility only; it is not a verification request or a reply obligation."):
                        self.assertIn(line, body)
                    for gone in REMOVED:
                        self.assertNotIn(gone, text)
                    if role == "orchestrator-reviewer":
                        visibility = lines(_section(text, "## Orchestrator-review visibility gate"))
                        for line in COPIED_RULINGS:
                            self.assertIn(line, visibility)
        # Check every installed adjacent pointer, including spawn prompts.
        paths = list(PLUGINS.glob("*/skills/*/reviewer-spawn-prompts.md"))
        paths += [PLUGINS / tier / "skills" / role / "SKILL.md" for role, tiers in REVIEWERS.items() for tier in tiers]
        for path in paths:
            pointers = re.findall(r"`([a-z-]+\.md)` § (Verification rule|Verification[a-z ]*)", path.read_text(encoding="utf-8"))
            self.assertTrue(pointers, str(path))
            for name, heading in pointers:
                target = path.parent / name
                self.assertTrue(target.is_file(), str(target))
                self.assertIn(f"## {heading}", lines(target.read_text(encoding="utf-8")))

    def test_reviewer_skills_receive_review_panels(self):
        # Independent consumer row expectation catches a green reversion of the mirror.
        module = ast.parse(self.canonical_text("tools/check-generate-plugins.py"))
        mapping = next(n.value for n in module.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "LOCKED_SHARED_ASSETS" for t in n.targets))
        rows = {ast.literal_eval(k): v for k, v in zip(mapping.keys, mapping.values)}
        for name in ASSETS:
            self.assertEqual(set(ast.literal_eval(rows[name].args[0])), {"pair-planner", "orchestrator-planner", "orchestrator-reviewer", "master-reviewer"})
        for role, tiers in REVIEWERS.items():
            self.assertEqual(set(self.installed_texts(f"skills/{role}/SKILL.md")), set(tiers))
            for tier in tiers:
                for name in ASSETS:
                    with self.subTest(tier=tier, role=role, name=name):
                        banner = f"<!-- GENERATED by tools/generate-plugins.py from shared/{name} — kit v{_generator().KIT_VERSION}. Do not edit; edit the canonical source. -->\n\n"
                        expected = banner.encode() + (ROOT / "shared" / name).read_bytes()
                        path = PLUGINS / tier / "skills" / role / name
                        self.assertTrue(path.is_file(), str(path))
                        self.assertEqual(path.read_bytes(), expected)

    def test_plan_claims_carry_searches(self):
        anchors = {"pair-planner": "Decompose it into right-sized tasks with their file structure, and review it yourself before sending it (see Practices).", "pair-implementer": "Review your pair Planner's written plan before implementation."}
        for role, anchor in anchors.items():
            rel = f"skills/{role}/SKILL.md"
            copies = {rel: self.canonical_text(rel), **self.installed_texts(rel)}
            for where, text in copies.items():
                with self.subTest(role=role, where=where):
                    body = lines(text)
                    self.assertEqual(body.count(PLAN_CLAIMS), 1)
                    self.assertEqual(body[body.index(anchor) + 1], PLAN_CLAIMS)

    def test_spawn_prompts_question_rule(self):
        for where, text in self.shared_copies("reviewer-spawn-prompts.md").items():
            with self.subTest(where=where):
                self.assertIsNone(re.search(r"human[\s_-]*gate[\s_-]*required", text, re.I))
                intro = lines(text.split("## Shared review context", 1)[0])
                for line in (QUESTION, PLAIN, "Use `NEEDS: answer` for seat-to-seat questions.", "Follow `review-panels.md` § Verification rule for every spawned review."):
                    self.assertIn(line, intro)
