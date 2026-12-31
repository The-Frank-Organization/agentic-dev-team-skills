"""P7 instruction/distribution guards; P1-P6 require retained agent outputs.

These checks catch dropped carrier duties and contradictory waits, not scheduling
behavior. The controlled mutations never modify the repository or call an agent.
"""

import json
import re
import unittest

from test_kit_stage_a import KitTreeCase, ROOT


PLANNERS = ('master-planner', 'orchestrator-planner', 'pair-planner')
REVIEWERS = ('master-reviewer', 'orchestrator-reviewer', 'pair-implementer')
TIERS = {
    'master-planner': ('adt-master',),
    'master-reviewer': ('adt-master',),
    'orchestrator-planner': ('adt-master', 'adt-orchestrator'),
    'orchestrator-reviewer': ('adt-master', 'adt-orchestrator'),
    'pair-planner': ('adt-master', 'adt-orchestrator', 'adt-pair'),
    'pair-implementer': ('adt-master', 'adt-orchestrator', 'adt-pair'),
}
ROLE_SECTION = '## Ready work and real dependencies'
PROTOCOL = 'shared/protocol.md'
MOVES = 'skills/orchestrator-planner/orchestration-moves.md'
TEMPLATE = 'skills/orchestrator-planner/handoff-templates.md'

# Independently enumerated obligations: a duty in another role cannot cover it.
PLANNER_RULES = {
    'readiness': r'decomposition, dispatch and each received substantive unblock.*ready independent authorized work.*actual prerequisite edges',
    'advance': r'Advance ready independent work.*scope, authority and available capacity',
    'wait': r'For every wait.*conflicting operation.*artifact/contract version.*why.*dependent increment.*release condition',
    'narrow': r'Serialize only the affected increment.*unaffected.*authorized',
    'events': r'Reassess relevant readiness on received dependency, collision or capacity events.*do not poll.*timer.*survey capacity',
    'holds': r'Preserve exact source holds, resource limits and bound dependencies/commit boundaries.*light work.*no automatic exemption',
}
REVIEW_RULES = {
    'exclusive_reason': r'Challenge exclusive access without a shared conflict or a native check without a specific host requirement\.',
    'host_scope': r'Require a separate reason for exclusive use of a computer\.',
    'overlap': r'Challenge delays to authorized independent work during approval writes\.',
    'delivery_scope': r'Reject unrelated clearance requirements and any use of receipts as permission or proof of release\.',
    'failure_cleanup': r'Challenge a resource return without verified cleanup, after a failure as well as after a success\.',
    'balanced': r'Challenge both unnecessary ordering/idle authorized work and unsafe overlap',
    'evidence': r'For each finding.*actual prerequisite.*conflicting operation.*contract/version.*reason.*release.*smallest remedy',
    'limits': r'Preserve exact authority, source holds and resource/capacity limits.*no new actor.*approval gate',
    'event_review': r'Check readiness after received substantive events.*no polling.*task acknowledgment',
}
PAIR_RULES = {
    'execution': r'Implementer owns execution.*valid dispatched plan.*without a fresh Planner task acknowledgment',
    'boundaries': r'Do not reorder bound dependencies or commit boundaries.*scope/lock/grant/resource changes.*existing.*route',
    'single_capacity': r'One authorized execution capacity.*no second Implementer',
}
COLLISION_RULES = {
    'operations': r'Every category.*actual conflicting operation or required-contract/version invalidation',
    'category_limit': r'Component, migration, canonical semantics, asserting test, generated artifact, API/event contract and consumer labels alone.*do not serialize',
    'readonly': r'Two read-only uses of a pinned consumer.*no collision',
    'invalidation': r'A separate-file change.*invalidate.*required contract',
    'writers': r'Shared writes.*write/read.*write/write.*unsafe',
    'release': r'Name the artifact/version.*operation.*reason.*dependent increment.*release condition',
    'narrow': r'Serialize only that increment.*unaffected.*own authority.*capacity',
}
TEMPLATE_RULES = {
    'ready': r'Ready independent work:.*owner.*current authority/capacity',
    'wait': r'Actual waits:.*operation or required artifact/contract version.*reason.*dependent increment.*release',
    'events': r'Received-event reassessment:.*dependency/collision/capacity.*no polling.*task-ack gate',
}
PROTOCOL_RULES = {
    'common': r'Advance ready work; justify narrow waits/releases; reassess events and tell affected owners; review idle/unsafe work\.',
}
FORBIDDEN = (
    r'Reserve the whole computer for every native check\.',
    r'Require clearance from all seats before every reservation\.',
    r'A delivery receipt gives permission to start\.',
    r'A delivery receipt proves resource release\.',
    r'Keep every reservation after a failed check\.',
    r'Delay all private checks during approval writes\.',
    r'Serialize when teams touch:',
    r'Shared files, migrations, generated schemas, downstream contracts, or the same asserting test must serialize\.',
    r'Require a fresh Planner task acknowledgment before ready execution\.',
    r'Ignore an exact source hold to advance light work\.',
)


