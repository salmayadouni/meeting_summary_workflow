// Unit tests of the rendering logic in frontend/agent/chat.js: safe Markdown, action
// statuses, auto-scroll, long messages and conversation restore. Synthetic data only.
// Run: node --test tests/frontend/   (also run by tests/test_frontend.py)
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {
  renderMarkdown, actionView, shouldAutoScroll, isLongMessage, conversationTimeline,
} = require('../../frontend/agent/chat.js');

// ── Markdown ──────────────────────────────────────────────────────────────

test('markdown: headings, bold, lists, paragraphs and line breaks', () => {
  const html = renderMarkdown([
    '## Summary', '', 'The **Atlas** release ships in two phases.', 'Second line.', '',
    '- Jordan: mock-ups', '- Casey: *login* bug', '', '1. First', '2. Second',
  ].join('\n'));
  assert.equal(html,
    '<h2>Summary</h2>' +
    '<p>The <strong>Atlas</strong> release ships in two phases.<br>Second line.</p>' +
    '<ul><li>Jordan: mock-ups</li><li>Casey: <em>login</em> bug</li></ul>' +
    '<ol><li>First</li><li>Second</li></ol>');
});

test('markdown: nested lists and numbered lists that do not start at 1', () => {
  assert.equal(renderMarkdown('- Tasks\n  - Robin: review\n  - Jordan: design\n- Decisions'),
    '<ul><li>Tasks<ul><li>Robin: review</li><li>Jordan: design</li></ul></li><li>Decisions</li></ul>');
  assert.equal(renderMarkdown('3. Third\n4. Fourth'), '<ol start="3"><li>Third</li><li>Fourth</li></ol>');
});

test('markdown: raw HTML from the model is shown as text, never as markup', () => {
  const attacks = [
    '<script>alert(1)</script>',
    '<img src=x onerror=alert(1)>',
    '**<b onmouseover="x()">bold</b>**',
    '- <iframe src="javascript:alert(1)"></iframe>',
    '# <svg onload=alert(1)>',
    '[click](javascript:alert(1))',
    '"><script>x</script>',
  ];
  for (const text of attacks) {
    const html = renderMarkdown(text);
    assert.doesNotMatch(html, /<(script|img|iframe|svg|a|b)\b/i, text);
    // no tag carries an attribute (the escaped text may still *show* "onerror=", as text)
    assert.doesNotMatch(html.replace(/<ol start="\d+">/g, ''), /<[a-z0-9]+\s[^>]*>/i, text);
    assert.doesNotMatch(html, /<[^>]*href/i, text);
  }
  assert.equal(renderMarkdown('<script>x</script>'), '<p>&lt;script&gt;x&lt;/script&gt;</p>');
});

test('markdown: only a fixed set of tags is produced', () => {
  const html = renderMarkdown('# H\n**b** *i* `c`\n\n- a\n1. b\n\ntext <u>u</u> & "q"');
  const tags = new Set([...html.matchAll(/<\/?([a-z0-9]+)/g)].map(m => m[1]));
  for (const tag of tags) assert.ok(['h1', 'p', 'br', 'strong', 'em', 'code', 'ul', 'ol', 'li'].includes(tag), tag);
  assert.match(html, /&lt;u&gt;u&lt;\/u&gt; &amp; &quot;q&quot;/);
});

test('markdown: empty and non-string input', () => {
  assert.equal(renderMarkdown(''), '');
  assert.equal(renderMarkdown(null), '');
  assert.equal(renderMarkdown('a\r\nb'), '<p>a<br>b</p>');
});

// ── Action statuses ───────────────────────────────────────────────────────

const EMAIL = 'send_email_with_confirmation';

