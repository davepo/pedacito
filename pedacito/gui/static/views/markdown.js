// pedacito gui view -- Full GFM Markdown renderer & offline syntax highlighter.
// Pure Preact/HTM vnodes, pure DOM/vnodes only, zero CDN, zero build.

import { html, useEffect, useRef, useState } from '../vendor.js';
import { PDC, copyText } from '../app.js';

const LANG_ALIASES = {
  py: 'python', python3: 'python',
  js: 'javascript', mjs: 'javascript', cjs: 'javascript', jsx: 'javascript',
  ts: 'typescript', tsx: 'typescript',
  sh: 'bash', shell: 'bash', zsh: 'bash', console: 'bash',
  yml: 'yaml', patch: 'diff', rs: 'rust',
};

const KW_COMMON = new Set([
  'if', 'else', 'elif', 'for', 'while', 'do', 'break', 'continue', 'return',
  'switch', 'case', 'default', 'try', 'catch', 'finally', 'throw', 'raise',
  'import', 'from', 'export', 'as', 'default', 'function', 'def', 'class',
  'struct', 'enum', 'trait', 'impl', 'fn', 'let', 'const', 'var', 'val',
  'async', 'await', 'yield', 'with', 'in', 'is', 'not', 'and', 'or', 'of',
  'new', 'this', 'self', 'super', 'true', 'false', 'null', 'None', 'True',
  'False', 'undefined', 'void', 'pass', 'lambda', 'match', 'type', 'interface',
  'pub', 'mut', 'use', 'mod', 'package', 'func', 'go', 'defer', 'select',
  'chan', 'range', 'map', 'make', 'local', 'then', 'fi', 'done', 'esac',
]);

function normLang(lang) {
  const raw = String(lang || '').trim().toLowerCase();
  return LANG_ALIASES[raw] || raw;
}

function highlightDiff(code) {
  const lines = String(code || '').split('\n');
  const out = [];
  for (let i = 0; i < lines.length; i += 1) {
    const ln = lines[i];
    const nl = i < lines.length - 1 ? '\n' : '';
    if (ln.startsWith('@@')) {
      out.push(html`<span key=${i} class="tok-hunk">${ln + nl}</span>`);
    } else if (ln.startsWith('+++') || ln.startsWith('---') || ln.startsWith('diff ') || ln.startsWith('index ')) {
      out.push(html`<span key=${i} class="tok-meta">${ln + nl}</span>`);
    } else if (ln.startsWith('+')) {
      out.push(html`<span key=${i} class="tok-add">${ln + nl}</span>`);
    } else if (ln.startsWith('-')) {
      out.push(html`<span key=${i} class="tok-del">${ln + nl}</span>`);
    } else {
      out.push(ln + nl);
    }
  }
  return out;
}

