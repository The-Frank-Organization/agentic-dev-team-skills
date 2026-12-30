// The test fixture is deliberately separate from the production page and engine.
import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';

const statusBodies = JSON.parse(readFileSync(new URL('./status_bodies.json', import.meta.url), 'utf8'));

const id = '11111111-1111-7111-8111-111111111111';
const missingId = '44444444-4444-7444-8444-444444444444';
const title = 'Which branch first?';
const refreshedTitle = 'Which branch after recovery?';
const signedOut = 'This page is not signed in. To open it, run adt console open in a terminal.';
const lost = 'Cannot reach the engine, so this page may be out of date. Run adt engine status.';
const ready = page => page.getByRole('heading', { name: 'Waiting for you · 1', exact: true }).waitFor();
const heading = (page, name) => page.getByRole('heading', { name, exact: true, level: 1 });
const status = (page, text) => page.getByRole('status').filter({ hasText: text });
const copy = line => line.getByRole('button', { name: 'Copy command', exact: true });
const send = page => page.getByRole('button', { name: 'Send answer', exact: true });
const open = async page => {
  await page.getByRole('button', { name: 'Answer: ' + title, exact: true }).click();
  await heading(page, title).waitFor();
};
const sha256 = bytes => createHash('sha256').update(bytes).digest('hex');
const sessions = requests => requests.filter(request => new URL(request.url()).pathname === '/api/session');
const acts = requests => requests.filter(request => {
  const path = new URL(request.url()).pathname;
  return path.startsWith('/api/op/') && path !== '/api/op/queue.allows' && path !== '/api/op/queue.context';
});

const timezoneId = process.env.ADT_PAGE_WALK_TZ === 'America/Los_Angeles'
  ? 'America/Los_Angeles' : 'UTC';
const isLA = timezoneId === 'America/Los_Angeles';
const queueRows = page => page.locator('article');
const queueReady = (page, count) =>
  page.getByRole('heading', { name: 'Waiting for you · ' + count, exact: true }).waitFor();
const readOperations = (requests, operation) => requests
  .filter(request => new URL(request.url()).pathname === '/api/read/' + operation)
  .map(request => new URL(request.url()).searchParams);
const rowText = async row => [
  await row.getByRole('heading', { level: 2 }).textContent(),
  await row.locator('.message').textContent(),
].filter(Boolean).join('\n');

const task3 = {
  async list_newest_first(page, requests) {
    await page.goto(launchUrl());
    await queueReady(page, 24);
    const rows = queueRows(page);
    const lines = await Promise.all((await rows.all()).map(rowText));
    assert.equal(lines.length, 24);
    assert.equal(lines.at(-1), 'Summer\nBody');
    assert.equal(lines.at(-2), 'Winter\nBody');
    assert.equal(lines.at(-3), 'payments finished.\nSubject: Deploy\nCaused by: the program');
    assert.equal(lines.at(-4), 'Popup first.');
    assert.equal(lines.at(-5), "payments was stopped at " +
      (isLA ? "2026-11-12 08:23" : "2026-11-12 16:23") +
      ". A stopped project's agents cannot send relays, get approvals, or commit or merge where the engine's permission is needed.");
    const restart = value => "This project's top seat asked v3 to restart at " + value + ".";
    assert.equal(lines.at(-6), restart(isLA ? '2026-11-04 02:12' : '2026-11-04 10:12'));
    assert.equal(lines.at(-7), 'v3 was not running from ' +
      (isLA ? '2026-11-04 02:12 to 2026-11-04 02:20' : '2026-11-04 10:12 to 2026-11-04 10:20') +
      '; nothing was lost. Run adt engine status if it stops again.');
    assert.equal(lines.at(-8), restart('"1793787120000"'));
    assert.equal(lines.at(-9), restart('true'));
    assert.equal(lines.at(-10), restart('<time>'));
    assert.deepEqual(lines.slice(-16, -10), [
      'Landed target release/<project>.', '{"subject": "s"}', '{"title": "x"}', '{}',
      'not json', 'Sentence not ring.',
    ]);
    assert.equal(lines.at(-17), restart('"2026-02-30T10:12:00Z"'));
    assert.equal(lines.at(-18), restart('"2026-11-04T10:12:00+05:60"'));
    assert.equal(lines.at(-19), restart(isLA ? '2028-02-29 02:12' : '2028-02-29 10:12'));
    assert.equal(lines.at(-20), restart('"0001-01-01T00:00:00Z"'));
    assert.equal(lines.at(-21), restart('"9999-12-31T23:59:00-23:59"'));
    assert.equal(lines.at(-22), restart('253370764800000'));
    assert.equal(lines.at(-23), restart(isLA ? '9998-12-30 16:00' : '9998-12-31 00:00'));
    assert.equal(lines.at(-24), restart(isLA ? '9998-12-31 15:59' : '9998-12-31 23:59'));
    assert.equal(await rows.nth(23).locator('time').textContent(),
      isLA ? '2026-07-01 05:00' : '2026-07-01 12:00');
    assert.equal(await rows.nth(22).locator('time').textContent(),
      isLA ? '2026-11-04 02:12' : '2026-11-04 10:12');
    for (const value of ['Question', 'payments', 'from payments.planner'])
      assert.ok(await rows.nth(23).getByText(value, { exact: true }).count());
    assert.equal(readOperations(requests, 'queue.list')[0].has('kind'), false);
  },
  async project_filter(page, requests) {
    await page.goto(launchUrl());
    await queueReady(page, 3);
    assert.equal(await page.getByText('all projects', { exact: true }).count(), 1);
    await page.getByRole('combobox', { name: 'Project', exact: true }).selectOption('payments');
    await queueReady(page, 1);
    assert.equal(await page.getByText('Global notice.', { exact: true }).count(), 0);
    assert.equal(await page.getByText('Ledger project', { exact: true }).count(), 0);
    assert.ok(readOperations(requests, 'queue.list').some(query => query.get('scope') === 'payments'));
  },
  async message_whole(page) {
    await page.goto(launchUrl());
    await queueReady(page, 1);
    assert.equal(await queueRows(page).first().locator('.message').textContent(), '0123456789'.repeat(400));
  },
  async message_markup_is_text(page) {
    await page.goto(launchUrl());
    await queueReady(page, 1);
    const row = queueRows(page).first();
    assert.equal(await row.locator('.message').textContent(),
      '<img src=x onerror="window.__x=1"><script>window.__y=1</script>');
    assert.equal(await row.locator('img,script').count(), 0);
    assert.deepEqual(await page.evaluate(() => [typeof window.__x, typeof window.__y]),
      ['undefined', 'undefined']);
  },
  async item_history(page, requests) {
    await page.goto(launchUrl());
    await queueReady(page, 1);
    await page.getByRole('button', { name: 'Answer: History question', exact: true }).click();
    await heading(page, 'History question').waitFor();
    assert.equal(await send(page).count(), 1);
    assert.deepEqual((await page.locator('.history li').allTextContents())
      .map(text => text.split(' · ')[1]), ['raised', 'answered']);
    const reads = readOperations(requests, 'queue.get');
    assert.equal(reads.length, 2);
    assert.equal(reads[1].get('history_continuation'), 'opaque-history-2');
  },
  async list_paged(page, requests) {
    await page.goto(launchUrl());
    await queueReady(page, 1250);
    assert.equal(await queueRows(page).count(), 1250);
    assert.equal(await queueRows(page).first().getByRole('heading').textContent(), 'Question 1250');
    assert.equal(await queueRows(page).last().getByRole('heading').textContent(), 'Question 1');
    const reads = readOperations(requests, 'queue.list');
    assert.deepEqual(reads.slice(0, 13).map(query => query.get('continuation')),
      [null, ...Array.from({length: 12}, (_, i) => 'opaque-page-' + ((i + 1) * 100))]);
    assert.ok(reads.every(query => query.get('page_size') === '100'));
  },
};

const oldNotice = '22222222-2222-7222-8222-000000000001';
const newNotice = '22222222-2222-7222-8222-000000000002';
const keys = ['00000000000040008000000000000001', '00000000000040008000000000000002'];
const actNames = requests => acts(requests).map(r => new URL(r.url()).pathname.slice('/api/op/'.length));
const fixtureActs = snapshot => snapshot.requests.filter(request =>
  request.operation !== 'queue.allows' && request.operation !== 'queue.context');
const actLookups = snapshot => snapshot.lookups.filter(op =>
  ['queue.open', 'queue.dismiss', 'queue.dismiss-all', 'queue.dismiss_all'].includes(op));
async function fixOperationKeys(page) {
  await page.addInitScript(values => {
    let at = 0;
    const real = crypto.randomUUID.bind(crypto);
    crypto.randomUUID = () => values[at++] ?? real();
  }, keys.map(key => key.replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, '$1-$2-$3-$4-$5')));
}
const findRow = (page, text) => page.locator('article').filter({ hasText: text });
const button = (target, name) => target.getByRole('button', { name, exact: true });

async function dismissAllWalk(page, requests, n) {
  await fixOperationKeys(page);
  await page.goto(launchUrl());
  await queueReady(page, 1);
  const before = await evidence();
  assert.deepEqual(fixtureActs(before), []);
  const dismissAll = button(page, 'Dismiss all notices');
  const [response] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === '/api/op/queue.dismiss-all'),
    dismissAll.click(),
  ]);
  if (!response.ok()) {
    const refusal = await evidence();
    assert.fail('notice act ' + new URL(response.url()).pathname + ' returned ' + response.status() +
      '; fixture act lookups: ' + JSON.stringify(actLookups(refusal)));
  }
  await findRow(page, 'New notice after read.').waitFor();
  assert.equal(await findRow(page, 'Old notice.').count(), 0);
  const expected = Array.from({ length: n }, () => 'queue.dismiss-all');
  const result = await evidence();
  assert.deepEqual(actNames(requests), expected, 'wrong operation or unexpected third request');
  assert.deepEqual(fixtureActs(result).map(request => request.operation), expected);
  assert.deepEqual(actLookups(result), expected);
  assert.deepEqual(fixtureActs(result).map(request => request.body), keys.slice(0, n).map(key => ({
    scope: 'machine', up_to_event_position: '999999999999998', operation_key: key,
  })));
}

const task5 = {
  async host_notice_opened(page, requests) {
    const sentence = '23 agents on Codex cannot be told when a relay arrives: Codex lost its monitor tool, ' +
      "often by updating itself. Reinstall your build, restart Codex's background service, then message each agent.";
    await fixOperationKeys(page);
    await page.goto(launchUrl());
    await queueReady(page, 1);
    assert.equal(await page.getByRole('combobox', { name: 'Project' }).inputValue(), 'machine');
    const row = findRow(page, sentence);
    assert.equal(await row.getByText('all projects', { exact: true }).count(), 1);
    assert.equal(await button(row, 'Dismiss').count(), 1);
    await button(row, 'Open').click();
    await heading(page, "Agents on Codex can't be told when a relay arrives").waitFor();
    assert.equal(await page.locator('.detail > .message').first().textContent(), sentence);
    assert.equal(await page.getByRole('heading', { name: 'Listed when raised', exact: true }).count(), 1);
    const listed = page.locator('.detail ul:not(.history) li');
    assert.deepEqual(await listed.allTextContents(), Array.from({ length: 20 }, (_, i) => {
      const project = i === 0 ? 'Payments' : 'Books';
      return project + ': ' + (i ? 'team-' + String(i).padStart(2, '0') + '.planner' : 'an agent with no address yet');
    }));
    assert.equal(await page.getByText('and 3 more', { exact: true }).count(), 1);
    assert.deepEqual(actNames(requests), ['queue.open']);
    assert.match(await page.locator('.history li').first().textContent(), / · opened$/);
    await button(page, 'Back to the list').click();
    await queueReady(page, 1);
    await button(findRow(page, sentence), 'Open').click();
    await heading(page, "Agents on Codex can't be told when a relay arrives").waitFor();
    assert.deepEqual(await listed.allTextContents(), Array.from({ length: 19 }, (_, i) =>
      'Books: team-' + String(i + 1).padStart(2, '0') + '.planner'));
    assert.equal(await page.getByText('and 4 more', { exact: true }).count(), 1);
    assert.deepEqual(actNames(requests), ['queue.open', 'queue.open']);
  },
  async notice_open_and_dismiss(page, requests) {
    await fixOperationKeys(page);
    await page.goto(launchUrl() + '&item=' + oldNotice);
    await heading(page, 'Old notice.').waitFor();
    assert.deepEqual(actNames(requests), [], 'a notice deep link must never post');
    assert.deepEqual(fixtureActs(await evidence()), []);
    await button(page, 'Back to the list').click();
    await queueReady(page, 2);
    assert.deepEqual(actNames(requests), [], 'a notice list must never post');
    await button(findRow(page, 'Old notice.'), 'Open').click();
    await heading(page, 'Old notice.').waitFor();
    assert.deepEqual(actNames(requests), ['queue.open']);
    assert.match(await page.locator('.history li').first().textContent(), / · opened$/);
    await button(page, 'Back to the list').click();
    await queueReady(page, 1);
    await button(findRow(page, 'New notice after read.'), 'Dismiss').click();
    await queueReady(page, 0);
    const result = await evidence();
    assert.deepEqual(actNames(requests), ['queue.open', 'queue.dismiss']);
    assert.deepEqual(actLookups(result), ['queue.open', 'queue.dismiss']);
    assert.deepEqual(fixtureActs(result).map(request => request.body),
      [oldNotice, newNotice].map((id, i) => ({
        expected_revision: '7', item_id: id, operation_key: keys[i],
      })));
  },
  async dismiss_all_bounded_by_seen_position(page, requests) {
    await dismissAllWalk(page, requests, 1);
  },
  async dismiss_all_continues(page, requests) {
    await dismissAllWalk(page, requests, 2);
  },
};

const task4Id = i => '22222222-2222-7222-8222-00000000000' + i;
const task4Keys = [...keys, '00000000000040008000000000000003'];
const task4Choices = {
  plain: 'Go ahead',
  without: 'Go ahead without review',
  waive: 'Waive this one verification',
};
const task4Limit = 'a browser extension with access to the v3 web page could do anything on it in your name, including the two waiver answers';
const task4Advice = 'use a browser profile without extensions for the v3 page';

async function task4OperationKeys(page) {
  await page.addInitScript(values => {
    const real = crypto.randomUUID.bind(crypto);
    crypto.randomUUID = () => {
      const n = Number(sessionStorage.getItem('task4-operation-index') ?? '0');
      sessionStorage.setItem('task4-operation-index', String(n + 1));
      return values[n] ?? real();
    };
  }, task4Keys.map(key => key.replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, '$1-$2-$3-$4-$5')));
}
async function task4Open(page, i, title, first = false) {
  await page.goto((first ? launchUrl() + '&' : origin + '/#') + 'item=' + task4Id(i));
  if (!first) await page.reload();
  await heading(page, title).waitFor({ timeout: 60000 });
}
async function task4Click(page, name, operation = 'queue.answer', http = 200) {
  const [response] = await Promise.all([
    page.waitForResponse(r => r.url() === origin + '/api/op/' + operation, { timeout: 60000 }),
    button(page, name).click({ timeout: 60000 }),
  ]);
  assert.equal(response.status(), http);
  return response.json();
}
function task4Body(i, j, answer) {
  const body = { item_id: task4Id(i), expected_revision: '7', operation_key: task4Keys[j - 1] };
  return answer ? { ...body, answer } : body;
}
async function task4Acts(requests, expected) {
  assert.deepEqual(acts(requests).map(r => ({
    operation: new URL(r.url()).pathname.slice('/api/op/'.length),
    body: r.postDataJSON(),
  })), expected, 'browser act bodies');
  assert.deepEqual(fixtureActs(await evidence()).map(({ operation, body }) => ({ operation, body })),
    expected, 'fixture act bodies');
}
function task4Finding(page, text) {
  return page.locator('.detail').getByText(text, { exact: true });
}
async function task4Record(page) {
  const findings = page.locator('.detail').getByRole('list', { name: 'Open blocking findings' });
  await findings.waitFor({ timeout: 60000 });
  assert.deepEqual(await findings.getByRole('listitem').allTextContents(), ['F-17', 'F-24']);
  await task4Finding(page, 'Verification state: objected').waitFor({ timeout: 60000 });
  for (const value of ['payments-repo', '72', '4be1c9a', 'release', 'merge-claim-72'])
    assert.equal(await task4Finding(page, value).count(), 1);
  assert.ok(await findings.evaluate((node, name) => {
    const act = [...document.querySelectorAll('button')].find(button => button.textContent === name);
    return act && Boolean(node.compareDocumentPosition(act) & Node.DOCUMENT_POSITION_FOLLOWING);
  }, task4Choices.without), 'findings must come before the control');
}
const task4 = {
  async answer_choice(page, requests) {
    await task4OperationKeys(page);
    await task4Open(page, 1, 'Task 4 question', true);
    assert.deepEqual(await page.locator('form .choices button').allTextContents(),
      ['release first', 'test first']);
    assert.equal(await page.getByRole('textbox', { name: 'Your answer' }).count(), 1);
    await task4Acts(requests, []);
    await task4Click(page, 'release first');
    await status(page, 'Your answer is recorded and being delivered.').waitFor({ timeout: 60000 });
    await task4Acts(requests, [{ operation: 'queue.answer',
      body: task4Body(1, 1, { choice: 'release first' }) }]);
  },
  async answer_text_kept_on_refusal(page, requests) {
    await task4OperationKeys(page);
    await task4Open(page, 1, 'Task 4 question', true);
    const draft = page.getByRole('textbox', { name: 'Your answer' });
    await draft.fill('Keep this draft.');
    const refused = await task4Click(page, 'Send answer', 'queue.answer', 409);
    assert.equal(refused.error.cause.kind, 'revision_mismatch');
    await heading(page, 'Question at revision eight').waitFor({ timeout: 60000 });
    assert.equal(await draft.inputValue(), 'Keep this draft.');
    assert.equal(await page.getByRole('heading', { name: 'Recorded answer' }).count(), 0);
    await task4Acts(requests, [{ operation: 'queue.answer',
      body: task4Body(1, 1, { text: 'Keep this draft.' }) }]);
  },
  async answer_outcomes(page, requests) {
    for (const [i, label] of ['Answer delivered.', 'Answer delivery refused. answer_unroutable',
      'Answer delivery faulted.'].entries()) {
      await task4Open(page, i + 1, 'Task 4 question', i === 0);
      await status(page, label).waitFor({ timeout: 60000 });
      assert.equal(await send(page).count(), 0);
      assert.equal(await page.getByText(/superseded/i).count(), 0);
    }
    await task4Acts(requests, []);
  },
  async question_without_answer_to(page, requests) {
    await task4OperationKeys(page);
    await task4Open(page, 1, 'Task 4 question', true);
    await task4Finding(page, 'No answer can be sent: the agent that asked this has left its team.')
      .waitFor({ timeout: 60000 });
    assert.equal(await page.locator('.detail form').count(), 0);
    await task4Click(page, 'Dismiss', 'queue.dismiss');
    await queueReady(page, 0);
    await task4Acts(requests, [{ operation: 'queue.dismiss', body: task4Body(1, 1) }]);
  },
  async go_ahead_without_review_findings_first(page, requests) {
    await task4OperationKeys(page);
    await task4Open(page, 1, 'Merge review', true);
    await task4Record(page);
    await task4Acts(requests, []);
    await task4Click(page, task4Choices.without);
    await task4Acts(requests, [{ operation: 'queue.answer',
      body: task4Body(1, 1, { choice: 'go_ahead_without_review' }) }]);
  },
  async waiver_record_first(page, requests) {
    const raisedAt = 1793787120000; // The waiver_record_first fixture's raised_at_ms.
    await page.clock.setFixedTime(new Date(raisedAt + 3 * 60 * 60 * 1000));
    await task4OperationKeys(page);
    await task4Open(page, 2, 'Held verification', true);
    await checkLegacyVerification(page, waiverWords.absent);
    await task4Open(page, 1, 'Held verification');
    await checkLegacyVerification(page, waiverWords.asked);
    for (const value of ['Approval #44 by payments.planner: Check <approval> 1', 'plan', 'payments.reviewer',
      'At least 3 hours', waiverWords.asked]) {
      await task4Finding(page, value).waitFor({ timeout: 60000 });
      assert.ok(await task4Finding(page, value).evaluate((node, name) => {
        const act = [...document.querySelectorAll('button')].find(button => button.textContent === name);
        return act && Boolean(node.compareDocumentPosition(act) & Node.DOCUMENT_POSITION_FOLLOWING);
      }, task4Choices.waive), 'the waiver record must come before the control');
    }
    await waiverHistory(requests);
    await task4Click(page, task4Choices.waive);
    await task4Acts(requests, [{ operation: 'queue.answer',
      body: task4Body(1, 1, { choice: 'waive' }) }]);
  },
  async waiver_sends_what_it_shows(page, requests) {
    await task4OperationKeys(page);
    const expected = [];
    for (const [i, title, label, choice, text, stale] of [
      [1, 'Merge review', task4Choices.without, 'go_ahead_without_review',
        'Pinned findings accepted.', 'findings_changed'],
      [2, 'Held verification', task4Choices.waive, 'waive',
        'Pinned claim accepted.', 'verification_resolved'],
    ]) {
      await task4Open(page, i, title, i === 1);
      if (i === 1) await task4Record(page);
      else await checkLegacyVerification(page, waiverWords.asked);
      await page.getByRole('textbox', { name: 'Why, optional' }).fill(text, { timeout: 60000 });
      const received = page.waitForResponse(async r => {
        if (!r.url().startsWith(origin + '/api/read/queue.get?')) return false;
        const reply = await r.json();
        return reply.result?.item?.state === 'superseded';
      }, { timeout: 60000 });
      await task4Click(page, label);
      const reply = await (await received).json();
      assert.equal(JSON.parse(reply.result.item.outcome).stale_pin, stale);
      await status(page, stale).waitFor({ timeout: 60000 });
      assert.equal(await button(page, label).count(), 0);
      if (i === 2) await staleHistory(page, reply.result);
      expected.push({ operation: 'queue.answer', body: task4Body(i, i, { choice, text }) });
      await task4Acts(requests, expected);
    }
  },
  async extension_limit_beside_waivers(page, requests) {
    for (const [i, title, label] of [[1, 'Merge review', task4Choices.without],
      [2, 'Held verification', task4Choices.waive]]) {
      await task4Open(page, i, title, i === 1);
      const control = button(page, label);
      await control.waitFor({ timeout: 60000 });
      if (i === 2) await checkLegacyVerification(page, waiverWords.asked);
      const sameGroup = control.locator('..');
      assert.equal(await sameGroup.getByText(task4Limit + '. ' + task4Advice + '.',
        { exact: true }).count(), 1);
    }
    await waiverHistory(requests);
  },
  async go_ahead_reviewer_absent_one_choice(page, requests) {
    await task4OperationKeys(page);
    await task4Open(page, 1, 'Merge review', true);
    await task4Record(page);
    assert.equal(await button(page, task4Choices.plain).count(), 0);
    const expected = [{ operation: 'queue.answer',
      body: task4Body(1, 1, { choice: 'go_ahead_without_review' }) }];
    await task4Acts(requests, []);
    await task4Click(page, task4Choices.without);
    await task4Acts(requests, expected);
    await task4Open(page, 2, 'Merge review');
    assert.equal(await button(page, task4Choices.without).count(), 1);
    const refused = await task4Click(page, task4Choices.plain, 'queue.answer', 400);
    assert.equal(refused.error.cause.kind, 'choice_not_allowed');
    await status(page, 'choice_not_allowed').waitFor({ timeout: 60000 });
    await button(page, task4Choices.plain).waitFor({ state: 'detached', timeout: 60000 });
    assert.equal(await button(page, task4Choices.without).count(), 1);
    expected.push({ operation: 'queue.answer', body: task4Body(2, 2, { choice: 'go_ahead' }) });
    await task4Acts(requests, expected);
    await task4Open(page, 3, 'Merge review');
    assert.equal(await button(page, task4Choices.plain).count(), 1);
    await task4Click(page, task4Choices.without);
    expected.push({ operation: 'queue.answer',
      body: task4Body(3, 3, { choice: 'go_ahead_without_review' }) });
    await task4Acts(requests, expected);
  },
};

