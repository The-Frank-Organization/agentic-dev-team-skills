"""Placement and shipped reply guidance for the eight Kit role skills."""

from itertools import takewhile
import sys
from unittest.mock import patch

from test_kit_stage_a import KitTreeCase, PLUGINS, ROOT

DELIVERY_HOLD = "The service can hold an ordinary relay for up to one project delivery interval, but it does not hold the operator's relays."
NUDGE_INTERVAL_CLAUSE = ", after you count the project's delivery interval, send "
NUDGE_ANCHORS = {
    "pair-planner": "## Silent counterpart",
    "pair-implementer": "## Silent counterpart",
    "orchestrator-planner": "**Silent seats.**",
}

REPLY_BODY: tuple[str, ...] = (
    "A reply may answer more than one relay: `PARENT` names one, and each other relay it answers goes on its own `ANSWERS` line, written as `PARENT` is, `#<n>` or a lowercase UUID.",
    "Do not list the parent in `ANSWERS` as well.",
    "The engine refuses an `ANSWERS` line that names no relay of the project (`E-ANSWERS-UNKNOWN`), a relay not sent to you in `TO` or `CC` (`E-ANSWERS-NOT-ADDRESSED`), a relay you have not read yet (`E-ANSWERS-UNOPENED`), or the parent or a relay already listed (`E-ANSWERS-REPEATED`).",
    "A relay already answered by a reply naming it as `PARENT` or listing it in `ANSWERS` needs no new act when its arrival line comes again.",
    "A second reply to a relay already answered is noise, not an unsafe act.",
    DELIVERY_HOLD,
)
REPLY_LEAD = "**Replies.** "
# Unit 3 keeps delivery guidance adjacent to the existing reply block.
READ_GUIDANCE = (
    'An arrival line reads `relay: <relay_id> from <sender>: <subject> — read it with adt read <relay_id>`.',
    'Read the relay with `adt read <relay_id>` before acting.',
    'After a restart, use `adt inbox SEAT_ADDRESS` to find unanswered relays.',
    'Exit status 3 means some are unanswered.',
    'Exit status 0 means none are unanswered.',
)
ANSWERS_CODES: tuple[str, ...] = (
    "E-ANSWERS-UNKNOWN",
    "E-ANSWERS-NOT-ADDRESSED",
    "E-ANSWERS-UNOPENED",
    "E-ANSWERS-REPEATED",
)
XPROJECT_LINES: tuple[str, ...] = (
    "A seat in another project of this computer's store is addressed `<team>.<role>@<project>`, in `TO` or `CC`.",
    'The engine refuses an address whose project or seat this store does not have (`E-ADDRESS`); 3.0 delivers no relay between computers.',
    'Seats of your own project receive the relay at once, and each other project receives it only after the operator allows it; until then it is held.',
    'Only the operator answers a held relay, separately for each other project it is sent to: allow always for that direction, or allow once or deny for that relay to that project; no seat can answer or withdraw one, and it does not time out.',
    "After the engine admits a relay, each other project's part goes its own way, and one project's outcome never changes another's: a part denied for a project is never delivered there; a part allowed to a stopped project waits until that project starts; a part to a project that is no longer active, or that names a seat there confirmed gone, is returned and delivered to no seat of that project, and you may send it again to the seats that remain; a read of that project that cannot complete proves no seat gone, and the part waits and is tried again.",
    'An allow lets relays reach the other project and nothing else: an IMPL sent there gives no go-ahead, and no allow appoints a reviewer, opens a repository or grants a landing.',
    'A reply from the other project travels its own direction, and is held on first use unless the operator has allowed that project to yours.',
    "A relay from another project that names you in `TO` arrives on your arrival line like one of your own, with that project's name and the command to read it: `adt read <relay_id> --source-project <project>`.",
    '`adt inbox-foreign` lists every relay other projects sent you, in `TO` or `CC`, with its project and state; it does not show which, so read one with `adt read <relay_id> --source-project <project>` to see its `TO` and `CC` lines; a relay that names you only in `CC` stays `unanswered` there and needs no reply from you.',
    'The reply lines above are for relays of your own project; to reply to or answer a relay from another project, write it as `#<n>@<project>` or `<uuid>@<project>` in `PARENT` or `ANSWERS`, with the handle or id that relay has there, and, as above, do not name the parent or one relay twice, however it is spelled.',
    'For such a relay, the engine refuses one that names no relay delivered to you from that project, including one that exists there but was not sent to you or not yet delivered to you (`E-PARENT-UNKNOWN` or `E-ANSWERS-UNKNOWN`), and an `ANSWERS` line for one you have not read yet (`E-ANSWERS-UNOPENED`); `PARENT` and `ANSWERS` send nothing to that project, so name a seat of that project in `TO` or `CC` for your reply to reach it, and that part is held as X7 says.',
    'If the submit answers `receiver_unavailable`, nothing is stored. Ask your top seat and do not resend. If it answers `admission_not_stored`, nothing is stored. Send the same submission again, which the submission key makes safe. Neither answer is a sign that a seat is gone.',
    'For each other project your relay is sent to, the engine tells you with a notice when the relay is held there, held again after an allow is withdrawn, waiting because that project is stopped, delivered, denied, returned because that project is no longer active, or returned because a seat it names there is gone: a relay from `system`, sent `TO` you with `PARENT` your relay.',
    "A notice grants nothing and needs no reply; a denial's notice ends with the code `E-AUTHORITY-CROSS-PROJECT-DENIED`, its cause and its remedy.",
    'No notice comes while a delivery is only being tried again.',
)
OTHER_LEAD = "**Other projects.** "
OTHER_HEADING = "## Other projects"
XPROJECT_PHRASES: dict[int, tuple[str, ...]] = {
    1: ("(`E-ADDRESS`)", "3.0 delivers no relay between computers"),
    3: ("separately for each other project it is sent to", "to that project",
        "no seat can answer or withdraw one"),
    4: ("one project's outcome never changes another's", "delivered to no seat of that project"),
    7: ("names you in `TO`", "--source-project <project>"),
    8: ("`adt inbox-foreign`", "in `TO` or `CC`", "needs no reply from you"),
    9: ("`#<n>@<project>`", "`<uuid>@<project>`", "relays of your own project", "however it is spelled"),
    10: ("`E-PARENT-UNKNOWN`", "`E-ANSWERS-UNKNOWN`", "`E-ANSWERS-UNOPENED`",
         "send nothing to that project", "in `TO` or `CC`"),
    11: ("`receiver_unavailable`", "Ask your top seat and do not resend", "`admission_not_stored`",
        "Send the same submission again", "Neither answer is a sign that a seat is gone"),
    12: ("from `system`", "with `PARENT` your relay", "held there", "held again after an allow is withdrawn",
         "waiting because that project is stopped", "delivered", "denied",
         "returned because that project is no longer active", "returned because a seat it names there is gone"),
    13: ("grants nothing", "needs no reply", "`E-AUTHORITY-CROSS-PROJECT-DENIED`"),
    14: ("No notice comes while a delivery is only being tried again",),
}
XPROJECT_AFTER: dict[str, str | None] = {
    'pair-planner': '## Silent counterpart',
    'pair-implementer': '## Silent counterpart',
    'orchestrator-planner': '## Ready work and real dependencies',
    'orchestrator-reviewer': '## Orchestrator-review visibility gate',
    'master-planner': '## Ready work and real dependencies',
    'master-reviewer': '## Ready work and real dependencies',
    'domain-planner': None,
    'domain-reviewer': None,
}