test('status: comes from the action record, with a specific label per tool', () => {
  const cases = [
    [EMAIL, { status: 'completed' }, 'done', 'sent'],
    ['create_calendar_event', { status: 'completed' }, 'done', 'created'],
    ['delete_calendar_event', { status: 'completed' }, 'done', 'deleted'],
    ['lookup_contact', { status: 'completed' }, 'done', 'completed'],
    [EMAIL, { status: 'awaiting_approval' }, 'awaiting', 'awaiting approval'],
    [EMAIL, { status: 'pending' }, 'running', 'running'],
    [EMAIL, { status: 'skipped', reason: 'already_sent' }, 'skipped', 'skipped'],
    [EMAIL, { status: 'cancelled' }, 'cancelled', 'cancelled'],
    ['create_calendar_event', { status: 'failed', reason: 'Calendar unavailable' }, 'failed', 'failed'],
    [EMAIL, { status: 'unknown_outcome' }, 'unknown', 'outcome unknown'],
  ];
  for (const [tool, action, state, label] of cases) {
    const view = actionView(tool, action, { status: 'whatever' });
    assert.equal(view.state, state, `${tool} ${action.status}`);
    assert.equal(view.label, label, `${tool} ${action.status}`);
  }
});

test('status: unsuccessful actions carry a short reason; successful ones none', () => {
  assert.equal(actionView(EMAIL, { status: 'failed', reason: 'Casey not found in contacts' }).reason,
    'Casey not found in contacts');
  assert.equal(actionView(EMAIL, { status: 'cancelled' }).reason, 'cancelled in the review');
  assert.match(actionView(EMAIL, { status: 'unknown_outcome' }).reason, /Sent folder/);
  assert.equal(actionView(EMAIL, { status: 'completed', reason: 'x' }).reason, '');
  assert.ok(actionView(EMAIL, { status: 'failed', reason: 'x'.repeat(500) }).reason.length <= 160);
});

test('status: never "done" without a record saying so', () => {
  assert.equal(actionView(EMAIL, undefined, undefined).state, 'running');
  assert.equal(actionView(EMAIL, undefined, { status: 'failed', reason: 'boom' }).state, 'failed');
  assert.equal(actionView(EMAIL, undefined, { status: 'sent' }).state, 'unknown');
  assert.notEqual(actionView(EMAIL, null, { status: 'ok' }).state, 'done');
});

// ── Scrolling and long messages ───────────────────────────────────────────

test('auto-scroll only when the user is near the bottom', () => {
  const el = (scrollTop) => ({ scrollHeight: 2000, clientHeight: 500, scrollTop });
  assert.equal(shouldAutoScroll(el(1500)), true);    // at the bottom
  assert.equal(shouldAutoScroll(el(1450)), true);    // within the threshold
  assert.equal(shouldAutoScroll(el(600)), false);    // reading older messages
  assert.equal(shouldAutoScroll({ scrollHeight: 300, clientHeight: 500, scrollTop: 0 }), true);
});

test('long messages are detected by length or by line count', () => {
  assert.equal(isLongMessage('short'), false);
  assert.equal(isLongMessage('x'.repeat(701)), true);
  assert.equal(isLongMessage('line\n'.repeat(13)), true);
  assert.equal(isLongMessage(''), false);
});

// ── Restore ───────────────────────────────────────────────────────────────

test('restore: user message, recorded actions, then one summary per run', () => {
  const conversation = {
    messages: [
      { role: 'user', content: 'Meeting: Atlas sync', run_id: 'r1' },
      { role: 'assistant', kind: 'summary', content: 'SUMMARY', run_id: 'r1' },
      { role: 'assistant', kind: 'summary', content: 'Done.', run_id: 'r1' },   // legacy duplicate
      { role: 'user', content: 'Who was absent?', run_id: 'r2' },
      { role: 'assistant', kind: 'answer', content: 'Morgan.', run_id: 'r2' },
      { role: 'user', content: 'Email Robin', run_id: 'r3' },                      // interrupted run
    ],
    runs: [
      { run_id: 'r1', actions: [{ action_id: 'a1', tool: EMAIL, status: 'cancelled', args: {} }] },
      { run_id: 'r2', actions: [] },
      { run_id: 'r3', actions: [{ action_id: 'a2', tool: EMAIL, status: 'cancelled', args: {} }] },
    ],
  };
  const items = conversationTimeline(conversation);
  assert.deepEqual(items.map(i => i.type === 'action' ? `action:${i.action.action_id}` : `${i.type}:${i.text}`), [
    'user:Meeting: Atlas sync', 'action:a1', 'summary:SUMMARY',
    'user:Who was absent?', 'assistant:Morgan.',
    'user:Email Robin', 'action:a2',
  ]);
  assert.deepEqual(conversationTimeline({}), []);
});