const waitRow = page => page.locator('.detail dt').filter({ hasText: /^Wait$/ }).locator('xpath=following-sibling::dd[1]');
const allowsRequests = requests => requests.filter(r => new URL(r.url()).pathname === '/api/op/queue.allows');
const revokeRequests = requests => requests.filter(r => new URL(r.url()).pathname === '/api/op/queue.revoke');

async function stepPoll(page, operation = 'queue.list', ms = 5000) {
  const response = page.waitForResponse(r =>
    new URL(r.url()).pathname === '/api/read/' + operation && r.ok(), { timeout: 60000 });
  await page.clock.fastForward(ms);
  assert.equal(await (await response).finished(), null);
}

const waiverWords = {
  covered: "If you waive this verification: v3 records your waiver of this approval's check for every file in this approval. Objections on these exact file versions that are recorded before your waiver stop blocking. This includes any objection to this approval, and any objection recorded after this page read the list. A later objection from another approval of these files can still block. The reviewer's history stays, and other checks still apply. A waiver is not a new approval of the files.",
  incomplete: "If you waive this verification: v3 records your waiver of this approval's check for every file in this approval, including files this page could not show. Objections on those file versions that are recorded before your waiver stop blocking. A later objection from another approval of these files can still block. The reviewer's history stays, and other checks still apply. A waiver is not a new approval of the files.",
  limit: "Only this approval gets a waiver. Earlier objections to these same file versions also stop blocking other approvals of these versions.",
  asked: "payments.reviewer was asked to check this approval and has not answered yet.",
  absent: "No reviewer was asked to check this approval when it was filed. A reviewer assigned now is not asked.",
  waiting: "If you wait: this approval stays held until you waive it.",
  failed: "v3 could not read what this approval covers.",
  changed: "This approval changed while the page was reading it.",
  closed: "v3 could not read the verification result.",
  applying: 'Your answer is recorded and is being applied.',
};

const contextPath = '/api/op/queue.context';
const contextRequests = requests => requests.filter(r => new URL(r.url()).pathname === contextPath);
const verification = page => page.locator('.detail .authority-answer');
const exactLine = async (page, text) => task4Finding(page, text).waitFor({ timeout: 60000 });
async function waiverOpen(page, n = 1, first = true, title = 'Approval ' + n) {
  await task4Open(page, n, title, first);
  assert.equal(await task4Finding(page, 'What this approval covers').count(), 1,
    'C-1: the verification detail must identify the scope of this approval');
}
async function waiverControls(page, shown, consequence = null, wait = null) {
  const area = verification(page);
  const control = area.locator('.waiver-action');
  assert.equal(await control.count(), Number(shown));
  assert.equal(await area.getByText(waiverWords.limit, { exact: true }).count(), Number(shown));
  if (shown) {
    assert.equal(await control.evaluate(node => node.previousElementSibling?.textContent), waiverWords.limit);
    assert.equal(await control.locator('p').first().textContent(), 'The waiver is recorded as yours.');
    assert.equal(await button(control, task4Choices.waive).count(), 1);
  }
  assert.deepEqual(await area.locator('p').filter({ hasText: /^If you waive/ }).allTextContents(),
    consequence ? [consequence] : []);
  assert.deepEqual(await area.locator('p').filter({ hasText: /^If you wait/ }).allTextContents(), wait ? [wait] : []);
  const text = await page.locator('.detail').textContent();
  assert.doesNotMatch(text, /No verification result yet\.|Work can continue without/);
  noOldLimit(text);
}
async function waiverHistory(requests, expected = []) {
  await task4Acts(requests, expected);
  const fixture = (await evidence()).requests;
  const reads = contextRequests(requests);
  assert.ok(reads.length > 0);
  assert.deepEqual(reads.map(r => r.postDataJSON()), fixture.filter(r => r.operation === 'queue.context').map(r => r.body));
  assert.equal(allowsRequests(requests).length, fixture.filter(r => r.operation === 'queue.allows').length);
  for (const r of reads) {
    assert.equal(r.method(), 'POST');
    assert.deepEqual(Object.keys(r.postDataJSON()), ['item_id']);
    assert.ok(r.headers()['x-adt-csrf']);
  }
}
async function staleHistory(page, body) {
  await exactLine(page, 'Recorded answer');
  await exactLine(page, 'History');
  const events = await page.locator('.history li').allTextContents();
  assert.deepEqual(events.map(line => line.split(' · ')[1]), ['answered', 'superseded', 'condition_closed']);
  assert.equal(JSON.parse(body.events[1].detail).stale_pin, 'verification_resolved');
  assert.equal(JSON.parse(body.item.answer.answer).choice, 'waive');
}

async function holdContext(page) {
  const arrived = Promise.withResolvers();
  const resume = Promise.withResolvers();
  const finished = Promise.withResolvers();
  await page.route('**/api/op/queue.context', async route => {
    try {
      const response = await route.fetch();
      arrived.resolve();
      const options = await resume.promise;
      if (options === 'abort') await route.abort('connectionfailed');
      else await route.fulfill(options ?? { response });
      finished.resolve();
    } catch (error) {
      arrived.reject(error);
      finished.reject(error);
    }
  }, { times: 1 });
  return {
    arrived: arrived.promise,
    async release(options) {
      const settled = page.waitForEvent(options === 'abort' ? 'requestfailed' : 'requestfinished', {
        predicate: r => new URL(r.url()).pathname === contextPath, timeout: 60000,
      });
      resume.resolve(options);
      await Promise.all([settled, finished.promise]);
      await page.evaluate(() => new Promise(resolve => {
        const { port1, port2 } = new MessageChannel();
        port1.onmessage = () => { port1.close(); port2.close(); resolve(); };
        port2.postMessage('');
      }));
    },
  };
}

// Apply the same assertion to the rendered detail and to a detached copy with one wrong fact.
async function checkRenderedLine(page, label, expected, wrong) {
  const [actual, altered] = await page.locator('.detail').evaluate((node, [before, after]) => {
    const copy = node.cloneNode(true);
    const lines = parent => [...parent.querySelectorAll('li, p')];
    const target = lines(copy).find(row => row.textContent === before);
    if (!target) throw new Error('Expected detail line is absent: ' + before);
    target.textContent = after;
    return [node, copy].map(root => lines(root).map(row => row.textContent));
  }, [expected, wrong]);
  const check = rows => assert.equal(rows.filter(line => line === expected).length, 1, label);
  check(actual);
  assert.throws(() => check(altered), { code: 'ERR_ASSERTION' });
  console.log('Rejected altered detail: ' + label);
}

const oldLimit = 'Only this approval gets a waiver. Earlier objections to these same file versions can stop blocking other approvals.';
const closedPending = 'This item is closed. v3 has no verdict for this approval yet.';

function rejectWrongFact(label, check, actual, altered) {
  check(actual);
  assert.throws(() => check(altered), { code: 'ERR_ASSERTION' }, label);
  console.log('Rejected wrong fact: ' + label);
}

function noOldLimit(text) {
  assert.ok(!text.includes(oldLimit), 'C-27: the r6 limit must not appear');
}

async function checkApplying(page, controls = false) {
  const detail = await page.locator('.detail').textContent();
  assert.equal(await task4Finding(page, waiverWords.applying).count(), 1);
  const check = text => {
    for (const line of [closedPending, waiverWords.closed]) assert.ok(!text.includes(line), line);
  };
  check(detail);
  if (controls) for (const line of [closedPending, waiverWords.closed]) {
    rejectWrongFact('T3 applying with ' + line, check, detail, detail + line);
  }
  await waiverControls(page, false);
}

async function checkLegacyVerification(page, expected) {
  await exactLine(page, expected);
  const detail = await page.locator('.detail').textContent();
  assert.ok(!detail.includes('No verification result yet.'));
  noOldLimit(detail);
}

async function baseFacts(page) {
  return verification(page).locator('dl dt').evaluateAll(terms =>
    terms.map(term => [term.textContent, term.nextElementSibling.textContent]));
}

async function checkFallback(page, claim, reviewer) {
  const gate = await holdContext(page);
  await button(page, 'Read again').click();
  await gate.arrived;
  await exactLine(page, contextReading);
  const reading = await baseFacts(page);
  await gate.release(refusedRead);
  await exactLine(page, waiverWords.failed);
  for (const rows of [reading, await baseFacts(page)]) {
    assert.deepEqual(rows.slice(0, 3), [['Claim', claim], ['Kind', 'plan'], ['Reviewer', reviewer]]);
    assert.equal(rows[3][0], 'Wait');
    assert.ok(rows[3][1]);
  }
  await waiverControls(page, true, waiverWords.incomplete);
}

async function unnamedReviewer(page, requests, available) {
  await waiverOpen(page);
  const area = verification(page);
  await area.getByText(/^Read at /).waitFor({ timeout: 60000 });
  const missing = 'v3 could not read part of this approval: the reviewer name' +
    (available ? ', the approval subject, the subject of request #31.' : '.');
  assert.equal(await area.getByText(missing, { exact: true }).count(), 1);
  if (available) {
    assert.equal(await area.getByText('Approval #44 by payments.planner: subject unavailable', { exact: true }).count(), 1);
    assert.deepEqual(await area.getByRole('list', { name: 'Files', exact: true }).locator('li').allTextContents(),
      ['File 1 · Guide.md · payments-repo · from #31: subject unavailable · version abcdef012345 · ' +
        'abcdef0123456789'.repeat(4)]);
  }
  const line = available ? 'The recorded reviewer has not answered yet.' :
    'The recorded reviewer can no longer answer. A reviewer assigned now is not asked.';
  assert.deepEqual(await area.locator('[data-verification-state]').allTextContents(), [line],
    'P3: missing address, can_answer ' + available);
  assert.doesNotMatch(await area.innerText(), /payments\.reviewer\b|could not read whether|\bnull\b/);
  await waiverControls(page, true, waiverWords.covered, available
    ? 'If you wait: this approval stays held until the reviewer answers or you waive it.' : waiverWords.waiting);
  if (!available) await checkFallback(page, 'claim-44', 'reviewer unavailable');
  await waiverHistory(requests);
}

function checkFileNames(rows, labels) {
  assert.equal(rows.length, labels.length);
  rows.forEach((text, i) => {
    const [number, label] = text.split(' · ');
    assert.equal(number, 'File ' + (i + 1));
    assert.equal(label, labels[i], 'File ' + (i + 1) + ' name: ' + label);
  });
}

function expectedPartial(result) {
  const messages = new Set();
  for (const entry of result.missing) {
    const { number, request_index, review_handle } = entry;
    switch (entry.field) {
      case 'claim_subject': messages.add('the approval subject'); break;
      case 'claim_approver_address': messages.add('who filed this approval'); break;
      case 'reviewer_address': messages.add('the reviewer name'); break;
      case 'can_answer': messages.add('whether the reviewer can answer'); break;
      case 'file_label': messages.add('the name of file ' + number); break;
      case 'file_repository': messages.add('the repository of file ' + number); break;
      case 'request_subject':
        messages.add('the subject of request #' + result.requests[Number(request_index) - 1].handle);
        break;
      case 'objection_reviewer_address': messages.add('who filed objection #' + review_handle); break;
      case 'objection_claim_approver_address': {
        const objection = result.objections.find(row => row.review_handle === review_handle);
        messages.add('who filed approval #' + objection.claim_handle);
        break;
      }
      default: assert.fail('Unknown missing field ' + entry.field);
    }
  }
  return messages.size ? ['v3 could not read part of this approval: ' + [...messages].join(', ') + '.'] : [];
}

// Only a disposable runner has the six exported scenarios. --validate rejects their names without those files.
function renderContext(source, mode, missingCount, unreadable) {
  return async (page, requests) => {
    const file = new URL('./scenarios/waiver_' + source + '_' + mode + '.json', import.meta.url);
    const data = JSON.parse(readFileSync(file, 'utf8'))['queue.context'][0].body.result;
    assert.equal(data.files.length, 1170);
    assert.equal(data.requests.length, 1170);
    assert.equal(data.objections.length, 64);
    assert.equal(data.missing.length, missingCount);
    const unknown = new Set(data.missing.filter(row => row.field === 'file_label').map(row => row.number));
    assert.equal(unknown.size, unreadable);
    const labels = data.files.map((row, i) => {
      assert.equal(row.number, String(i + 1));
      assert.equal(row.label_state, 'shown');
      assert.equal(row.label === null, unknown.has(row.number));
      return unknown.has(row.number) ? 'name unavailable' : row.label;
    });

    await page.goto(launchUrl());
    await queueReady(page, 1);
    assert.equal(await queueRows(page).count(), 1);
    await button(queueRows(page), 'Open: Approval 1').click();
    await heading(page, 'Approval 1').waitFor();
    assert.equal(await task4Finding(page, 'What this approval covers').count(), 1,
      'C-1: the verification detail must identify the scope of this approval');
    const area = verification(page);
    await area.getByText(/^Read at /).waitFor({ timeout: 60000 });
    const reads = contextRequests(requests);
    assert.equal(reads.length, 1);
    assert.deepEqual(reads[0].postDataJSON(), { item_id: data.item_id });
    const files = area.locator('ul[aria-label="Files"] > li');
    const first = await files.allTextContents();
    assert.equal(first.length, 32);
    await button(area, 'Show all 1170 files').click();
    const rows = await files.allTextContents();
    checkFileNames(rows, labels);
    assert.deepEqual(rows.slice(0, 32), first);
    assert.equal(contextRequests(requests).length, 1);
    for (const [i, row] of data.files.entries()) {
      const request = data.requests[Number(row.request_index) - 1];
      const repo = row.repository === null ? '' : ' · ' + row.repository;
      assert.equal(rows[i], 'File ' + row.number + ' · ' + labels[i] + repo +
        ' · from #' + request.handle + ': ' + (request.subject ?? 'subject unavailable') +
        ' · version ' + row.digest.slice(0, 12) + ' · ' + row.digest);
    }

    const by = address => address === null ? ' (approver unavailable)' : ' by ' + address;
    const claim = data.claim;
    const paragraphs = await area.locator('p').allTextContents();
    assert.deepEqual(paragraphs.filter(line => line.startsWith('Approval #')),
      ['Approval #' + claim.handle + by(claim.approver_address) + ': ' + (claim.subject ?? 'subject unavailable')]);
    assert.deepEqual(paragraphs.filter(line => line.startsWith('v3 could not read part')), expectedPartial(data));
    const objections = area.locator('ul[aria-label="Earlier objections on these exact files"] > li');
    const texts = await objections.allTextContents();
    assert.equal(texts.length, 64);
    for (const [i, row] of data.objections.entries()) {
      const who = row.reviewer_address === null ? ' (reviewer unavailable)' : ' by ' + row.reviewer_address;
      assert.equal(texts[i], '#' + row.review_handle + ' ' + row.verdict + who +
        ' on approval #' + row.claim_handle + by(row.claim_approver_address) + ', for files ' + row.files.join(', '));
    }
    assert.equal(contextRequests(requests).length, 1);
    await waiverHistory(requests);
  };
}