WAIT_LINES = (
    'Also name the resource instance, the access mode, the present owner and the evidence.',
    'A shared host alone cannot justify a wait.',
    'A container, private path or job label alone cannot prove isolation.',
    'Check isolation for the current source, environment and outer command.',
    'Include mounts, ports, account records, observers, outputs, load and cleanup scope.',
    'If the isolation evidence is missing or expires, hold only the affected operation.',
    'If that operation cannot be separated from its run, hold that run.',
    'Name the missing evidence and who can supply it.',
    'Waiting for another owner to edit a shared file affects only the conflicting write.',
    'This wait creates no functional dependency.',
    'End the wait when the owner finishes, defers or cancels that edit.',
    'Keep each real contract dependency.',
    'Spare capacity cannot release a required dependency.',
    'Reserve exclusive access only for a named shared resource with incompatible operations.',
    'For a native check, name the exact behavior that requires this host.',
    'Before reserving the whole computer, explain why concurrent work would invalidate that check.',
    'Use a narrower reservation whenever it protects the check.',
    'Continue independent work on other hosts and compatible private checks during approval writes.',
    'First verify isolation, authority and capacity for each job.',
    'Coordinate conflicts with the resource owners only.',
    'Require no clearance from unrelated seats.',
)

EVENT_LINES = (
    'After a verified merge, release or deferral, check base, prerequisites, authority and capacity at once.',
    'Send each affected owner in `TO` the verified base and its next permitted action.',
    'If work stays blocked, send the blocker, its owner and its release condition.',
    'A notice gives no permission to start.',
    'A delivery receipt proves arrival only.',
    'Verify permission and resource release separately.',
    'The owner acts only under its own current authority.',
    'Record the actual delivery reference for each owner.',
    'Check missing, stale or repeated notices against current authority, prior delivery and completion.',
    'If a notice is missing, send it once with the present base.',
    'Never restart completed work.',
    'If an owner took the resource, verify the cleanup of that owner before another owner gets the resource.',
    'If several seats share one slot, name one seat to return it.',
    'That seat returns it only after each writer has reported completion or deferral.',
    'Return the resource after verified cleanup, even after failure or interruption.',
    'If cleanup is uncertain, retain only the affected resources and report the missing proof.',
    'Keep mandatory reviews, production safeguards and complete native release checks.',
)

TEMPLATE_LINES = (
    'Ready independent work: <increment, source version, owner, current authority/capacity, independence evidence and actual prerequisite edges>.',
    'Wait evidence: <resource instance, access mode, present owner and evidence for each wait>.',
    'Exclusive use: <shared resource, incompatible operations and smallest necessary reservation, or none>.',
    'Native check: <required host behavior and separate reason for exclusive host use, or none>.',
    'Affected owners: <event, verified base and each owner in TO>.',
    'Owner notices: <next permitted action or remaining blocker, and actual delivery reference per owner>.',
)

NOTICE_LINES = (
    '    As soon as the merge is verified, send the notices of § Ready work and real dependencies.',
    '    Do not hold these notices for deploy or live checks.',
)