REPLY_ANCHORS: dict[str, tuple[str, str | None]] = {
    'pair-planner': (
        '12. **MERGE/LIVE-VERIFY gate** — recommend one verdict from `protocol.md`. Treat merge, deploy, and live verification as separate evidence levels.\n'
        '    If the PR contains work of more than one bundle, name each bundle with one relay ID of it in a relay to the Orchestrator Planner and the reviewer, before you file the merge claim.',
        OTHER_HEADING,
    ),
    'pair-implementer': (
        "The engine's act check never allows a merge for an Implementer seat because only the serving Orchestrator Planner holds a merge slip.",
        OTHER_HEADING,
    ),
    'orchestrator-planner': (
        'For v3 delivery, connect with `adt connect --key <key-path>` (DD-v3-adapter § 4.1–4.2).',
        OTHER_LEAD + XPROJECT_LINES[0],
    ),
    'orchestrator-reviewer': (
        'Do not replace a missing relay with a review panel; require the relay to be written, then review it.',
        OTHER_LEAD + XPROJECT_LINES[0],
    ),
    'master-planner': (
        '**Authority (DD-v29-master-authority-20260809).** This seat never holds an implement slip.\nThe engine issues implement slips only to Implementers.\nThis seat files no IMPL relay.\nThe commissioned pair\'s Planner files the IMPL relay under the commissioning PLAN\'s delegation.\nThis seat never holds a merge slip.\nCommissioned work is executed by the commissioned pair under the settled pair gate.\nIt may issue reviewer-gated design locks only for governance artifacts—cross-domain decomposition records and sub-team charters—as record kind `design-doc` or `audit-record`; a lock becomes citable only after a master-reviewer `DESIGN-REVIEW` approval parented to the exact originating `DESIGN` or planner `AUDIT` relay.\nIt may grant delegation but never receive it; only a commissioning `PLAN` dispatch, under the equality-bound commissioning machine, may carry a grant, addressed to the chartered pair planner and citing the operator-authorized scope and charter, never to itself, any master/domain seat, or outside a commission.\n`direct-override` is never allowed.',
        OTHER_LEAD + XPROJECT_LINES[0],
    ),
    'master-reviewer': (
        '**Authority (DD-v29-master-authority-20260809).** This seat never holds an implement slip.\nThe engine issues implement slips only to Implementers.\nThis seat files no IMPL relay.\nThis seat never holds a merge slip.\nIt may cite locks; never issues them.\nIt never grants or receives delegation, and `direct-override` is never allowed.',
        OTHER_LEAD + XPROJECT_LINES[0],
    ),
    'domain-planner': (
        "**Authority (DD-v29-master-authority-20260809).** This seat never holds an implement slip.\nThe engine issues implement slips only to Implementers.\nThis seat files no IMPL relay.\nThe commissioned pair's Planner files the IMPL relay under the commissioning PLAN's delegation.\nThis seat never holds a merge slip.\nCommissioned pair work implements the spec-of-record change and cites the domain lock.\nIt may issue reviewer-gated locks only for the domain spec of record and its scoped addenda as record kind `design-doc` or `audit-record`; a lock becomes citable only after a domain-reviewer `DESIGN-REVIEW` approval parented to the exact originating `DESIGN` or planner `AUDIT` relay.\nIt never grants or receives delegation; its `amend` / `accept` / `decline-with-reason` rulings govern content, while execution rides the requesting sub-team's existing commission.\n`direct-override` is never allowed.",
        OTHER_LEAD + XPROJECT_LINES[0],
    ),
    'domain-reviewer': (
        '**Authority (DD-v29-master-authority-20260809).** This seat never holds an implement slip.\nThe engine issues implement slips only to Implementers.\nThis seat files no IMPL relay.\nThis seat never holds a merge slip.\nIt may cite locks; never issues them.\nIt never grants or receives delegation, and `direct-override` is never allowed.\nConsumer review of adjacent specs at locked seams is citation-only by construction.',
        OTHER_LEAD + XPROJECT_LINES[0],
    ),
}