const waiverWalks = {
  waiver_real_full: renderContext('real', 'full', 0, 0),
  waiver_real_missing: renderContext('real', 'missing', 3642, 1170),
  waiver_real_mixed: renderContext('real', 'mixed', 1202, 585),
  waiver_synthetic_full: renderContext('synthetic', 'full', 0, 0),
  waiver_synthetic_missing: renderContext('synthetic', 'missing', 3642, 1170),
  waiver_synthetic_mixed: renderContext('synthetic', 'mixed', 1819, 585),
  async waiver_unnamed_available(page, requests) {
    await unnamedReviewer(page, requests, true);
  },
  async waiver_unnamed_unavailable(page, requests) {
    await unnamedReviewer(page, requests, false);
  },
  async waiver_design(page, requests) {
    await waiverOpen(page);
    await exactLine(page, waiverWords.asked);
    for (const text of [
      'Approval #44 by payments.planner: Check <approval> 1', 'design',
      'approval names this exact document digest', 'quoted operator answers match the operator relays',
      'One waiver covers all 1 files of this approval, including any not shown.',
    ]) await exactLine(page, text);
    assert.equal(await verification(page).getByRole('heading', { name: 'What this verification covers', exact: true }).count(), 1);
    const files = verification(page).getByRole('list', { name: 'Files', exact: true });
    const digest = 'abcdef0123456789'.repeat(4);
    assert.deepEqual(await files.getByRole('listitem').allTextContents(), [
      'File 1 · Guide.md · payments-repo · from #31: Check <source> 1 · version abcdef012345 · ' + digest,
    ]);
    assert.equal(await verification(page).locator('approval, source').count(), 0);
    assert.match(await verification(page).textContent(), /Read at \d\d:\d\d/);
    await waiverControls(page, true, waiverWords.covered,
      'If you wait: this approval stays held until payments.reviewer answers or you waive it.');
    assert.equal(await task4Finding(page, 'Earlier objections on these exact files').count(), 0);
    await button(page, 'Read again').click();
    await exactLine(page, '#503 must-revise by payments503.reviewer on approval #403 by payments.planner, for files 1');
    assert.equal(contextRequests(requests).length, 2);
    await checkRenderedLine(page, 'C-19 new objection', '#503 must-revise by payments503.reviewer on approval #403 by payments.planner, for files 1', '#502 must-revise by payments503.reviewer on approval #403 by payments.planner, for files 1');
    await waiverHistory(requests);
  },
  async waiver_files(page, requests) {
    await waiverOpen(page);
    await exactLine(page, 'Approval #44 by operator: Check <approval> 1');
    const area = verification(page);
    const rows = area.getByRole('list', { name: 'Files', exact: true }).getByRole('listitem');
    assert.equal(await rows.count(), 32);
    assert.equal(contextRequests(requests).length, 1);
    await button(page, 'Show all 40 files').click();
    assert.equal(await rows.count(), 40);
    const texts = await rows.allTextContents();
    for (const [i, text] of texts.entries()) assert.ok(text.startsWith('File ' + (i + 1) + ' · '));
    assert.ok(texts.slice(0, 2).every(t => t.includes('Guide.md') && t.endsWith('abcdef0123456789'.repeat(4))));
    assert.ok(texts.slice(2, 4).every(t => t.includes('name withheld')));
    // The scripted item carries private markers outside its display fields. Producer filtering is a separate check.
    const get = requests.find(r => new URL(r.url()).pathname === '/api/read/queue.get');
    const item = (await (await get.response()).json()).result.item;
    const markers = JSON.parse(item.condition_key);
    assert.deepEqual(markers, {
      path: '/Users/synthetic-c9/hidden.txt', repository_id: 'repo-id-synthetic-c9', foreign_claim: 'other-project-c9',
    });
    const detail = await page.locator('.detail').textContent();
    const noDisclosure = text => assert.doesNotMatch(text, /\/Users\/|repo-id-|other-project|claim-44|request-44|request-51/);
    for (const [field, value] of Object.entries(markers)) {
      rejectWrongFact('T5 disclosed ' + field, noDisclosure, detail, detail + value);
    }
    await exactLine(page, 'One waiver covers all 40 files of this approval, including any not shown.');
    await exactLine(page, '70 objections. The newest 64 are listed.');
    await checkRenderedLine(page, 'C-6 total versus shown', '70 objections. The newest 64 are listed.', '64 objections. The newest 64 are listed.');
    const objections = area.getByRole('list', { name: 'Earlier objections on these exact files', exact: true });
    assert.equal(await objections.getByRole('listitem').count(), 64);
    await exactLine(page, '#500 must-revise by payments500.reviewer on approval #400 by operator, for files 1, 2');
    await exactLine(page, '#499 must-revise by payments499.reviewer on approval #44 by payments.planner, for files 3, 4');
    assert.equal(contextRequests(requests).length, 1);
    await waiverHistory(requests);
  },
  async waiver_partial(page, requests) {
    await waiverOpen(page);
    const area = verification(page);
    await area.getByText(/^Read at /).waitFor({ timeout: 60000 });
    checkFileNames(await area.locator('ul[aria-label="Files"] > li').allTextContents(),
      ['Guide.md', 'name withheld', 'name unavailable']);
    await exactLine(page, 'One waiver covers all 3 files of this approval, including any not shown.');
    await exactLine(page, 'v3 could not read whether the reviewer can answer.');
    await exactLine(page, 'Approval #44 (approver unavailable): Check <approval> 1');
    const text = await verification(page).innerText();
    assert.doesNotMatch(text, /\b(null|None|system)\b|payments\.reviewer\b/);
    const partial = 'v3 could not read part of this approval: the reviewer name, whether the reviewer can answer, ' +
      'who filed this approval, the subject of request #31, the repository of file 1, the name of file 3, who filed objection #503, ' +
      'who filed approval #402, who filed objection #501, who filed approval #401.';
    const warnings = await verification(page).locator('p').filter({ hasText: /^v3 could not read part/ }).allTextContents();
    rejectWrongFact('T1 split partial line', rows => assert.deepEqual(rows, [partial]), warnings,
      partial.split(', the subject').map((part, i) => i ? 'the subject' + part : part));
    for (const row of [
      '#504 must-revise by payments504.reviewer on approval #404 by payments.planner, for files 1',
      '#503 must-revise (reviewer unavailable) on approval #403 by payments.planner, for files 1',
      '#502 must-revise by payments502.reviewer on approval #402 (approver unavailable), for files 1',
      '#501 must-revise (reviewer unavailable) on approval #401 (approver unavailable), for files 1',
    ]) await exactLine(page, row);
    await waiverControls(page, true, waiverWords.covered);
    await checkRenderedLine(page, 'C-25 missing names', '#501 must-revise (reviewer unavailable) on approval #401 (approver unavailable), for files 1', '#501 must-revise by null on approval #401 by system, for files 1');
    await waiverOpen(page, 2, false);
    await exactLine(page, 'The recorded reviewer, payments.reviewer, can no longer answer. A reviewer assigned now is not asked.');
    await waiverControls(page, true, waiverWords.covered, waiverWords.waiting);
    await waiverOpen(page, 3, false);
    await exactLine(page, waiverWords.absent);
    await waiverControls(page, true, waiverWords.covered, waiverWords.waiting);
    await checkFallback(page, 'claim-46', 'no reviewer');
    await waiverHistory(requests);
  },
  async waiver_verdicts(page, requests) {
    await task4OperationKeys(page);
    for (const [i, line] of [
      'The reviewer objected to this approval.', 'This verification is already waived.',
      'The reviewer checked this approval and agreed.',
    ].entries()) {
      await waiverOpen(page, i + 1, i === 0);
      await exactLine(page, line);
      await exactLine(page, 'A new waiver will not take effect.');
      if (i === 1) await checkRenderedLine(page, 'C-14 waived with missing subject', line, waiverWords.asked);
      await waiverControls(page, true);
      if (!i) {
        const reply = await task4Click(page, task4Choices.waive, 'queue.answer', 409);
        assert.equal(reply.error.cause.kind, 'verification_resolved');
        await status(page, 'This verification changed.').waitFor();
      } else if (i === 1) await exactLine(page, 'v3 could not read part of this approval: the approval subject.');
    }
    await waiverHistory(requests, [{ operation: 'queue.answer', body: task4Body(1, 1, { choice: 'waive' }) }]);
  },
  async waiver_siblings(page, requests) {
    await task4OperationKeys(page);
    await waiverOpen(page, 2);
    const b = 'Approval #45 by payments.planner: Check <approval> 2';
    const a = 'Approval #44 by payments.planner: Check <approval> 1';
    await exactLine(page, b);
    const before = await verification(page).locator('li').allTextContents();
    assert.match(before[0], /from #32: Check <source> 2/);
    await waiverOpen(page, 1, false);
    await exactLine(page, a);
    assert.match(await verification(page).innerText(), /from #31: Check <source> 1/);
    assert.equal(await task4Finding(page, b).count(), 0);
    await exactLine(page, '#510 must-revise by payments510.reviewer on approval #410 by payments.planner, for files 1');
    await page.getByLabel('Why, optional').fill('Only A.');
    const result = page.waitForResponse(async r => r.url().includes('/api/read/queue.get?') &&
      (await r.json()).result.item.state === 'superseded');
    await task4Click(page, task4Choices.waive);
    const body = (await (await result).json()).result;
    assert.equal(JSON.parse(body.item.outcome).stale_pin, 'verification_resolved');
    await status(page, 'verification_resolved').waitFor();
    await staleHistory(page, body);
    await exactLine(page, 'waive Only A.');
    await checkRenderedLine(page, 'sibling stale result', 'Your answer no longer applies. verification_resolved', 'Your answer no longer applies. verification_changed');
    await exactLine(page, a);
    await waiverControls(page, false);
    await waiverOpen(page, 2, false);
    await exactLine(page, b);
    assert.deepEqual(await verification(page).locator('li').allTextContents(), before);
    assert.equal(await task4Finding(page, a).count(), 0);
    await waiverHistory(requests, [{ operation: 'queue.answer',
      body: task4Body(1, 1, { choice: 'waive', text: 'Only A.' }) }]);
  },
  async waiver_closed(page, requests) {
    const gate = await holdContext(page);
    await waiverOpen(page);
    await gate.arrived;
    await exactLine(page, waiverWords.applying);
    await checkApplying(page, true);
    await gate.release();
    await verification(page).getByText(/^Read at /).waitFor();
    await checkApplying(page);
    for (const [options, expected] of [
      [{ status: 409, json: { error: { code: 'E_QUEUE_STATE', cause: { kind: 'context_changed' } } } }, waiverWords.changed],
      ['abort', waiverWords.failed],
    ]) {
      const retry = await holdContext(page);
      await button(page, 'Read again').click();
      await retry.arrived;
      await exactLine(page, 'Reading the files of this approval.');
      await retry.release(options);
      await exactLine(page, expected);
      await checkApplying(page);
    }
    for (const [n, line] of [[2, 'This item is closed. v3 has no verdict for this approval yet.'],
      [3, waiverWords.closed], [4, 'This verification is already waived.']]) {
      const pending = n === 2 ? await holdContext(page) : null;
      await waiverOpen(page, n, false);
      await exactLine(page, 'Your answer was applied.');
      if (pending) {
        await pending.arrived;
        await exactLine(page, waiverWords.closed);
        await exactLine(page, 'Reading the files of this approval.');
        await pending.release();
      }
      await exactLine(page, line);
      if (n === 3) {
        await exactLine(page, waiverWords.failed);
        await checkRenderedLine(page, 'C-14 unreadable terminal result', waiverWords.closed, 'This item is closed. v3 has no verdict for this approval yet.');
        assert.doesNotMatch(await verification(page).innerText(), /no verdict/);
      }
      await waiverControls(page, false);
    }
  },
  async waiver_context_errors(page, requests) {
    await page.clock.setFixedTime(new Date(1793787120000));
    const gate = await holdContext(page);
    await waiverOpen(page);
    await gate.arrived;
    await exactLine(page, 'Reading the files of this approval.');
    await waiverControls(page, true, waiverWords.incomplete);
    const reading = await baseFacts(page);
    await gate.release();
    await exactLine(page, waiverWords.changed);
    const changed = await baseFacts(page);
    const detail = await page.locator('.detail').textContent();
    rejectWrongFact('T2 old limit alongside current limit', noOldLimit, detail, detail + oldLimit);
    await checkRenderedLine(page, 'C-27 changed context', waiverWords.limit, 'Only this approval gets a waiver.');
    await waiverControls(page, true, waiverWords.incomplete);
    await button(page, 'Read again').click();
    await exactLine(page, waiverWords.failed);
    await waiverControls(page, true, waiverWords.incomplete);
    const expected = [['Claim', 'claim-44'], ['Kind', 'plan'], ['Reviewer', 'payments.reviewer'], ['Wait', firstMinute]];
    assert.deepEqual([reading, changed, await baseFacts(page)], [expected, expected, expected],
      'P2: keep the pinned claim and the recorded reviewer through loading, change and refusal');
    await waiverHistory(requests);
  },
};

const contextReady = 'Approval #44 by payments.planner: Check <approval> 1';
const contextReading = 'Reading the files of this approval.';
const reasonBox = page => page.getByLabel('Why, optional');
const reRead = page => button(page, 'Read again');
const queueListRoute = '**/api/read/queue.list?*';

async function startVerification(page, n = 1) {
  await manualQueueClock(page);
  await page.addInitScript(() => {
    const fetch = window.fetch.bind(window);
    window.contextStarts = 0;
    window.fetch = (input, options) => {
      if (input === '/api/op/queue.context') window.contextStarts++;
      return fetch(input, options);
    };
  });
  await task4OperationKeys(page);
  await Promise.all([handledPath(page, contextPath), waiverOpen(page, n)]);
  await exactLine(page, waiverWords.asked);
}
async function contextBack(page) {
  await button(page, 'Back to the list').click();
  await queueReady(page, 2);
}
async function contextOpen(page, n) {
  await button(page, 'Open: Approval ' + n).click();
  await heading(page, 'Approval ' + n).waitFor();
}
async function releaseRead(page, held, response) {
  await Promise.all([handledPath(page, contextPath), held.release(response)]);
}
async function readCounts(requests, expected) {
  const browser = requests.map(r => new URL(r.url()).pathname)
    .filter(path => path.startsWith('/api/op/')).map(path => path.slice(8));
  const fixture = (await evidence()).requests.map(row => row.operation);
  for (const ops of [browser, fixture]) {
    const counts = {};
    for (const op of ops) counts[op] = (counts[op] ?? 0) + 1;
    assert.equal(counts['queue.context'], expected);
    assert.ok(counts['queue.allows'] > 0);
    assert.deepEqual(Object.keys(counts).sort(), ['queue.allows', 'queue.context']);
  }
  assert.equal(browser.filter(op => op === 'queue.allows').length, fixture.filter(op => op === 'queue.allows').length);
}

const verificationWalks = {
  async waiver_retry(page, requests) {
    await startVerification(page);
    const gets = readOperations(requests, 'queue.get').length;
    const first = await holdContext(page);
    await reRead(page).click();
    await first.arrived;
    await exactLine(page, contextReading);
    const reason = reasonBox(page);
    await reason.fill('Typed during the read.');
    const next = await holdContext(page);
    await releaseRead(page, first);
    assert.equal(await task4Finding(page, waiverWords.changed).count(), 0, 'C-12: retry the first mismatch');
    await next.arrived;
    await releaseRead(page, next);
    await exactLine(page, waiverWords.changed);
    assert.equal(await task4Finding(page, contextReady).count(), 0);
    assert.equal(await reason.inputValue(), 'Typed during the read.');
    assert.equal(await reason.evaluate(el => el === document.activeElement), true);
    await readCounts(requests, 3);
    const fresh = await holdContext(page);
    await reRead(page).click();
    await fresh.arrived;
    await button(page, task4Choices.waive).focus();
    await releaseRead(page, fresh);
    await exactLine(page, contextReady);
    assert.ok(await button(page, task4Choices.waive).evaluate(el => el === document.activeElement));
    assert.equal(await reason.inputValue(), 'Typed during the read.');
    const failure = await holdContext(page);
    await reRead(page).click();
    await failure.arrived;
    await releaseRead(page, failure, refusedRead);
    await exactLine(page, waiverWords.failed);
    assert.equal(await task4Finding(page, contextReady).count(), 0);
    await waiverControls(page, true, waiverWords.incomplete);
    assert.equal(await button(page, task4Choices.waive).isEnabled(), true);
    assert.equal(sessions(requests).length, 1);
    assert.equal(readOperations(requests, 'queue.get').length, gets);
    await readCounts(requests, 5);
    await once(page, queueListRoute, refusedRead);
    await once(page, sessionRoute, refusedRead);
    await Promise.all([sessionHandled(page), nextPoll(page)]);
    await status(page, signedOut).waitFor();
    assert.equal(sessions(requests).length, 2);
    await readCounts(requests, 5);
  },
  async waiver_revision(page, requests) {
    await installReplyHolds(page);
    await startVerification(page);
    await exactLine(page, contextReady);
    const prior = await holdReply(page);
    await reRead(page).click();
    await prior.arrived;
    await reasonBox(page).fill('Keep this revision.');
    const replacement = await holdReply(page);
    await Promise.all([handledRead(page, 'queue.get'), nextPoll(page)]);
    await heading(page, 'Updated approval').waitFor();
    const before = await page.evaluate(() => window.contextStarts);
    const facts = await verification(page).innerText();
    await prior.release();
    await replacement.arrived;
    await replacement.release();
    assert.equal(before, 2, 'C-12: wait for the old revision to settle before another read');
    assert.ok(facts.includes(contextReading));
    assert.doesNotMatch(facts, /Check <approval>|#510/);
    await exactLine(page, 'Approval #44 by payments.planner: Revision eight');
    assert.equal(await reasonBox(page).inputValue(), 'Keep this revision.');
    await readCounts(requests, 3);
    await task4Click(page, task4Choices.waive);
    await exactLine(page, 'This verification is already waived.');
    await task4Acts(requests, [{ operation: 'queue.answer', body: {
      ...task4Body(1, 1, { choice: 'waive', text: 'Keep this revision.' }), expected_revision: '8',
    } }]);
  },
  async waiver_navigation(page, requests) {
    await installReplyHolds(page);
    await startVerification(page);
    for (const response of [undefined, refusedRead]) {
      await exactLine(page, contextReady);
      await reasonBox(page).fill('Belongs to A.');
      const a = await holdReply(page);
      await reRead(page).click();
      await a.arrived;
      await contextBack(page);
      const b = await holdReply(page);
      await contextOpen(page, 2);
      await b.arrived;
      await a.release(response);
      await exactLine(page, contextReading);
      assert.equal(await reasonBox(page).inputValue(), '');
      assert.doesNotMatch(await verification(page).innerText(), /Check <approval> 1|#510|could not read/);
      await b.release();
      await exactLine(page, 'Approval #45 by payments.planner: Check <approval> 2');
      await contextBack(page);
      await contextOpen(page, 1);
    }
    await exactLine(page, contextReady);
    for (const reply of [refusedRead, undefined]) {
      const old = await holdReply(page);
      await reRead(page).click();
      await old.arrived;
      await contextBack(page);
      const fresh = await holdReply(page);
      await contextOpen(page, 1);
      const before = await page.evaluate(() => window.contextStarts);
      await old.release(reply);
      await fresh.arrived;
      const after = await page.evaluate(() => window.contextStarts);
      await exactLine(page, contextReading);
      assert.doesNotMatch(await verification(page).innerText(), /Check <approval> 1|#510|could not read/);
      await fresh.release();
      assert.equal(after, before + 1, 'C-12: reopening the same item cannot overlap the earlier attempt');
      await exactLine(page, contextReady);
    }
    assert.equal(sessions(requests).length, 1);
    await readCounts(requests, 11);
  },
  async waiver_recovery(page, requests) {
    await installReplyHolds(page);
    await startVerification(page);
    await exactLine(page, contextReady);
    const down = { status: 503, json: { error: { code: 'offline', message: 'Try later.' } } };
    await once(page, queueListRoute, down);
    await Promise.all([handledRead(page, 'queue.list'), nextPoll(page)]);
    await status(page, 'Cannot reach the engine').waitFor();
    const stale = await task4Finding(page, contextReady).count();
    assert.equal(stale, 0, 'C-12: do not keep prior facts through a lost queue session');
    await Promise.all([handledPath(page, contextPath), nextPoll(page)]);
    await exactLine(page, contextReady);
    await readCounts(requests, 2);
    const sample = await (await contextRequests(requests).at(-1).response()).json();
    for (const [index, response] of [undefined, refusedRead].entries()) {
      const earlier = await holdReply(page);
      await reRead(page).click();
      await earlier.arrived;
      await once(page, queueListRoute, refusedRead);
      const token = 'test-recovery-' + index;
      await once(page, sessionRoute, { json: { csrf_token: token } });
      await Promise.all([sessionHandled(page), nextPoll(page)]);
      const replacement = await holdReply(page);
      await Promise.all([handledRead(page, 'queue.get'), nextPoll(page)]);
      await earlier.release(response ?? { json: sample });
      await replacement.arrived;
      await exactLine(page, contextReading);
      assert.equal(contextRequests(requests).at(-1).headers()['x-adt-csrf'], token);
      await replacement.release({ json: sample });
      await exactLine(page, contextReady);
    }
    const readyRecord = await page.evaluate(() => contextRecord);
    assert.equal(readyRecord.state, 'ready');
    assert.equal(readyRecord.result.item_id, task4Id(1));
    const pending = await holdReply(page);
    await reRead(page).click();
    await pending.arrived;
    await once(page, queueListRoute, refusedRead);
    await once(page, sessionRoute, refusedRead);
    await Promise.all([sessionHandled(page), nextPoll(page)]);
    await status(page, signedOut).waitFor();
    assert.equal(await page.evaluate(() => contextRecord), null, 'sign-out clears the pending record');
    await pending.release({ json: sample });
    rejectWrongFact('T4 obsolete success after sign-out', record => assert.equal(record, null),
      await page.evaluate(() => contextRecord), readyRecord);
    assert.equal(await verification(page).count(), 0);
    assert.equal(sessions(requests).length, 4);
    await readCounts(requests, 7);
  },
  async waiver_lost_answer(page, requests) {
    await installReplyHolds(page);
    await startVerification(page, 2);
    await reasonBox(page).fill('Still unsent.');
    await button(page, task4Choices.waive).focus();
    const terminal = await holdReply(page);
    await Promise.all([handledRead(page, 'queue.get'), nextPoll(page)]);
    await terminal.arrived;
    await terminal.release();
    await exactLine(page, 'The reviewer checked this approval and agreed.');
    await exactLine(page, 'Still unsent.');
    const focused = await page.evaluate(() => document.activeElement?.textContent.slice(0, 120));
    assert.equal(focused, 'The reviewer checked this approval and agreed.',
      'C-21: the state line takes focus when the action disappears');
    await readCounts(requests, 2);
    await contextBack(page);
    await contextOpen(page, 1);
    await exactLine(page, contextReady);
    assert.equal(await reasonBox(page).inputValue(), '');
    await reasonBox(page).fill('Only A.');
    await page.route('**/api/op/queue.answer', async route => {
      await route.fetch();
      await route.abort('connectionfailed');
    }, { times: 1 });
    await Promise.all([handledRead(page, 'queue.get'), button(page, task4Choices.waive).click()]);
    await status(page, 'Could not tell whether your answer was recorded').waitFor();
    await status(page, 'verification_resolved').waitFor();
    await exactLine(page, 'Recorded answer');
    await exactLine(page, 'The reviewer checked this approval and agreed.');
    await Promise.all([handledRead(page, 'queue.get'), nextPoll(page)]);
    await task4Acts(requests, [{ operation: 'queue.answer',
      body: task4Body(1, 1, { choice: 'waive', text: 'Only A.' }) }]);
  },
};

// Hold individual fixture replies after the network read. The completion marker
// runs in a new task after the page has resumed from this particular json().
async function installReplyHolds(page) {
  await page.addInitScript(() => {
    const send = window.fetch.bind(window);
    const queue = [];
    const holds = new Map();
    let ordinal = 0;
    window.replyHolds = {
      add() {
        const id = ++ordinal;
        const hold = { id, phase: 'waiting', gate: Promise.withResolvers() };
        queue.push(hold);
        holds.set(id, hold);
        return id;
      },
      progress(id) {
        const { phase, item, error } = holds.get(id);
        return { id, phase, item, error };
      },
      release(id, options) {
        const hold = holds.get(id);
        if (hold.phase !== 'arrived') throw new Error('Unexpected release of reply ' + id + ': ' + hold.phase);
        hold.phase = 'released';
        hold.gate.resolve(options);
      },
    };
    window.fetch = async (input, options) => {
      const hold = input === '/api/op/queue.context' ? queue.shift() : null;
      if (!hold) return send(input, options);
      hold.item = JSON.parse(options.body).item_id;
      hold.phase = 'fetching';
      try {
        const reply = await send(input, options);
        const bytes = await reply.text();
        hold.phase = 'arrived';
        const delivered = await hold.gate.promise;
        const result = new Response(delivered ? JSON.stringify(delivered.json) : bytes, {
          status: delivered ? delivered.status ?? 200 : reply.status,
          headers: { 'Content-Type': 'application/json' },
        });
        result.json = async () => {
          const data = JSON.parse(await result.text());
          hold.phase = 'consumed';
          const { port1, port2 } = new MessageChannel();
          port1.onmessage = () => {
            port1.close();
            port2.close();
            hold.phase = 'complete';
          };
          port2.postMessage(null);
          return data;
        };
        return result;
      } catch (error) {
        hold.error = String(error);
        throw error;
      }
    };
  });
}

async function holdReply(page) {
  const id = await page.evaluate(() => window.replyHolds.add());
  async function waitForPhase(phase) {
    const deadline = performance.now() + 60000;
    let last;
    do {
      last = await page.evaluate(n => window.replyHolds.progress(n), id);
      if (last.error) throw new Error(JSON.stringify(last));
      if (last.phase === phase) return last;
      await delay(25);
    } while (performance.now() < deadline);
    assert.fail('Waiting for ' + phase + ', last state: ' + JSON.stringify(last));
  }
  return {
    get arrived() { return waitForPhase('arrived'); },
    async release(response) {
      await page.evaluate(([n, options]) => window.replyHolds.release(n, options), [id, response]);
      const last = await waitForPhase('complete');
      console.log('Consumed context reply ' + id + ' for ' + last.item);
    },
  };
}

const firstMinute = 'In the queue for less than 1 minute';
const testAndFix = {
  async waiver_wait_forms(page, requests) {
    const raisedAt = 1793787120000;
    let malformed = false;
    await page.route('**/api/read/queue.get?*', async route => {
      const response = await route.fetch();
      const json = await response.json();
      if (malformed) json.result.item.raised_at_ms = 'not a raise time';
      await route.fulfill({ response, json });
    });
    const forms = [
      [0, firstMinute], [59, firstMinute], [60, 'At least 1 minute'],
      [45 * 60, 'At least 45 minutes'], [60 * 60, 'At least 1 hour'],
      [61 * 60, 'At least 1 hour 1 minute'], [180 * 60, 'At least 3 hours'],
      [-60, firstMinute], [0, 'Unavailable'],
    ];
    const observed = [];
    for (const [i, [seconds]] of forms.entries()) {
      malformed = i === forms.length - 1;
      await page.clock.setFixedTime(new Date(raisedAt + seconds * 1000));
      await task4Open(page, 1, 'Held verification', i === 0);
      await checkLegacyVerification(page, waiverWords.asked);
      observed.push(await waitRow(page).textContent());
    }
    assert.deepEqual(observed, forms.map(([, text]) => text));
    await waiverHistory(requests);
  },
  async waiver_wait_first_minute(page, requests) {
    const raisedAt = 1793787120000;
    await page.clock.install({ time: new Date(raisedAt - 10000) });
    await page.clock.pauseAt(new Date(raisedAt));
    const observed = [];
    for (const item of [1, 2]) {
      if (item === 2) await page.clock.setSystemTime(new Date(raisedAt));
      await task4Open(page, item, 'Held verification', item === 1);
      await checkLegacyVerification(page, item === 1 ? waiverWords.asked : waiverWords.absent);
      const waive = button(page, task4Choices.waive);
      await waive.focus();
      const original = await waive.elementHandle();
      const before = await waitRow(page).textContent();
      await stepPoll(page, 'queue.get', 60000);
      observed.push([before, await waitRow(page).textContent()]);
      assert.ok(await original.evaluate(node => node === document.activeElement),
        'the existing Waive button keeps focus');
    }
    assert.deepEqual(observed, [[firstMinute, 'At least 1 minute'], [firstMinute, 'At least 1 minute']]);
    await waiverHistory(requests);
  },
  async waiver_wait_counts_up(page, requests) {
    const raisedAt = 1793787120000;
    await page.clock.install({ time: new Date(raisedAt) });
    await task4Open(page, 1, 'Held verification', true);
    await checkLegacyVerification(page, waiverWords.asked);
    const waive = button(page, task4Choices.waive);
    const original = await waive.elementHandle();
    await waive.focus();
    const before = await waitRow(page).textContent();
    await stepPoll(page, 'queue.get', 61 * 60000);
    assert.equal(await waitRow(page).textContent(), 'At least 1 hour 1 minute',
      'an unchanged snapshot must refresh the elapsed wait');
    assert.equal(before, firstMinute);
    assert.equal(await original.evaluate(node => node === document.activeElement), true,
      'the existing Waive button keeps focus');
    await waiverHistory(requests);
  },
  async answer_text_kept_on_not_pending(page, requests) {
    await task4OperationKeys(page);
    await task4Open(page, 1, 'Task 4 question', true);
    await page.getByRole('textbox', { name: 'Your answer' }).fill('Keep this draft.');
    const refused = await task4Click(page, 'Send answer', 'queue.answer', 409);
    assert.equal(refused.error.cause.kind, 'item_not_pending');
    await heading(page, 'Question at revision eight').waitFor();
    await page.getByRole('heading', { name: 'Your draft', exact: true }).waitFor();
    assert.equal(await page.locator('.detail .message').filter({ hasText: /^Keep this draft\.$/ }).count(), 1);
    assert.equal(await send(page).count(), 0);
    await task4Acts(requests, [{ operation: 'queue.answer',
      body: task4Body(1, 1, { text: 'Keep this draft.' }) }]);
  },
  async question_send_checks_its_item(page, requests) {
    await page.clock.install();
    let newer = false;
    await page.route('**/api/read/queue.get?*', async route => {
      const response = await route.fetch();
      const json = await response.json();
      if (newer) {
        json.result.item.revision = '8';
        const texts = JSON.parse(json.result.item.texts);
        texts.subject = 'Question at revision eight';
        json.result.item.texts = JSON.stringify(texts);
      }
      await route.fulfill({ response, json });
    });
    // Record the act at the browser boundary without mutating the fixture.
    const sent = [];
    await page.route('**/api/op/queue.answer', async route => {
      sent.push(route.request().postDataJSON());
      await route.fulfill({ status: 409, json: { request_id: '1', error: {
        code: 'E_QUEUE_STATE', cause: { kind: 'revision_mismatch' },
      } } });
    });
    await task4Open(page, 1, 'Task 4 question', true);
    await page.getByRole('textbox', { name: 'Your answer' }).fill('Active item');
    await task4Click(page, 'Send answer', 'queue.answer', 409);
    assert.deepEqual(sent.map(({ item_id, expected_revision, answer }) =>
      ({ item_id, expected_revision, answer })), [{
      item_id: task4Id(1), expected_revision: '7', answer: { text: 'Active item' },
    }]);

    const observed = [];
    for (const action of ['choice', 'submit']) {
      newer = false;
      await task4Open(page, 1, 'Task 4 question');
      const old = await (action === 'choice' ? button(page, 'release first') :
        page.locator('.detail form')).elementHandle();
      newer = true;
      await stepPoll(page, 'queue.get');
      await heading(page, 'Question at revision eight').waitFor();
      assert.equal(await old.evaluate(node => node.isConnected), false);
      const offset = actNames(requests).length;
      await old.evaluate((node, kind) => {
        if (kind === 'choice') node.click();
        else {
          node.querySelector('textarea').value = 'Old rendered form';
          node.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
        }
      }, action);
      await stepPoll(page, 'queue.get');
      observed.push({ action, requests: acts(requests).slice(offset).map(request => {
        const { item_id, expected_revision, answer } = request.postDataJSON();
        return { item_id, expected_revision, answer };
      }) });
    }
    assert.deepEqual(observed, [
      { action: 'choice', requests: [] }, { action: 'submit', requests: [] },
    ], 'old handlers must not send at the newer pending revision');
  },
  async standing_allows_read_moments(page, requests) {
    await page.clock.install();
    await fixOperationKeys(page);
    await page.goto(launchUrl());
    const section = page.getByRole('region', { name: 'Allowed always' });
    await section.getByText(/Origin → Target allowed /).waitFor();
    const onLoad = allowsRequests(requests).length;
    await stepPoll(page);
    await stepPoll(page);
    const afterPolls = allowsRequests(requests).length;
    const initialRevokes = revokeRequests(requests).length;
    let first = true;
    await page.route('**/api/op/queue.revoke', async route => {
      if (!first) return route.continue();
      first = false;
      const response = await route.fetch();
      assert.equal(response.status(), 200);
      await route.abort();
    });
    await button(section, 'Revoke').first().click();
    const confirm = section.getByRole('group', { name: 'Confirm revoke' });
    await button(confirm, 'Revoke').click();
    await section.getByText(/^v3 did not confirm the revoke/).waitFor();
    await stepPoll(page);
    const afterUnknown = allowsRequests(requests).length;
    assert.equal(revokeRequests(requests).length, initialRevokes + 1);
    await button(confirm, 'Revoke').click();
    await section.getByText(/Revoked the allow from Origin to Target/).waitFor();
    await section.getByText(/Origin → Target allowed /).waitFor({ state: 'hidden' });
    const [sent, retry] = revokeRequests(requests).slice(initialRevokes);
    assert.equal(sent.postData(), retry.postData());
    assert.deepEqual([onLoad, afterPolls, afterUnknown, allowsRequests(requests).length],
      [1, 1, 1, 2], 'allows reads occur only at load and final outcome');
  },
  async standing_allows_recovery_reads_once(page, requests) {
    await page.clock.install();
    await page.goto(launchUrl());
    const section = page.getByRole('region', { name: 'Allowed always' });
    await section.getByText(/Origin → Target allowed /).waitFor();
    const before = allowsRequests(requests).length;
    const initialSessions = sessions(requests).length;
    await page.route('**/api/op/queue.revoke', route => route.fulfill({
      status: 403, json: { error: 'refused' },
    }));
    await page.route('**/api/session', route => route.abort(), { times: 1 });
    await page.route('**/api/op/queue.allows', route => route.fulfill({
      status: 200, json: { request_id: '1', result: { rows: [], unreadable: [] } },
    }));
    await button(section, 'Revoke').first().click();
    const confirm = section.getByRole('group', { name: 'Confirm revoke' });
    await button(confirm, 'Revoke').click();
    await section.getByText(/^v3 hit a fault/).waitFor();
    await confirm.waitFor({ state: 'hidden' });
    assert.equal(allowsRequests(requests).length, before, 'a lost page must not read allows');
    assert.deepEqual(sessions(requests).slice(initialSessions).map(r => r.method()), ['GET']);
    await stepPoll(page);
    await section.getByText('No project is allowed to send without asking.').waitFor();
    await stepPoll(page);
    assert.equal(allowsRequests(requests).length, before + 1, 'only the first recovered poll reads allows');
    assert.equal(revokeRequests(requests).length, 1);
  },
  async standing_allows_refused_rechecks_session(page, requests) {
    await page.clock.install();
    await page.goto(launchUrl());
    const section = page.getByRole('region', { name: 'Allowed always' });
    await section.getByText(/Origin → Target allowed /).waitFor();
    const before = sessions(requests).length;
    await page.route('**/api/op/queue.revoke', route => route.fulfill({
      status: 403, json: { error: 'refused' },
    }));
    await button(section, 'Revoke').first().click();
    await button(section.getByRole('group', { name: 'Confirm revoke' }), 'Revoke').click();
    await section.getByText(/^v3 hit a fault/).waitFor();
    await stepPoll(page);
    assert.deepEqual(sessions(requests).slice(before).map(r => r.method()), ['GET']);
    assert.equal(revokeRequests(requests).length, 1);
  },
};

const permissionTitle = "An agent asks to send a relay to payments-gateway. Allow it always, once, or deny it on v3's page.";
const permissionText = (page, text) =>
  page.locator('.detail').getByText(text, { exact: true }).waitFor({ timeout: 60000 });

function permissionChoice(label, choice, recorded) {
  return async (page, requests) => {
    await task4OperationKeys(page);
    await task4Open(page, 1, permissionTitle, true);
    await task4Click(page, label);
    await status(page, 'Your answer was applied.').waitFor({ timeout: 60000 });
    await task4Acts(requests, [{ operation: 'queue.answer', body: task4Body(1, 1, { choice }) }]);
    await permissionText(page, 'Why it was held when you were asked');
    await permissionText(page, recorded);
    assert.equal(await button(page, label).count(), 0);
    if (choice === 'allow_always') {
      await permissionText(page, 'billing-service → payments-gateway now appears in Allowed always, where Revoke ends it.');
    }
  };
}

const closedRequest = 'This request was closed. It no longer waits for your answer.';
function lateAnswer(cause) {
  return async (page, requests) => {
    await task4OperationKeys(page);
    await task4Open(page, 1, permissionTitle, true);
    const refused = await task4Click(page, 'Deny', 'queue.answer', 409);
    assert.equal(refused.error.cause.kind, cause);
    await status(page, 'Your answer was not recorded: this request changed or was closed before your answer arrived.')
      .waitFor({ timeout: 60000 });
    if (cause === 'item_not_pending') await permissionText(page, closedRequest);
    else await page.waitForFunction(() => state.snapshot.item.revision === '8', null, { timeout: 60000 });
    assert.doesNotMatch(await page.locator('body').innerText(),
      /E_QUEUE_STATE|revision_mismatch|item_not_pending|raw late refusal/);
    await task4Acts(requests, [{ operation: 'queue.answer', body: task4Body(1, 1, { choice: 'deny' }) }]);
  };
}

// Serve the final fixture state only after the operator reaches the intended view.
// The fixture still validates the answer body, including the submitted revision.
function watchPermission({ unknown = false, pending = false, onItem = false, hold = false,
                           once = false, refused = false } = {}) {
  return async (page, requests) => {
    await page.clock.install({ time: new Date('2026-11-01T00:00:00Z') });
    await page.clock.pauseAt(new Date('2026-11-01T00:00:01Z'));
    await task4OperationKeys(page);
    const gets = () => readOperations(requests, 'queue.get').filter(q => q.get('item_id') === task4Id(1)).length;
    const reads = () => allowsRequests(requests).length;
    const settle = () => page.waitForFunction(() => !state.sending && !state.loading && activeRead === null,
      null, { timeout: 60000 });
    const poll = async () => {
      await stepPoll(page);
      await settle();
    };
    const back = async () => {
      await button(page, 'Back to the list').click();
      await page.locator('.detail').waitFor({ state: 'detached', timeout: 60000 });
      await settle();
    };

    await task4Open(page, 1, permissionTitle, true);
    await page.waitForFunction(() => allows.listing !== null, null, { timeout: 60000 });
    assert.equal(reads(), 1);
    assert.equal(gets(), 1);
    let finished = false;
    if (!once && !refused) {
      await page.route('**/api/read/queue.get?*', async route => {
        const response = await route.fetch();
        const json = await response.json();
        const item = json.result.item;
        if (!finished && item.state !== 'pending') {
          item.state = 'applying';
          item.revision = '8';
        }
        await route.fulfill({ response, json });
      });
      await page.route('**/api/op/queue.allows', route => finished ? route.continue() :
        route.fulfill({ json: { request_id: '1', result: { rows: [], unreadable: [] } } }));
    }
    if (unknown) {
      await page.route('**/api/op/queue.answer', async route => {
        const response = await route.fetch();
        assert.equal(response.status(), 200);
        await route.abort();
      });
      await button(page, 'Allow always').click();
      await status(page, 'Could not tell whether your answer was recorded.').waitFor({ timeout: 60000 });
    } else {
      const result = await task4Click(page, once ? 'Allow once' : 'Allow always', 'queue.answer', refused ? 409 : 200);
      if (refused) assert.equal(result.error.cause.kind, 'revision_mismatch');
      else assert.equal(result.result.state, 'applying');
    }
    await settle();
    assert.equal(gets(), 2, 'reuse the open item read');
    const stateOfItem = () => page.evaluate(() => [state.snapshot.item.state, state.snapshot.item.revision]);
    if (once || refused) {
      assert.deepEqual(await stateOfItem(), once ? ['resolved', '9'] : ['pending', '8']);
      await back();
      await poll();
      assert.equal(gets(), 2);
      assert.equal(reads(), 1);
    } else {
      assert.deepEqual(await stateOfItem(), pending ? ['pending', '7'] : ['applying', '8']);
      if (!onItem) await back();
      assert.equal(reads(), 1, 'no list read before application');
      if (hold || pending) {
        for (let i = 0; i < (hold ? 3 : 1); ++i) {
          const before = gets();
          await poll();
          assert.equal(gets(), before + 1, 'one item read per applying poll');
          assert.equal(reads(), 1);
        }
      }
      const before = gets();
      finished = true;
      await poll();
      assert.equal(gets(), before + 1, 'read the watched item once on completion');
      if (onItem) {
        const hint = page.locator('.detail .hint').filter({ hasText: 'now appears in' });
        await hint.waitFor({ timeout: 60000 });
        const text = await hint.innerText();
        const sectionName = text.match(/now appears in (.+), where Revoke ends it\.$/);
        assert.ok(sectionName, text);
        await back();
        const title = await page.locator('#allowed-always-heading').innerText();
        assert.equal(sectionName[1], title, 'allows_section_one_name');
        assert.equal(text, 'billing-service → payments-gateway now appears in Allowed always, where Revoke ends it.');
      }
      if (!hold) {
        const row = page.locator('.allow-row').filter({ hasText: 'billing-service → payments-gateway' });
        await button(row, 'Revoke').waitFor({ timeout: 60000 });
      }
      assert.equal(reads(), 2, 'one list read after application or refusal');
      await poll();
      assert.equal(gets(), before + 1, 'the watch ended');
      assert.equal(reads(), 2);
    }
    await task4Acts(requests, [{ operation: 'queue.answer', body: task4Body(1, 1,
      { choice: once ? 'allow_once' : 'allow_always' }) }]);
  };
}

const permissionWalks = {
  permission_allow_always_applied_later: watchPermission(),
  permission_allow_always_applied_on_item_view: watchPermission({ onItem: true }),
  permission_allow_always_answer_unknown: watchPermission({ unknown: true }),
  permission_allow_always_unknown_then_pending: watchPermission({ unknown: true, pending: true }),
  permission_allow_always_refused_no_watch: watchPermission({ refused: true }),
  permission_allow_always_still_applying: watchPermission({ hold: true }),
  permission_allow_once_no_allows_read: watchPermission({ once: true }),
  permission_revision: lateAnswer('revision_mismatch'),
  permission_closed: lateAnswer('item_not_pending'),
  async permission_cleared(page) {
    await task4Open(page, 1, permissionTitle, true);
    await status(page, closedRequest).waitFor({ timeout: 60000 });
    for (const label of ['Allow once', 'Allow always', 'Deny']) assert.equal(await button(page, label).count(), 0);
  },
  async permission_go_ahead(page, requests) {
    await task4OperationKeys(page);
    await task4Open(page, 2, 'Merge review', true);
    await task4Click(page, task4Choices.plain, 'queue.answer', 409);
    await status(page, 'E_QUEUE_STATE · revision_mismatch').waitFor({ timeout: 60000 });
    await task4Acts(requests, [{ operation: 'queue.answer', body: task4Body(2, 1, { choice: 'go_ahead' }) }]);
  },
  permission_allow_always: permissionChoice('Allow always', 'allow_always', 'Allow always (that direction only)'),
  permission_allow_once: permissionChoice('Allow once', 'allow_once', 'Allow once (this relay only)'),
  permission_deny: permissionChoice('Deny', 'deny', 'Deny (this relay only)'),
  async permission_fields(page) {
    await task4Open(page, 1, permissionTitle, true);
    for (const value of [
      'From', 'billing-service, seat billing.implementer',
      'To', 'payments-gateway, seats payments.planner and payments.implementer',
      'Relay', '<strong>Refund</strong>', 'Body digest', 'ab'.repeat(32),
      'Why it is held', 'billing-service has no standing allow to send relays to payments-gateway.',
      'Allow always (that direction only): You give permission for this direction until you revoke it. It covers every later relay from billing-service to payments-gateway, and you can revoke it in Allowed always.',
      'Allow once (this relay only): You give permission for this relay only. The next one asks you again.',
      'Deny (this relay only): this relay is not delivered. The next one asks you again.',
    ]) await permissionText(page, value);
    assert.equal(await page.locator('.detail strong').filter({ hasText: 'Refund' }).count(), 0);
  },
  async permission_invalid(page, requests) {
    await task4Open(page, 1, permissionTitle, true);
    await page.evaluate(async () => {
      const item = state.snapshot.item;
      if (!canAct() || !isCurrentPendingItem(item)) throw new Error('expected an actionable item');
      await sendAnswer({ choice: 'waive' }, item);
    });
    await task4Acts(requests, []);
  },
  async permission_legacy(page) {
    await task4Open(page, 1, permissionTitle, true);
    for (const prefix of ['billing-service, seat', 'payments-gateway, seats', 'subject', 'reason']) {
      await permissionText(page, prefix + ' not recorded for this request');
    }
    await task4Open(page, 2, permissionTitle);
    await permissionText(page, 'Why it is held');
    await permissionText(page, 'Cross-project relay held: the receiving project is stopped.');
    assert.equal(await page.getByText('reason not recorded for this request').count(), 0);
    await task4Open(page, 3, permissionTitle);
    await permissionText(page, 'unknown-id, seats payments.planner and payments.implementer');
  },
  async permission_stale(page) {
    const reasons = [
      'the relay changed after you saw it', 'the relay is no longer waiting for your answer',
      'the standing allows for this direction changed', 'the receiving project is not available',
      'the sending project was put back from a backup', null,
    ];
    for (const [index, reason] of reasons.entries()) {
      await task4Open(page, index + 1, permissionTitle, index === 0);
      await permissionText(page, 'Your answer no longer applies' + (reason ? ': ' + reason : '') + '.');
    }
  },
};

const folderTable = page => page.locator('section').filter({
  has: page.getByRole('heading', { level: 2, name: /^Registered folders: / }),
}).locator(':scope > table');
const folderRows = page => folderTable(page).locator('tbody');
const folderBack = page => button(page, '← Back to the list');
const folderResult = page => page.locator('.folder-result');

async function projectsView(page) {
  await button(page, 'Projects').click();
  await heading(page, 'Projects').waitFor();
  await page.getByRole('heading', { name: /^Registered folders: / }).waitFor();
}

async function startFolders(page) {
  page.setDefaultTimeout(60000);
  await page.goto(launchUrl());
  await page.getByText('No pending items.', { exact: true }).waitFor();
  assert.equal(await button(page, 'Projects').count(), 1);
  await projectsView(page);
}

async function folderAct(page, requests, control, action, code, http = 200) {
  const operation = 'checkout.' + action;
  const [response, list] = await Promise.all([
    page.waitForResponse(r => r.url() === origin + '/api/op/' + operation),
    page.waitForResponse(r => r.url() === origin + '/api/read/checkout.list'),
    control.click(),
  ]);
  assert.equal(response.status(), http);
  const req = response.request();
  assert.equal(req.method(), 'POST');
  assert.ok(req.headers()['x-adt-csrf']);
  assert.ok(requests.indexOf(list.request()) > requests.indexOf(req));
  assert.equal(list.status(), 200);
  const body = await response.json();
  const result = folderResult(page);
  await result.getByText(code, { exact: true }).waitFor();
  const text = body.result?.text ?? body.error.message;
  assert.equal(await result.locator('code').textContent(), code);
  assert.equal(await result.locator('.message').textContent(), text);
  assert.doesNotMatch(await result.textContent(), /Not (un)?registered:/);
  assert.equal(await folderRows(page).count(), (await list.json()).result.checkouts.length);
}

async function registerFields(page) {
  const inputs = ['Project', 'Repository', 'Folder'].map(label => page.getByLabel(label, { exact: true }));
  const [project, repository, folder] = inputs;
  await project.locator('option[value="pdc"]').waitFor({ state: 'attached' });
  assert.deepEqual((await project.locator('option').allTextContents()).filter(Boolean), ['pdc', 'other']);
  await project.selectOption('pdc');
  await repository.fill('pdc-api');
  await folder.fill('/Users/op/src/pdc-api');
  return () => Promise.all(inputs.map(input => input.inputValue()));
}

const namesWarning = 'v3 could not read the project names. It tries again while Projects is visible.';
const statusRoute = '**/api/read/engine.status';
const listRoute = '**/api/read/checkout.list';
const noListing = { status: 503, json: { error: { code: 'unavailable', message: 'List unavailable.' } } };
const namesAnswer = (...names) => {
  const result = statusBodies.success[['empty', 'one', 'two'][names.length]];
  assert.deepEqual(result.projects.map(row => row.name), names);
  return { json: { result } };
};

async function manualQueueClock(page) {
  page.setDefaultTimeout(60000);
  await page.clock.install({ time: new Date('2026-11-01T00:00:00Z') });
  await page.clock.pauseAt(new Date('2026-11-01T00:00:01Z'));
  // Observe a task after response handling, even if the expected result is no DOM change.
  await page.addInitScript(() => {
    const json = Response.prototype.json;
    Response.prototype.json = async function () {
      const body = await json.call(this);
      const path = new URL(this.url).pathname;
      const { port1, port2 } = new MessageChannel();
      port1.onmessage = () => {
        port1.close();
        port2.close();
        console.debug('handled ' + path);
      };
      port2.postMessage(null);
      return body;
    };
  });
}
async function fixedQueue(page) {
  await manualQueueClock(page);
  await page.goto(launchUrl());
  await page.getByText('No pending items.', { exact: true }).waitFor();
}

const handledRead = (page, op) => handledPath(page, '/api/read/' + op);

async function handledPath(page, op) {
  try {
    await page.waitForEvent('console', {
      predicate: message => message.text() === 'handled ' + op,
      timeout: 60000,
    });
  } catch (error) {
    if (error.name !== 'TimeoutError') throw error;
    assert.fail('The page did not handle the expected ' + op + ' response.');
  }
}

async function checkNames(page, names, failed = false) {
  const options = page.locator('#folder-project option');
  assert.deepEqual(await options.allTextContents(), ['', ...names]);
  assert.equal(await page.getByText(namesWarning, { exact: true }).count(), 0);
  assert.equal(await page.getByText(/^v3 could not read the projects/).count(), Number(failed));
  assert.equal(await projectsArea(page).getByText(missingStatus, { exact: true }).count(), Number(failed));
}

async function backToQueue(page, requests) {
  const before = readOperations(requests, 'queue.list').length;
  assert.ok(await folderBack(page).isEnabled(), 'Back must allow return during loading or loss');
  await Promise.all([handledRead(page, 'queue.list'), folderBack(page).click()]);
  assert.equal(readOperations(requests, 'queue.list').length, before + 1);
  await checkQueue(page);
}

async function checkQueue(page) {
  assert.ok(await button(page, 'Projects').isEnabled());
  assert.equal(await page.locator('#console > div:first-child').textContent(), '');
}

async function openWithStatus(page, requests) {
  const before = readOperations(requests, 'engine.status').length;
  await Promise.all([
    handledRead(page, 'engine.status'),
    projectsView(page).then(() => {
      assert.equal(readOperations(requests, 'engine.status').length, before + 1, 'Opening Projects must read status again');
    }),
  ]);
}

const folderRecovery = {
  async folders_names_recover(page, requests) {
    let failed = true;
    const unavailable = { status: 503, json: { error: { code: 'unavailable' } } };
    await page.route(statusRoute, route => route.fulfill(failed ? unavailable : namesAnswer('one', 'two')));
    await Promise.all([handledRead(page, 'engine.status'), fixedQueue(page)]);
    const count = () => readOperations(requests, 'engine.status').length;
    await openWithStatus(page, requests);
    await checkNames(page, [], true);
    failed = false;
    await Promise.all([handledRead(page, 'engine.status'), page.clock.runFor(5000)]);
    assert.equal(count(), 3);
    await checkNames(page, ['one', 'two']);
  },

  async folders_names_on_open(page, requests) {
    const held = Promise.withResolvers();
    let names = ['one'];
    await page.route(statusRoute, route => route.fulfill(namesAnswer(...names)));
    await Promise.all([handledRead(page, 'engine.status'), fixedQueue(page)]);
    const openWith = async expected => {
      names = expected;
      await openWithStatus(page, requests);
      await checkNames(page, expected);
    };
    await openWith(['one', 'two']);
    await Promise.all([handledRead(page, 'engine.status'), backToQueue(page, requests)]);
    await openWith([]);
    await page.route(statusRoute, async route => {
      await held.promise;
      await route.fulfill(namesAnswer('one'));
    }, { times: 1 });
    try {
      await backToQueue(page, requests);
      await openWith(['one', 'two']);
      const late = handledRead(page, 'engine.status');
      held.resolve();
      await late;
      await checkNames(page, ['one', 'two']);
    } finally {
      held.resolve();
    }
  },

  async folders_list_error_back(page, requests) {
    await fixedQueue(page);
    const fail = route => route.fulfill(noListing);
    await page.route(listRoute, fail);
    await button(page, 'Projects').click();
    const error = page.getByText('unavailable · List unavailable.', { exact: true });
    await error.waitFor();
    for (const field of ['project', 'repository', 'folder']) {
      assert.ok(await page.locator('#folder-' + field).isDisabled());
    }
    assert.ok(await button(page, 'Register this folder').isDisabled());
    await backToQueue(page, requests);
    await page.unroute(listRoute, fail);

    await projectsView(page);
    const rows = folderRows(page);
    assert.equal(await rows.count(), 2);
    const controls = rows.getByRole('button');
    assert.equal(await controls.count(), 4);
    const held = Promise.withResolvers();
    await page.route('**/api/op/checkout.unregister', async route => {
      await held.promise;
      await route.continue();
    });
    try {
      await Promise.all([page.waitForRequest('**/api/op/checkout.unregister'),
        button(rows.nth(1), 'Unregister').click()]);
      assert.ok(await folderBack(page).isDisabled());
      held.resolve();
      await error.waitFor();
      assert.equal(await rows.count(), 2);
      assert.deepEqual(await controls.evaluateAll(nodes => nodes.map(b => b.disabled)), [true, true, true, true]);
      await backToQueue(page, requests);
    } finally {
      held.resolve();
    }
  },

  async folders_late_list_answer(page, requests) {
    await fixedQueue(page);
    const held = Promise.withResolvers();
    await page.route(listRoute, async route => {
      await held.promise;
      await route.fulfill({ status: 403, json: { error: 'refused' } });
    });
    try {
      await Promise.all([page.waitForRequest(listRoute), button(page, 'Projects').click()]);
      const before = sessions(requests).length;
      await backToQueue(page, requests);
      const late = handledRead(page, 'checkout.list');
      held.resolve();
      await late;
      await checkQueue(page);
      assert.equal(sessions(requests).length, before);
    } finally {
      held.resolve();
    }
  },
};

const projectsArea = page => page.locator('.folders > section').filter({
  has: page.getByRole('heading', { level: 2, name: /^Projects(: |$)/ }),
});
const statusCells = page => projectsArea(page).locator('tbody td').allTextContents();
const statusCount = page => projectsArea(page).locator('h2').allTextContents();
const missingStatus = 'v3 could not read the projects. It tries again while Projects is visible.';
const incomplete = 'Some projects could not be shown.';
const emptyStore = 'This store has no active projects.';
const readTime = minute => (isLA ? '17:' : '00:') + String(minute).padStart(2, '0');
const staleRowsAt = minute => 'v3 could not read the projects this time. The states above were read at ' +
  readTime(minute) + '. It tries again while Projects is visible.';
const staleEmptyAt = minute => 'v3 could not read the projects this time. At ' + readTime(minute) +
  ' this store had no active projects. It tries again while Projects is visible.';
const staleRows = staleRowsAt(0);
const staleTimeMessage = 'The stale line must use the last successful status time';

// Change wall time without running the poll interval or expiring a held request.
async function setProjectMinute(page, requests, minute) {
  const counts = () => [readOperations(requests, 'engine.status').length, sessions(requests).length];
  const before = counts();
  const instant = Date.UTC(2026, 10, 1, 0, minute, 1);
  await page.clock.setSystemTime(new Date(instant));
  assert.equal(await page.evaluate(() => Date.now()), instant);
  assert.deepEqual(counts(), before);
  for (const request of requests) {
    if (request.url() === origin + '/api/read/engine.status') assert.equal(request.failure(), null);
  }
}

const failedStatus = { status: 503, json: { error: { code: 'unavailable' } } };
const refusedRead = { status: 403, json: { error: 'refused' } };
const projectReply = name => {
  if (typeof name !== 'string') return name;
  const result = statusBodies.success[name] ?? statusBodies.negative[name];
  assert.ok(result, 'Unknown status body ' + name);
  return { json: { result } };
};

async function waitForProjects(page) {
  // The caller has observed the status handler, separately from checkout.list.
  const area = projectsArea(page);
  assert.equal(await area.count(), 1, 'Missing Projects section after engine.status');
  assert.equal(await area.getByText('Reading the projects.', { exact: true }).count(), 0);
}

async function emptyQueue(page) {
  assert.equal(await heading(page, 'Waiting for you · 0').count(), 1);
  assert.deepEqual(await page.locator('#queue-project option').allTextContents(), ['All projects']);
  assert.equal(await page.getByText('No pending items.', { exact: true }).count(), 1);
}

async function projectQueue(page, initial) {
  let reply = initial;
  await page.route(statusRoute, route => route.fulfill(projectReply(reply)));
  await Promise.all([handledRead(page, 'engine.status'), fixedQueue(page)]);
  return async next => {
    reply = next;
    await Promise.all([handledRead(page, 'engine.status'), page.clock.runFor(5000)]);
  };
}

async function projectView(page, requests, initial) {
  const poll = await projectQueue(page, initial);
  await openWithStatus(page, requests);
  await waitForProjects(page);
  return poll;
}

async function checkProjects(page, count, cells, lines = [], message) {
  const area = projectsArea(page);
  assert.deepEqual(await statusCount(page), [count === null ? 'Projects' : 'Projects: ' + count]);
  assert.equal(await area.getByRole('table').count(), Number(cells.length > 0));
  assert.deepEqual(await statusCells(page), cells);
  assert.deepEqual(await area.locator('p').allTextContents(), lines, message);
}

// Delay one response without blocking the next poll. Observe the page processing it on release.
async function holdStatus(page, name, issue) {
  const gate = Promise.withResolvers();
  await page.route(statusRoute, async route => {
    await gate.promise;
    await route.fulfill(projectReply(name));
  }, { times: 1 });
  await Promise.all([page.waitForRequest(statusRoute), issue()]);
  return async () => {
    const handled = handledRead(page, 'engine.status');
    gate.resolve();
    await handled;
  };
}

const oneRow = ['one', 'served'];
const twoRows = [...oneRow, 'two', 'served'];
const projectWalks = {
  async projects_b0(page, requests) {
    await projectQueue(page, 'four');
    await emptyQueue(page);
    await openWithStatus(page, requests);
    await waitForProjects(page);
    await checkProjects(page, 4, ['east', 'north', 'south', 'west'].flatMap(n => [n, 'served']));
    assert.equal(await page.getByText('Registered folders: 0', { exact: true }).count(), 1);
    await Promise.all([handledRead(page, 'engine.status'), backToQueue(page, requests)]);
    await emptyQueue(page);
    assert.equal(sessions(requests).length, 1);
    assert.deepEqual(acts(requests), []);
    assert.equal(readOperations(requests, 'engine.status').length, 3);
  },
  async projects_b1(page, requests) {
    await projectView(page, requests, 'mixed');
    const time = isLA ? '2026-10-31 17:00' : '2026-11-01 00:00';
    assert.deepEqual(await statusCount(page), ['Projects: 4']);
    assert.deepEqual(await statusCells(page),
      ['south', 'not served yet', 'east', 'served', 'west', 'held', 'north', 'stopped since ' + time]);
  },
  async projects_b14(page, requests) {
    await projectView(page, requests, 'four');
    const area = projectsArea(page);
    assert.deepEqual(await statusCount(page), ['Projects: 4']);
    const table = area.getByRole('table');
    assert.deepEqual(await table.locator('th').allTextContents(), ['Project', 'State']);
    assert.deepEqual(await table.getByRole('columnheader').allTextContents(), ['Project', 'State']);
    assert.deepEqual(await table.evaluate(node => {
      const style = getComputedStyle(node);
      return [node.matches('.folders table'), style.tableLayout, style.borderCollapse];
    }), [true, 'fixed', 'collapse']);
    assert.ok(await area.evaluate(section => {
      const h1 = section.previousElementSibling;
      const back = h1?.previousElementSibling;
      const registered = [...section.parentElement.querySelectorAll('h2')]
        .find(node => node.textContent.startsWith('Registered folders:'));
      return h1?.matches('h1') && h1.textContent === 'Projects' && back?.matches('button.back') &&
        section.firstElementChild.matches('h2') && registered && !section.contains(registered) &&
        Boolean(section.compareDocumentPosition(registered) & Node.DOCUMENT_POSITION_FOLLOWING);
    }));
  },
  async projects_b3(page, requests) {
    await projectView(page, requests, 'empty');
    await checkProjects(page, 0, [], [emptyStore]);
    assert.equal(await folderTable(page).count(), 1);
  },
  async projects_b4(page, requests) {
    await projectView(page, requests, failedStatus);
    await checkProjects(page, null, [], [missingStatus]);
    assert.equal(await folderTable(page).count(), 1);
  },
  async projects_b5(page, requests) {
    const poll = await projectView(page, requests, 'two');
    await checkProjects(page, 2, twoRows);
    await setProjectMinute(page, requests, 1);
    await poll(failedStatus);
    await checkProjects(page, null, twoRows, [staleRows], staleTimeMessage);
    await poll('one');
    await checkProjects(page, 1, oneRow);
  },
  async projects_b5e(page, requests) {
    const poll = await projectView(page, requests, 'empty');
    await checkProjects(page, 0, [], [emptyStore]);
    await setProjectMinute(page, requests, 1);
    await poll(failedStatus);
    await checkProjects(page, null, [], [staleEmptyAt(0)], staleTimeMessage);
  },
  async projects_b5m(page, requests) {
    await projectView(page, requests, 'B-5m');
    await checkProjects(page, null, [], [missingStatus]);
  },
  async projects_b5p(page, requests) {
    const poll = await projectView(page, requests, 'B-5p');
    const cells = ['east', 'served', 'west', 'served'];
    await checkProjects(page, null, cells, [incomplete]);
    await setProjectMinute(page, requests, 1);
    await poll(failedStatus);
    await checkProjects(page, null, cells, [incomplete, staleRows], staleTimeMessage);
  },
  async projects_b5z(page, requests) {
    const poll = await projectView(page, requests, 'B-5z');
    await checkProjects(page, null, [], [incomplete]);
    await poll(failedStatus);
    await checkProjects(page, null, [], [incomplete, missingStatus]);
  },
  async projects_b5r(page, requests) {
    const poll = await projectView(page, requests, 'one');
    await poll(failedStatus);
    await checkProjects(page, null, oneRow, [staleRows]);
    await Promise.all([handledRead(page, 'engine.status'), backToQueue(page, requests)]);
    const release = await holdStatus(page, 'two', () => projectsView(page));
    await checkProjects(page, null, oneRow, [staleRows]);
    await release();
    await checkProjects(page, 2, twoRows);
  },
  async projects_b6(page, requests) {
    await projectView(page, requests, 'unnamed');
    assert.deepEqual(await statusCount(page), ['Projects: 1']);
    assert.deepEqual(await statusCells(page), ['Name unavailable unnamed-id', 'served']);
    assert.equal(await projectsArea(page).locator('td code').textContent(), 'unnamed-id');
    await checkNames(page, []);
  },
  async projects_b7a(page, requests) {
    const poll = await projectView(page, requests, 'one');
    await checkProjects(page, 1, oneRow);
    const older = await holdStatus(page, 'empty', () => page.clock.runFor(5000));
    await poll('two');
    await checkProjects(page, 2, twoRows);
    await older();
    await checkProjects(page, 2, twoRows);
  },
  async projects_b7b(page, requests) {
    const poll = await projectView(page, requests, 'one');
    await checkProjects(page, 1, oneRow);
    const older = await holdStatus(page, failedStatus, () => page.clock.runFor(5000));
    await poll('two');
    await checkProjects(page, 2, twoRows);
    await older();
    await checkProjects(page, 2, twoRows);
  },
  async projects_b7c(page, requests) {
    const poll = await projectView(page, requests, 'one');
    await checkProjects(page, 1, oneRow);
    const older = await holdStatus(page, 'two', () => page.clock.runFor(5000));
    await setProjectMinute(page, requests, 1);
    await poll(failedStatus);
    await checkProjects(page, null, oneRow, [staleRows], staleTimeMessage);
    await setProjectMinute(page, requests, 2);
    await older();
    await checkProjects(page, null, twoRows, [staleRowsAt(2)], staleTimeMessage);
  },
  async projects_b7d(page, requests) {
    const poll = await projectView(page, requests, 'one');
    await checkProjects(page, 1, oneRow);
    for (const signOut of [false, true]) {
      const late = await holdStatus(page, 'four', () => page.clock.runFor(5000));
      await Promise.all([handledRead(page, 'engine.status'), backToQueue(page, requests)]);
      await page.route('**/api/session', route => route.fulfill(signOut
        ? refusedRead : { json: { csrf_token: 'new-test-token' } }), { times: 1 });
      if (signOut) {
        await page.route(listRoute, route => route.fulfill(refusedRead), { times: 1 });
        await Promise.all([handledPath(page, '/api/session'), handledRead(page, 'engine.status'),
          button(page, 'Projects').click()]);
        assert.ok((await page.locator('body').innerText()).includes(signedOut));
        await late();
        assert.ok((await page.locator('body').innerText()).includes(signedOut));
        assert.equal(await projectsArea(page).count(), 0);
        // The signed-out view is empty even if the late reply repopulates the record.
        assert.ok(await page.evaluate(() => projectRecord.kept === null && projectRecord.failedAfter === 0),
          'A late reply must not restore project data after sign-out');
      } else {
        // Finish the opening status under the old token before the refusal changes it.
        const gate = Promise.withResolvers();
        await page.route(listRoute, async route => {
          await gate.promise;
          await route.fulfill(refusedRead);
        }, { times: 1 });
        try {
          await Promise.all([page.waitForRequest(listRoute), handledRead(page, 'engine.status'),
            button(page, 'Projects').click()]);
          await checkProjects(page, 1, oneRow);
          const changed = sessionHandled(page);
          gate.resolve();
          await changed;
        } finally {
          gate.resolve();
        }
        assert.ok(await page.evaluate(() => state.csrf === 'new-test-token' &&
          projectRecord.kept === null && projectRecord.failedAfter === 0));
        assert.deepEqual(await statusCells(page), []);

        // With no newer success, only the token check can reject this old response.
        const before = readOperations(requests, 'engine.status').length;
        await late();
        assert.equal(readOperations(requests, 'engine.status').length, before);
        assert.deepEqual(await statusCells(page), [], 'The old token must not restore project rows');
        assert.ok(await page.evaluate(() => projectRecord.kept === null));
        await Promise.all([handledRead(page, 'checkout.list'), poll('two')]);
        await checkProjects(page, 2, twoRows);
      }
    }
  },
  async projects_b7e(page, requests) {
    const poll = await projectView(page, requests, 'one');
    await checkProjects(page, 1, oneRow);
    const second = await holdStatus(page, failedStatus, () => page.clock.runFor(5000));
    const third = await holdStatus(page, 'two', () => page.clock.runFor(5000));
    await poll(failedStatus);
    await checkProjects(page, null, oneRow, [staleRows]);
    await second();
    await third();
    await checkProjects(page, null, twoRows, [staleRows]);
    await poll('one');
    await checkProjects(page, 1, oneRow);
  },
  async projects_b7n(page, requests) {
    await projectView(page, requests, 'one');
    await checkProjects(page, 1, oneRow);
    const late = await holdStatus(page, 'two', () => page.clock.runFor(5000));
    const queue = await holdStatus(page, 'one', () => backToQueue(page, requests));
    await late();
    const reopened = await holdStatus(page, 'empty', () => projectsView(page));
    await checkProjects(page, 2, twoRows);
    await queue();
    await reopened();
    await checkProjects(page, 0, [], [emptyStore]);
  },
  async projects_b9(page, requests) {
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => { window.copied = text; } } });
    });
    await projectView(page, requests, 'heldChanged');
    const area = projectsArea(page);
    assert.deepEqual(await statusCells(page), ['orchard', 'held']);
    const line = area.getByRole('status');
    assert.equal(await line.textContent(),
      'A held project is not served. To see why, run adt engine status.Copy command');
    await copy(line).click();
    assert.equal(await page.evaluate(() => window.copied), 'adt engine status');
  },
  async projects_b10(page, requests) {
    await projectView(page, requests, 'markup');
    await checkProjects(page, 1, ['<img src=x>', 'served']);
    assert.equal(await projectsArea(page).locator('img').count(), 0);
  },
  async projects_b11(page) {
    await projectQueue(page, 'four');
    await emptyQueue(page);
  },
  async projects_b12(page, requests) {
    const poll = await projectView(page, requests, 'mixed');
    const area = projectsArea(page);
    assert.ok(await heading(page, 'Projects').evaluate(node => node === document.activeElement));
    assert.equal(await area.locator('button, a, input, select, textarea, [tabindex]').count(), 1);
    await page.keyboard.press('Tab');
    const first = await copy(area).elementHandle();
    assert.ok(await first.evaluate(node => node === document.activeElement));
    await poll('mixed');
    assert.ok(await first.evaluate(node => node === document.activeElement));
    await poll('heldChanged');
    assert.deepEqual(await statusCells(page), ['orchard', 'held']);
    assert.ok(await first.evaluate(node => !node.isConnected));
    assert.ok(await copy(area).evaluate(node => node === document.activeElement));
  },
  async projects_b13(page, requests) {
    const errors = [];
    page.on('pageerror', error => {
      errors.push(error.message);
      console.error('Projects page error:', error);
    });
    const poll = await projectView(page, requests, 'mixed');
    const selector = page.locator('#folder-project');
    const repo = page.locator('#folder-repository');
    const folder = page.locator('#folder-folder');
    const mixed = ['south', 'east', 'west', 'north'];
    const four = ['east', 'north', 'south', 'west'];
    const checkForm = async (names, selected) => {
      assert.deepEqual(await selector.locator('option').allTextContents(), ['', ...names]);
      assert.equal(await selector.inputValue(), selected);
      assert.equal(await repo.inputValue(), 'sample');
      assert.equal(await folder.inputValue(), '/tmp/sample');
    };
    await repo.fill('sample');
    await folder.fill('/tmp/sample');
    await selector.selectOption('east');
    await checkForm(mixed, 'east');
    await poll('four');
    await checkForm(four, 'east');

    // A null HTTP body reaches the envelope reader before project validation.
    const folderReads = () => readOperations(requests, 'checkout.list').length;
    const before = folderReads();
    const sessionCount = sessions(requests).length;
    const checkReads = (lists, rechecks) => {
      assert.equal(folderReads(), before + lists);
      assert.equal(sessions(requests).length, sessionCount + rechecks);
      assert.equal(readSessions(requests).length, rechecks);
    };
    const [reply] = await Promise.all([
      page.waitForResponse(statusRoute),
      poll({ status: 200, contentType: 'application/json', body: 'null' }),
    ]);
    assert.equal(reply.status(), 200);
    assert.equal(await reply.text(), 'null');
    assert.deepEqual(await projectsArea(page).locator('p').allTextContents(), [staleRows],
      'A null status answer must show the last successful read time');
    await checkProjects(page, null, four.flatMap(name => [name, 'served']), [staleRows]);
    await checkForm([], '');
    checkReads(0, 0);

    await poll('mixed');
    assert.deepEqual(await statusCount(page), ['Projects: 4']);
    const time = isLA ? '2026-10-31 17:00' : '2026-11-01 00:00';
    assert.deepEqual(await statusCells(page),
      ['south', 'not served yet', 'east', 'served', 'west', 'held', 'north', 'stopped since ' + time]);
    assert.deepEqual(await projectsArea(page).locator('p').allTextContents(),
      ['A held project is not served. To see why, run adt engine status.Copy command']);
    await checkForm(mixed, '');
    checkReads(0, 0);

    // Keep the original 503 and recovery checks with a selected project.
    await poll('two');
    await selector.selectOption('two');
    await poll(failedStatus);
    await checkForm([], '');
    await poll('two');
    await checkForm(['one', 'two'], '');
    checkReads(0, 0);

    // A refused status schedules a folder read. Only its refusal rechecks the session.
    await poll(refusedRead);
    await checkProjects(page, null, twoRows, [staleRows]);
    assert.equal(await lostList(page).count(), 1);
    checkReads(0, 0);
    await once(page, listRoute, refusedRead);
    await Promise.all([sessionHandled(page), foldersHandled(page), poll(failedStatus)]);
    assert.equal(await lostList(page).count(), 1);
    checkReads(1, 1);
    await Promise.all([foldersHandled(page), poll('one')]);
    assert.equal(await lostList(page).count(), 0);
    assert.ok(await selector.isEnabled());
    checkReads(2, 1);
    assert.deepEqual(errors, [], 'Projects must not throw or leave a rejected promise unhandled');
  },};