PLANNER_CLAUSES = {
    'exclusive': 'Reserve exclusive access only for a named shared resource with incompatible operations.',
    'native_reason': 'For a native check, name the exact behavior that requires this host.',
    'host_reason': 'Before reserving the whole computer, explain why concurrent work would invalidate that check.',
    'narrower': 'Use a narrower reservation whenever it protects the check.',
    'parallel_checks': 'Continue independent work on other hosts and compatible private checks during approval writes.',
    'overlap_proof': 'First verify isolation, authority and capacity for each job.',
    'clearance': 'Coordinate conflicts with the resource owners only.',
    'unrelated': 'Require no clearance from unrelated seats.',
    'receipt': 'A delivery receipt proves arrival only.',
    'release_proof': 'Verify permission and resource release separately.',
    'on_failure': 'Return the resource after verified cleanup, even after failure or interruption.',
    'uncertain': 'If cleanup is uncertain, retain only the affected resources and report the missing proof.',
    'preserve': 'Keep mandatory reviews, production safeguards and complete native release checks.',
    'resource': 'name the resource instance',
    'access': 'the access mode',
    'present_owner': 'the present owner',
    'wait_evidence': 'and the evidence.',
    'shared_host': 'A shared host alone cannot justify a wait.',
    'label': 'A container, private path or job label alone cannot prove isolation.',
    'source': 'the current source',
    'environment': ', environment and',
    'outer_command': 'outer command',
    'mounts': 'mounts,',
    'ports': 'ports,',
    'accounts': 'account records',
    'observers': 'observers',
    'outputs': 'outputs',
    'load': 'load and',
    'cleanup_scope': 'cleanup scope',
    'expiry': 'If the isolation evidence is missing or expires',
    'affected_only': 'hold only the affected operation',
    'whole_run': 'If that operation cannot be separated from its run, hold that run.',
    'supplier': 'Name the missing evidence and who can supply it.',
    'edit_wait': 'Waiting for another owner to edit a shared file affects only the conflicting write.',
    'no_dependency': 'This wait creates no functional dependency.',
    'edit_wait_end': 'End the wait when the owner finishes, defers or cancels that edit.',
    'contract_stays': 'Keep each real contract dependency.',
    'spare': 'Spare capacity cannot release a required dependency.',
    'event': 'After a verified merge, release or deferral',
    'event_check': 'check base, prerequisites, authority and capacity at once',
    'direct': 'Send each affected owner in `TO`',
    'base': 'the verified base',
    'next_action': 'its next permitted action',
    'blocker': 'send the blocker, its owner and its release condition',
    'no_permission': 'A notice gives no permission to start.',
    'own_authority': 'The owner acts only under its own current authority.',
    'delivery': 'Record the actual delivery reference for each owner.',
    'reconcile': 'Check missing, stale or repeated notices',
    'against': 'current authority, prior delivery and completion',
    'once': 'If a notice is missing, send it once with the present base.',
    'no_restart': 'Never restart completed work.',
    'custody': 'If an owner took the resource, verify the cleanup of that owner before another owner gets the resource.',
    'one_returner': 'If several seats share one slot, name one seat to return it.',
    'after_all_writers': 'That seat returns it only after each writer has reported completion or deferral.',
}

TEMPLATE_CLAUSES = {
    'exclusive_use': 'Exclusive use: <shared resource, incompatible operations and smallest necessary reservation, or none>.',
    'native_fact': 'Native check: <required host behavior and separate reason for exclusive host use, or none>.',
    'ready_source': 'source version',
    'ready_proof': 'independence evidence',
    'wait_resource': 'resource instance',
    'wait_access': 'access mode',
    'wait_owner': 'present owner',
    'wait_proof': 'evidence for each wait',
    'owners': 'Affected owners: <event',
    'owners_base': 'verified base',
    'owners_to': 'each owner in TO',
    'owners_action': 'next permitted action',
    'owners_blocker': 'remaining blocker',
    'owners_delivery': 'actual delivery reference per owner',
}

PROTOCOL_DUTIES = {
    'advance': 'Advance ready work',
    'justify': 'justify narrow waits/releases',
    'reassess': 'reassess events',
    'tell': 'tell affected owners',
    'review': 'review idle/unsafe work',
}


def role_path(role):
    return f'skills/{role}/SKILL.md'