PAIR_ROLES = ("pair-planner", "pair-implementer")
INSTALLED_TIERS = {
    **dict.fromkeys(PAIR_ROLES, {"adt-pair", "adt-orchestrator", "adt-master"}),
    **dict.fromkeys(("orchestrator-planner", "orchestrator-reviewer"), {"adt-orchestrator", "adt-master"}),
    **dict.fromkeys(("master-planner", "master-reviewer", "domain-planner", "domain-reviewer"), {"adt-master"}),
}


GO_AHEAD_LINES: tuple[str, ...] = (
    "If an implementing agent approves a plan, receives its go-ahead, and later asks for revisions to that same plan, it can still commit under the go-ahead it holds.",
    "A seat holds one live go-ahead per bundle and repository: a newer one replaces the earlier.",
    "No command in this build revokes one go-ahead, for a seat or for the operator.",
    "To stop a seat's work, send that seat a relay with `NEEDS: answer` that tells it to stop, and ask what stopped and which processes still run.",
    "The answer is a statement of that seat and does not revoke the go-ahead, so the engine can still allow a commit.",
    "A new session or a new key for the seat does not end the go-ahead.",
    "Use a newer go-ahead only if the work continues.",
    "If no answer comes, tell the Orchestrator Planner, or the operator in a standalone run.",
    "The operator can stop the project, which holds the acts of all its seats.",
    "No page or command lists a seat's live go-aheads.",
    "When an approval arrives, check that its `TO` or `CC` names the seat that can file a direct IMPL: the Orchestrator Planner, or `operator` in a standalone run.",
    "If it does not, file the plan again with the same `PARENT` as before and `NEEDS: review`, and ask for a new approval that names the seat.",
    "A second approval on the same request does not work, because the first one holds the lock.",
    "Your report does not make that seat a member of the review.",
)
STEP_8_LAST: str = 'After approve, a correction that leaves bound items unchanged is an erratum with a delta review of the erratum alone, per the Plan contract section of `protocol.md`; a change to a bound item is a reissue.'


