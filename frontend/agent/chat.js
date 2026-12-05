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

  /* ── Safe Markdown ─────────────────────────────────────────────────────
   * Model output is untrusted. The whole text is HTML-escaped FIRST, then a
   * fixed set of tags is generated from the Markdown syntax: headings, bold,
   * italic, inline code, bullet / numbered lists (nested by indentation),
   * paragraphs and line breaks. No link, image, attribute or raw HTML is ever
   * produced from the text (the only attribute is a numeric `start` on <ol>).
   */
  function escapeHtml(s) {
    return String(s ?? '').replace(/[&<>"']/g, m => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#039;',
    }[m]));
  }

  function inlineMarkdown(escaped) {
    return escaped
      .replace(/`([^`\n]+)`/g, '<code>$1</code>')
      .replace(/\*\*(?=\S)([^*\n]*?\S)\*\*/g, '<strong>$1</strong>')
      .replace(/__(?=\S)([^_\n]*?\S)__/g, '<strong>$1</strong>')
      .replace(/(^|[^*\w])\*(?=\S)([^*\n]*?\S)\*(?![*\w])/g, '$1<em>$2</em>');
  }

  function renderMarkdown(text) {
    const lines = String(text ?? '').replace(/\r\n?/g, '\n').split('\n');
    const out = [];
    const lists = [];        // open lists: {tag, indent}
    let paragraph = [];

    const flushParagraph = () => {
      if (paragraph.length) out.push('<p>' + paragraph.map(inlineMarkdown).join('<br>') + '</p>');
      paragraph = [];
    };
    const closeLists = (indent = -1) => {
      while (lists.length && lists[lists.length - 1].indent > indent) out.push(`</li></${lists.pop().tag}>`);
    };

    for (const raw of lines) {
      const line = escapeHtml(raw.replace(/\t/g, '    '));
      const heading = /^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$/.exec(line);
      const item = /^(\s*)([-*+•]|\d{1,9}[.)])\s+(.*)$/.exec(line);

      if (!line.trim()) { flushParagraph(); continue; }   // a blank line ends a paragraph (lists may continue)
      if (heading) {
        flushParagraph(); closeLists();
        const level = heading[1].length;
        out.push(`<h${level}>${inlineMarkdown(heading[2])}</h${level}>`);
      } else if (item) {
        flushParagraph();
        const indent = item[1].length;
        const tag = /\d/.test(item[2]) ? 'ol' : 'ul';
        closeLists(indent);
        const top = lists[lists.length - 1];
        if (top && top.indent === indent && top.tag !== tag) { out.push(`</li></${lists.pop().tag}>`); }
        const current = lists[lists.length - 1];
        if (current && current.indent === indent) {
          out.push('</li><li>');
        } else {
          const start = tag === 'ol' ? parseInt(item[2], 10) : 1;
          out.push(`<${tag}${tag === 'ol' && start !== 1 ? ` start="${start}"` : ''}><li>`);
          lists.push({ tag, indent });
        }
        out.push(inlineMarkdown(item[3]));
      } else if (lists.length && /^\s+/.test(line)) {
        out.push('<br>' + inlineMarkdown(line.trim()));     // continuation of a list item
      } else {
        closeLists();
        paragraph.push(line.trim());
      }
    }
    flushParagraph(); closeLists();
    return out.join('');
  }

  /* ── Action status of a tool card ──────────────────────────────────────
   * From the structured action record sent with `tool_result` (or stored in the
   * conversation), never from the model's prose. Returns the badge to show.
   *   state: running | awaiting | done | skipped | cancelled | failed | unknown
   */
  const DONE_LABELS = {
    send_email_with_confirmation: 'sent',
    create_calendar_event: 'created',
    delete_calendar_event: 'deleted',
  };

  function shortReason(reason, limit = 160) {
    const text = String(reason ?? '').trim();
    return text.length <= limit ? text : text.slice(0, limit - 1) + '…';
  }

  function actionView(tool, action, result) {
    const status = action && action.status;
    const r = result && typeof result === 'object' ? result : {};
    const reason = shortReason((action && action.reason) || r.detail || r.reason || r.error || '');
    switch (status) {
      case 'completed':
        return { state: 'done', label: DONE_LABELS[tool] || 'completed', reason: '' };
      case 'awaiting_approval':
        return { state: 'awaiting', label: 'awaiting approval', reason: '' };
      case 'pending':
        return { state: 'running', label: 'running', reason: '' };
      case 'skipped':
        return { state: 'skipped', label: 'skipped', reason };
      case 'cancelled':
        return { state: 'cancelled', label: 'cancelled', reason: reason || 'cancelled in the review' };
      case 'failed':
        return { state: 'failed', label: 'failed', reason };
      case 'unknown_outcome':
        return { state: 'unknown', label: 'outcome unknown',
                 reason: reason || 'the send was attempted; check the Gmail Sent folder' };
    }
    if (result === undefined || result === null) return { state: 'running', label: 'running', reason: '' };
    // No action record (older events): never claim success without one.
    if (['failed', 'error', 'not_allowed', 'invalid_arguments'].includes(r.status)) return { state: 'failed', label: 'failed', reason };
    if (r.status === 'skipped') return { state: 'skipped', label: 'skipped', reason };
    return { state: 'unknown', label: 'finished (status not recorded)', reason: '' };
  }

  /* ── Scrolling ── follow new content only if the user is near the bottom. */
  function shouldAutoScroll(el, threshold = 80) {
    return el.scrollHeight - el.scrollTop - el.clientHeight <= threshold;
  }

  /* ── Long user messages are shown collapsed with "Show more", never cut. */
  function isLongMessage(text, maxChars = 700, maxLines = 12) {
    const s = String(text ?? '');
    return s.length > maxChars || s.split('\n').length > maxLines;
  }

  /* ── Restore a conversation from the server record ──────────────────────
   * Returns what to render, in order, for each run: the user message, the
   * action cards from the stored records (also for interrupted runs), then the
   * assistant messages. Older
   * runs stored the summary twice: only the first summary of a run is shown.
   */
  function conversationTimeline(conversation) {
    const messages = (conversation && conversation.messages) || [];
    const runs = (conversation && conversation.runs) || [];
    const actionsByRun = new Map(runs.map(r => [r.run_id, r.actions || []]));
    const items = [];
    const summaryShown = new Set();

    for (const m of messages) {
      if (m.role === 'user') {
        items.push({ type: 'user', text: m.content });
        for (const action of actionsByRun.get(m.run_id) || []) items.push({ type: 'action', action });
      } else if (m.kind === 'summary') {
        if (summaryShown.has(m.run_id)) continue;      // legacy duplicate summary
        summaryShown.add(m.run_id);
        items.push({ type: 'summary', text: m.content });
      } else {
        items.push({ type: 'assistant', kind: m.kind, text: m.content });
      }
    }
    return items;
  }

  return {
    Composer, createSSEParser, escapeHtml, renderMarkdown, actionView,
    shouldAutoScroll, isLongMessage, conversationTimeline,
  };
});