def required_carriers():
    """Literal tier inventory, independent of generator metadata/discovery."""
    result = {PROTOCOL: PROTOCOL_RULES, MOVES: COLLISION_RULES,
              TEMPLATE: TEMPLATE_RULES}
    for role in PLANNERS + REVIEWERS:
        rules = dict(PLANNER_RULES if role in PLANNERS else REVIEW_RULES)
        if role in ('pair-planner', 'pair-implementer'):
            rules.update(PAIR_RULES)
        if role == 'pair-implementer':
            rules['outer_check'] = r'Check the outer command for access to shared approval records before scheduling a private check\.'
            rules['return_after_failure'] = r'Return the resource after verified cleanup, even after failure or interruption\.'
            rules['missing_cleanup'] = r'Report incomplete cleanup and retain the affected resources\.'
        path = role_path(role)
        result[path] = rules
        for tier in TIERS[role]:
            result[f'plugins/{tier}/{path}'] = rules
    for tier in ('adt-master', 'adt-orchestrator'):
        for path, rules in ((MOVES, COLLISION_RULES), (TEMPLATE, TEMPLATE_RULES)):
            result[f'plugins/{tier}/{path}'] = rules
    for role in ('domain-planner', 'domain-reviewer') + PLANNERS + REVIEWERS:
        for tier in TIERS.get(role, ('adt-master',)):
            result[f'plugins/{tier}/skills/{role}/protocol.md'] = PROTOCOL_RULES
    for role in ('pair-planner', 'pair-implementer'):
        result[f'skills/variants/{role}/SKILL.md'] = result[role_path(role)]
    return result


def contract_body(path, text):
    """Check the actual carrier's section, not incidental words elsewhere."""
    if path.endswith('/SKILL.md'):
        return text.partition(ROLE_SECTION + '\n')[2].split('\n## ', 1)[0]
    if path.endswith('orchestration-moves.md'):
        return text.partition('## Sequencing and collision management\n')[2].split('\n## ', 1)[0]
    if path.endswith('handoff-templates.md'):
        return text.partition('## Template D — PROCEED-TO-PLAN handoff\n')[2].split('## Template E', 1)[0]
    return text.partition('## Plan contract\n')[2].split('\n## ', 1)[0]


def check_parallel_guidance(texts: dict[str, str]) -> list[str]:
    failures = []
    for path, rules in required_carriers().items():
        if path not in texts:
            failures.append(f'{path}:missing-carrier')
            continue
        body = contract_body(path, texts[path])
        for name, pattern in rules.items():
            if not re.search(pattern, body):
                failures.append(f'{path}:{name}')
        for pattern in FORBIDDEN:
            if re.search(pattern, texts[path]):
                failures.append(f'{path}:contradictory-wait-or-hold')
    return failures


def wait_and_notice_carriers():
    """Select only the planner roles, their variant and Template D."""
    for path in required_carriers():
        if path.endswith('/SKILL.md') and path.split('/')[-2] in PLANNERS:
            yield path, PLANNER_CLAUSES
        elif path.endswith(TEMPLATE):
            yield path, TEMPLATE_CLAUSES


def clause_lines(path, text):
    """Pair expected lines with actual lines at fixed offsets from each anchor."""
    body = contract_body(path, text).splitlines()

    def anchored(prefix, expected, offset=1):
        hits = [i for i, line in enumerate(body) if line.startswith(prefix)]
        if len(hits) != 1:
            return [(line, '') for line in expected]
        start = hits[0] + offset
        return [(line, body[i] if 0 <= i < len(body) else '')
                for i, line in enumerate(expected, start)]

    if path.endswith(TEMPLATE):
        return (anchored('Actual waits:', TEMPLATE_LINES[:1], -1)
                + anchored('Actual waits:', TEMPLATE_LINES[1:]))
    return (anchored('For every wait,', WAIT_LINES)
            + anchored('Reassess relevant readiness', EVENT_LINES))


def missing_clauses(path, pairs, clauses):
    """A phrase on a different line cannot satisfy this obligation."""
    missing = []
    for name, phrase in clauses.items():
        actual, = [seen for expected, seen in pairs if phrase in expected]
        if phrase not in actual:
            missing.append(f'{path}:{name}')
    return missing


def notice_before_deploy(lines):
    def position(prefix):
        matches = [i for i, line in enumerate(lines) if line.startswith(prefix)]
        return matches[0] if len(matches) == 1 else -1

    start = position('10. **MERGE/LIVE-VERIFY**')
    end = position('11. **SITREP reconciliation**')
    deploy = position('    Verify the deploy artifact and SHA')
    return (0 <= start < deploy - len(NOTICE_LINES) < deploy < end
            and tuple(lines[deploy - len(NOTICE_LINES):deploy]) == NOTICE_LINES
            and all(lines.count(line) == 1 for line in NOTICE_LINES))