class TestSeatReplies(KitTreeCase):
    def _role_copies(self, role):
        rel = f"skills/{role}/SKILL.md"
        yield "canonical", self.canonical_text(rel)
        if role in PAIR_ROLES:
            yield "variant", self.canonical_text(f"skills/variants/{role}/SKILL.md")
        installed = self.installed_texts(rel)
        self.assertEqual(set(installed), INSTALLED_TIERS[role])
        yield from installed.items()

    def _assert_placement(self, role, text):
        lines = text.splitlines()
        b1, *rest = REPLY_BODY
        before, after = REPLY_ANCHORS[role]
        if role in PAIR_ROLES:
            self.assertEqual(lines.count("## Replies"), 1)
            at = lines.index("## Replies")
            block = ["## Replies", "", b1, *rest]
        else:
            lead = REPLY_LEAD + b1
            self.assertEqual(lines.count(lead), 1)
            at = lines.index(lead)
            block = [lead, *rest]
        anchor = before.splitlines()
        if role == "orchestrator-planner":
            anchor.extend(READ_GUIDANCE)
            anchor.append("Keep the terminal `RELAY`/`TO`/`CC` handoff pointer as the fallback.")
        elif role not in PAIR_ROLES:
            anchor.extend(("", *READ_GUIDANCE))
        self.assertGreaterEqual(at, len(anchor) + 1)
        self.assertEqual(lines[at - len(anchor) - 1 : at + len(block)], [*anchor, "", *block])
        if after is None:
            self.assertEqual(lines[at + len(block) :], [])
            self.assertTrue(text.endswith("\n"))
        else:
            self.assertEqual(lines[at + len(block) : at + len(block) + 2], ["", after])

    def _assert_code(self, b3, code, errors):
        self.assertIn(f"(`{code}`)", b3)
        self.assertIn(code, errors)

    def test_reply_and_delivery_paragraph(self):
        with patch.object(sys, "path", [str(ROOT / "tools"), *sys.path]):
            from relay_engine.errors import ERRORS

        for role in REPLY_ANCHORS:
            for copy, text in self._role_copies(role):
                with self.subTest(role=role, copy=copy):
                    lines = text.splitlines()
                    for line in REPLY_BODY[1:]:
                        with self.subTest(sentence=line):
                            self.assertEqual(lines.count(line), 1)
                    self._assert_placement(role, text)
                    b3 = lines[lines.index(REPLY_BODY[2])]
                    for code in ANSWERS_CODES:
                        with self.subTest(code=code):
                            self._assert_code(b3, code, ERRORS)
                            with self.assertRaises(AssertionError):
                                self._assert_code(b3.replace(code, ""), code, ERRORS)
                    if REPLY_ANCHORS[role][1] is None:
                        with self.assertRaises(AssertionError):
                            self._assert_placement(role, text + "Trailing material.\n")

        text = self.canonical_text("skills/pair-planner/SKILL.md")
        already_answered, noise = REPLY_BODY[-3:-1]
        no_already_answered = text.replace(already_answered + "\n", "")
        self.assertNotIn(already_answered, no_already_answered)
        self.assertIn(noise, no_already_answered)
        with self.assertRaises(AssertionError):
            self._assert_placement("pair-planner", no_already_answered)

        for path in [ROOT / "shared/protocol.md", *sorted(PLUGINS.glob("*/skills/*/protocol.md"))]:
            with self.subTest(protocol=path.relative_to(ROOT)):
                self.assertNotIn("ANSWERS", path.read_text(encoding="utf-8"))


    def _assert_nudge_has_no_number(self, paragraph):
        self.assertNotRegex(
            paragraph,
            r"(?i)\d|(?<!\w['’])\bs\b|\b(?:secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?)\b",
        )

    def test_silent_counterpart_delivery_interval(self):
        for role, anchor in NUDGE_ANCHORS.items():
            for copy, text in self._role_copies(role):
                with self.subTest(role=role, copy=copy):
                    lines = text.splitlines()
                    if anchor.startswith("## "):
                        at = lines.index(anchor)
                        self.assertEqual(lines[at + 1], "")
                        start = at + 2
                    else:
                        start, = (i for i, line in enumerate(lines) if line.startswith(anchor + " "))
                    paragraph = "\n".join(takewhile(str.strip, lines[start:]))
                    self.assertIn(NUDGE_INTERVAL_CLAUSE, paragraph)
                    self._assert_nudge_has_no_number(paragraph)

    def test_numbered_nudge_controls(self):
        nudge = ("When a relay is well past due, after you count the project's delivery interval, "
                 "send one short relay.")
        self._assert_nudge_has_no_number(nudge)
        for phrase in ("after 10 minutes", "after 15 min", "after 300 s"):
            with self.subTest(phrase=phrase), self.assertRaises(AssertionError):
                self._assert_nudge_has_no_number(nudge.replace("after you count", f"{phrase}, after you count"))

    def test_live_go_ahead_line(self):
        def check_block(text):
            lines = text.splitlines()
            for line in GO_AHEAD_LINES:
                self.assertEqual(lines.count(line), 1, line)
            at = lines.index(GO_AHEAD_LINES[0])
            end = at + len(GO_AHEAD_LINES)
            self.assertGreater(at, 0)
            self.assertEqual(lines[at - 1:end], [STEP_8_LAST, *GO_AHEAD_LINES])
            self.assertLess(end, len(lines))
            self.assertTrue(lines[end].startswith("9. **Implementation dispatch**"))

        def check_lifetime(text):
            for line in text.splitlines():
                if "go-ahead" not in line.lower():
                    continue
                # Keep the explicit denials. Reject instructions to revoke and both expiry claims.
                rest = line.lower().replace("no command in this build revokes one go-ahead", "")
                rest = rest.replace("no command revokes one go-ahead", "")
                rest = rest.replace("does not revoke the go-ahead", "")
                self.assertNotRegex(rest, r"\brevok(?:e[ds]?|ing)\b|\bbundle closes?\b|\bclosed bundle\b")

        for role in INSTALLED_TIERS:
            for copy, text in self._role_copies(role):
                if role == "pair-planner":
                    check_block(text)
                with self.subTest(role=role, copy=copy):
                    check_lifetime(text)

        protocol = self.canonical_text("shared/protocol.md")
        for line in GO_AHEAD_LINES:
            self.assertNotIn(line, protocol)

        changelog = self.canonical_text("CHANGELOG.md")
        unreleased = changelog.split("\n## [Unreleased]\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("- The pair Planner's plan-review step states the go-ahead rule: an approved plan's go-ahead stays usable after a later revision request, no command revokes one go-ahead, and a newer go-ahead replaces the earlier one.", unreleased.splitlines())
        self.assertIn("- The pair skills and the dispatch templates say that a plan approval names the seat that files a direct IMPL, and what to do if it does not.", unreleased.split("\n### Fixed\n", 1)[1].split("\n### ", 1)[0].splitlines())
        check_lifetime(unreleased)
        for old in (
            "If an implementing agent approves a plan, receives its go-ahead, and later asks for revisions to that same plan, it can still commit under the go-ahead it holds until that go-ahead is revoked or its bundle closes.",
            "To stop a seat's work in a bundle, revoke its go-ahead there.",
            "- The pair Planner's plan-review step states the go-ahead rule: an approved plan's go-ahead stays usable after a later revision request until it is revoked or its bundle closes, and a newer go-ahead replaces the earlier one.",
        ):
            with self.assertRaises(AssertionError):
                check_lifetime(old)

    def _assert_phrases(self, index, line):
        for phrase in XPROJECT_PHRASES.get(index, ()):
            self.assertIn(phrase, line, f"line {index + 1} requires {phrase!r}")
        if index == 7:
            self.assertNotIn("`CC`", line)
        elif index == 8:
            self.assertNotIn("exit", line)
        elif index == 11:
            receiver, marker, retry = line.partition("If it answers `admission_not_stored`")
            self.assertTrue(marker)
            self.assertIn("`receiver_unavailable`", receiver)
            self.assertIn("Ask your top seat and do not resend", receiver)
            self.assertNotIn("Send the same submission again", receiver)
            self.assertIn("Send the same submission again", retry)
            self.assertEqual(receiver.count("nothing is stored"), 1)
            self.assertEqual(retry.count("nothing is stored"), 1)
            self.assertNotIn("admission_unknown", line)

    def _assert_xproject(self, role, text):
        lines = text.splitlines()
        bare, *rest = XPROJECT_LINES
        lead = OTHER_LEAD + bare
        for expected in rest:
            self.assertEqual(lines.count(expected), 1, expected)
        self.assertEqual(lines.count(bare) + lines.count(lead), 1)
        if role in PAIR_ROLES:
            self.assertEqual(lines.count(OTHER_HEADING), 1)
            self.assertEqual(lines.count(bare), 1)
            block = [OTHER_HEADING, "", bare, *rest]
        else:
            self.assertEqual(lines.count(lead), 1)
            block = [lead, *rest]
        start = lines.index(block[0])
        end = start + len(block)
        self.assertEqual(lines[start - 2:start], [REPLY_BODY[-1], ""])
        self.assertEqual(lines[start:end], block)
        after = XPROJECT_AFTER[role]
        if after is None:
            self.assertEqual(lines[end:], [])
            self.assertTrue(text.endswith("\n"))
        else:
            self.assertEqual(lines[end:end + 2], ["", after])
        for index, line in enumerate(lines[end - len(XPROJECT_LINES):end]):
            self._assert_phrases(index, line)
        with patch.object(sys, "path", [str(ROOT / "tools"), *sys.path]):
            from relay_engine.errors import ERRORS, api_error_catalog
            from relay_engine.submit import NOTICE_KINDS

            self.assertIn("E-AUTHORITY-CROSS-PROJECT-DENIED", ERRORS)
            self.assertEqual(NOTICE_KINDS, {
                "xproject-notice-held", "xproject-notice-held-again", "xproject-notice-waiting-stopped",
                "xproject-notice-delivered", "xproject-notice-denied", "xproject-notice-returned-gone",
                "xproject-notice-returned-seat",
            })

            self.assertIn("E-ADDRESS", ERRORS)
            for code in ("E-PARENT-UNKNOWN", "E-ANSWERS-UNKNOWN", "E-ANSWERS-UNOPENED"):
                self.assertIn(code, ERRORS)
            branches = {(b.cause_kind, b.remedy) for v in api_error_catalog().variants
                        if v.code == "E_API_UNAVAILABLE" for b in v.branches}
            self.assertIn(("receiver_unavailable", "ask_top_seat"), branches)
            self.assertIn(("admission_not_stored", "retry_same_submission"), branches)

    def _xproject_fixture(self, role):
        lines = [REPLY_ANCHORS[role][0], ""]
        if role in PAIR_ROLES:
            lines.extend(["## Replies", "", *REPLY_BODY, "", OTHER_HEADING, "", *XPROJECT_LINES])
        else:
            lines.extend([REPLY_LEAD + REPLY_BODY[0], *REPLY_BODY[1:], "",
                          OTHER_LEAD + XPROJECT_LINES[0], *XPROJECT_LINES[1:]])
        if XPROJECT_AFTER[role] is not None:
            lines.extend(["", XPROJECT_AFTER[role]])
        return "\n".join(lines) + "\n"

    def test_cross_project_lines(self):
        for role in REPLY_ANCHORS:
            for copy, text in self._role_copies(role):
                with self.subTest(role=role, copy=copy):
                    self._assert_xproject(role, text)
        for path in [ROOT / "shared/protocol.md", *sorted(PLUGINS.glob("*/skills/*/protocol.md"))]:
            with self.subTest(protocol=path.relative_to(ROOT)):
                self.assertNotIn("@<project>", path.read_text(encoding="utf-8"))

        with patch.object(sys, "path", [str(ROOT / "tools"), *sys.path]):
            from relay_engine import adt_cli
            parser = adt_cli._parser(())
            self.assertEqual(parser.parse_args(["inbox-foreign"]).command, "inbox-foreign")
            args = parser.parse_args(["read", "id", "--source-project", "project"])
            self.assertEqual(args.source_project, "project")
            self._assert_foreign_cc()

    def _assert_foreign_cc(self):
        from contextlib import closing
        from relay_engine import held_relays, store_layout
        from relay_engine.tests.test_adt_reads_cli import ForeignCliTests
        from relay_engine.tests.test_xproject_admission import P, Q, REMOTE

        fixture = ForeignCliTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.seed()
        fixture.write(lambda conn: conn.execute(
            "INSERT INTO cross_project_allows(receiver_project_id,revision,granted_at,granted_by)"
            " VALUES (?,1,1,'operator')", (Q,)).close())
        relay = fixture.admitted(fixture.send(to="platform.implementer", cc=REMOTE))

        # Project the actual recipient role. The fixture's catalogue_rows assumes TO.
        with closing(store_layout.open_ledger(fixture.root, P)) as ledger:
            delivered = held_relays.delivered_recipients(ledger)
        self.assertEqual([(r.relay_id, r.seat_id, r.role) for r in delivered], [(relay, Q, "cc")])
        with closing(store_layout.open_catalogue(fixture.root)) as catalogue, catalogue:
            held_relays.apply_inbox(catalogue, P, held_relays.plan_inbox(P, delivered, ()))
        fixture.binding()
        status, out, err = fixture.listing()
        self.assertEqual((status, err), (3, ""), out)
        rows = fixture.page()["rows"]
        self.assertEqual([(row["relay_id"], row["state"]) for row in rows], [(relay, "unanswered")])
        self.assertIn(fixture.row_line(rows[0]), out.decode().splitlines())

    def test_cross_project_controls(self):
        roles = ("pair-planner", "orchestrator-planner", "domain-planner")
        for role in roles:
            self._assert_xproject(role, self._xproject_fixture(role))
        for role in roles:
            text = self._xproject_fixture(role)
            pair = role in PAIR_ROLES
            start = text.index(OTHER_HEADING if pair else OTHER_LEAD)
            first = text.index(XPROJECT_LINES[0])
            end = text.index(XPROJECT_LINES[-1]) + len(XPROJECT_LINES[-1]) + 1
            reply = text.index("## Replies" if pair else REPLY_LEAD)
            mutants = {
                "before replies": text[:reply] + text[start:end] + "\n" + text[reply:start] + text[end:],
                "duplicate bare": XPROJECT_LINES[0] + "\n" + text,
                "duplicate lead": OTHER_LEAD + XPROJECT_LINES[0] + "\n" + text,
            }
            if role == "domain-planner":
                mutants["trailing"] = text + "Trailing material.\n"
            for i in range(len(XPROJECT_LINES)):
                lines = list(XPROJECT_LINES)
                del lines[i]
                mutants[f"remove {i}"] = text[:first] + "\n".join(lines) + "\n" + text[end:]
                if i:
                    lines = list(XPROJECT_LINES)
                    lines[i-1], lines[i] = lines[i], lines[i-1]
                    mutants[f"swap {i}"] = text[:first] + "\n".join(lines) + "\n" + text[end:]
            for label, mutant in mutants.items():
                with self.subTest(role=role, control=label), self.assertRaises(AssertionError):
                    self._assert_xproject(role, mutant)

        for i, phrases in XPROJECT_PHRASES.items():
            for phrase in phrases:
                with self.subTest(index=i, removed=phrase), self.assertRaises(AssertionError):
                    self._assert_phrases(i, XPROJECT_LINES[i].replace(phrase, ""))
        arrival, listing = XPROJECT_LINES[7:9]
        refusal = XPROJECT_LINES[11]
        ask = "Ask your top seat and do not resend."
        retry = "Send the same submission again, which the submission key makes safe."
        controls = [
            (14, XPROJECT_LINES[14].replace("tried again", "")),
            (9, XPROJECT_LINES[9].replace("@<project>", "")),
            (7, arrival.replace("--source-project", "")),
            (7, arrival + " A `CC` also arrives."),
            (8, listing.replace("adt inbox-foreign", "adt inbox")),
            (8, listing + " An exit of 3 requires a reply."),
            (11, refusal.replace(ask, "#").replace(retry, ask).replace("#", retry)),
            (11, refusal.replace(ask, ask + " " + retry)),
            (11, refusal.replace("nothing is stored", "", 1)),
            (11, refusal.replace("admission_not_stored", "admission_unknown")),
            (11, refusal.replace("Neither answer is a sign that a seat is gone", "The seat is gone")),
        ]
        for index, mutant in controls:
            with self.subTest(index=index, mutant=mutant), self.assertRaises(AssertionError):
                self._assert_phrases(index, mutant)
