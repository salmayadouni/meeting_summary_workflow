// Unit tests of frontend/agent/chat.js (input behaviour of the agent chat).
// Run: node --test tests/frontend/   (also run by tests/test_frontend.py)
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { Composer, createSSEParser } = require('../../frontend/agent/chat.js');

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

test('empty or whitespace-only input is not submitted', async () => {
  for (const value of ['', '   \n\t ']) {
    const input = { value };
    let calls = 0;
    const outcome = await new Composer(input).submit(async () => { calls += 1; });
    assert.equal(outcome.status, 'empty');
    assert.equal(calls, 0);
    assert.equal(input.value, value);
  }
});

test('input is cleared as soon as the message is submitted and the trimmed text is sent', async () => {
  const input = { value: '  Meeting notes  ' };
  let valueDuringSend, sentText;
  const outcome = await new Composer(input).submit(async (text, accepted) => {
    valueDuringSend = input.value;
    sentText = text;
    accepted();
  });
  assert.equal(valueDuringSend, '');
  assert.equal(sentText, 'Meeting notes');
  assert.deepEqual(outcome, { status: 'completed', text: 'Meeting notes' });
  assert.equal(input.value, '');
});

test('a second submit during a run is refused; the next message can be typed meanwhile', async () => {
  const input = { value: 'first' };
  const composer = new Composer(input);
  const run = deferred();
  let calls = 0;
  const first = composer.submit(async (_text, accepted) => { calls += 1; accepted(); await run.promise; });

  input.value = 'follow-up typed while the agent works';
  const second = await composer.submit(async () => { calls += 1; });
  assert.equal(second.status, 'busy');
  assert.equal(input.value, 'follow-up typed while the agent works');   // not cleared, not lost

  run.resolve();
  assert.equal((await first).status, 'completed');
  assert.equal(calls, 1);
  assert.equal(input.value, 'follow-up typed while the agent works');
  assert.equal(composer.busy, false);   // the next message can now be submitted
});

test('double click: two immediate submits send once', async () => {
  const input = { value: 'notes' };
  const composer = new Composer(input);
  let calls = 0;
  const send = async (_text, accepted) => { calls += 1; accepted(); };
  const outcomes = await Promise.all([composer.submit(send), composer.submit(send)]);
  assert.deepEqual(outcomes.map(o => o.status).sort(), ['completed', 'empty']);
  assert.equal(calls, 1);
});

test('a message the server never accepted is put back in the input', async () => {
  const input = { value: 'notes' };
  const outcome = await new Composer(input).submit(async () => { throw new Error('HTTP 500'); });
  assert.equal(outcome.status, 'rejected');
  assert.equal(outcome.error.message, 'HTTP 500');
  assert.equal(input.value, 'notes');
});

test('restoring never overwrites text typed after the submit', async () => {
  const input = { value: 'notes' };
  const outcome = await new Composer(input).submit(async () => {
    input.value = 'new draft';
    throw new Error('network down');
  });
  assert.equal(outcome.status, 'rejected');
  assert.equal(input.value, 'new draft');
});

test('a failure after acceptance does not restore the input (the message is in the history)', async () => {
  const input = { value: 'notes' };
  const outcome = await new Composer(input).submit(async (_text, accepted) => {
    accepted();
    throw new Error('stream closed');
  });
  assert.equal(outcome.status, 'interrupted');
  assert.equal(input.value, '');
});

test('SSE parser handles events split across chunks and skips noise', () => {
  const events = [];
  const push = createSSEParser(e => events.push(e));
  push('data: {"type":"session","session_id":"s1"}\n\ndata: {"type":"tool');
  push('_call","tool":"x"}\n\n: keep-alive comment\ndata: not json\n\ndata: {"type":"done"}\n\n');
  assert.deepEqual(events, [
    { type: 'session', session_id: 's1' },
    { type: 'tool_call', tool: 'x' },
    { type: 'done' },
  ]);
});