const sessionRoute = '**/api/session';
const readSessions = requests => sessions(requests).filter(r => r.method() === 'GET');
const lostList = page => status(page, 'Cannot reach the engine, so this list may be out of date.');
const nextPoll = page => page.clock.runFor(5000);
const once = (page, path, response) => page.route(path, route => route.fulfill(response), { times: 1 });
const sessionHandled = page => handledPath(page, '/api/session');
const foldersHandled = page => handledRead(page, 'checkout.list');

async function refusedStatus(page, requests) {
  const poll = await projectView(page, requests, 'one');
  await checkProjects(page, 1, oneRow);
  await poll(refusedRead);
  await checkProjects(page, null, oneRow, [staleRows]);
  assert.equal(readSessions(requests).length, 0);
  assert.equal(await lostList(page).count(), 1, 'A Projects status refusal must trigger a folder poll');
  return poll;
}

// A network failure has no JSON response for handledPath to observe.
async function observeSessionFailure(page) {
  await page.addInitScript(() => {
    const fetch = window.fetch;
    window.fetch = async function (url, options) {
      try {
        return await fetch.call(window, url, options);
      } catch (error) {
        if (url === '/api/session') {
          const { port1, port2 } = new MessageChannel();
          port1.onmessage = () => {
            port1.close();
            port2.close();
            console.debug('handled /api/session');
          };
          port2.postMessage(null);
        }
        throw error;
      }
    };
  });
}

