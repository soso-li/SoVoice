// Shared by the Web app and the bundled Apple summary view. Content is always DOM text.
(function () {
  function safeSummaryLinkUrl(value) {
    const raw = String(value || '').trim();
    if (!/^(https?:|mailto:)/i.test(raw)) return '';
    try {
      const url = new URL(raw);
      if (['http:', 'https:', 'mailto:'].includes(url.protocol)) return url.href;
    } catch (_) {
      return '';
    }
    return '';
  }

  function appendSummaryInline(node, text, appendText) {
    const input = String(text || '');
    const re = /(`([^`]+)`|\[([^\]]+)\]\(([^)\s]+)\)|\*\*([^*]+)\*\*|__([^_]+)__|\*([^*]+)\*|_([^_]+)_)/g;
    let cursor = 0;
    for (const match of input.matchAll(re)) {
      const index = Number(match.index || 0);
      if (index > cursor) {
        appendText(node, input.slice(cursor, index));
      }

      if (match[2] !== undefined) {
        const code = document.createElement('code');
        code.className = 'summary-inline-code';
        code.textContent = match[2];
        node.appendChild(code);
      } else if (match[3] !== undefined) {
        const href = safeSummaryLinkUrl(match[4]);
        if (href) {
          const link = document.createElement('a');
          link.className = 'summary-link';
          link.href = href;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          link.textContent = match[3];
          node.appendChild(link);
        } else {
          appendText(node, match[0]);
        }
      } else if (match[5] !== undefined || match[6] !== undefined) {
        const strong = document.createElement('strong');
        appendSummaryInline(strong, match[5] || match[6], appendText);
        node.appendChild(strong);
      } else if (match[7] !== undefined || match[8] !== undefined) {
        const em = document.createElement('em');
        appendSummaryInline(em, match[7] || match[8], appendText);
        node.appendChild(em);
      } else {
        appendText(node, match[0]);
      }
      cursor = index + String(match[0] || '').length;
    }
    if (cursor < input.length) {
      appendText(node, input.slice(cursor));
    }
  }

  function parseMarkdownTableRow(line) {
    const raw = String(line || '').trim();
    if (!raw.includes('|')) return null;
    const body = raw.replace(/^\|/, '').replace(/\|$/, '');
    const cells = body.split('|').map((cell) => cell.trim());
    if (cells.length < 2 || cells.every((cell) => !cell)) return null;
    return { raw, cells };
  }

  function isMarkdownTableSeparator(row) {
    return row?.cells?.every((cell) => /^:?-{3,}:?$/.test(cell));
  }

  function renderSummaryPreview(container, text, appendText = (node, value) => node.appendChild(document.createTextNode(value))) {
    if (!container) return;
    container.textContent = '';
    const lines = String(text || '').split(/\r?\n/);
    let list = null;
    let codeLines = null;
    let codeLang = '';
    let tableRows = null;

    const closeList = () => {
      list = null;
    };
    const appendParagraph = (textValue) => {
      const node = document.createElement('p');
      node.className = 'summary-line';
      appendSummaryInline(node, textValue, appendText);
      container.appendChild(node);
    };
    const flushTable = () => {
      if (!tableRows) return;
      const rows = tableRows;
      tableRows = null;
      if (rows.length < 2 || !isMarkdownTableSeparator(rows[1])) {
        for (const row of rows) appendParagraph(row.raw);
        return;
      }

      const wrap = document.createElement('div');
      wrap.className = 'summary-table-wrap';
      const table = document.createElement('table');
      table.className = 'summary-table';
      const thead = document.createElement('thead');
      const headRow = document.createElement('tr');
      for (const cell of rows[0].cells) {
        const th = document.createElement('th');
        appendSummaryInline(th, cell, appendText);
        headRow.appendChild(th);
      }
      thead.appendChild(headRow);
      table.appendChild(thead);

      const tbody = document.createElement('tbody');
      for (const row of rows.slice(2)) {
        const tr = document.createElement('tr');
        for (const cell of row.cells) {
          const td = document.createElement('td');
          appendSummaryInline(td, cell, appendText);
          tr.appendChild(td);
        }
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      wrap.appendChild(table);
      container.appendChild(wrap);
    };
    const appendCodeBlock = () => {
      const pre = document.createElement('pre');
      pre.className = 'summary-code-block';
      const code = document.createElement('code');
      if (codeLang) code.dataset.lang = codeLang;
      code.textContent = (codeLines || []).join('\n');
      pre.appendChild(code);
      container.appendChild(pre);
      codeLines = null;
      codeLang = '';
    };
    const appendListItem = (type, textValue) => {
      if (!list || list.tagName.toLowerCase() !== type) {
        list = document.createElement(type);
        list.className = 'summary-list';
        container.appendChild(list);
      }
      const item = document.createElement('li');
      appendSummaryInline(item, textValue, appendText);
      list.appendChild(item);
    };

    for (const rawLine of lines) {
      const line = String(rawLine || '');
      const trimmed = line.trim();
      const fence = trimmed.match(/^```([A-Za-z0-9_-]*)\s*$/);
      if (fence) {
        flushTable();
        closeList();
        if (codeLines) {
          appendCodeBlock();
        } else {
          codeLines = [];
          codeLang = fence[1] || '';
        }
        continue;
      }
      if (codeLines) {
        codeLines.push(line);
        continue;
      }

      if (!line.trim()) {
        flushTable();
        closeList();
        const spacer = document.createElement('div');
        spacer.className = 'summary-spacer';
        container.appendChild(spacer);
        continue;
      }

      const tableRow = parseMarkdownTableRow(trimmed);
      if (tableRow) {
        closeList();
        if (!tableRows) tableRows = [];
        tableRows.push(tableRow);
        continue;
      }
      flushTable();

      let tag = 'p';
      let clean = trimmed;
      let className = 'summary-line';
      if (/^#{1,6}\s+/.test(clean)) {
        closeList();
        tag = clean.startsWith('###') ? 'h3' : 'h2';
        clean = clean.replace(/^#{1,6}\s+/, '');
        className = 'summary-heading';
      } else if (/^[-*]\s+/.test(clean)) {
        appendListItem('ul', clean.replace(/^[-*]\s+/, ''));
        continue;
      } else if (/^\d+\.\s+/.test(clean)) {
        appendListItem('ol', clean.replace(/^\d+\.\s+/, ''));
        continue;
      } else if (/^>\s?/.test(clean)) {
        closeList();
        tag = 'blockquote';
        clean = clean.replace(/^>\s?/, '');
        className = 'summary-quote';
      } else {
        closeList();
      }

      const node = document.createElement(tag);
      node.className = className;
      appendSummaryInline(node, clean, appendText);
      container.appendChild(node);
    }
    flushTable();
    if (codeLines) appendCodeBlock();
  }

  globalThis.SoVoiceMarkdown = { render: renderSummaryPreview };
})();