function highlightCode(code, lang) {
  const text = String(code || '');
  if (!text) return [''];
  if (text.length > 40000) return [text];
  const l = normLang(lang);
  if (l === 'diff') return highlightDiff(text);

  // Tokenize comments, strings, numbers, decorators/sections, identifiers.
  const isHashLang = l === 'python' || l === 'bash' || l === 'toml' || l === 'yaml' || l === 'ini' || l === '';
  const isSlashLang = l === 'javascript' || l === 'typescript' || l === 'rust' || l === 'go' || l === 'css' || l === 'json' || l === '';
  const re = new RegExp([
    '(?<tstr>"""[\\s\\S]*?"""|\'\'\'[\\s\\S]*?\'\'\')',
    isSlashLang ? '(?<bcom>/\\*[\\s\\S]*?\\*/|//[^\\n]*)' : null,
    isHashLang ? '(?<hcom>#[^\\n]*)' : null,
    '(?<htmlcom><!--[\\s\\S]*?-->)',
    '(?<str>"(?:\\\\.|[^"\\\\\\n])*"|\'(?:\\\\.|[^\'\\\\\\n])*\'|`(?:\\\\.|[^`\\\\])*`)',
    '(?<sec>^\\[[A-Za-z0-9_.-]+\\])',
    '(?<dec>@[A-Za-z_][A-Za-z0-9_.]*)',
    '(?<num>\\b(?:0x[0-9a-fA-F]+|0b[01]+|\\d+(?:\\.\\d+)?(?:[eE][+-]?\\d+)?)\\b)',
    '(?<id>\\b[A-Za-z_][A-Za-z0-9_]*\\b)',
  ].filter(Boolean).join('|'), 'gm');

  const out = [];
  let last = 0;
  let k = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) out.push(text.slice(last, m.index));
    const g = m.groups || {};
    const tok = m[0];
    if (g.bcom || g.hcom || g.htmlcom) {
      out.push(html`<span key=${k++} class="tok-com">${tok}</span>`);
    } else if (g.tstr || g.str) {
      // JSON / TOML key detection when followed by ':' or '='
      const after = text.slice(m.index + tok.length);
      if ((l === 'json' && /^\s*:/.test(after)) || ((l === 'toml' || l === 'yaml') && /^\s*[=:]/.test(after))) {
        out.push(html`<span key=${k++} class="tok-key">${tok}</span>`);
      } else {
        out.push(html`<span key=${k++} class="tok-str">${tok}</span>`);
      }
    } else if (g.sec) {
      out.push(html`<span key=${k++} class="tok-meta">${tok}</span>`);
    } else if (g.dec) {
      out.push(html`<span key=${k++} class="tok-meta">${tok}</span>`);
    } else if (g.num) {
      out.push(html`<span key=${k++} class="tok-num">${tok}</span>`);
    } else if (g.id) {
      const after = text.slice(m.index + tok.length);
      if ((l === 'toml' || l === 'yaml' || l === 'ini') && /^\s*[=:]/.test(after)) {
        out.push(html`<span key=${k++} class="tok-key">${tok}</span>`);
      } else if (KW_COMMON.has(tok)) {
        out.push(html`<span key=${k++} class="tok-kw">${tok}</span>`);
      } else if (/^\s*\(/.test(after)) {
        out.push(html`<span key=${k++} class="tok-fn">${tok}</span>`);
      } else {
        out.push(tok);
      }
    } else {
      out.push(tok);
    }
    last = m.index + tok.length;
    if (out.length > 6000) {
      out.push(text.slice(last));
      return out;
    }
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function CodeBlock({ code, lang }) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef(0);
  useEffect(() => () => { if (timerRef.current) clearTimeout(timerRef.current); }, []);
  const nodes = highlightCode(code, lang);
  const onCopy = (e) => {
    e.stopPropagation();
    copyText(String(code || ''));
    setCopied(true);
    if (timerRef.current) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => setCopied(false), 1400);
  };
  return html`
    <div class="md-codewrap">
      <div class="md-codehead">
        <span class="lang">${lang || 'text'}</span>
        <button type="button" class="ghost small md-copy-btn"
                title=${PDC.t('gui.code.copy_title', null, 'Copy code block')}
                onClick=${onCopy}>
          ${copied ? '\u2713 ' + PDC.t('gui.msg.copied', null, 'Copied') : PDC.t('gui.msg.copy', null, 'Copy')}
        </button>
      </div>
      <pre><code>${nodes}</code></pre>
    </div>`;
}

function isSafeHref(url) {
  const s = String(url || '').trim();
  if (!s) return false;
  if (s.startsWith('#') || (s.startsWith('/') && !s.startsWith('//'))) return true;
  return /^(?:https?|mailto):/i.test(s);
}