async function failRecheck(page, requests) {
  await observeSessionFailure(page);
  const poll = await refusedStatus(page, requests);
  await once(page, listRoute, refusedRead);
  await page.route(sessionRoute, route => route.abort(), { times: 1 });
  await Promise.all([sessionHandled(page), foldersHandled(page), poll(failedStatus)]);
  assert.equal(readSessions(requests).length, 1);
  assert.equal(await lostList(page).count(), 1);
  await checkProjects(page, null, oneRow, [staleRows]);
  assert.ok(await page.locator('#folder-project').isDisabled());
}

const sessionWalks = {
  async projects_b8a(page, requests) {
    const poll = await projectQueue(page, 'one');
    const heldList = Promise.withResolvers();
    await once(page, statusRoute, refusedRead);
    await page.route(listRoute, async route => {
      await heldList.promise;
      await route.continue();
    }, { times: 1 });
    try {
      await Promise.all([handledRead(page, 'engine.status'), button(page, 'Projects').click()]);
      assert.equal(await lostList(page).count(), 1, 'status first must show lost');
      const done = foldersHandled(page);
      heldList.resolve();
      await done;
      assert.equal(await lostList(page).count(), 0);
      await checkProjects(page, null, oneRow, [staleRows]);
    } finally {
      heldList.resolve();
    }
    await Promise.all([handledRead(page, 'engine.status'), backToQueue(page, requests)]);
    const release = await holdStatus(page, refusedRead, () => projectsView(page));
    assert.equal(await lostList(page).count(), 0);
    await release();
    assert.equal(await lostList(page).count(), 1, 'status last must show lost');
    await Promise.all([foldersHandled(page), poll(failedStatus)]);
    assert.equal(await lostList(page).count(), 0);
    await checkProjects(page, null, oneRow, [staleRows]);
    await poll('two');
    await checkProjects(page, 2, twoRows);
    assert.equal(readSessions(requests).length, 0);
  },
  async projects_b8b(page, requests) {
    const poll = await refusedStatus(page, requests);
    await once(page, listRoute, refusedRead);
    await Promise.all([sessionHandled(page), foldersHandled(page), poll(failedStatus)]);
    assert.equal(readSessions(requests).length, 1);
    assert.equal(await lostList(page).count(), 1);
    await Promise.all([foldersHandled(page), poll('one')]);
    assert.equal(await lostList(page).count(), 0);
    assert.ok(await page.locator('#folder-project').isEnabled());
    assert.equal(readSessions(requests).length, 1);
  },
  async projects_b8c(page, requests) {
    const poll = await refusedStatus(page, requests);
    await once(page, listRoute, refusedRead);
    await once(page, sessionRoute, refusedRead);
    await Promise.all([sessionHandled(page), foldersHandled(page), poll(failedStatus)]);
    assert.equal(readSessions(requests).length, 1);
    assert.ok((await page.locator('body').innerText()).includes(signedOut));
  },
  async projects_b8d(page, requests) {
    await failRecheck(page, requests);
    await Promise.all([sessionHandled(page), foldersHandled(page), handledRead(page, 'engine.status'), nextPoll(page)]);
    assert.equal(readSessions(requests).length, 2);
    assert.equal(await lostList(page).count(), 0);
    assert.ok(await page.locator('#folder-project').isEnabled());
  },
  async projects_recover_register(page, requests) {
    await observeSessionFailure(page);
    const poll = await projectView(page, requests, 'one');
    await checkProjects(page, 1, oneRow);
    const select = page.locator('#folder-project');
    const repository = page.locator('#folder-repository');
    const folder = page.locator('#folder-folder');
    const register = button(page, 'Register this folder');
    const controls = [select, repository, folder, register,
      button(page, 'Unregister'), button(page, 'Remove registration')];
    await select.selectOption('one');
    await repository.fill('second');
    await folder.fill('/tmp/second');
    await once(page, '**/api/op/checkout.register', refusedRead);
    await page.route(sessionRoute, route => route.abort(), { times: 1 });
    await Promise.all([sessionHandled(page), foldersHandled(page), register.click()]);

    // The folder read succeeded without a token. No lost-list refresh will redraw the form.
    const refusal = status(page, 'The engine refused the request.');
    assert.equal(await refusal.count(), 1);
    assert.equal(await lostList(page).count(), 0);
    assert.equal(readSessions(requests).length, 1);
    for (const control of controls) assert.ok(await control.isDisabled());
    await Promise.all([sessionHandled(page), poll('one')]);
    assert.equal(readSessions(requests).length, 2);
    assert.equal(readOperations(requests, 'checkout.list').length, 2);
    assert.equal(acts(requests).length, 1);
    for (const control of controls) assert.ok(await control.isEnabled(), 'Recovery must enable ' + control);
    assert.equal(await refusal.count(), 0);
    assert.deepEqual(await Promise.all([select, repository, folder].map(field => field.inputValue())),
      ['one', 'second', '/tmp/second']);
    await checkProjects(page, 1, oneRow);
  },
  async projects_b8e(page, requests) {
    const poll = await projectQueue(page, 'one');
    await once(page, listRoute, noListing);
    await Promise.all([foldersHandled(page), handledRead(page, 'engine.status'), button(page, 'Projects').click()]);
    assert.equal(await lostList(page).count(), 1);
    await once(page, listRoute, refusedRead);
    await Promise.all([sessionHandled(page), foldersHandled(page), poll(refusedRead)]);
    assert.equal(readSessions(requests).length, 1);
    assert.equal(await heading(page, 'Projects').count(), 1);
  },
  async projects_b8f(page, requests) {
    const poll = await projectQueue(page, 'one');
    await once(page, listRoute, refusedRead);
    await Promise.all([foldersHandled(page), handledRead(page, 'engine.status'),
      sessionHandled(page), button(page, 'Projects').click()]);
    assert.equal(await lostList(page).count(), 1);
    assert.equal(readSessions(requests).length, 1);
    await once(page, listRoute, refusedRead);
    await Promise.all([foldersHandled(page), poll(failedStatus)]);
    assert.equal(readSessions(requests).length, 1);
    assert.ok((await page.locator('body').innerText()).includes(signedOut));
  },
  async projects_b8g(page, requests) {
    await failRecheck(page, requests);
    for (const response of [{ json: { csrf_token: 'obsolete' } }, refusedRead]) {
      const gate = Promise.withResolvers();
      await page.route(sessionRoute, async route => {
        await gate.promise;
        await route.fulfill(response);
      }, { times: 1 });
      try {
        const before = readSessions(requests).length;
        await Promise.all([page.waitForRequest(sessionRoute), nextPoll(page)]);
        await nextPoll(page);
        assert.equal(readSessions(requests).length, before + 1);
        await Promise.all([sessionHandled(page), handledRead(page, 'engine.status'), backToQueue(page, requests)]);
        // The reopened view already owns a newer session. Its read must still apply.
        const current = await holdStatus(page, 'two', () => projectsView(page));
        const done = sessionHandled(page);
        gate.resolve();
        await done;
        await current();
        await checkProjects(page, 2, twoRows);
        assert.equal(readSessions(requests).length, before + 2);
      } finally {
        gate.resolve();
      }
      if (response !== refusedRead) {
        await once(page, statusRoute, refusedRead);
        await Promise.all([handledRead(page, 'engine.status'), nextPoll(page)]);
        await once(page, listRoute, refusedRead);
        await page.route(sessionRoute, route => route.abort(), { times: 1 });
        await Promise.all([sessionHandled(page), foldersHandled(page), handledRead(page, 'engine.status'), nextPoll(page)]);
        assert.equal(await lostList(page).count(), 1);
      }
    }
  },
  async projects_b8h(page, requests) {
    await failRecheck(page, requests);
    await once(page, sessionRoute, { status: 503, json: { error: { code: 'offline', message: 'Retry later.' } } });
    await Promise.all([sessionHandled(page), nextPoll(page)]);
    assert.equal(await page.getByText('offline · Retry later.', { exact: true }).count(), 1);
    assert.equal(await lostList(page).count(), 1);
    assert.ok(await page.locator('#folder-project').isDisabled());
    await Promise.all([sessionHandled(page), foldersHandled(page), nextPoll(page)]);
    assert.equal(readSessions(requests).length, 3);
    assert.ok(await page.locator('#folder-project').isEnabled());
  },
};