class TestParallelPlanning(KitTreeCase):
    def texts(self):
        return {p: (ROOT / p).read_text() for p in required_carriers()
                if (ROOT / p).is_file()}

    def assert_carriers(self, paths):
        wanted = set(paths)
        failures = check_parallel_guidance(self.texts())
        self.assertEqual([f for f in failures if f.split(':', 1)[0] in wanted], [])

    def test_wait_and_notice_clauses_in_each_carrier(self):
        carriers = list(wait_and_notice_carriers())
        self.assertEqual(sum(rules is PLANNER_CLAUSES for _, rules in carriers), 10)
        self.assertEqual(sum(rules is TEMPLATE_CLAUSES for _, rules in carriers), 3)
        for path, _ in carriers:
            with self.subTest(path=path):
                text = self.canonical_text(path)
                lines = contract_body(path, text).splitlines()
                pairs = clause_lines(path, text)
                self.assertEqual([expected for expected, _ in pairs
                                  if lines.count(expected) != 1], [])
                self.assertEqual([actual for _, actual in pairs],
                                 [expected for expected, _ in pairs])

    def test_each_clause_control_is_decisive(self):
        self.assertEqual((len(PLANNER_CLAUSES), len(TEMPLATE_CLAUSES)), (54, 14))
        for path, clauses in wait_and_notice_carriers():
            with self.subTest(path=path):
                text = self.canonical_text(path)
                body = contract_body(path, text)
                pairs = clause_lines(path, text)
                self.assertEqual(missing_clauses(path, pairs, clauses), [])
                for name, phrase in clauses.items():
                    with self.subTest(clause=name):
                        line, = [line for line, _ in pairs if phrase in line]
                        changed = body.replace(line, line.replace(phrase, '', 1), 1)
                        mutant = text.replace(body, changed, 1)
                        self.assertEqual(missing_clauses(path, clause_lines(path, mutant), clauses),
                                         [f'{path}:{name}'])

                # Keep the phrase in the section, but move it off its required line.
                if clauses is PLANNER_CLAUSES:
                    name, origin, other = 'access', WAIT_LINES[0], WAIT_LINES[1]
                else:
                    name, origin, other = 'ready_proof', TEMPLATE_LINES[0], TEMPLATE_LINES[1]
                phrase = clauses[name]
                moved = body.replace(origin, origin.replace(phrase, '', 1), 1)
                moved = moved.replace(other, other + ' ' + phrase, 1)
                mutant = text.replace(body, moved, 1)
                self.assertIn(phrase, contract_body(path, mutant))
                self.assertEqual(missing_clauses(path, clause_lines(path, mutant), clauses),
                                 [f'{path}:{name}'])

    def test_merge_notice_comes_before_deploy_checks(self):
        role = 'orchestrator-planner'
        source = role_path(role)
        for path in [source, *(f'plugins/{tier}/{source}' for tier in TIERS[role])]:
            with self.subTest(path=path):
                lines = self.canonical_text(path).splitlines()
                self.assertTrue(notice_before_deploy(lines))
                first = lines.index(NOTICE_LINES[0])
                self.assertFalse(notice_before_deploy(lines[:first] + lines[first + 1:]))
                rest = lines[:first] + lines[first + len(NOTICE_LINES):]
                step_11 = next(i for i, line in enumerate(rest)
                               if line.startswith('11. **SITREP reconciliation**'))
                for index in (first + 1, step_11 + 1):
                    moved = [*rest[:index], *NOTICE_LINES, *rest[index:]]
                    self.assertFalse(notice_before_deploy(moved))

    def test_protocol_line_29_duties(self):
        paths = [p for p in required_carriers() if p.endswith('/protocol.md')]
        self.assertEqual(len(paths), 15)
        source = self.canonical_text(PROTOCOL).splitlines()[28]

        def missing(line):
            return [name for name, phrase in PROTOCOL_DUTIES.items() if phrase not in line]

        for path in paths:
            with self.subTest(path=path):
                lines = self.canonical_text(path).splitlines()
                installed = path != PROTOCOL
                self.assertEqual(len(lines), 239 if installed else 237)
                if installed:
                    tier = path.split('/')[1]
                    metadata = self.canonical_text(f'plugins/{tier}/.claude-plugin/plugin.json')
                    version = json.loads(metadata)['version']
                    banner = ('<!-- GENERATED by tools/generate-plugins.py from shared/protocol.md '
                              f'— kit v{version}. Do not edit; edit the canonical source. -->')
                    self.assertEqual(lines[:2], [banner, ''])
                    self.assertLess(len((ROOT / path).read_bytes()), 16000)
                line = lines[30 if installed else 28]
                self.assertEqual(line, source)
                self.assertEqual(missing(line), [])
                for name, phrase in PROTOCOL_DUTIES.items():
                    with self.subTest(duty=name):
                        self.assertEqual(missing(line.replace(phrase, '', 1)), [name])

    def test_planner_duties_in_each_carrier(self):
        # Break caught: a planner tier loses one readiness/edge/event/hold duty.
        self.assert_carriers(role_path(r) for r in PLANNERS)

    def test_matching_review_checks_both_failures(self):
        # Break caught: a reviewer tier checks only safety or only utilization.
        self.assert_carriers(role_path(r) for r in REVIEWERS)

    def test_collision_rules_use_operations(self):
        # Break caught: category labels return as blanket serialization rules.
        self.assert_carriers([MOVES, role_path('orchestrator-planner')])
        routing = self.canonical_text(role_path('orchestrator-planner')).split('## Routing rules', 1)[1].split('\n## ', 1)[0]
        self.assertRegex(routing, r'actual conflicting operation.*required-contract/version invalidation')
        self.assertRegex(routing, r'reason.*dependent increment.*release condition')

    def test_pair_execution_has_no_ack_gate(self):
        # Break caught: either Pair carrier adds a task go-ahead/capacity fiction.
        self.assert_carriers([role_path('pair-planner'), role_path('pair-implementer')])

    def test_template_and_protocol_contract(self):
        # Break caught: shared/template contract disappears or exceeds size cap.
        self.assert_carriers([PROTOCOL, TEMPLATE])
        self.assertLess(len((ROOT / PROTOCOL).read_bytes()), 16000)  # R17 recovery text, including a separate cap on each installed copy.

    def test_generated_carriers_match_contract(self):
        # Break caught: a missing tier/copy or broken Pair derivation hides a duty.
        self.assertEqual(check_parallel_guidance(self.texts()), [])
        self.assertEqual(sum(p.startswith('plugins/') and p.endswith('/protocol.md')
                             for p in required_carriers()), 14)
        preamble = self.canonical_text('skills/variants/subordination-preamble.md')
        for role in ('pair-planner', 'pair-implementer'):
            text = self.canonical_text(role_path(role))
            front, body = text.split('\n---\n', 1)
            self.assertEqual(self.canonical_text(f'skills/variants/{role}/SKILL.md'),
                             front + '\n---\n\n' + preamble + '\n' + body)

    def test_controls_are_decisive(self):
        # Each isolated defect must fail at its own carrier while originals pass.
        original = self.texts()
        self.assertEqual(check_parallel_guidance(original), [])
        for path, rules in required_carriers().items():
            for name, pattern in rules.items():
                with self.subTest(path=path, duty=name):
                    body = contract_body(path, original[path])
                    match = re.search(pattern, body)
                    self.assertIsNotNone(match)
                    # Delete the entire duty line, not a phrase elsewhere.
                    line = next(l for l in body.splitlines() if re.search(pattern, l))
                    changed = dict(original)
                    changed[path] = original[path].replace(line, '', 1)
                    self.assertIn(f'{path}:{name}', check_parallel_guidance(changed))
            if path.startswith('plugins/'):
                changed = dict(original)
                del changed[path]
                self.assertIn(f'{path}:missing-carrier', check_parallel_guidance(changed))
        for path, defect in (
            (role_path('pair-planner'), 'Reserve the whole computer for every native check.'),
            (role_path('orchestrator-planner'), 'Require clearance from all seats before every reservation.'),
            (role_path('master-reviewer'), 'A delivery receipt gives permission to start.'),
            (role_path('orchestrator-reviewer'), 'A delivery receipt proves resource release.'),
            (role_path('pair-implementer'), 'Keep every reservation after a failed check.'),
            (role_path('master-planner'), 'Delay all private checks during approval writes.'),
            (MOVES, 'Serialize when teams touch:'),
            (role_path('pair-planner'), 'Require a fresh Planner task acknowledgment before ready execution.'),
            (role_path('pair-implementer'), 'Ignore an exact source hold to advance light work.'),
        ):
            changed = dict(original)
            changed[path] += '\n' + defect + '\n'
            self.assertIn(f'{path}:contradictory-wait-or-hold', check_parallel_guidance(changed))


if __name__ == '__main__':
    unittest.main()
