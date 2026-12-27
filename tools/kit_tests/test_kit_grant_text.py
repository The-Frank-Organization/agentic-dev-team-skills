"""The shipped authority guidance names engine decisions, not relay tokens."""

import re
import sys
from unittest.mock import patch

from test_kit_stage_a import KitTreeCase, ROOT


PAIR_ROLES = ("pair-implementer", "pair-planner")
MASTER_DOMAIN_ROLES = ("master-planner", "master-reviewer", "domain-planner", "domain-reviewer")
SCOPE_ROLES = (
    *PAIR_ROLES, *MASTER_DOMAIN_ROLES,
    "orchestrator-planner", "orchestrator-reviewer", "sprint-doc-setup",
)
OLD_IMPLEMENT = re.compile(
    r"\bDISPATCH IMPL\b|\b(?:the|exact|literal|bare|dispatch) token\b", re.IGNORECASE,
)
PAIR_RULE = (
    "Implementation authority requires a live implement slip.",
    "The engine may issue the slip when it admits an IMPL relay with `NEEDS: act`.",
    "The relay must name exactly one `TO`, an Implementer in the issuer's own project.",
    "Issuance requires usable lineage, an eligible issuer, and a repository binding.",
    "A pair Planner also needs live delegation.",
    "A restore hold prevents issuance unless the issuer is the operator.",
    "Admission alone does not grant a live slip.",
    "No text in a relay grants implementation authority.",
)

NO_IMP_RELAY = "This seat files no IMPL relay."
NO_MASTER_DOMAIN_IMP_RELAY = "No master or domain seat files an IMPL relay."
COMMISSIONED_FILING = "The commissioned pair's Planner files the IMPL relay under the commissioning PLAN's delegation."
DELEGATION_ISSUER = "Delegation comes from a PLAN with `NEEDS: act` filed by the Orchestrator Planner or the commissioning Master Planner."
STANDALONE_ISSUER = "In a standalone run, the operator files the IMPL relay directly."
OLD_OPERATOR_DELEGATION = "an operator PLAN in a standalone run"

DIRECT_ISSUERS = (
    "The operator or the Orchestrator Planner files a direct IMPL relay.",
    "The engine also accepts one from the commissioning Master Planner, "
    "but the master-tier rule forbids that seat to file one.",
    COMMISSIONED_FILING,
)
OLD_MASTER_PERMISSION = re.compile(r"commissioning Master Planner[^.\n]*\bcan file\b")


IC3 = (
    "The serving Orchestrator Planner holds the merge slip; a pair Planner and an Implementer never hold one.",
    "The pair Planner whose team owns the PR's head branch files the claim with `adt pr claim`, and the serving Orchestrator Planner requests the slip with `adt pr request-slip`.",
    "Filing a claim authorizes no merge, and a request that waits authorizes none either.",
    "A request waits for the operator when no reviewer can answer for the claim, the target is the protected release branch, a restore hold is on the project, or the claim is cut.",
    'A waiting request appears on the operator\'s page as the go-ahead item "PR N waits for your go-ahead.", and only the operator answers it there.',
    "After a new claim, at a new head or on a cut claim at the same head, the serving Orchestrator Planner requests the slip again, and the engine decides that request anew.",
    "A seat's merge needs the engine's act check to allow it at the PR's head and target.",
    "No text in a relay and no green test stands in for the slip.",
)
# R1's raisers make the old sentence 5 and its CHANGELOG repeat false.
OLD_IC3_GO_AHEAD = "In this alpha no page item and no command gives that go-ahead, so a waiting request stays waiting."
OLD_CHANGELOG_GO_AHEAD = "no page item or command gives the go-ahead"
OWN_KEY = "- Do not proxy-author relays for another seat. Submit each relay with your own seat's key."
OLD_OWN_ADDRESS = "`FROM` is your own address."
LINEAGE_BULLET = (
    "- The gated design-doc PLAN's `PARENT` names the PROCEED-TO-PLAN relay.",
    "  The approving DESIGN-REVIEW stays in the lineage through the design completion SITREP.",
)
LEGACY_BULLET_LABEL = "For the 2.9.7 relay engine only"
STEP6_PLANNER_ACTS = (
    "   The pair Planner sets that PLAN's `PARENT` to the PROCEED-TO-PLAN relay.",
    "   The pair Planner cites the locked design in `REF`.",
)
STEP6_REVIEWER = "   Keep the orchestrator reviewer, `<run>.orchestrator-reviewer`, on CC."
OLD_STEP6 = (
    "   Set that PLAN's `PARENT` to the PROCEED-TO-PLAN relay.",
    "   Cite the locked design in `REF`.",
    "   Keep the reviewer on CC.",
)
MERGE_EXIT = "Exit IMPL with branch, PR and report."
PLANNER_MERGE = (
    "- Deviations/hard triggers route to the operator; "
    "a team with no serving Orchestrator Planner gets no merge slip, "
    "because `adt pr claim` refuses it with `no-orchestrator`."
)
REVIEWER_MERGE = (
    "including that only the serving Orchestrator Planner holds a merge slip "
    "and that a seat's merge needs the engine's act check to allow it, and anti-self-authorization."
)
LEGACY_CITATION = "_".join(("AUTHORITY", "CHECK"))
PREAMBLE_END = "- Route escalations, blockers, scope deviations, and finishing choices"
OLD_MERGE = re.compile(
    r"\bDISPATCH MERGE\b|\b(?:the|exact|literal|bare|operative|merge) token\b",
    re.IGNORECASE,
)