const task9 = {
  async projects_view_folders_only(page, requests) {
    await Promise.all([handledRead(page, 'engine.status'), fixedQueue(page)]);
    await openWithStatus(page, requests);
    await waitForProjects(page);
    assert.equal(await page.getByRole('button', { name: /stop|start|engine|unseat/i }).count(), 0);
    assert.equal(await page.getByRole('table').count(), 2);
    await folderBack(page).click();
    await button(page, 'Projects').waitFor();
    assert.equal(await heading(page, 'Projects').count(), 0);
    const lifecycle = ['/api/op/engine.stop', '/api/op/engine.project-stop', '/api/op/engine.project-start'];
    assert.deepEqual(requests.map(r => new URL(r.url()).pathname).filter(p => lifecycle.includes(p)), []);
  },
  async folders_listed(page) {
    await startFolders(page);
    await page.getByRole('heading', { name: 'Registered folders: 5' }).waitFor();
    const time = isLA ? '2026-11-04 02:12' : '2026-11-04 10:12';
    const rows = folderRows(page);
    assert.deepEqual(await folderTable(page).getByRole('columnheader').allTextContents(),
      ['Project', 'Repository', 'Folder', 'Registered']);
    assert.deepEqual(await rows.locator('tr:first-child td').allTextContents(), [
      'pdc', 'pdc-api', '/Users/op/src/pdc-api', time,
      'other', 'web', '/Users/op/src/web', time,
      'pdc', 'Name unavailable', '/Users/op/src/old', time,
      'pdc', 'more', '/Users/op/src/more', time,
      'pdc', 'Name unavailable', '/Users/op/src/held', time,
    ]);
    for (const row of await rows.all()) {
      assert.equal(await button(row, 'Unregister').count(), 1);
      assert.equal(await button(row, 'Remove registration').count(), 1);
    }
  },
  async folders_truncated_line(page, requests) {
    await startFolders(page);
    for (const [i, count] of [3, 3, 0].entries()) {
      if (i) {
        await folderBack(page).click();
        await projectsView(page);
      }
      const reads = requests.filter(r => r.url() === origin + '/api/read/checkout.list');
      assert.equal(reads.length, i + 1);
      const { truncated_line: line } = (await (await reads[i].response()).json()).result;
      assert.equal(await folderRows(page).count(), count);
      if (i === 1) {
        assert.equal(line, null);
        assert.equal(await page.getByText(/registered checkouts are shown/).count(), 0);
      } else {
        assert.equal(line.split("--store-root '/Users/op/Other Store'").length, 3);
        const shown = page.getByText(line, { exact: true });
        assert.equal(await shown.count(), 1);
        assert.equal(await shown.textContent(), line);
      }
    }
  },
  async folder_register(page, requests) {
    await startFolders(page);
    const fields = await registerFields(page);
    await folderAct(page, requests, button(page, 'Register this folder'), 'register', 'registered');
    assert.deepEqual(await fields(), ['', '', '']);
    await folderRows(page).getByText('/Users/op/src/pdc-api', { exact: true }).waitFor();
  },
  async folder_register_refused(page, requests) {
    await startFolders(page);
    const fields = await registerFields(page);
    for (const [code, status] of [['not_a_checkout', 200], ['auth', 401]]) {
      await folderAct(page, requests, button(page, 'Register this folder'), 'register', code, status);
      assert.deepEqual(await fields(), ['pdc', 'pdc-api', '/Users/op/src/pdc-api']);
    }
    const uncertain = 'The page could not tell whether the folder action was recorded.';
    const calls = [];
    const outcomes = [];
    await page.route('**/api/op/checkout.register', async route => {
      calls.push('register');
      await route.fetch();
      await route.abort();
    });
    for (const failed of [false, true]) {
      await page.route('**/api/read/checkout.list', route => {
        calls.push('list');
        return route.fulfill(failed
          ? { status: 503, json: { request_id: '1', error: { code: 'unavailable', message: 'List unavailable.' } } }
          : { json: { request_id: '1', result: { checkouts: [], truncated: 'false', truncated_line: null } } });
      }, { times: 1 });
      await button(page, 'Register this folder').click();
      if (failed) await page.getByText('unavailable · List unavailable.', { exact: true }).waitFor();
      else await page.getByRole('heading', { name: 'Registered folders: 0', exact: true }).waitFor();
      outcomes.push([await page.getByText(uncertain, { exact: true }).count(),
        (await page.locator('body').innerText()).includes('Checking again')]);
    }
    assert.deepEqual(calls, ['register', 'list', 'register', 'list']);
    assert.deepEqual(outcomes, [[1, false], [1, false]]);
  },
  async folder_unregister(page, requests) {
    await startFolders(page);
    await folderAct(page, requests, button(folderRows(page).nth(1), 'Unregister'), 'unregister', 'unregistered');
    assert.deepEqual(await folderRows(page).locator('code').allTextContents(), ['/Users/op/src/web']);
  },
  async folder_unregister_stale(page, requests) {
    await startFolders(page);
    await folderAct(page, requests, button(page, 'Unregister'), 'unregister', 'checkout_selection_stale');
    assert.equal(await button(page, 'Unregister again').count(), 0);
    await folderRows(page).getByText('replacement').waitFor();
  },
  async folder_unregister_retry(page, requests) {
    await startFolders(page);
    await folderAct(page, requests, button(page, 'Unregister'), 'unregister', 'checkout_busy');
    const retry = button(page, 'Unregister again');
    await folderAct(page, requests, retry, 'unregister', 'hooks_remaining');
    await folderRows(page).getByText('replacement').waitFor();
    await folderAct(page, requests, retry, 'unregister', 'checkout_selection_stale');
    assert.equal(await retry.count(), 0);
  },
  async folder_forget(page, requests) {
    await startFolders(page);
    const remove = button(folderRows(page), 'Remove registration');
    const confirm = page.locator('.folder-confirm');
    await remove.click();
    for (const field of ['Project: pdc', 'Repository: Name unavailable', 'Folder: /Users/op/src/old',
      'Remove this registration? When you confirm, the kit checks /Users/op/src/old.git:']) {
      assert.ok((await confirm.textContent()).includes(field), field);
    }
    await button(confirm, 'Cancel').click();
    assert.equal(await confirm.count(), 0);
    await task4Acts(requests, []);
    const retry = button(page, 'Remove again');
    for (const code of ['removed', 'checkout_folder_unreadable', 'project_not_served']) {
      await remove.click();
      await folderAct(page, requests, button(confirm, 'Remove registration'), 'forget', code);
      assert.equal(await retry.count(), Number(code === 'project_not_served'));
    }
    for (const code of ['record_unavailable', 'record_unknown', 'record_ended_route_open',
      'route_unknown', 'record_ended_marker_owed', 'marker_unknown', 'checkout_folder_present']) {
      await folderAct(page, requests, retry, 'forget', code);
      assert.equal(await confirm.count(), 0);
    }
    assert.equal(await retry.count(), 0);
    await folderRows(page).getByText('replacement').waitFor();
    await folderAct(page, requests, button(folderResult(page), 'Unregister'), 'unregister', 'checkout_selection_stale');
  },
};

