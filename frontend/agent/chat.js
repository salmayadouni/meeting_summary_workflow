/*
 * Pure logic of the agent chat (no DOM access), shared by index.html and the
 * Node tests in tests/frontend/. Loaded as a classic script: exposes
 * `window.MeetingChat` in the browser and `module.exports` under Node.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.MeetingChat = api;
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  /**
   * Submission lifecycle of the message input.
   *
   *  - empty / whitespace-only text is ignored;
   *  - one message at a time: a submit while another is in progress is refused
   *    (the user can still type the next message meanwhile);
   *  - the input is cleared as soon as the message is submitted;
   *  - if the server never accepted the message (network error, HTTP error),
   *    the text is put back, unless the user has typed something new since.
   *
   * `input` is anything with a `value` property (the textarea).
   * `send(text, accepted)` performs the request and resolves when the run ends;
   * it must call `accepted()` once the server has accepted the message, and
   * throw on failure.
   */
  class Composer {
    constructor(input) {
      this.input = input;
      this.busy = false;
    }

    async submit(send) {
      const text = String(this.input.value ?? '').trim();
      if (!text) return { status: 'empty' };
      if (this.busy) return { status: 'busy' };

      this.busy = true;
      this.input.value = '';
      let accepted = false;
      try {
        await send(text, () => { accepted = true; });
        return { status: 'completed', text };
      } catch (error) {
        if (!accepted) {
          if (!String(this.input.value ?? '').trim()) this.input.value = text;
          return { status: 'rejected', text, error };
        }
        // Accepted, then the stream broke: the message is part of the history; nothing to restore.
        return { status: 'interrupted', text, error };
      } finally {
        this.busy = false;
      }
    }
  }

  /** Turn chunks of a `text/event-stream` body into parsed `data:` JSON events. */
  function createSSEParser(onEvent) {
    let buffer = '';
    return function push(chunk) {
      buffer += chunk;
      const lines = buffer.split('\n');
      buffer = lines.pop();
      for (const line of lines) {
        if (!line.startsWith('data: ')) continue;
        const raw = line.slice(6).trim();
        if (!raw) continue;
        let event;
        try { event = JSON.parse(raw); } catch { continue; }
        onEvent(event);
      }
    };
  }

  return { Composer, createSSEParser };
});