// Parse `[label](url)` starting at `idx`, supporting balanced `(...)` in url.
function parseLinkAt(text, idx) {
  if (text[idx] !== '[') return null;
  let closeBr = -1;
  for (let i = idx + 1; i < text.length; i += 1) {
    if (text[i] === '\n') return null;
    if (text[i] === '\\' && i + 1 < text.length) { i += 1; continue; }
    if (text[i] === ']') { closeBr = i; break; }
  }
  if (closeBr < 0 || text[closeBr + 1] !== '(') return null;
  let depth = 1;
  let j = closeBr + 2;
  while (j < text.length && depth > 0) {
    const ch = text[j];
    if (ch === '\n') return null;
    if (ch === '\\' && j + 1 < text.length) { j += 2; continue; }
    if (ch === '(') depth += 1;
    else if (ch === ')') depth -= 1;
    if (depth === 0) break;
    j += 1;
  }
  if (depth !== 0) return null;
  const label = text.slice(idx + 1, closeBr);
  const href = text.slice(closeBr + 2, j).trim();
  if (!label || !href) return null;
  return { label, href, end: j + 1 };
}

function inlineNodes(text) {
  const s = String(text || '');
  const out = [];
  let buf = '';
  let i = 0;
  let k = 0;
  const flushBuf = () => { if (buf) { out.push(buf); buf = ''; } };

  while (i < s.length) {
    const ch = s[i];

    // Escaped punctuation
    if (ch === '\\' && i + 1 < s.length && /[`*_~[\]()\\|]/.test(s[i + 1])) {
      buf += s[i + 1];
      i += 2;
      continue;
    }

    // Inline code (supports `a` or ``a ` b``)
    if (ch === '`') {
      let ticks = 1;
      while (s[i + ticks] === '`') ticks += 1;
      const needle = '`'.repeat(ticks);
      const end = s.indexOf(needle, i + ticks);
      if (end > i + ticks && s.slice(i + ticks, end).indexOf('\n') < 0) {
        flushBuf();
        let inner = s.slice(i + ticks, end);
        if (ticks >= 2 && inner.startsWith(' ') && inner.endsWith(' ') && inner.trim()) {
          inner = inner.slice(1, -1);
        }
        out.push(html`<code key=${k++}>${inner}</code>`);
        i = end + ticks;
        continue;
      }
    }

    // Markdown link with balanced parens
    if (ch === '[') {
      const link = parseLinkAt(s, i);
      if (link) {
        flushBuf();
        if (isSafeHref(link.href)) {
          out.push(html`<a key=${k++} href=${link.href} target="_blank" rel="noopener noreferrer">${inlineNodes(link.label)}</a>`);
        } else {
          out.push(link.label);
        }
        i = link.end;
        continue;
      }
    }

    // Strikethrough ~~...~~
    if (ch === '~' && s[i + 1] === '~') {
      const end = s.indexOf('~~', i + 2);
      if (end > i + 2 && s.slice(i + 2, end).indexOf('\n') < 0) {
        flushBuf();
        out.push(html`<del key=${k++}>${inlineNodes(s.slice(i + 2, end))}</del>`);
        i = end + 2;
        continue;
      }
    }

    // Bold **...** or __...__
    if ((ch === '*' && s[i + 1] === '*') || (ch === '_' && s[i + 1] === '_')) {
      const marker = ch + ch;
      const end = s.indexOf(marker, i + 2);
      if (end > i + 2 && s.slice(i + 2, end).indexOf('\n') < 0) {
        flushBuf();
        out.push(html`<strong key=${k++}>${inlineNodes(s.slice(i + 2, end))}</strong>`);
        i = end + 2;
        continue;
      }
    }

    // Italic *...* or _..._ (word-boundary safe for '_')
    if (ch === '*' || ch === '_') {
      const prevOk = ch === '*' || i === 0 || !/[A-Za-z0-9]/.test(s[i - 1]);
      if (prevOk && s[i + 1] && s[i + 1] !== ' ' && s[i + 1] !== ch) {
        let end = -1;
        for (let j = i + 1; j < s.length; j += 1) {
          if (s[j] === '\n') break;
          if (s[j] === ch && s[j - 1] !== ' ') {
            if (ch === '*' || j + 1 === s.length || !/[A-Za-z0-9]/.test(s[j + 1])) {
              end = j;
              break;
            }
          }
        }
        if (end > i + 1) {
          flushBuf();
          out.push(html`<em key=${k++}>${inlineNodes(s.slice(i + 1, end))}</em>`);
          i = end + 1;
          continue;
        }
      }
    }

    buf += ch;
    i += 1;
  }
  flushBuf();
  return out;
}

function splitTableCells(line) {
  let s = String(line || '').trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1);
  const cells = [];
  let cur = '';
  for (let i = 0; i < s.length; i += 1) {
    if (s[i] === '\\' && s[i + 1] === '|') {
      cur += '|';
      i += 1;
    } else if (s[i] === '|') {
      cells.push(cur.trim());
      cur = '';
    } else {
      cur += s[i];
    }
  }
  cells.push(cur.trim());
  return cells;
}