class TestGrantText(KitTreeCase):
    def copies(self, role):
        rel = f"skills/{role}/SKILL.md"
        yield rel, self.canonical_text(rel)
        tiers = {"adt-master"}
        if role not in MASTER_DOMAIN_ROLES:
            tiers.add("adt-orchestrator")
        if role in (*PAIR_ROLES, "sprint-doc-setup"):
            tiers.add("adt-pair")
        installed = self.installed_texts(rel)
        self.assertEqual(set(installed), tiers)
        yield from ((f"plugins/{tier}/{rel}", text) for tier, text in installed.items())
        if role in PAIR_ROLES:
            variant = f"skills/variants/{role}/SKILL.md"
            yield variant, self.canonical_text(variant)

    def boundary_copies(self):
        name = "master-tier-boundary.md"
        yield f"shared/{name}", self.canonical_text(f"shared/{name}")
        copies = self.installed_shared_copies(name)
        self.assertEqual(set(copies), {f"adt-master/skills/{role}/{name}" for role in MASTER_DOMAIN_ROLES})
        yield from copies.items()

    def check_no_implementation_token(self, text):
        for line in text.splitlines():
            if "DISPATCH MERGE" in line and not re.search(
                r"\b(?:implementation|implement|IMPL)\b", line, re.IGNORECASE,
            ):
                continue
            self.assertNotRegex(line, OLD_IMPLEMENT)

    def check_pair_rule(self, text):
        for sentence in PAIR_RULE:
            self.assertIn(sentence, text)

    def check_delegation_rule(self, text):
        self.assertIn(DELEGATION_ISSUER, text)
        self.assertIn(STANDALONE_ISSUER, text)
        self.assertNotIn(OLD_OPERATOR_DELEGATION, text)

    def check_master_domain_rule(self, text, *, boundary=False, planner=False):
        if boundary:
            self.assertIn("No master or domain seat ever holds an implement slip.", text)
            self.assertIn(NO_MASTER_DOMAIN_IMP_RELAY, text)
        else:
            self.assertIn("This seat never holds an implement slip.", text)
            self.assertIn(NO_IMP_RELAY, text)
        self.assertIn("The engine issues implement slips only to Implementers.", text)
        if boundary or planner:
            self.assertIn(COMMISSIONED_FILING, text)

    def test_no_text_token_grants_implementation(self):
        preamble = "skills/variants/subordination-preamble.md"
        copies = [(preamble, self.canonical_text(preamble)), *self.boundary_copies()]
        for role in SCOPE_ROLES:
            copies.extend(self.copies(role))
        for where, text in copies:
            with self.subTest(where=where):
                self.check_no_implementation_token(text)

    def test_implement_slip_rule(self):
        for role in PAIR_ROLES:
            for where, text in self.copies(role):
                with self.subTest(where=where):
                    self.check_pair_rule(text)
                    if role == "pair-planner":
                        self.check_delegation_rule(text)
                if role == "pair-planner":
                    lines = [line.strip() for line in text.splitlines()]
                    for sentence in DIRECT_ISSUERS:
                        with self.subTest(where=where, pin=sentence):
                            self.assertEqual(lines.count(sentence), 1)
                    with self.subTest(where=where, pin="forbidden Master Planner permission"):
                        self.assertNotRegex(text, OLD_MASTER_PERMISSION)
                    with self.subTest(where=where, pin="adjacent direct-issuer sentences"):
                        self.assertIn("\n".join(DIRECT_ISSUERS), "\n".join(lines))

    def test_master_domain_hold_no_implement_slip(self):
        for where, text in self.boundary_copies():
            with self.subTest(where=where):
                self.check_master_domain_rule(text, boundary=True)
        for role in MASTER_DOMAIN_ROLES:
            for where, text in self.copies(role):
                with self.subTest(where=where):
                    self.check_master_domain_rule(text, planner=role.endswith("-planner"))

    def test_implementation_token_controls(self):
        merge_only = (
            "- Fenced examples of `DISPATCH MERGE` are inert. "
            "An operative merge token must be bare, unfenced, un-backticked, "
            "and alone on its own line in a valid relay addressed to the actor."
        )
        self.check_no_implementation_token(merge_only)
        for bad in (
            "No master/domain seat ever carries `DISPATCH IMPL` or `DISPATCH MERGE`.",
            "This skill fixes only the interface: enter with the token plus the locked plan relay.",
            "If `SCOPE_DIFF_RESULT` is `deviation-present`, do not issue the token.",
            "Wait for the exact token before acting.",
            "Wait for a literal token before acting.",
            "Wait for a bare token before acting.",
        ):
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                self.check_no_implementation_token(merge_only + "\n" + bad)

    def test_implement_slip_rule_controls(self):
        text = "\n".join(PAIR_RULE)
        self.check_pair_rule(text)
        for clause in (" with `NEEDS: act`", " in the issuer's own project"):
            with self.subTest(clause=clause), self.assertRaises(AssertionError):
                self.check_pair_rule(text.replace(clause, ""))

    def test_delegation_issuer_control(self):
        text = self.canonical_text("skills/pair-planner/SKILL.md")
        self.check_delegation_rule(text)
        with self.assertRaises(AssertionError):
            self.check_delegation_rule(text.replace(DELEGATION_ISSUER, OLD_OPERATOR_DELEGATION))

    def test_master_domain_rule_control(self):
        text = self.canonical_text("skills/master-planner/SKILL.md")
        self.check_master_domain_rule(text, planner=True)
        for sentence, replacement in (
            (NO_IMP_RELAY, ""),
            ("This seat never holds an implement slip.", "This seat ever holds an implement slip."),
        ):
            with self.subTest(sentence=sentence), self.assertRaises(AssertionError):
                self.check_master_domain_rule(text.replace(sentence, replacement), planner=True)

    def check_no_merge_token(self, text):
        for line in text.splitlines():
            self.assertNotRegex(line, OLD_MERGE)

    def test_no_text_token_grants_merge(self):
        preamble = "skills/variants/subordination-preamble.md"
        copies = [(preamble, self.canonical_text(preamble)), *self.boundary_copies()]
        for role in SCOPE_ROLES:
            copies.extend(self.copies(role))
        for where, text in copies:
            with self.subTest(where=where):
                self.check_no_merge_token(text)

    def check_merge_instruction_limits(self, text):
        for phrase in (
            "no engine command requests a merge slip",
            "goes ahead only when",
            "separate operator/orchestrator gate",
            "merge authority operator-only",
            "operator's act in this alpha",
        ):
            self.assertNotIn(phrase, text)
        self.assertNotRegex(text, r"(?i)\bgive (?:the |a |your )?go-ahead\b")
        self.assertNotRegex(text, r"(?i)\bask the operator for (?:a |the )?go-ahead\b")

    def check_ic3(self, text):
        self.check_merge_instruction_limits(text)
        self.assertNotIn(OLD_IC3_GO_AHEAD, text)
        lines = [line.strip() for line in text.splitlines()]
        for sentence in IC3:
            self.assertEqual(lines.count(sentence), 1, sentence)
        self.assertIn("\n".join(IC3), "\n".join(lines))

    def test_merge_slip_rule(self):
        for where, text in self.copies("orchestrator-planner"):
            with self.subTest(where=where):
                self.check_merge_instruction_limits(text)
        with self.subTest(where="CHANGELOG.md"):
            changelog = self.canonical_text("CHANGELOG.md")
            self.check_merge_instruction_limits(changelog)
            self.assertNotIn(OLD_CHANGELOG_GO_AHEAD, changelog)
        preamble = "skills/variants/subordination-preamble.md"
        with self.subTest(where=preamble):
            self.check_ic3(self.canonical_text(preamble))
        for where, text in self.boundary_copies():
            with self.subTest(where=where):
                self.assertIn("No master or domain seat ever holds a merge slip.", text)
        for role in MASTER_DOMAIN_ROLES:
            for where, text in self.copies(role):
                with self.subTest(where=where):
                    self.assertIn("This seat never holds a merge slip.", text)
        for where, text in self.copies("sprint-doc-setup"):
            with self.subTest(where=where):
                self.check_ic3(text)
                self.assertIn("\n".join(("Text tokens grant nothing.", *IC3)), "\n".join(
                    line.strip().removeprefix("- ") for line in text.splitlines()
                ))
        for where, text in self.copies("orchestrator-reviewer"):
            with self.subTest(where=where):
                self.check_merge_instruction_limits(text)
                self.assertEqual(sum(line.endswith(REVIEWER_MERGE) for line in text.splitlines()), 1)
                for sentence in IC3:
                    self.assertNotIn(sentence, text)
        for role in PAIR_ROLES:
            for where, text in self.copies(role):
                # A subordinate copy contains the preamble and the standalone body.
                if "**Subordinate operation (derived variant).**" in text:
                    preamble_text, separator, _ = text.partition(PREAMBLE_END)
                    with self.subTest(where=where, section="preamble"):
                        self.assertTrue(separator)
                        self.check_ic3(preamble_text)
                    text = text.partition("- The body below is the adt-pair base skill")[2]
                with self.subTest(where=where, section="body"):
                    self.check_merge_instruction_limits(text)
                    self.assertEqual(text.splitlines().count(PLANNER_MERGE), int(role == "pair-planner"))
                    if role == "pair-implementer":
                        self.assertNotIn("merge-authorization relay", text)
                        self.assertNotIn("unless a separate", text)
                        self.check_ic3(text)
                        self.assertIn("\n".join((*IC3, MERGE_EXIT,
                            "Report evidence honestly: tests are E2; runtime checks are E3; deployed tenant proof is E4.",
                            "Do not label work complete before the required evidence level is reached.",
                        )), text)
                        self.assertNotIn(LEGACY_CITATION, text)
                        self.assertIn("The engine's act check never allows a merge for an Implementer seat", text)
                    else:
                        for sentence in IC3:
                            self.assertNotIn(sentence, text)

    def test_adopting_run_template_labels(self):
        rel = "skills/orchestrator-planner/handoff-templates.md"
        installed = self.installed_texts(rel)
        self.assertEqual(set(installed), {"adt-master", "adt-orchestrator"})
        copies = [(rel, self.canonical_text(rel))]
        copies.extend((f"plugins/{tier}/{rel}", text) for tier, text in installed.items())
        anchors = (
            ("F1", "in an adopting run, record `PLAN_ARTIFACT` and `PLAN_SHA256` here."),
            ("K", "an adopting run checks the PR head and base again before granting."),
            ("K", "If either pin differs, file a new Template L request"),
            ("G", "omit that line when the run does not adopt reviewer checkpoints."),
        )
        for where, text in copies:
            sections = {}
            template = None
            for line in text.splitlines():
                heading = re.match(r"^## Template ([A-Z0-9]+) — ", line)
                if heading:
                    template = heading[1]
                    sections.setdefault(template, [])
                elif template:
                    sections[template].append(line)
            for template, anchor in anchors:
                with self.subTest(where=where, template=template, anchor=anchor):
                    matches = [line for line in sections.get(template, ()) if anchor in line]
                    self.assertEqual(len(matches), 1, anchor)
                    self.assertIn("for the 2.9.7 relay engine only", matches[0].lower())

    def test_merge_gate_wording_census(self):
        pattern = re.compile(r"merge grant|merge-grant|gated separately|separately gated", re.I)
        for role in SCOPE_ROLES:
            path = f"skills/{role}/SKILL.md"
            lines = self.canonical_text(path).splitlines()
            if role == "sprint-doc-setup":
                label = '- `DISPATCH_ID`: For the 2.9.7 relay engine only, the merge grant/claim pair in this item applies.'
                duty = ('  authority-chain relays — PLAN, PLAN-REVIEW, IMPL, and the merge grant/claim pair — carry handoff-scoped ids, and each `PARENT_DISPATCH_ID` names its immediate predecessor; every other relay in the cycle carries the cycle id.',
                        '  PLAN, PLAN-REVIEW, and IMPL each use their own unique handoff id at the parent edge; a reissued PLAN or PLAN-REVIEW increments its numeric suffix (`-2`, `-3`, …) without asking the orchestrator; the merge grant/claim pair shares its merge-handoff id; non-authority-chain status relays carry the cycle id, never a handoff id.')
                self.assertIn(label, lines)
                index = lines.index(label)
                self.assertEqual(tuple(lines[index + 1:index + 3]), duty)
                del lines[index + 1:index + 3]
            for line in lines:
                if pattern.search(line):
                    with self.subTest(where=path, line=line):
                        self.assertTrue("2.9.7" in line or "merge slip" in line, line)
        planner = self.canonical_text("skills/orchestrator-planner/SKILL.md")
        self.assertNotIn("human-gated merge", planner)
        self.assertIn("    " + IC3[3] + "\n    " + IC3[4], planner)

    @staticmethod
    def bullets(text):
        """Split top-level `- ` bullets with their two-space continuation lines."""
        groups, current = [], None
        for line in text.splitlines():
            if line.startswith("- "):
                current = [line]
                groups.append(current)
            elif current is not None and line.startswith("  ") and line.strip():
                current.append(line)
            else:
                current = None
        return groups

    @staticmethod
    def bare(line):
        """A bullet line's text without its indent or its leading dash."""
        return line.strip().removeprefix("- ")

    def check_lineage_bullet(self, text):
        bullets = self.bullets(text)
        self.assertIn(list(LINEAGE_BULLET), bullets, "Lineage bullet missing")
        lineage = [self.bare(line) for line in LINEAGE_BULLET]
        for bullet in bullets:
            if LEGACY_BULLET_LABEL in bullet[0]:
                parts = [self.bare(part) for part in bullet]
                for line in lineage:
                    self.assertNotIn(line, parts, "Lineage line inside a 2.9.7-only bullet")
        self.assertEqual([self.bare(line) for line in text.splitlines()].count(lineage[0]), 1,
                         "PARENT lineage line repeated")

    def test_sprint_doc_setup_own_key_and_lineage(self):
        for where, text in self.copies("sprint-doc-setup"):
            with self.subTest(where=where):
                self.assertEqual(text.splitlines().count(OWN_KEY), 1)
                self.assertNotIn(OLD_OWN_ADDRESS, text)
                self.check_lineage_bullet(text)

    def test_lineage_bullet_control(self):
        rel = "skills/sprint-doc-setup/SKILL.md"
        text = self.canonical_text(rel)
        lines = text.splitlines()
        start = lines.index(LINEAGE_BULLET[0])
        previous = max(i for i in range(start) if lines[i].startswith("- "))
        self.assertIn(LEGACY_BULLET_LABEL, lines[previous])
        # Folding the two lines back under the preceding 2.9.7-only bullet must fail.
        moved = lines[:start] + ["  " + LINEAGE_BULLET[0][2:]] + lines[start + 1:]
        with self.assertRaisesRegex(AssertionError, "Lineage bullet missing"):
            self.check_lineage_bullet("\n".join(moved))

    def test_lineage_duplicate_in_legacy_bullet_control(self):
        rel = "skills/sprint-doc-setup/SKILL.md"
        lines = self.canonical_text(rel).splitlines()
        start = lines.index(LINEAGE_BULLET[0])
        # Keep the new bullet and also leave the PARENT line in the 2.9.7-only bullet.
        duplicated = lines[:start] + ["  " + LINEAGE_BULLET[0][2:]] + lines[start:]
        with self.assertRaisesRegex(AssertionError, "Lineage line inside a 2.9.7-only bullet"):
            self.check_lineage_bullet("\n".join(duplicated))

    def test_orchestrator_planner_step6_actors(self):
        for where, text in self.copies("orchestrator-planner"):
            with self.subTest(where=where):
                step = text.split("6. **DESIGN completion -> PROCEED-TO-PLAN**", 1)[1].split("\n7. ", 1)[0]
                lines = step.splitlines()
                for line in (*STEP6_PLANNER_ACTS, STEP6_REVIEWER):
                    self.assertEqual(lines.count(line), 1, line)
                for line in OLD_STEP6:
                    self.assertNotIn(line, lines)
        # Step 6 names the reviewer as Template D's CC line does.
        templates = self.canonical_text("skills/orchestrator-planner/handoff-templates.md")
        template_d = templates.split("\n## Template D — ", 1)[1].split("\n## ", 1)[0]
        self.assertIn("<run>.orchestrator-reviewer", template_d)

    def test_merge_token_controls(self):
        for bad in (
            "The merge grant is `DISPATCH MERGE`.",
            "Only the exact token permits a merge.",
            "Only the literal token permits a merge.",
            "Require a bare token before merging.",
            "The token grants the merge.",
        ):
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                self.check_no_merge_token(bad)