const walks = new Map(Object.entries({
  async held_question(page) {
    const { heldQuestion } = await import('./held.mjs');
    const project_id = 'billing';
    const item = { item_id: id, kind: 'notice', subkind: 'project_held_5d', project_id,
      raised_position: '1', revision: '1', raised_at_ms: '1793787120000', state: 'pending',
      texts: JSON.stringify({ sentence: '<project> is held: an approval change from before v3 last stopped could not be settled.' }),
      fields: JSON.stringify({ minted_at: 1793787100000, entries: [
        { number: 1, kind: 'slip-issued', subject: '<img src=x>', runtime_instance_id: '01934f2a-abc', transaction: 3 },
        { number: 2, cause: 'missing' },
      ] }) };
    const ordinary = { ...item, item_id: missingId, raised_position: '2', subkind: 'report_awaiting_confirmation',
      texts: JSON.stringify({ sentence: 'Report ready' }) };
    const listing = items => ({ items, continuation: null, queue_event_position: '2' });
    const raised = { event_kind: 'raised', at_ms: item.raised_at_ms };
    const cleared = { event_kind: 'cleared', at_ms: item.raised_at_ms,
      detail: JSON.stringify({ answer: 'no', voided: 2, unread: [2] }) };
    const detail = { item, events: [raised], continuation: null };
    const snapshots = [{ listing: listing([item, ordinary]), detail }, { listing: listing([item]), detail },
      { listing: listing([]), detail: { ...detail, item: { ...item, state: 'cleared' }, events: [raised, cleared] } }];
    const states = ['not_served_yet', 'served', 'held', 'stopped'].map(
      state => statusBodies.success['billing_' + state].projects);
    await heldQuestion(page, launchUrl(), snapshots, states, true);
  },
  ...task9,
  ...sessionWalks,
  ...projectWalks,
  ...folderRecovery,
  ...permissionWalks,
  ...task4,
  ...waiverWalks,
  ...verificationWalks,
  ...testAndFix,
  ...task5,
  ...task3,
  async standing_allows(page, requests) {
    await page.clock.install();
    await fixOperationKeys(page);
    const section = page.getByRole('region', { name: 'Allowed always' });
    const confirm = section.getByRole('group', { name: 'Confirm revoke' });
    const revokeRows = section.getByRole('button', { name: 'Revoke', exact: true });
    const reads = () => requests.filter(request => new URL(request.url()).pathname === '/api/op/queue.allows');
    await page.goto(launchUrl());
    await section.getByText(/Origin → Target allowed /).waitFor();
    await section.getByText(/Target → Origin allowed /).waitFor();
    assert.equal(await revokeRows.count(), 2);
    assert.equal(reads()[0].method(), 'POST');
    assert.ok(await reads()[0].headerValue('X-ADT-CSRF'));
    await revokeRows.first().click();
    await confirm.getByText('Stop allowing Origin to send to Target without asking?').waitFor();
    await confirm.getByRole('button', { name: 'Keep' }).click();
    assert.deepEqual(actNames(requests), []);

    const revokes = () => requests.filter(request => request.method() === 'POST' &&
      new URL(request.url()).pathname === '/api/op/queue.revoke');
    let calls = 0;
    await page.route('**/api/op/queue.revoke', async route => {
      if ([1, 3].includes(++calls)) {
        const answer = await route.fetch();
        assert.equal(answer.status(), 200);
        await route.abort();
      } else {
        await route.continue();
      }
    });
    await revokeRows.first().click();
    const screenshot = process.env.ADT_ALLOWS_SCREENSHOT;
    if (screenshot) await section.screenshot({ path: screenshot });
    await confirm.getByRole('button', { name: 'Revoke', exact: true }).click();
    await section.getByText(/^v3 did not confirm the revoke/).waitFor();
    await confirm.getByText('Stop allowing Origin to send to Target without asking?').waitFor();
    await confirm.getByRole('button', { name: 'Revoke', exact: true }).click();
    await section.getByText('Revoked the allow from Origin to Target. The list below shows any allow now in force.').waitFor();
    const sent = revokes();
    assert.equal(sent.length, 2);
    assert.equal(sent[0].postData(), sent[1].postData());

    // Lose the answer for the other direction. Reload must read, not replay.
    await section.getByText(/Origin → Target allowed /).waitFor({ state: 'hidden' });
    await section.getByText(/Target → Origin allowed /).waitFor();
    await revokeRows.click();
    await confirm.getByText('Stop allowing Target to send to Origin without asking?').waitFor();
    await confirm.getByRole('button', { name: 'Revoke', exact: true }).click();
    await section.getByText(/^v3 did not confirm the revoke/).waitFor();
    assert.equal(revokes().slice(sent.length).length, 1);
    const freshAllows = page.waitForResponse(response =>
      new URL(response.url()).pathname === '/api/op/queue.allows' && response.ok());
    await page.reload();
    await freshAllows;
    await section.getByText('No project is allowed to send without asking.').waitFor();
    assert.equal(await confirm.count(), 0);
    assert.equal(await revokeRows.count(), 0);
    assert.equal(revokes().slice(sent.length).length, 1, 'reload sent a revoke without an operator press');
    const afterLoad = reads().length;
    await stepPoll(page);
    assert.equal(revokes().slice(sent.length).length, 1, 'the poll after reload sent a revoke');
    assert.equal(reads().length, afterLoad, 'the poll after reload sent another allows read');
    await page.route('**/api/op/queue.allows', route => route.fulfill({
      status: 503, json: { request_id: '1', error: { code: 'E_API_UNAVAILABLE' } },
    }));
    await page.reload();
    await section.getByText('v3 could not read the allows. Try again later.').waitFor();
    assert.equal(await revokeRows.count(), 0);
    assert.equal(await section.getByText('No project is allowed to send without asking.').count(), 0);
  },
  async smoke(page) {
    await page.goto(origin);
    assert.equal(await page.locator('#smoke').count(), 1);
  },
  async sign_in(page, requests) {
    const script = page.waitForResponse(response => response.url() === origin + '/page.js');
    const launch = launchUrl();
    await page.goto(launch);
    const received = sha256(await (await script).body());
    const onDisk = sha256(readFileSync(resolve(pageDir, 'page.js')));
    assert.equal(received, onDisk, 'page.js response must match the selected page directory');
    console.log('page.js sha256 ' + received);
    await ready(page);
    assert.ok(!new URL(page.url()).hash, 'launch fragment remained visible');
    const [session] = sessions(requests);
    assert.equal(sessions(requests).length, 1, 'expected one session exchange');
    assert.equal(session.method(), 'POST', 'launch did not POST a session');
    const secret = new URLSearchParams(new URL(launch).hash.slice(1)).get('launch');
    assert.equal(session.postDataJSON()?.launch === secret, true, 'incorrect launch payload');
  },
  async sign_in_item(page) {
    await page.goto(launchUrl() + '&item=' + id);
    await heading(page, title).waitFor();
    assert.ok(!new URL(page.url()).hash, 'deep link fragment remained visible');
    const next = await restart();
    await page.goto('about:blank');
    await page.goto(next + '&item=' + missingId);
    await ready(page);
    assert.equal(await page.getByText('That question is no longer available.', { exact: true }).count(), 1);
  },
  async two_tabs(page) {
    await page.goto(launchUrl());
    await ready(page);
    const second = await page.context().newPage();
    try {
      const request = second.waitForRequest(candidate => candidate.url() === origin + '/api/session');
      await second.goto(origin);
      assert.equal((await request).method(), 'GET', 'second tab did not get the existing session');
      await ready(second);
    } finally {
      await second.close();
    }
  },
  async restart_drops_session(page, requests) {
    await page.goto(launchUrl());
    await open(page);
    const before = await evidence();
    assert.equal(before.seq, '1');
    assert.ok(before.lookups.includes('queue.get'));
    assert.deepEqual(fixtureActs(before), []);
    assert.notEqual(await restart(), initialLaunch, 'fixture did not rotate the launch URL');
    const refused = page.waitForResponse(response => response.url() === origin + '/api/op/queue.answer');
    await page.getByRole('button', { name: 'release first', exact: true }).click();
    assert.equal((await refused).status(), 403, 'the pre-restart act was not refused');
    const notice = status(page, signedOut);
    await notice.waitFor();
    assert.equal(await copy(notice).count(), 1);
    assert.equal(await send(page).count(), 0);
    const after = await evidence();
    assert.equal(after.seq, '2');
    assert.deepEqual(after.requests, before.requests, 'refused session reached the authenticated append point');
    assert.ok(!after.lookups.includes('queue.answer'), 'refused session reached an answer lookup');
    assert.deepEqual(sessions(requests).map(request => request.method()), ['POST', 'GET']);
    assert.equal(acts(requests).length, 1, 'the page retried a refused act');
    const first = acts(requests)[0];
    const oldToken = await first.headerValue('x-adt-csrf');
    assert.ok(oldToken, 'the first act did not carry its original token');
    for (const later of requests.slice(requests.indexOf(first) + 1)) {
      assert.equal(await later.headerValue('x-adt-csrf') === oldToken, false, 'a later request reused the old token');
    }
    console.log('fixture launch rotated; evidence seq ' + before.seq + ', ' + after.seq);
  },
  async not_signed_in(page, requests) {
    const refused = page.waitForResponse(response => response.url() === origin + '/api/session');
    await page.goto(origin + '/#launch=refused-fixture-launch');
    assert.equal((await refused).status(), 403, 'the invalid launch was not refused');
    const notice = status(page, signedOut);
    await notice.waitFor();
    assert.ok(!new URL(page.url()).hash);
    assert.equal(await copy(notice).count(), 1);
    assert.equal(acts(requests).length, 0);
  },
  async lost_engine(page, requests) {
    await page.goto(launchUrl());
    await open(page);
    const abort = route => route.abort();
    await page.route('**/api/read/**', abort);
    const notice = status(page, lost);
    try {
      await notice.waitFor();
      assert.equal(await copy(notice).count(), 1);
      assert.equal(await send(page).isDisabled(), true, 'the answer button stayed enabled while reads failed');
      const choice = page.getByRole('button', { name: 'release first', exact: true });
      assert.equal(await choice.isDisabled(), true, 'a choice stayed enabled while reads failed');
      await choice.evaluate(button => button.click());
      assert.equal(acts(requests).length, 0, 'a control sent an act while reads failed');
    } finally {
      await page.unroute('**/api/read/**', abort);
    }
    await heading(page, refreshedTitle).waitFor();
    assert.equal(await notice.count(), 0);
    assert.equal(await send(page).isEnabled(), true, 'the answer button stayed disabled after refresh');
  },
  async project_names(page, requests) {
    await fixOperationKeys(page);
    await page.clock.install({ time: new Date('2026-11-01T00:00:00Z') });
    await page.clock.pauseAt(new Date('2026-11-01T00:00:01Z'));
    const statusPath = '**/api/read/engine.status';
    const isStatus = x => new URL(x.url()).pathname === '/api/read/engine.status';
    const listPath = '**/api/read/queue.list?**';
    await page.addInitScript(() => {
      const watch = new Set(['/api/read/queue.list', '/api/read/engine.status']);
      const issued = new Map();
      const pins = new WeakMap();
      const read = window.fetch;
      window.fetch = async (input, options) => {
        const path = new URL(input, location.href).pathname;
        if (!watch.has(path)) return read.call(window, input, options);
        const ordinal = (issued.get(path) ?? 0) + 1;
        issued.set(path, ordinal);
        const response = await read.call(window, input, options);
        pins.set(response, { path, ordinal });
        return response;
      };
      const readJson = Response.prototype.json;
      Response.prototype.json = async function () {
        const body = await readJson.call(this);
        const pin = pins.get(this);
        if (pin) {
          // A real browser task runs after the caller's response microtasks, even with the walk clock paused.
          const { port1, port2 } = new MessageChannel();
          port1.onmessage = () => {
            port1.close();
            port2.close();
            console.debug('project_names handled ' + pin.path + ' ' + pin.ordinal + ' ' + this.status);
          };
          port2.postMessage(null);
        }
        return body;
      };
    });
    const handled = (operation, ordinal, code = 200) => page.waitForEvent('console', {
      predicate: message => message.text() === 'project_names handled /api/read/' + operation + ' ' + ordinal + ' ' + code,
    });
    const nextHandled = (operation, code) => handled(operation, readOperations(requests, operation).length + 1, code);
    const project = page.getByRole('combobox', { name: 'Project', exact: true });
    const option = id => project.locator('option[value="' + id + '"]');
    const meta = id => page.locator('.meta').getByText(id, { exact: true });
    const statusReads = () => readOperations(requests, 'engine.status').length;
    const heldInitial = Promise.withResolvers();
    const heldStale = Promise.withResolvers();
    let releaseStatus;
    let releaseList;
    let mode = 'initial';
    const staleRouted = Promise.withResolvers();

    await page.route(statusPath, async route => {
      if (mode === 'initial') {
        await heldInitial.promise;
      } else if (releaseStatus) {
        await releaseStatus.promise;
      } else if (mode === 'transport') {
        return route.abort('connectionfailed');
      } else if (mode === 'stale') {
        const response = await route.fetch();
        const json = await response.json();
        for (const project of json.result.projects) project.name = 'Stale ' + project.name;
        staleRouted.resolve(route.request());
        await heldStale.promise;
        return route.fulfill({ response, json });
      }
      return route.continue();
    });

    await page.route(listPath, async route => {
      if (releaseList) await releaseList.promise;
      return route.continue();
    });

    const firstStatus = page.waitForRequest(isStatus).catch(error => {
      if (error.name !== 'TimeoutError') throw error;
      assert.fail('project_names: missing required engine.status request');
    });
    try {
      await Promise.all([page.goto(launchUrl()), firstStatus]);
      await queueReady(page, 4);
      const rows = queueRows(page);
      const order = () => rows.locator('h2').allTextContents();
      const initial = ['payments is ready.', 'Unknown project', 'Ledger project', 'Global notice.'];
      assert.deepEqual(await order(), initial);
      for (const id of ['payments', 'ledger', 'unknown-project']) {
        assert.equal(await option(id).textContent(), id);
        assert.equal(await meta(id).count(), 1);
      }
      assert.equal(await meta('all projects').count(), 1);
      assert.equal(await option('unused-project').count(), 0);
      assert.equal(statusReads(), 1); // The same refresh already painted while status was held.

      mode = 'good';
      const queueReads = () => readOperations(requests, 'queue.list').length;
      const firstHandled = handled('engine.status', 1);
      heldInitial.resolve();
      await firstHandled;
      assert.equal(queueReads(), 1, 'the initial named refresh must send queue.list once');
      const names = ['Payments Platform', 'Ledger Operations'];
      await heading(page, 'Waiting for you · 4').waitFor();
      await rows.getByRole('heading', { level: 2, name: names[0] + ' is ready.', exact: true }).waitFor();
      assert.deepEqual(await order(), [names[0] + ' is ready.', ...initial.slice(1)]);
      assert.equal(await meta(names[0]).count(), 1);
      assert.equal(await meta(names[1]).count(), 1);
      assert.equal(await meta('unknown-project').count(), 1);
      assert.equal(await meta('all projects').count(), 1);
      assert.equal(await option('payments').textContent(), names[0]);
      assert.equal(await option('ledger').textContent(), names[1]);
      assert.equal(await option('unknown-project').textContent(), 'unknown-project');
      assert.equal(await option('unused-project').count(), 0);
      assert.equal(await option('ledger').getAttribute('value'), 'ledger');
      assert.equal(statusReads(), 1);

      await project.evaluate(node => {
        node.focus();
        window.__projectNamesFocused = node;
        window.__projectNamesFirstRow = document.querySelector('article');
      });
      releaseStatus = Promise.withResolvers();
      const pollList = nextHandled('queue.list');
      const pollStatus = nextHandled('engine.status');
      await page.clock.runFor(5000);
      await pollList;
      releaseStatus.resolve();
      await pollStatus;
      releaseStatus = undefined;
      assert.deepEqual(await project.evaluate(node => [
        document.activeElement === node,
        window.__projectNamesFocused === node,
        window.__projectNamesFirstRow === document.querySelector('article'),
      ]), [true, true, true], 'unchanged poll must preserve filter focus and list identity');
      assert.equal(statusReads(), 2);
      assert.equal(queueReads(), 2);

      await rows.first().getByRole('button', { name: 'Open', exact: true }).click();
      await heading(page, names[0] + ' is ready.').waitFor();
      assert.equal(await meta(names[0]).count(), 1);
      const backStatus = nextHandled('engine.status');
      await page.getByRole('button', { name: 'Back to the list', exact: true }).click();
      await queueReady(page, 4);
      await backStatus;
      await meta(names[0]).waitFor();
      assert.equal(statusReads(), 4);

      // Load ledger with names, then prove that the fixture's refusal clears
      // the already-applied name for the same scope on its next poll.
      releaseList = Promise.withResolvers();
      const ledgerStatus = nextHandled('engine.status');
      const firstLedgerSelection = project.selectOption('ledger');
      await ledgerStatus;
      releaseList.resolve();
      await firstLedgerSelection;
      await queueReady(page, 1);
      await meta(names[1]).waitFor();
      releaseList = undefined;

      const refusedList = nextHandled('queue.list');
      const refused = nextHandled('engine.status', 403);
      await page.clock.runFor(5000);
      await Promise.all([refusedList, refused]);
      await meta('ledger').waitFor();
      assert.equal(await project.inputValue(), 'ledger');
      assert.equal(await meta('ledger').count(), 1);
      assert.equal(await option('payments').textContent(), 'payments');
      assert.equal(await option('ledger').textContent(), 'ledger');
      assert.ok(readOperations(requests, 'queue.list').some(args => args.get('scope') === 'ledger'));
      assert.equal(statusReads(), 6);
      assert.equal(await status(page, lost).count(), 0);
      assert.equal(await status(page, signedOut).count(), 0);

      releaseStatus = Promise.withResolvers();
      const machineList = nextHandled('queue.list');
      await project.selectOption('machine');
      await machineList; // The fixture restores the successful status script.
      releaseStatus.resolve();
      await queueReady(page, 4);
      await meta(names[0]).waitFor();
      releaseStatus = undefined;
      assert.equal(statusReads(), 7);

      mode = 'transport';
      const dropped = page.waitForEvent('requestfailed', { predicate: isStatus });
      await page.clock.runFor(5000);
      await dropped;
      await rows.getByRole('heading', { level: 2, name: initial[0], exact: true }).waitFor();
      assert.deepEqual(await order(), initial);
      assert.equal(await option('payments').textContent(), 'payments');
      assert.equal(await option('ledger').textContent(), 'ledger');
      assert.equal(statusReads(), 8);
      assert.equal(await status(page, lost).count(), 0);
      assert.equal(await status(page, signedOut).count(), 0);

      mode = 'stale';
      const staleHandled = nextHandled('engine.status');
      const old = page.waitForRequest(isStatus);
      await page.clock.runFor(5000);
      const [, staleRequest] = await Promise.all([old, staleRouted.promise]);
      await queueReady(page, 4);
      assert.equal(await option('ledger').textContent(), 'ledger');
      mode = 'good';
      releaseList = Promise.withResolvers();
      const freshHandled = nextHandled('engine.status');
      // Take the fixture's good status before the second ledger list switches it again.
      // Start the change without awaiting the action; wait for status with the list still held.
      const ledgerSelection = project.selectOption('ledger');
      await freshHandled;
      releaseList.resolve();
      await ledgerSelection;
      await queueReady(page, 1);
      await meta(names[1]).waitFor();
      releaseList = undefined;
      assert.equal(statusReads(), 10);

      assert.ok(staleRequest, 'old status must be held before the scope change');
      heldStale.resolve();
      await staleHandled;
      assert.equal(await option('ledger').textContent(), names[1], 'consumed stale reply must not replace labels');
      assert.equal(await project.inputValue(), 'ledger');
      assert.equal(await meta(names[1]).count(), 1);
      assert.deepEqual(await order(), ['Ledger project']);
      assert.equal(statusReads(), 10);

      // Ledger has a name now. Switching to all projects must paint ids
      // while the new status is held and before that response can relabel.
      releaseStatus = Promise.withResolvers();
      const scopeList = nextHandled('queue.list');
      const scopeStatus = nextHandled('engine.status');
      await project.selectOption('machine');
      await scopeList;
      await queueReady(page, 4);
      assert.equal(await option('ledger').textContent(), 'ledger');
      assert.equal(await meta('ledger').count(), 1);
      assert.equal(await meta(names[1]).count(), 0);
      assert.deepEqual(await order(), initial);
      releaseStatus.resolve();
      await scopeStatus;
      releaseStatus = undefined;
      assert.equal(await option('ledger').textContent(), names[1]);
      assert.equal(statusReads(), 11);
      assert.equal(queueReads(), 11);
    } finally {
      heldInitial.resolve();
      heldStale.resolve();
      releaseStatus?.resolve();
      releaseList?.resolve();
    }
  },
  async dark_scheme(page) {
    await page.emulateMedia({ colorScheme: 'light' });
    await page.goto(launchUrl());
    await ready(page);
    const background = () => page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    const light = await background();
    await page.emulateMedia({ colorScheme: 'dark' });
    assert.notEqual(await background(), light, 'the background did not respond to the system theme');
    assert.equal(await page.getByRole('switch').count(), 0);
  },
}));

