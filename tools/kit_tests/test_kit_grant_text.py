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

    def test_go_ahead_notice_lines(self):
        waiting = "    " + IC3[4]
        notice = (
            "    When the operator gives the go-ahead for a waiting request, the engine sends you a SITREP from `system` that names the PR and the claim.",
            "    This notice grants nothing and needs no reply.",
            "    Run `adt pr request-slip --claim ID` again with that claim, and follow the answer.",
        )

        def check(text, path):
            lines = text.splitlines()
            self.assertEqual(lines.count(waiting), 1, path)
            index = lines.index(waiting)
            self.assertEqual(lines[index + 1:index + 4], list(notice), path)
            steps = [i for i, line in enumerate(lines) if re.match(r"^\d+\. ", line)]
            previous = max((i for i in steps if i < index), default=-1)
            following = min((i for i in steps if i > index), default=-1)
            self.assertGreaterEqual(previous, 0, path)
            self.assertGreater(following, index + 3, path)
            self.assertTrue(lines[previous].startswith("10. **MERGE/LIVE-VERIFY**"), path)
            self.assertTrue(lines[following].startswith("11. **SITREP reconciliation**"), path)
            for sentence in notice:
                self.assertEqual(text.count(sentence.strip()), 1, path)

        copies = list(self.copies("orchestrator-planner"))
        for path, text in copies:
            check(text, path)
        for path, text in copies:
            for sentence in notice:
                with self.assertRaises(AssertionError, msg=path):
                    check(text.replace(sentence + "\n", "", 1), path)
            block = "\n".join(notice) + "\n"
            moved = text.replace(block, "", 1).splitlines()
            step = next(i for i, line in enumerate(moved) if line.startswith("11. **SITREP reconciliation**"))
            moved[step + 1:step + 1] = notice
            with self.assertRaises(AssertionError, msg=path):
                check("\n".join(moved), path)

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
Never leave a blocked file out to get a slip.
An approval of a revised file with a new name does not unblock the old file.
A new name or a new parent alone does not resolve a finding.
If a revised file replaces a blocked file, keep the old file and each earlier review unchanged, and ask nobody to approve the old file.
If another seat than the Implementer refused, first ask that seat with `NEEDS: answer` whether the revised files resolve each of its findings. If that seat is gone, ask another independent reviewer.
Then file a new request for the revised files on the last relay before the refused request in whose parent chain no file is blocked. You must be the sender or a recipient of that relay. If there is no such relay, stop and ask the Orchestrator Planner, or the operator in a standalone run.
If the refused request itself had no `PARENT`, file the new request also without `PARENT`, with the same `BUNDLE` line.
Cite the revised files with `REF`, and never an old file that they replace.
Cite also each other blocked file of the old chain that the work still uses.
In the body name the refusal, each of its findings, each old file with path and digest, and the answer of the other seat if there is one. For each blocked file that you do not cite, say why the work does not use it.
The Implementer who is to get the implement slip checks the revised files against each earlier finding, says for each one what resolves it, and approves only if all are resolved.
For the implement slip the engine does not compare the new chain with the old refusal, so this review is the only check there.
A blocking finding of the old review that is not closed still holds the merge of the bundle, unless the operator waived the review and the waiver showed this finding. A waiver does not close the finding.
After the new approval, the seat that raised the finding closes it with `RESOLVE: F<n> withdrawn REASON`, and the reason names the new review. If that seat is gone, an Orchestrator Planner can close it.
After the approval of a revised design continue with step 6, and file the completion report, the plan and each later relay again.
After the approval of a revised plan continue with step 9. The delegation before the refused request stays valid.
No approval of a replaced file moves to the new chain."""


class TestTemplateAdmission(KitTreeCase):
    """Fill Kit handoff headers and admit the chain through the Engine fixture."""

    def setUp(self):
        with patch.object(sys, "path", [str(ROOT / "tools"), *sys.path]):
            from relay_engine import queries, raisers
            from relay_engine.tests.test_claims import REVIEWER
            from relay_engine.tests.test_slips import SlipStore, with_repo
            from relay_engine.slips import _evidence
            from relay_engine.submit import read_guard
            from relay_engine.tests.test_submit import IMPL, ORCH, OTHER, PLANNER, SEATS, draft

        self.queries, self.raisers = queries, raisers
        self.operator, self.reviewer = SEATS["operator"], REVIEWER
        self.with_repo = with_repo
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

    def governing_plan(self, store, *, delegate=False):
        template = self.handoff("Template D — ")
        return store.submit(self.fill(template, needs="act" if delegate else "none"), self.orch)

    def dispatch(self, approval):
        return self.fill(self.handoff("Template E — "), parent=approval.relay_id)

    def assert_not_member(self, store, data, sender):
        def counts():
            return store.conn.execute(
                "SELECT (SELECT count(*) FROM relays), (SELECT count(*) FROM slips)"
            ).fetchone()

        before = counts()
        store.refused("E-PARENT-NOT-MEMBER", data, sender)
        self.assertEqual(counts(), before)

    def test_direct_impl_needs_membership(self):
        for case in ("direct", "missing", "summary", "revised"):
            with self.subTest(case=case):
                store = self.store()
                go = self.governing_plan(store)
                if case == "revised":
                    first = store.ask("plan", go, store.plan)
                    original = store.answer(first, "approve", store.plan, cc=self.orch.address)
                    store.verify(original)
                    store.plan.write_bytes(b"revised plan\n")
                request = store.ask("plan", go, store.plan)
                cc = self.orch.address if case == "direct" else self.reviewer.address
                approval = store.answer(request, "approve", store.plan, cc=cc)
                store.verify(approval)
                if case == "summary":
                    store.submit(self.draft(to=self.orch.address, parent=approval.relay_id))
                data = self.dispatch(approval)
                if case == "direct":
                    store.issued(store.submit(data, self.orch))
                else:
                    self.assert_not_member(store, data, self.orch)

    def test_missing_issuer_needs_a_new_request(self):
        store = self.store()
        go = self.governing_plan(store)
        request = store.ask("plan", go, store.plan)
        first = store.answer(request, "approve", store.plan, cc=self.reviewer.address)
        store.verify(first)
        second = store.answer(request, "approve", store.plan, cc=self.orch.address)
        self.assertIsNone(store.request(second))
        self.assert_not_member(store, self.dispatch(first), self.orch)
        admitted = store.submit(self.dispatch(second), self.orch)
        self.assertIsNone(store.slip(admitted))

        # The same file on a new request can acquire a new lock.
        fresh = store.ask("plan", go, store.plan)
        self.assertNotEqual(fresh.relay_id, request.relay_id)
        approval = store.answer(fresh, "approve", store.plan, cc=self.orch.address)
        store.verify(approval)
        impl = store.submit(self.dispatch(approval), self.orch)
        store.issued(impl)
        self.assertEqual(store.claim_artifacts(impl), {("plan", approval.relay_id): [str(store.plan)]})

    def test_membership_gives_no_authority(self):
        store = self.store()
        go = self.governing_plan(store, delegate=True)
        request = store.ask("plan", go, store.plan)
        approval = store.answer(request, "approve", store.plan,
                                cc=f"{self.reviewer.address}, {self.other.address}")
        store.verify(approval)
        data = self.dispatch(approval)
        for sender in (self.reviewer, self.other):
            with self.subTest(sender=sender.address):
                admitted = store.submit(data, sender)
                self.assertIsNone(store.slip(admitted))
                with self.read_guard(store.conn):
                    failure, _, _ = self.evidence(
                        store.conn, admitted.relay_id, sender.seat_id, self.impl.seat_id)
                self.assertEqual(failure, "not-issuer")
        delegated = store.submit(data, self.planner)
        self.assertEqual(store.issued(delegated), store.act().slip_id)

    def standalone_store(self):
        store = self.store()
        team = self.impl.team_instance_id
        store.conn.execute("UPDATE team_instances SET parent_instance_id = NULL WHERE id = ?", (team,))
        store.conn.execute("UPDATE team_instances SET closed_at = 2 WHERE project_id = ? AND id != ?",
                           (self.impl.project_id, team))
        store.conn.commit()
        return store

    def test_standalone_operator_issue(self):
        project = self.impl.project_id

        def questions(store):
            return [row.relay_id for row in self.queries.operator_questions(store.conn, project, 0, 10)]

        def chain(cc):
            store = self.standalone_store()
            refs = ("file:" + str(store.plan),)
            request = store.submit(self.draft(kind="PLAN", needs="review", to=self.impl.address, refs=refs))
            # The answer helper supplies issuers when CC is absent. Omit the line instead.
            review = self.draft(kind="PLAN-REVIEW", verdict="approve", to=self.planner.address,
                                parent=request.relay_id, refs=refs, cc=cc)
            self.assertEqual([line for line in review.splitlines() if line.startswith(b"CC:")],
                             [b"CC: operator"] if cc else [])
            approval = store.submit(review, self.impl)
            claim = approval.relay_id
            self.assertEqual(store.request(approval), (None, None))
            self.assertEqual(store.state(approval), "pending")
            wants = self.raisers.read_wants(store.conn, project, store.clock)
            self.assertEqual(wants.go_aheads, ())
            self.assertEqual(questions(store), [])
            self.assertEqual(len(wants.verifications), 1)
            key, (pins, reviewer, _) = wants.verifications[0]
            self.assertEqual(key, (claim, "no-reviewer"))
            self.assertEqual(pins, dict(claim_relay_id=claim, claim_kind="plan",
                                        expected_request_relay_id=None))
            self.assertIsNone(reviewer)

            data = self.with_repo(self.draft(kind="IMPL", needs="act", to=self.impl.address, parent=claim))
            if cc:
                store.issued(store.submit(data, self.operator))
                held = store.code("verification-pending")
                self.assertEqual((held.outcome, held.unblocker), ("held", "operator"))
            else:
                self.assert_not_member(store, data, self.operator)
            return claim

        without = chain(None)
        with_cc = chain("operator")
        self.assertNotEqual(without, with_cc)
        control = self.standalone_store()
        question = control.submit(self.draft(kind="QUESTION", to="operator", needs="answer"))
        self.assertEqual(questions(control), [question.relay_id])

    def test_direct_issuer_texts(self):
        def check(text, heading, before, block, after, old=None):
            lines = text.splitlines()
            self.assertEqual(lines.count(heading), 1)
            for line in block:
                self.assertEqual(lines.count(line), 1, line)
            at = lines.index(before, lines.index(heading) + 1)
            end = at + 1 + len(block)
            self.assertEqual(lines[at + 1:end], block)
            self.assertTrue("\n".join(lines[end:]).startswith(after))
            if old:
                self.assertNotIn(old, lines)

        def copies(path, *rule):
            canonical = self.canonical_text(path)
            check(canonical, *rule)
            expected = {"adt-master", "adt-orchestrator"}
            if path.endswith("/SKILL.md"):
                expected.add("adt-pair")
                check(self.canonical_text(path.replace("skills/", "skills/variants/")), *rule)
            installed = self.installed_texts(path)
            self.assertEqual(set(installed), expected)
            for tier, text in installed.items():
                with self.subTest(path=path, tier=tier):
                    check(text, *rule)

            _, _, block, _, *old = rule
            for line in block:
                removed = canonical.replace(line + "\n", "", 1)
                moved = removed + "\n## Another section\n" + line + "\n"
                for broken in (removed, moved):
                    with self.assertRaises(AssertionError):
                        check(broken, *rule)
            if old:
                with self.assertRaises(AssertionError):
                    check(canonical.replace("\n".join(block), old[0]), *rule)

        copies("skills/pair-implementer/SKILL.md", "### PLAN-REVIEW",
               "Return `approve`, `must-revise`, `reject-narrow`, or `human-decision-required`.",
               ["In an orchestrated run, put the Orchestrator Planner on `CC` of each PLAN-REVIEW, each revised one included.",
                "In a standalone run, put `operator` there.",
                "The seat that files a direct IMPL names your approval as `PARENT`, and the engine refuses that with `E-PARENT-NOT-MEMBER` if the approval does not name the seat.",
                "`CC` gives no authority and asks for no reply."],
               "\n### IMPL\n")
        planner = "skills/pair-planner/SKILL.md"
        copies(planner, "8. **Plan review fold** — receive Implementer/human plan-review findings.",
               "No page or command lists a seat's live go-aheads.",
               ["When an approval arrives, check that its `TO` or `CC` names the seat that can file a direct IMPL: the Orchestrator Planner, or `operator` in a standalone run.",
                "If it does not, file the plan again with the same `PARENT` as before and `NEEDS: review`, and ask for a new approval that names the seat.",
                "A second approval on the same request does not work, because the first one holds the lock.",
                "Your report does not make that seat a member of the review."],
               "9. **Implementation dispatch**")
        copies(planner, "9. **Implementation dispatch**",
               "   When authoring the grant, see `skills/pair-implementer/SKILL.md` § IMPL for the managed-root direct-message rule.",
               ["For each other relay, use `PARENT` for the applicable plan or review relay, and use `REF` for locked artifacts."],
               "For continuations, see `skills/pair-implementer/SKILL.md` § Resume checks.",
               "Use `PARENT` for the applicable plan or review relay and `REF` for locked artifacts.")
        handoffs = "skills/orchestrator-planner/handoff-templates.md"
        copies(handoffs, "## Template D — PROCEED-TO-PLAN handoff",
               "The delegated IMPL uses the approving PLAN-REVIEW as `PARENT`.",
               ["Each PLAN-REVIEW names the Orchestrator Planner on `CC`, so that a direct IMPL can use the approving one as `PARENT`."],
               "PROCEED-TO-PLAN is a subject-line")
        copies(handoffs, "## Template E — IMPL dispatch",
               "Use this draft to request a live implement slip for one Implementer.",
               ["If the plan has a PLAN-REVIEW, set `PARENT` to the PLAN-REVIEW that approves it, for a direct and for a delegated IMPL.",
                "If it has none, set `PARENT` to the applicable plan.",
                "You must be the sender of the `PARENT` relay or stand on its `TO` or `CC`.",
                "If an approving PLAN-REVIEW exists and does not name you, stop, and ask the pair Planner to file the plan again for review.",
                "Do not use the plan, an earlier plan or a summary as `PARENT` in its place."],
               "A pair Planner needs live delegation from the governing PLAN and must check that scope stays in bounds.",
               "Set `PARENT` to the applicable plan or approving review.")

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
            broken_copies = [lines[:-1], [*lines[:-2], lines[-1], lines[-2]]]
            if role == "pair-planner":
                for prefix in ("A blocking finding of the old review", "If the refused request itself"):
                    broken_copies.append([line for line in lines if not line.startswith(prefix)])
            for broken in broken_copies:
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
        chain = RefusalChain(self)
        store = chain.store
        start = store.submit(self.fill(self.handoff("Template B — ")), self.orch)
        if kind == "DESIGN-REVIEW":
            request = chain.design_request(start, "A")
        else:
            request = chain.plan_request(chain.approve_design(start, "A"), "PA")

        # Row 7 differs from 5a only in the seat that refuses and withdraws.
        reviewer = self.other if row == "7" else self.impl
        finding = "blocking 3 check output" if named == "ABC" else "blocking 1 review"
        body = "Review the cited files.\n"
        if row == "3":
            finding = "advisory background"
            body = f"Background only: {chain.files['B']}\n"
        refusal = store.submit(self.draft(kind=kind, verdict="must-revise", parent=request.relay_id,
                                          to=self.planner.address, refs=chain.refs(named), findings=(finding,),
                                          body=body), reviewer)
        withdrawn = store.submit(self.draft(parent=refusal.relay_id, to=self.planner.address,
                                            resolves=("F1 withdrawn checked again",)), reviewer)
        self.assertEqual(store.conn.execute("SELECT status FROM findings WHERE handle = 1").fetchone(),
                         ("withdrawn",))

        # Prove the intermediate refusal in both recovery cases before repairing it.
        parent = withdrawn
        if row == "2":
            parent = chain.issue(chain.approve_design(parent, "A"), "P")
            chain.denied(parent, "B", refusal, request)
        elif row == "6b":
            parent = chain.issue(parent, "PA")
            chain.denied(parent, "A", refusal, request)
        if design:
            parent = chain.approve_design(parent, design)
        impl = chain.issue(parent, plan)
        if blocked:
            chain.denied(impl, blocked, refusal, request)
        else:
            slip_id = store.issued(impl)
            answer = store.act()
            self.assertEqual(answer.outcome, "allow")
            self.assertEqual(answer.slip_id, slip_id)

    def test_revised_file_with_new_name(self):
        # Rows 8 keep the refusal in the parent chain. Rows 9 start before it.
        for row, key, same_chain in (("8a", "A", True), ("8b", "P", True),
                                     ("9a", "A", False), ("9b", "P", False), ("9c", "P", False)):
            with self.subTest(row=row):
                self.check_revised_file(key, same_chain, direct=row == "9c")

    def check_revised_file(self, key, same_chain, *, direct):
        chain = RefusalChain(self)
        store = chain.store
        revised = key + "2"
        chain.files[revised] = chain.files[key].with_name(f"{revised}.md")
        chain.files[revised].write_bytes(b"revised file\n")

        # In 9c both PLAN requests start at BUNDLE b1, without a PARENT or delegation.
        base = None if direct else store.submit(self.fill(self.handoff("Template B — ")), self.orch)
        if key == "A":
            kind = "DESIGN-REVIEW"
            request = chain.design_request(base, "A")
        else:
            kind = "PLAN-REVIEW"
            if not direct:
                base = chain.approve_design(base, "A")
            request = chain.plan_request(base, "P")
        refusal = store.submit(self.draft(kind=kind, verdict="must-revise", parent=request.relay_id,
                                          to=self.planner.address, refs=chain.refs(key),
                                          findings=("blocking 1 review",)), self.impl)

        parent = refusal if same_chain else base
        if key == "A":
            new_request = chain.design_request(parent, ("A2",))
            approval = chain.review_design(new_request, ("A2",))
            impl = chain.issue(chain.delegate(approval), "P")
        else:
            new_request = chain.plan_request(parent, ("P2",))
            approval = store.answer(new_request, "approve", chain.files["P2"],
                                    cc=self.orch.address if direct else None)
            store.verify(approval)
            impl = store.submit(self.dispatch(approval), self.orch if direct else self.planner)

        if same_chain:
            chain.denied(impl, key, refusal, request)
        else:
            slip_id = store.issued(impl)
            answer = store.act()
            self.assertEqual((answer.outcome, answer.slip_id), ("allow", slip_id))

        walk = self.queries.lineage(store.conn, impl.relay_id)
        ids = [node.id for node in walk]
        self.assertEqual(refusal.relay_id in ids, same_chain)
        self.assertIn(new_request.relay_id, ids)
        self.assertEqual(walk[ids.index(new_request.relay_id)].parent_id,
                         parent.relay_id if parent else None)
        old = self.queries.lineage(store.conn, refusal.relay_id)
        bundle = walk[0].bundle_id
        self.assertIsNotNone(bundle)
        self.assertEqual({node.bundle_id for node in old + walk}, {bundle})
        if direct:
            self.assertEqual([node.id for node in old], [refusal.relay_id, request.relay_id])
            self.assertEqual(ids, [impl.relay_id, approval.relay_id, new_request.relay_id])

        # The bundle still has an open finding even when the new chain earned a slip.
        findings = self.queries.blocking_findings(store.conn, bundle)
        self.assertEqual([(f.handle, f.raised_in, f.status) for f in findings],
                         [(1, refusal.relay_id, "open")])
        store.refused("E-RESOLVE-STATE", self.draft(parent=refusal.relay_id, to=self.planner.address,
                                                   resolves=("F1 fix-accepted no commit",)), self.impl)
        self.assertEqual(self.queries.blocking_findings(store.conn, bundle), findings)
        store.submit(self.draft(parent=refusal.relay_id, to=self.planner.address,
                                resolves=(f"F1 withdrawn approved in {approval.relay_id}",)), self.impl)
        self.assertEqual(self.queries.blocking_findings(store.conn, bundle), [])
        self.assertEqual(store.conn.execute("SELECT status FROM findings WHERE handle = 1").fetchone(),
                         ("withdrawn",))


class RefusalChain:
    """Build each refusal and its later reviews in a separate fixture store."""

    def __init__(self, case):
        self.case = case
        self.store = case.store()
        store = self.store
        self.files = {"A": store.design, "B": store.plan.with_name("second.md"),
                      "C": store.plan.with_name("check.log"), "P": store.plan}
        self.files["B"].write_bytes(b"second design\n")
        self.files["C"].write_bytes(b"check output\n")

    def refs(self, keys):
        return tuple("file:" + str(self.files[key]) for key in keys)

    def design_request(self, parent, keys):
        template = self.case.canonical_text("shared/design-request-template.md").split("\n```text\n", 1)[1]
        data = self.case.fill(template.split("\n```", 1)[0], parent=parent.relay_id, artifacts=self.refs(keys))
        return self.store.submit(data)

    def review_design(self, request, keys):
        case = self.case
        approval = self.store.submit(case.fill(case.handoff("Template C — "), parent=request.relay_id,
                                               artifacts=self.refs(keys)), case.impl)
        self.store.verify(approval)
        return approval

    def delegate(self, approval):
        case = self.case
        completed = self.store.submit(case.fill(case.handoff("DESIGN-completion SITREP — "),
                                                parent=approval.relay_id))
        return self.store.submit(case.fill(case.handoff("Template D — "), parent=completed.relay_id,
                                           needs="act"), case.orch)

    def approve_design(self, parent, keys):
        request = self.design_request(parent, keys)
        return self.delegate(self.review_design(request, keys))

    def plan_request(self, parent, keys):
        case = self.case
        return self.store.submit(case.draft(kind="PLAN", needs="review", to=case.impl.address,
                                            cc=case.other.address, parent=parent.relay_id if parent else None,
                                            refs=self.refs(keys)))

    def issue(self, parent, keys):
        request = self.plan_request(parent, keys)
        approval = self.store.answer(request, "approve", *(self.files[key] for key in keys))
        self.store.verify(approval)
        return self.store.submit(self.case.dispatch(approval))

    def denied(self, impl, key, refusal, request):
        case, store = self.case, self.store
        case.assertIsNone(store.slip(impl))
        store.code("lineage-incomplete")
        with case.read_guard(store.conn):
            failure, _, objection = case.evidence(
                store.conn, impl.relay_id, case.planner.seat_id, case.impl.seat_id)
        case.assertEqual(failure, "lineage-incomplete")
        case.assertIsNotNone(objection)
        case.assertEqual(objection, (str(self.files[key]), refusal.relay_id, request.relay_id))