function parseTableSeparator(line) {
  if (!line || line.indexOf('|') < 0) return null;
  const cells = splitTableCells(line);
  if (!cells.length) return null;
  const aligns = [];
  for (const c of cells) {
    if (!/^:?-{2,}:?$/.test(c)) return null;
    if (c.startsWith(':') && c.endsWith(':')) aligns.push('center');
    else if (c.endsWith(':')) aligns.push('right');
    else if (c.startsWith(':')) aligns.push('left');
    else aligns.push('');
  }
  return aligns;
}

function parseListTree(lines, startIdx) {
  const itemRe = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;
  const rootItems = [];
  const stack = [];
  let i = startIdx;

  while (i < lines.length) {
    const ln = lines[i];
    const m = itemRe.exec(ln);
    if (!m) break;
    const indent = m[1].replace(/\t/g, '  ').length;
    const ordered = /\d/.test(m[2]);
    let rawText = m[3];
    let checked = null;
    const task = /^\[([ xX])\]\s+(.*)$/.exec(rawText);
    if (task) {
      checked = task[1].toLowerCase() === 'x';
      rawText = task[2];
    }
    const item = { text: rawText, checked, children: [] };

    while (stack.length && indent < stack[stack.length - 1].indent) {
      stack.pop();
    }
    if (!stack.length) {
      const list = { ordered, indent, items: [item] };
      rootItems.push(list);
      stack.push(list);
    } else {
      const top = stack[stack.length - 1];
      if (indent > top.indent && top.items.length) {
        const parentItem = top.items[top.items.length - 1];
        let sub = parentItem.children.find((c) => c.ordered === ordered && c.indent === indent);
        if (!sub) {
          sub = { ordered, indent, items: [] };
          parentItem.children.push(sub);
        }
        sub.items.push(item);
        stack.push(sub);
      } else if (top.ordered !== ordered) {
        stack.pop();
        if (stack.length && stack[stack.length - 1].items.length) {
          const parentItem = stack[stack.length - 1].items[stack[stack.length - 1].items.length - 1];
          const sub = { ordered, indent, items: [item] };
          parentItem.children.push(sub);
          stack.push(sub);
        } else {
          const list = { ordered, indent, items: [item] };
          rootItems.push(list);
          stack.push(list);
        }
      } else {
        top.items.push(item);
      }
    }
    i += 1;
  }

  const renderList = (list, keyPrefix) => html`<${list.ordered ? 'ol' : 'ul'} key=${keyPrefix}>
    ${list.items.map((it, idx) => html`<li key=${idx} class=${it.checked !== null ? 'md-task' : null}>
      ${it.checked !== null ? html`<input type="checkbox" disabled checked=${it.checked} /> ` : null}
      ${inlineNodes(it.text)}
      ${it.children.map((ch, ci) => renderList(ch, keyPrefix + '-' + idx + '-' + ci))}
    </li>`)}
  <//>`;

  return { vnodes: rootItems.map((l, idx) => renderList(l, 'l' + startIdx + '-' + idx)), nextIdx: i };
}