REFUSAL_FILES = """## Files in a refusal

A refusal is a review with a verdict other than `approve`.
A `DESIGN-REVIEW` refusal counts from any seat.
A `PLAN-REVIEW` or `REVIEW` refusal counts only from the Implementer who is to get the implement slip.
A reply to a claim verification has its own rule and is not meant here. The engine holds each commit until that claim is approved or waived.
An IMPL relay of a Planner gets no implement slip while a file in its parent chain is blocked.
A refusal that counts blocks each file that it cites with `REF`, also a design of another team or the output of a check.
If it cites no file of its request, it also blocks the files of the request.
Only in that case, a file of the request that is already locked with the same bytes stays free.
A `REF` to a relay is not a file.
So cite each file that you refuse, and name background files in the body, with path and digest.
Keep each `REF` that a blocking finding needs, and say in the body that this file needs a review too."""
REFUSAL_RECOVERY = """A withdrawn finding does not unblock a file.
Only an approval by the Implementer who is to get the implement slip does, later in the same parent chain.
List each blocked file by the rules in `skills/pair-implementer/SKILL.md` § Files in a refusal.
If the refusal cites no file of its request, the files of the request are blocked too, except those that are already locked with the same bytes.
File a new request in the same chain, with that Implementer on `TO` and a `REF` for each listed file.
Use `KIND: DESIGN` after a `DESIGN-REVIEW` refusal, and for each file that is a design of this chain. A `PLAN-REVIEW` approval does not unblock these files.
Use `KIND: PLAN` for the other files after a `PLAN-REVIEW` or `REVIEW` refusal.
If both kinds are necessary, file two requests, the design request first.
The Implementer reviews each file and approves with a `REF` for each one, at the same bytes as in the request.
The Implementer answers a design request with `DESIGN-REVIEW` and a plan request with `PLAN-REVIEW`. An approval with `KIND: REVIEW` unblocks nothing.
After a design approval continue with step 6. After a plan approval continue with step 9.
Never leave a blocked file out to get a slip."""