const inputs = process.argv.slice(2);
if (inputs[0] === '--validate') {
  for (const name of inputs.slice(1)) {
    if (!walks.has(name) || (name !== 'smoke' && !existsSync(new URL('./scenarios/' + name + '.json', import.meta.url)))) {
      console.error('console page walk: unknown scenario: ' + name);
      process.exit(2);
    }
  }
  process.exit(0);
}

const [originFile, launchFile, evidenceFile, fixturePid, pageDir, name] = inputs;
if (!walks.has(name)) {
  console.error('console page walk: unknown scenario: ' + name);
  process.exit(2);
}
const toolchain = process.env.ADT_PAGE_TOOLCHAIN;
if (!toolchain || process.env.PLAYWRIGHT_BROWSERS_PATH !== toolchain + '/browsers')
  throw new Error('console page walk: browser path must be the toolchain browsers folder');
const require = createRequire(resolve(toolchain, 'package.json'));
const { chromium } = require('playwright');

const origin = readFileSync(originFile, 'utf8').trim();
const address = new URL(origin);
assert.equal(address.protocol, 'http:');
assert.equal(address.hostname, '127.0.0.1');
assert.equal(address.origin, origin);
assert.match(fixturePid, /^[1-9][0-9]*$/);

const launchUrl = () => readFileSync(launchFile, 'utf8').trim();
const initialLaunch = launchUrl();
let lastSeq = 0n;
async function waitForFixture(read, failure) {
  const deadline = performance.now() + 60000;
  let state = 'no sample';
  const observed = value => { state = value; };
  while (performance.now() < deadline) {
    const result = read(observed);
    if (result !== undefined) return result;
    await delay(Math.min(25, Math.max(0, deadline - performance.now())));
  }
  throw new Error(failure + "; last state: " + state);
}
async function restart() {
  const previous = launchUrl();
  process.kill(Number(fixturePid), 'SIGUSR1');
  return waitForFixture(observed => {
    const current = launchUrl();
    observed(current === previous ? 'launch URL unchanged' : 'unexpected launch URL format');
    if (current !== previous && current.startsWith(origin + '/#launch=')) return current;
  }, 'fixture did not issue a fresh launch URL within 60 s');
}
async function evidence() {
  process.kill(Number(fixturePid), 'SIGUSR2');
  const value = await waitForFixture(observed => {
    if (!existsSync(evidenceFile)) {
      observed('evidence file absent');
      return;
    }
    const snapshot = JSON.parse(readFileSync(evidenceFile, 'utf8'));
    assert.match(snapshot.seq, /^[1-9][0-9]*$/);
    observed('sequence ' + snapshot.seq + ', required greater than ' + lastSeq);
    if (BigInt(snapshot.seq) > lastSeq) return snapshot;
  }, 'fixture did not publish a newer evidence snapshot within 60 s');
  lastSeq = BigInt(value.seq);
  assert.ok(Array.isArray(value.requests));
  assert.ok(Array.isArray(value.lookups));
  return value;
}

await test(name, async () => {
  let browser;
  try {
    browser = await chromium.launch({ headless: true });
  } catch (error) {
    console.error('console page walk: browser launch refused: ' + error.message);
    throw error;
  }
  try {
    const context = await browser.newContext({ timezoneId, serviceWorkers: 'block' });
    try {
      await context.route('**/*', async route => {
        const url = new URL(route.request().url());
        if (url.origin !== origin || url.hostname !== '127.0.0.1')
          return route.abort('blockedbyclient');
        await route.continue();
      });
      const page = await context.newPage();
      const requests = [];
      context.on('request', request => requests.push(request));
      await walks.get(name)(page, requests);
    } finally {
      await context.close();
    }
  } finally {
    await browser.close();
  }
});