function md(text) {
  const blocks = [];
  const lines = String(text || '').replace(/\r\n/g, '\n').split('\n');
  let i = 0;
  let para = [];

  const flushPara = () => {
    if (para.length) {
      blocks.push(html`<p key=${blocks.length}>${inlineNodes(para.join('\n'))}</p>`);
      para = [];
    }
  };

  while (i < lines.length) {
    const ln = lines[i];

    // 3+ backtick fenced code blocks (supports 3-backtick and 4-backtick fences)
    const fence = /^\s*(`{3,})\s*([\w.+-]*)\s*$/.exec(ln);
    if (fence) {
      flushPara();
      const tickLen = fence[1].length;
      const lang = fence[2] || '';
      const buf = [];
      i += 1;
      const closeRe = new RegExp('^\\s*`{' + tickLen + ',}\\s*$');
      while (i < lines.length && !closeRe.test(lines[i])) {
        buf.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      blocks.push(html`<${CodeBlock} key=${blocks.length} code=${buf.join('\n')} lang=${lang} />`);
      continue;
    }

    // Horizontal rule
    if (/^\s*(?:---+|\*\*\*+|___+)\s*$/.test(ln)) {
      flushPara();
      blocks.push(html`<hr key=${blocks.length} />`);
      i += 1;
      continue;
    }

    // Headings h1..h6
    const hd = /^(#{1,6})\s+(.*)$/.exec(ln);
    if (hd) {
      flushPara();
      blocks.push(html`<${'h' + hd[1].length} key=${blocks.length}>${inlineNodes(hd[2])}<//>`);
      i += 1;
      continue;
    }

    // Blockquote
    if (/^\s*>\s?/.test(ln)) {
      flushPara();
      const qLines = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^\s*>\s?/, ''));
        i += 1;
      }
      blocks.push(html`<blockquote key=${blocks.length}>${md(qLines.join('\n'))}</blockquote>`);
      continue;
    }

    // GFM pipe table
    if (ln.indexOf('|') >= 0 && i + 1 < lines.length) {
      const aligns = parseTableSeparator(lines[i + 1]);
      if (aligns) {
        flushPara();
        const headers = splitTableCells(ln);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim() && lines[i].indexOf('|') >= 0 && !/^\s*```/.test(lines[i])) {
          rows.push(splitTableCells(lines[i]));
          i += 1;
        }
        blocks.push(html`
          <div key=${blocks.length} class="md-table-wrap">
            <table class="md-table">
              <thead>
                <tr>${aligns.map((al, ci) => html`<th key=${ci} style=${al ? 'text-align:' + al : null}>${inlineNodes(headers[ci] || '')}</th>`)}</tr>
              </thead>
              <tbody>
                ${rows.map((r, ri) => html`<tr key=${ri}>
                  ${aligns.map((al, ci) => html`<td key=${ci} style=${al ? 'text-align:' + al : null}>${inlineNodes(r[ci] || '')}</td>`)}
                </tr>`)}
              </tbody>
            </table>
          </div>`);
        continue;
      }
    }

    // Nested lists & task checkboxes
    if (/^\s*([-*+]|\d+[.)])\s+/.test(ln)) {
      flushPara();
      const parsed = parseListTree(lines, i);
      parsed.vnodes.forEach((v) => blocks.push(html`<div key=${blocks.length} class="md-list-wrap">${v}</div>`));
      i = parsed.nextIdx;
      continue;
    }

    if (!ln.trim()) {
      flushPara();
      i += 1;
      continue;
    }

    para.push(ln);
    i += 1;
  }
  flushPara();
  return blocks;
}

export { CodeBlock, highlightCode, inlineNodes, md };