class TestTemplateAdmission(KitTreeCase):
    """Fill Kit handoff headers and admit the chain through the Engine fixture."""

    def setUp(self):
        with patch.object(sys, "path", [str(ROOT / "tools"), *sys.path]):
            from relay_engine.tests.test_slips import SlipStore
            from relay_engine.slips import _evidence
            from relay_engine.submit import read_guard
            from relay_engine.tests.test_submit import IMPL, ORCH, OTHER, PLANNER, draft

        self.store_type = SlipStore
        self.evidence, self.read_guard = _evidence, read_guard
        self.other = OTHER
        self.impl, self.orch, self.planner = IMPL, ORCH, PLANNER
        self.draft = draft
        self.handoffs = self.canonical_text("skills/orchestrator-planner/handoff-templates.md")

    def store(self):
        store = self.store_type()
        self.addCleanup(store.doCleanups)
        store.setUp()
        return store

    def handoff(self, heading):
        section = self.handoffs.split(f"\n## {heading}", 1)[1]
        return section.split("\n```text\n", 1)[1].split("\n```", 1)[0]

    def fill(self, block, *, parent=None, artifact=None, needs=None, artifacts=()):
        head, _, body = block.partition("\n\n")
        lines = []
        for line in head.splitlines():
            if line.startswith("REF:"):
                if artifact is not None:
                    lines.append(f"REF: file:{artifact}")
                lines.extend(f"REF: {ref}" for ref in artifacts)
                continue
            if line.startswith("PARENT:"):
                line = f"PARENT: {parent}" if parent is not None else "BUNDLE: b1"
            if line.startswith("NEEDS:") and needs is not None:
                line = f"NEEDS: {needs}"
            for placeholder, value in (
                ("<team>.planner", self.planner.address),
                ("<team>.implementer", self.impl.address),
                ("<run>.orchestrator-planner", self.orch.address),
                ("<run>.orchestrator-reviewer", "v3.orchestrator-reviewer"),
                ("<approve | must-revise | reject-narrow | human-decision-required>", "approve"),
                ("<repository_id>", "bivpak"),
                ("<summary>", "Kit template chain"),
            ):
                line = line.replace(placeholder, value)
            lines.append(line)
        return ("\n".join(lines) + "\n\n" + body + "\n").encode()

    def test_template_b_ref_exists_at_submission(self):
        template = self.handoff("Template B — ")
        store = self.store()
        audit = store.plan.with_name("audit.md")
        audit.write_text("Reconciled audit.\n", encoding="utf-8")
        for path in (audit, None):
            with self.subTest(path=path):
                self.assertIsNotNone(store.submit(self.fill(template, artifact=path), self.orch).relay_id)
        store.refused("E-REF-UNRESOLVED",
                      self.fill(template, artifact=audit.with_name("not-yet-written.md")), self.orch)
        self.assertIn("REF: file:<reconciled_audit_path; omit line when absent>",
                      template.partition("\n\n")[0].splitlines())

    def test_template_d_delegation_reaches_impl(self):
        template = self.handoff("Template D — ")
        head = template.partition("\n\n")[0]
        needs = re.search(r"(?m)^NEEDS: (.+)$", head)[1]
        # An unmodified old template selects 'none' even when it delegates.
        delegating_needs = "act" if needs == "<act | none>" else needs
        uses_proceed = "uses this PROCEED-TO-PLAN relay as `PARENT`" in template
        for label, selected_needs, plan_uses_proceed, should_issue in (
            ("shipped delegation", delegating_needs, uses_proceed, True),
            ("no delegation", "none", True, False),
            ("old PLAN parent", "act", False, False),
        ):
            with self.subTest(chain=label):
                store = self.store()
                start = store.submit(self.fill(self.handoff("Template B — ")), self.orch)
                request = store.submit(self.fill(self.canonical_text("shared/design-request-template.md")
                                                 .split("\n```text\n", 1)[1].split("\n```", 1)[0],
                                                 parent=start.relay_id, artifact=store.design))
                design = store.submit(self.fill(self.handoff("Template C — "), parent=request.relay_id,
                                                artifact=store.design), self.impl)
                completed = store.submit(self.fill(self.handoff("DESIGN-completion SITREP — "),
                                                   parent=design.relay_id))
                proceed = store.submit(self.fill(template, parent=completed.relay_id,
                                                 needs=selected_needs), self.orch)
                parent = proceed if plan_uses_proceed else design
                plan = store.submit(self.draft(kind="PLAN", needs="review", to=self.impl.address,
                                               parent=parent.relay_id,
                                               refs=("file:" + str(store.design), "file:" + str(store.plan))))
                approval = store.answer(plan, "approve", store.plan)
                store.verify(design)
                store.verify(approval)
                impl = store.submit(self.fill(self.handoff("Template E — "), parent=approval.relay_id))
                if should_issue:
                    self.assertEqual(store.act().slip_id, store.issued(impl))
                    self.assertEqual(store.act().outcome, "allow")
                else:
                    self.assertIsNone(store.slip(impl))
                    store.code("lineage-incomplete")

    def test_refusal_text_in_pair_skills(self):
        def check(text, role, block):
            lines = text.splitlines()
            self.assertEqual(text.count(block), 1, role)
            start = lines.index(block.splitlines()[0])
            end = start + len(block.splitlines())
            self.assertEqual(lines[start:end], block.splitlines())
            if role == "pair-implementer":
                self.assertEqual(lines.count("## Files in a refusal"), 1)
                self.assertEqual(text.split(block, 1)[1].lstrip().splitlines()[0],
                                 "## Ready work and real dependencies")
            else:
                self.assertTrue(lines[start - 1].startswith("Do not proceed to a design-doc-backed PLAN"))
                self.assertTrue(lines[end].startswith("6. **DESIGN completion report and hold**"))

        for role, block in (("pair-implementer", REFUSAL_FILES), ("pair-planner", REFUSAL_RECOVERY)):
            path = f"skills/{role}/SKILL.md"
            canonical = self.canonical_text(path)
            check(canonical, role, block)
            check(self.canonical_text(f"skills/variants/{role}/SKILL.md"), role, block)
            copies = self.installed_texts(path)
            self.assertEqual(set(copies), {"adt-pair", "adt-orchestrator", "adt-master"})
            for tier, text in copies.items():
                with self.subTest(role=role, tier=tier):
                    check(text, role, block)

            lines = block.splitlines()
            for broken in (lines[:-1], [*lines[:-2], lines[-1], lines[-2]]):
                with self.assertRaises(AssertionError):
                    check(canonical.replace(block, "\n".join(broken)), role, block)

    def test_refusal_files_and_recovery(self):
        # Each row gets its own ledger. A, B and C are files, P is the plan.
        # The last column is the file that must still block issuance.
        rows = (
            # row, refusal, named files, later design approvals, later plan approvals, blocked
            ("1",  "DESIGN-REVIEW", "ABC", "A",   "P",  "B"),
            ("2",  "DESIGN-REVIEW", "ABC", "ABC", "P",  None),
            ("3",  "DESIGN-REVIEW", "A",   "A",   "P",  None),
            ("4",  "DESIGN-REVIEW", "B",   "B",   "P",  "A"),
            ("5a", "PLAN-REVIEW",   "PC",  "",    "P",  "C"),
            ("5b", "REVIEW",        "PC",  "",    "P",  "C"),
            ("6a", "PLAN-REVIEW",   "PA",  "",    "PA", "A"),
            ("6b", "PLAN-REVIEW",   "PA",  "A",   "P",  None),
            ("7",  "PLAN-REVIEW",   "PC",  "",    "P",  None),
        )
        for row, kind, named, design, plan, blocked in rows:
            with self.subTest(row=row):
                self.check_refusal_chain(row, kind, named, design, plan, blocked)

    def check_refusal_chain(self, row, kind, named, design, plan, blocked):
        store = self.store()
        files = {"A": store.design, "B": store.plan.with_name("second.md"),
                 "C": store.plan.with_name("check.log"), "P": store.plan}
        files["B"].write_bytes(b"second design\n")
        files["C"].write_bytes(b"check output\n")

        def refs(keys):
            return tuple("file:" + str(files[key]) for key in keys)

        def design_request(parent, keys):
            template = self.canonical_text("shared/design-request-template.md").split("\n```text\n", 1)[1]
            return self.fill(template.split("\n```", 1)[0], parent=parent.relay_id, artifacts=refs(keys))

        def approve_design(parent, keys):
            request = store.submit(design_request(parent, keys))
            approval = store.submit(self.fill(self.handoff("Template C — "), parent=request.relay_id,
                                              artifacts=refs(keys)), self.impl)
            store.verify(approval)
            completed = store.submit(self.fill(self.handoff("DESIGN-completion SITREP — "),
                                               parent=approval.relay_id))
            return store.submit(self.fill(self.handoff("Template D — "), parent=completed.relay_id,
                                          needs="act"), self.orch)

        def plan_request(parent, keys):
            return store.submit(self.draft(kind="PLAN", needs="review", to=self.impl.address,
                                           cc=self.other.address, parent=parent.relay_id, refs=refs(keys)))

        def issue(parent, keys):
            request = plan_request(parent, keys)
            approval = store.answer(request, "approve", *(files[key] for key in keys))
            store.verify(approval)
            return store.submit(self.fill(self.handoff("Template E — "), parent=approval.relay_id))

        def denied(impl, key):
            self.assertIsNone(store.slip(impl))
            store.code("lineage-incomplete")
            with self.read_guard(store.conn):
                failure, _, objection = self.evidence(
                    store.conn, impl.relay_id, self.planner.seat_id, self.impl.seat_id)
            self.assertEqual(failure, "lineage-incomplete")
            self.assertIsNotNone(objection)
            self.assertEqual(objection, (str(files[key]), refusal.relay_id, request.relay_id))

        start = store.submit(self.fill(self.handoff("Template B — ")), self.orch)
        if kind == "DESIGN-REVIEW":
            request = store.submit(design_request(start, "A"))
        else:
            request = plan_request(approve_design(start, "A"), "PA")

        # Row 7 differs from 5a only in the seat that refuses and withdraws.
        reviewer = self.other if row == "7" else self.impl
        finding = "blocking 3 check output" if named == "ABC" else "blocking 1 review"
        body = "Review the cited files.\n"
        if row == "3":
            finding = "advisory background"
            body = f"Background only: {files['B']}\n"
        refusal = store.submit(self.draft(kind=kind, verdict="must-revise", parent=request.relay_id,
                                          to=self.planner.address, refs=refs(named), findings=(finding,),
                                          body=body), reviewer)
        withdrawn = store.submit(self.draft(parent=refusal.relay_id, to=self.planner.address,
                                            resolves=("F1 withdrawn checked again",)), reviewer)
        self.assertEqual(store.conn.execute("SELECT status FROM findings WHERE handle = 1").fetchone(),
                         ("withdrawn",))

        # Prove the intermediate refusal in both recovery cases before repairing it.
        parent = withdrawn
        if row == "2":
            parent = issue(approve_design(parent, "A"), "P")
            denied(parent, "B")
        elif row == "6b":
            parent = issue(parent, "PA")
            denied(parent, "A")
        if design:
            parent = approve_design(parent, design)
        impl = issue(parent, plan)
        if blocked:
            denied(impl, blocked)
        else:
            slip_id = store.issued(impl)
            answer = store.act()
            self.assertEqual(answer.outcome, "allow")
            self.assertEqual(answer.slip_id, slip_id)
