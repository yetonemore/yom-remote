// Minimal, safe Markdown → DOM. Builds nodes with textContent only; never an HTML
// string sink, so agent output cannot inject markup. Covers what chat replies
// use most: fenced code, inline code, bold, italics, links, headings,
// lists, quotes. Anything else renders as plain text.

const SAFE_LINK = /^(https?:|mailto:)/i;

function inline(parent, text) {
  // Tokens: `code`, **bold**, *em* / _em_, [label](url), bare URLs.
  const re = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|(\*[^*\n]+\*|_[^_\n]+_)|(\[[^\]\n]+\]\([^)\s]+\))|(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])/g;
  let last = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) parent.append(text.slice(last, m.index));
    const tok = m[0];
    let el;
    if (m[1]) {
      el = document.createElement('code');
      el.textContent = tok.slice(1, -1);
    } else if (m[2]) {
      el = document.createElement('strong');
      inline(el, tok.slice(2, -2));
    } else if (m[3]) {
      el = document.createElement('em');
      inline(el, tok.slice(1, -1));
    } else if (m[4]) {
      const i = tok.indexOf('](');
      const label = tok.slice(1, i);
      const href = tok.slice(i + 2, -1);
      if (SAFE_LINK.test(href)) {
        el = document.createElement('a');
        el.className = 'chat-link';
        el.href = href;
        el.target = '_blank';
        el.rel = 'noopener noreferrer';
        el.textContent = label;
      } else {
        el = document.createTextNode(tok);
      }
    } else {
      el = document.createElement('a');
      el.className = 'chat-link';
      el.href = tok;
      el.target = '_blank';
      el.rel = 'noopener noreferrer';
      el.textContent = tok;
    }
    parent.append(el);
    last = m.index + tok.length;
  }
  if (last < text.length) parent.append(text.slice(last));
}

function paragraph(parent, lines) {
  if (!lines.length) return;
  const p = document.createElement('p');
  lines.forEach((line, i) => {
    if (i) p.append(document.createElement('br'));
    inline(p, line);
  });
  parent.append(p);
}

export function renderMarkdown(text) {
  const frag = document.createDocumentFragment();
  const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n');
  let para = [];
  let list = null;
  const flush = () => { paragraph(frag, para); para = []; };
  const endList = () => { list = null; };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fence = line.match(/^\s*(```|~~~)\s*([\w+-]*)\s*$/);
    if (fence) {
      flush(); endList();
      const code = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith(fence[1])) code.push(lines[i++]);
      const pre = document.createElement('pre');
      const c = document.createElement('code');
      if (fence[2]) c.dataset.lang = fence[2];
      c.textContent = code.join('\n');
      pre.append(c);
      frag.append(pre);
      continue;
    }
    if (!line.trim()) { flush(); endList(); continue; }
    const h = line.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      flush(); endList();
      const el = document.createElement(`h${Math.min(6, h[1].length + 2)}`);
      inline(el, h[2]);
      frag.append(el);
      continue;
    }
    const li = line.match(/^\s*([-*+]|\d+[.)])\s+(.*)$/);
    if (li) {
      flush();
      const ordered = /\d/.test(li[1]);
      if (!list || (list.tagName === 'OL') !== ordered) {
        list = document.createElement(ordered ? 'ol' : 'ul');
        frag.append(list);
      }
      const item = document.createElement('li');
      inline(item, li[2]);
      list.append(item);
      continue;
    }
    const q = line.match(/^>\s?(.*)$/);
    if (q) {
      flush(); endList();
      const bq = document.createElement('blockquote');
      inline(bq, q[1]);
      frag.append(bq);
      continue;
    }
    endList();
    para.push(line);
  }
  flush();
  return frag;
}
