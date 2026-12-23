'use strict';

// Reusable on-root labels & structured search module for MediaServe (modeled on Room 2D).
window.createMediaServeLabels = function createMediaServeLabels(opts) {
  const PREFIX = opts.prefix || '/';
  const FAVORITES_ID = 'favorites';
  const UNLOCKED = Boolean(opts.unlocked);
  const onChange = typeof opts.onChange === 'function' ? opts.onChange : () => {};

  let data = normalizeStoreData(opts.initialData);
  let etag = opts.initialEtag || '';
  let writable = opts.writable !== false;
  let activeLabels = []; // array of label IDs
  let labelMode = 'all'; // 'all' | 'any'
  let editingPath = '';
  let editingTitle = '';

  let byId = new Map();
  let foldedById = new Map();
  let directByPath = new Map();
  let fsTagsById = new Map(); // id ('fs:red') -> {id, name, color}
  let fsDirectByPath = new Map(); // itemPath -> [{id, name, color}]
  let fsInheritedByPath = new Map(); // itemPath -> [{id, name, color}]
  if (Array.isArray(opts.initialFinderTags)) {
    for (const t of opts.initialFinderTags) {
      if (t && t.id && !fsTagsById.has(t.id)) fsTagsById.set(t.id, t);
    }
  }
  const FINDER_TAG_EMOJI = {1: '⚪', 2: '🟢', 3: '🟣', 4: '🔵', 5: '🟡', 6: '🔴', 7: '🟠'};

  function registerItemsFinderTags(items) {
    if (!Array.isArray(items)) return;
    let changed = false;
    for (const it of items) {
      if (!it || !it.path) continue;
      const d = Array.isArray(it.fs_tags) ? it.fs_tags : [];
      const inh = Array.isArray(it.fs_inherited_tags) ? it.fs_inherited_tags : [];
      if (d.length) fsDirectByPath.set(it.path, d);
      if (inh.length) fsInheritedByPath.set(it.path, inh);
      for (const t of [...d, ...inh]) {
        if (t && t.id && !fsTagsById.has(t.id)) {
          fsTagsById.set(t.id, t);
          changed = true;
        }
      }
    }
    if (changed) syncUi();
  }

  function foldName(s) {
    return String(s || '').normalize('NFKC').trim().replace(/\s+/g, ' ').toLowerCase();
  }

  function escHtml(s) {
    return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function normalizeStoreData(raw) {
    if (!raw || !Array.isArray(raw.labels)) {
      return {version: 1, labels: [{id: FAVORITES_ID, name: 'Favorites', items: []}]};
    }
    return {
      version: 1,
      labels: raw.labels.map((l) => ({
        id: String(l.id || ''),
        name: String(l.name || ''),
        items: Array.isArray(l.items) ? [...l.items] : [],
      })),
    };
  }

  function rebuildIndex() {
    byId = new Map();
    foldedById = new Map();
    directByPath = new Map();
    for (const lbl of data.labels) {
      byId.set(lbl.id, lbl);
      foldedById.set(lbl.id, foldName(lbl.name));
      for (const p of lbl.items) {
        let arr = directByPath.get(p);
        if (!arr) { arr = []; directByPath.set(p, arr); }
        arr.push(lbl.id);
      }
    }
  }
  rebuildIndex();

  function orderedLabels() {
    const fav = byId.get(FAVORITES_ID);
    const rest = data.labels
      .filter((l) => l.id !== FAVORITES_ID)
      .sort((a, b) => a.name.localeCompare(b.name, undefined, {sensitivity: 'base'}));
    return fav ? [fav, ...rest] : rest;
  }

  function pathAncestors(normPath) {
    const parts = String(normPath || '').replace(/^\/+|\/+$/g, '').split('/').filter(Boolean);
    if (parts.length <= 1) return [];
    const out = [];
    let acc = '';
    for (let i = 0; i < parts.length - 1; i++) {
      acc += '/' + parts[i];
      out.push(acc);
    }
    return out;
  }

  function effectiveForPath(itemPath) {
    const direct = directByPath.get(itemPath) ? [...directByPath.get(itemPath)] : [];
    const directSet = new Set(direct);
    const inherited = [];
    const seenInh = new Set();
    for (const anc of pathAncestors(itemPath)) {
      const ancList = directByPath.get(anc);
      if (!ancList) continue;
      for (const lid of ancList) {
        if (!directSet.has(lid) && !seenInh.has(lid)) {
          seenInh.add(lid);
          inherited.push(lid);
        }
      }
    }
    const fsDirect = fsDirectByPath.get(itemPath) || [];
    const fsInherited = fsInheritedByPath.get(itemPath) || [];
    const all = new Set([...direct, ...inherited, ...fsDirect.map((t) => t.id), ...fsInherited.map((t) => t.id)]);
    return {direct, inherited, fsDirect, fsInherited, all};
  }

  function isFavorited(itemPath) {
    return effectiveForPath(itemPath).all.has(FAVORITES_ID);
  }

  function isDirectlyFavorited(itemPath) {
    const direct = directByPath.get(itemPath);
    return Boolean(direct && direct.includes(FAVORITES_ID));
  }

  function matchesLabelQuery(qVal, effSet) {
    const q = foldName(qVal);
    if (!q) return false;
    if (q.startsWith('fs:')) return effSet.has(q);
    if (q === 'fav' || q === 'favorite' || q === 'favorites') return effSet.has(FAVORITES_ID);
    for (const lid of effSet) {
      if (lid.toLowerCase() === q) return true;
      const fn = foldedById.get(lid) || (fsTagsById.get(lid) ? foldName(fsTagsById.get(lid).name) : '');
      if (fn && fn.includes(q)) return true;
    }
    return false;
  }

  // --- Structured Search Query Parser (1:1 with mediaserve/labels.py) ---
  const FIELD_NAMES = new Set(['label', 'tag', 'ext', 'type', 'kind', 'path', 'in', 'is']);

  function tokenizeQuery(raw) {
    const s = String(raw || '');
    const n = s.length;
    let i = 0;
    const tokens = [];
    while (i < n) {
      const ch = s[i];
      if (/\s/.test(ch)) { i++; continue; }
      if (ch === '(') { tokens.push({kind: 'LPAREN', val: '('}); i++; continue; }
      if (ch === ')') { tokens.push({kind: 'RPAREN', val: ')'}); i++; continue; }
      if (ch === '"') {
        let j = i + 1;
        let buf = '';
        while (j < n && s[j] !== '"') {
          if (s[j] === '\\' && j + 1 < n) { buf += s[j + 1]; j += 2; }
          else { buf += s[j]; j++; }
        }
        i = j < n ? j + 1 : n;
        if (buf) tokens.push({kind: 'WORD', val: buf, quoted: true});
        continue;
      }
      let j = i;
      let buf = '';
      let quotedPart = false;
      while (j < n && !/\s/.test(s[j]) && s[j] !== '(' && s[j] !== ')') {
        if (s[j] === '"') {
          quotedPart = true;
          j++;
          while (j < n && s[j] !== '"') {
            if (s[j] === '\\' && j + 1 < n) { buf += s[j + 1]; j += 2; }
            else { buf += s[j]; j++; }
          }
          if (j < n) j++;
        } else {
          buf += s[j];
          j++;
        }
      }
      i = j;
      if (!buf) continue;
      if (!quotedPart && buf === 'OR') tokens.push({kind: 'OR', val: 'OR'});
      else if (!quotedPart && buf === 'NOT') tokens.push({kind: 'NOT', val: 'NOT'});
      else if (!quotedPart && buf === 'AND') continue;
      else tokens.push({kind: 'WORD', val: buf, quoted: quotedPart});
    }
    return tokens;
  }

  function makePred(tok) {
    let raw = tok.val;
    let negated = false;
    if (!tok.quoted && raw.startsWith('-') && raw.length > 1) {
      negated = true;
      raw = raw.slice(1);
    }
    let field = null;
    let value = raw;
    const colon = raw.indexOf(':');
    if (colon > 0) {
      const f = raw.slice(0, colon).toLowerCase();
      const rest = raw.slice(colon + 1);
      if (FIELD_NAMES.has(f) && rest) {
        field = f;
        value = rest;
      }
    }
    const node = {type: 'PRED', field, value: value.toLowerCase()};
    return negated ? {type: 'NOT', child: node} : node;
  }

  function parseSearchQuery(raw) {
    const tokens = tokenizeQuery(raw);
    if (!tokens.length) return null;
    let pos = 0;
    const peek = () => (pos < tokens.length ? tokens[pos] : null);
    function parseOr() {
      const left = parseAnd();
      if (!left) return null;
      const items = [left];
      while (peek() && peek().kind === 'OR') {
        pos++;
        const right = parseAnd();
        if (right) items.push(right);
      }
      return items.length === 1 ? items[0] : {type: 'OR', children: items};
    }
    function parseAnd() {
      const items = [];
      while (true) {
        const t = peek();
        if (!t || t.kind === 'OR' || t.kind === 'RPAREN') break;
        const node = parseNot();
        if (node) items.push(node);
      }
      if (!items.length) return null;
      return items.length === 1 ? items[0] : {type: 'AND', children: items};
    }
    function parseNot() {
      const t = peek();
      if (t && t.kind === 'NOT') {
        pos++;
        const child = parseNot();
        return child ? {type: 'NOT', child} : null;
      }
      return parseAtom();
    }
    function parseAtom() {
      const t = peek();
      if (!t) return null;
      if (t.kind === 'LPAREN') {
        pos++;
        const inner = parseOr();
        if (peek() && peek().kind === 'RPAREN') pos++;
        return inner;
      }
      if (t.kind === 'WORD') {
        pos++;
        return makePred(t);
      }
      pos++;
      return null;
    }
    return parseOr();
  }

  function matchesSearchAst(ast, item) {
    const eff = effectiveForPath(item.path).all;
    function evalNode(node) {
      if (!node) return true;
      if (node.type === 'AND') return node.children.every(evalNode);
      if (node.type === 'OR') return node.children.some(evalNode);
      if (node.type === 'NOT') return !evalNode(node.child);
      if (node.type === 'PRED') {
        const f = node.field;
        const v = node.value;
        if (!f) {
          const rel = String(item.rel || '').toLowerCase() + (item.is_dir ? '/' : '');
          if (rel.includes(v)) return true;
          for (const lid of eff) {
            const fn = foldedById.get(lid) || (fsTagsById.get(lid) ? foldName(fsTagsById.get(lid).name) : '');
            if (fn && fn.includes(v)) return true;
          }
          return false;
        }
        if (f === 'label' || f === 'tag') return matchesLabelQuery(v, eff);
        if (f === 'ext') {
          if (item.is_dir) return false;
          const want = v.startsWith('.') ? v : '.' + v;
          return String(item.name || '').toLowerCase().endsWith(want);
        }
        if (f === 'type' || f === 'kind') {
          const kind = String(item.kind || '').toLowerCase();
          if (['image', 'images', 'img', 'photo', 'photos'].includes(v)) return kind === 'image';
          if (['video', 'videos', 'vid', 'movie', 'movies'].includes(v)) return kind === 'video' || kind === 'legacy-video';
          if (['folder', 'folders', 'dir', 'dirs'].includes(v)) return kind === 'dir' || Boolean(item.is_dir);
          return kind === v;
        }
        if (f === 'path' || f === 'in') {
          const p = String(item.path || '').toLowerCase() + (item.is_dir ? '/' : '');
          return p.includes(v);
        }
        if (f === 'is') {
          if (v === 'hidden') return Boolean(UNLOCKED && item.is_hidden);
          if (v === 'visible') return !item.is_hidden;
          if (v === 'labeled' || v === 'tagged') return eff.size > 0;
          if (v === 'unlabeled' || v === 'untagged') return eff.size === 0;
          if (v === 'fav' || v === 'favorite' || v === 'favorites') return eff.has(FAVORITES_ID);
          return false;
        }
      }
      return true;
    }
    return evalNode(ast);
  }

  function matchesActiveLabelFilter(itemPath) {
    if (!activeLabels.length) return true;
    const eff = effectiveForPath(itemPath).all;
    if (labelMode === 'any') return activeLabels.some((id) => eff.has(id));
    return activeLabels.every((id) => eff.has(id));
  }

  // --- Server API ---
  async function refreshFromServer() {
    const headers = {};
    if (etag) headers['If-None-Match'] = etag;
    const resp = await fetch(PREFIX + '_api/labels', {headers, cache: 'no-store'});
    if (resp.status === 401) { location.reload(); return data; }
    const wHdr = resp.headers.get('X-Labels-Writable');
    if (wHdr !== null) writable = wHdr === '1';
    if (resp.status === 304) return data;
    if (!resp.ok) throw new Error('Could not load labels.');
    const nextEtag = resp.headers.get('ETag') || '';
    const json = await resp.json();
    data = normalizeStoreData(json);
    etag = nextEtag;
    rebuildIndex();
    syncUi();
    return data;
  }

  async function toggleItem(itemPath, labelId, assigned = null, createName = null) {
    const payload = {path: itemPath};
    if (createName !== null) payload.create_name = createName;
    else payload.label_id = labelId;
    if (assigned !== null) payload.assigned = Boolean(assigned);
    const resp = await fetch(PREFIX + '_api/labels/toggle', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    if (resp.status === 401) { location.reload(); return {}; }
    const out = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(out.error || 'Could not update label.');
    etag = resp.headers.get('ETag') || etag;
    const wHdr = resp.headers.get('X-Labels-Writable');
    if (wHdr !== null) writable = wHdr === '1';
    data = normalizeStoreData({version: out.version || 1, labels: out.labels});
    rebuildIndex();
    syncUi();
    onChange('data');
    return out;
  }

  async function saveFull(mutator) {
    for (let attempt = 0; attempt < 2; attempt++) {
      const next = normalizeStoreData(JSON.parse(JSON.stringify(data)));
      const result = mutator(next);
      if (result === false) return null;
      const resp = await fetch(PREFIX + '_api/labels', {
        method: 'PUT',
        headers: {'Content-Type': 'application/json', 'If-Match': etag || '""'},
        body: JSON.stringify(next),
      });
      if (resp.status === 401) { location.reload(); return null; }
      if (resp.status === 412 && attempt === 0) {
        await refreshFromServer();
        continue;
      }
      const out = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(out.error || 'Could not save labels.');
      etag = resp.headers.get('ETag') || etag;
      data = normalizeStoreData(out);
      rebuildIndex();
      // Drop any deleted label IDs from active filter
      activeLabels = activeLabels.filter((id) => byId.has(id));
      syncUi();
      onChange('data');
      return data;
    }
    throw new Error('Labels changed elsewhere. Try again.');
  }

  // --- DOM Elements ---
  const favOnlyBtn = document.getElementById('fav-only-btn');
  const labelFilterSel = document.getElementById('label-filter-sel');
  const openMgrBtn = document.getElementById('open-label-mgr');
  const activeChipsEl = document.getElementById('active-label-chips');
  const lblPickerBtn = document.getElementById('lbl-picker-btn');
  const lblPanel = document.getElementById('lbl-panel');
  const lblPanelSearch = document.getElementById('lbl-panel-search');
  const lblPanelGrid = document.getElementById('lbl-panel-grid');
  const lblPanelClose = document.getElementById('lbl-panel-close');
  const lblPanelMgr = document.getElementById('lbl-panel-mgr');
  const lblPanelClear = document.getElementById('lbl-panel-clear');
  const lblPanelMode = document.getElementById('lbl-panel-mode');
  const mgrDlg = document.getElementById('manage-labels-dlg');
  const mgrList = document.getElementById('mgr-labels-list');
  const mgrNewForm = document.getElementById('mgr-new-label-form');
  const mgrNewInput = document.getElementById('mgr-new-label-name');
  const mgrStatus = document.getElementById('mgr-labels-status');
  const mgrExportBtn = document.getElementById('mgr-export-labels');
  const mgrImportInput = document.getElementById('mgr-import-labels');
  const itemDlg = document.getElementById('item-labels-dlg');
  const itemDlgTitle = document.getElementById('item-labels-title');
  const itemDlgForm = document.getElementById('item-new-label-form');
  const itemDlgInput = document.getElementById('item-new-label-name');
  const itemDlgStatus = document.getElementById('item-labels-status');
  const itemDlgOpts = document.getElementById('item-labels-options');

  function setActiveLabels(ids, mode = labelMode, triggerChange = true) {
    const seen = new Set();
    const clean = [];
    for (const raw of ids || []) {
      let id = raw;
      if (!byId.has(id) && !fsTagsById.has(id)) {
        const f = foldName(raw);
        for (const lbl of data.labels) {
          if (foldName(lbl.name) === f || lbl.id.toLowerCase() === f) { id = lbl.id; break; }
        }
        if (!byId.has(id)) {
          for (const [fid, ft] of fsTagsById) {
            if (foldName(ft.name) === f || fid === f) { id = fid; break; }
          }
        }
      }
      if ((byId.has(id) || fsTagsById.has(id) || id.startsWith('fs:')) && !seen.has(id)) { seen.add(id); clean.push(id); }
    }
    activeLabels = clean;
    labelMode = mode === 'any' ? 'any' : 'all';
    syncUi();
    if (triggerChange) onChange('filter');
  }

  function addFilterLabel(labelId) {
    if (!byId.has(labelId) && !fsTagsById.has(labelId) && !String(labelId).startsWith('fs:')) return;
    if (!activeLabels.includes(labelId)) {
      activeLabels.push(labelId);
      syncUi();
      onChange('filter');
    }
  }

  function removeFilterLabel(labelId) {
    activeLabels = activeLabels.filter((id) => id !== labelId);
    syncUi();
    onChange('filter');
  }

  function toggleFavoritesFilter() {
    if (activeLabels.includes(FAVORITES_ID)) removeFilterLabel(FAVORITES_ID);
    else addFilterLabel(FAVORITES_ID);
  }

  function renderLabelPanel() {
    if (!lblPanelGrid) return;
    const q = lblPanelSearch ? lblPanelSearch.value.trim().toLowerCase() : '';
    const allLbls = orderedLabels();
    const fsList = [...fsTagsById.values()].sort((a, b) => a.name.localeCompare(b.name, undefined, {sensitivity: 'base'}));
    lblPanelGrid.replaceChildren();
    let shown = 0;
    for (const lbl of allLbls) {
      if (q && !lbl.name.toLowerCase().includes(q)) continue;
      const isOn = activeLabels.includes(lbl.id);
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'active-lbl-chip' + (isOn ? ' is-active' : '');
      chip.setAttribute('aria-pressed', String(isOn));
      const count = lbl.items.length;
      const prefix = lbl.id === FAVORITES_ID ? (isOn ? '★ ' : '☆ ') : '';
      chip.innerHTML = escHtml(prefix + lbl.name) + (count ? ' <span class="lbl-cnt">' + count + '</span>' : '');
      chip.addEventListener('click', () => {
        if (activeLabels.includes(lbl.id)) removeFilterLabel(lbl.id);
        else addFilterLabel(lbl.id);
      });
      lblPanelGrid.append(chip);
      shown++;
    }
    for (const ft of fsList) {
      if (q && !ft.name.toLowerCase().includes(q)) continue;
      const isOn = activeLabels.includes(ft.id);
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'active-lbl-chip' + (isOn ? ' is-active' : '');
      chip.setAttribute('aria-pressed', String(isOn));
      chip.innerHTML = '<span class="fs-dot c-' + (ft.color || 0) + '"></span>' + escHtml(ft.name);
      chip.addEventListener('click', () => {
        if (activeLabels.includes(ft.id)) removeFilterLabel(ft.id);
        else addFilterLabel(ft.id);
      });
      lblPanelGrid.append(chip);
      shown++;
    }
    if (shown === 0) {
      const empty = document.createElement('span');
      empty.className = 'lbl-panel-empty';
      empty.textContent = q ? 'No labels match "' + lblPanelSearch.value.trim() + '"' : 'No labels yet — click Manage to create one.';
      lblPanelGrid.append(empty);
    }
    if (lblPanelMode) {
      lblPanelMode.hidden = activeLabels.length < 2;
      lblPanelMode.textContent = labelMode === 'all' ? 'Match: All' : 'Match: Any';
    }
    if (lblPanelClear) {
      lblPanelClear.hidden = activeLabels.length === 0;
    }
  }

  const lblBackdrop = document.getElementById('lbl-backdrop');
  function setLabelPanelOpen(open) {
    if (!lblPanel) return;
    lblPanel.hidden = !open;
    if (lblBackdrop) lblBackdrop.hidden = !open;
    if (lblPickerBtn) {
      lblPickerBtn.setAttribute('aria-expanded', String(open));
    }
    if (open) {
      renderLabelPanel();
    }
  }

  if (lblPickerBtn && lblPanel) {
    lblPickerBtn.addEventListener('click', () => setLabelPanelOpen(lblPanel.hidden));
  }
  if (lblBackdrop) {
    lblBackdrop.addEventListener('click', () => setLabelPanelOpen(false));
  }
  if (lblPanelClose) {
    lblPanelClose.addEventListener('click', () => setLabelPanelOpen(false));
  }
  if (lblPanelSearch) {
    lblPanelSearch.addEventListener('input', renderLabelPanel);
    lblPanelSearch.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        if (lblPanelSearch.value) { lblPanelSearch.value = ''; renderLabelPanel(); }
        else setLabelPanelOpen(false);
      }
    });
  }
  if (lblPanelMode) {
    lblPanelMode.addEventListener('click', () => {
      labelMode = labelMode === 'all' ? 'any' : 'all';
      syncUi();
      onChange('filter');
    });
  }
  if (lblPanelClear) {
    lblPanelClear.addEventListener('click', () => setActiveLabels([], 'all', true));
  }
  if (lblPanelMgr) {
    lblPanelMgr.addEventListener('click', () => {
      setLabelPanelOpen(false);
      openManagerDialog();
    });
  }
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && lblPanel && !lblPanel.hidden) {
      setLabelPanelOpen(false);
    }
  });

  function syncUi() {
    if (favOnlyBtn) {
      const active = activeLabels.includes(FAVORITES_ID);
      favOnlyBtn.setAttribute('aria-pressed', String(active));
      favOnlyBtn.innerHTML = (active ? SVG_STAR_ON : SVG_STAR_OFF) + '<span class="fav-btn-txt"> Favorites</span>';
      favOnlyBtn.title = active ? 'Showing Favorites (click to clear)' : 'Show Favorites';
    }
    if (lblPickerBtn) {
      const n = activeLabels.length;
      lblPickerBtn.setAttribute('aria-pressed', String(n > 0));
      lblPickerBtn.innerHTML = SVG_TAG + '<span class="lbl-btn-txt"> Labels</span>' + (n > 0 ? ' <span class="lbl-btn-cnt">' + n + '</span>' : '');
      lblPickerBtn.title = n > 0 ? ('Labels (' + n + ' active)') : 'Browse & filter all labels';
    }
    if (labelFilterSel) {
      labelFilterSel.replaceChildren(new Option('🏷 Filter label…', ''));
      for (const lbl of orderedLabels()) {
        if (activeLabels.includes(lbl.id)) continue;
        const count = lbl.items.length;
        labelFilterSel.add(new Option(lbl.name + (count ? ' (' + count + ')' : ''), lbl.id));
      }
      const fsList = [...fsTagsById.values()].sort((a, b) => a.name.localeCompare(b.name, undefined, {sensitivity: 'base'}));
      for (const ft of fsList) {
        if (activeLabels.includes(ft.id)) continue;
        const dot = FINDER_TAG_EMOJI[ft.color] || '🏷';
        labelFilterSel.add(new Option(dot + ' ' + ft.name + ' (Finder)', ft.id));
      }
      labelFilterSel.value = '';
    }
    if (activeChipsEl) {
      if (!activeLabels.length) {
        activeChipsEl.hidden = true;
        activeChipsEl.replaceChildren();
      } else {
        activeChipsEl.hidden = false;
        activeChipsEl.replaceChildren();
        for (const lid of activeLabels) {
          const lbl = byId.get(lid);
          const ft = fsTagsById.get(lid);
          if (!lbl && !ft && !lid.startsWith('fs:')) continue;
          const chip = document.createElement('button');
          chip.type = 'button';
          chip.className = 'active-lbl-chip is-active';
          const dispName = lbl ? lbl.name : (ft ? ft.name : lid.slice(3));
          chip.title = 'Remove label filter "' + dispName + '"';
          if (ft) {
            chip.innerHTML = '<span class="fs-dot c-' + (ft.color || 0) + '"></span>' + escHtml(dispName) + ' ×';
          } else {
            chip.textContent = (lid === FAVORITES_ID ? '★ ' : '') + dispName + ' ×';
          }
          chip.addEventListener('click', () => removeFilterLabel(lid));
          activeChipsEl.append(chip);
        }
        if (activeLabels.length >= 2) {
          const modeBtn = document.createElement('button');
          modeBtn.type = 'button';
          modeBtn.className = 'lbl-mode-btn';
          modeBtn.textContent = labelMode === 'all' ? 'Match: All' : 'Match: Any';
          modeBtn.title = 'Toggle between matching all labels (AND) or any label (OR)';
          modeBtn.addEventListener('click', () => {
            labelMode = labelMode === 'all' ? 'any' : 'all';
            syncUi();
            onChange('filter');
          });
          activeChipsEl.append(modeBtn);
        }
        const clearBtn = document.createElement('button');
        clearBtn.type = 'button';
        clearBtn.className = 'lbl-mode-btn';
        clearBtn.textContent = '✕ Clear';
        clearBtn.addEventListener('click', () => setActiveLabels([], 'all', true));
        activeChipsEl.append(clearBtn);
      }
    }
    if (lblPanel && !lblPanel.hidden) renderLabelPanel();
    if (mgrDlg && mgrDlg.open) renderManagerList();
    if (itemDlg && itemDlg.open && editingPath) renderItemOptions();
  }

  // --- Item Labels Dialog ---
  function renderItemOptions() {
    if (!itemDlgOpts || !editingPath) return;
    const {direct, inherited} = effectiveForPath(editingPath);
    const directSet = new Set(direct);
    const inhSet = new Set(inherited);
    itemDlgOpts.replaceChildren();
    for (const lbl of orderedLabels()) {
      const row = document.createElement('label');
      row.className = 'lbl-opt-row';
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = directSet.has(lbl.id);
      cb.disabled = !writable;
      cb.addEventListener('change', async () => {
        cb.disabled = true;
        if (itemDlgStatus) itemDlgStatus.textContent = 'Saving…';
        try {
          await toggleItem(editingPath, lbl.id, cb.checked);
          if (itemDlgStatus) itemDlgStatus.textContent = '';
        } catch (err) {
          cb.checked = !cb.checked;
          if (itemDlgStatus) itemDlgStatus.textContent = err.message;
        } finally {
          cb.disabled = !writable;
        }
      });
      const nameSpan = document.createElement('span');
      nameSpan.textContent = (lbl.id === FAVORITES_ID ? '★ ' : '') + lbl.name;
      row.append(cb, nameSpan);
      if (inhSet.has(lbl.id)) {
        const badge = document.createElement('span');
        badge.className = 'lbl-inh-note';
        badge.textContent = 'inherited from folder';
        row.append(badge);
      }
      itemDlgOpts.append(row);
    }
  }

  function openItemDialog(itemPath, title) {
    if (!itemDlg) return;
    editingPath = itemPath;
    editingTitle = title || itemPath;
    if (itemDlgTitle) itemDlgTitle.textContent = 'Labels · ' + editingTitle;
    if (itemDlgStatus) itemDlgStatus.textContent = writable ? '' : 'Read-only volume — labels cannot be edited.';
    if (itemDlgInput) { itemDlgInput.value = ''; itemDlgInput.disabled = !writable; }
    renderItemOptions();
    itemDlg.showModal();
    refreshFromServer().catch(() => {});
  }

  // --- Manage Labels Dialog ---
  function renderManagerList() {
    if (!mgrList) return;
    mgrList.replaceChildren();
    for (const lbl of orderedLabels()) {
      const row = document.createElement('div');
      row.className = 'mgr-lbl-row';
      if (lbl.id === FAVORITES_ID) {
        const strong = document.createElement('strong');
        strong.textContent = '★ Favorites';
        strong.style.flex = '1';
        row.append(strong);
      } else {
        const inp = document.createElement('input');
        inp.value = lbl.name;
        inp.maxLength = 60;
        inp.disabled = !writable;
        inp.setAttribute('aria-label', 'Rename ' + lbl.name);
        const renameBtn = document.createElement('button');
        renameBtn.type = 'button';
        renameBtn.className = 'btn';
        renameBtn.textContent = 'Rename';
        renameBtn.disabled = !writable;
        renameBtn.addEventListener('click', async () => {
          const nextName = inp.value.trim();
          if (!nextName) return;
          if (mgrStatus) mgrStatus.textContent = 'Saving…';
          try {
            await saveFull((d) => {
              const target = d.labels.find((x) => x.id === lbl.id);
              if (target) target.name = nextName;
            });
            if (mgrStatus) mgrStatus.textContent = 'Label renamed.';
          } catch (err) {
            if (mgrStatus) mgrStatus.textContent = err.message;
          }
        });
        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'btn danger';
        delBtn.textContent = 'Delete';
        delBtn.disabled = !writable;
        delBtn.addEventListener('click', async () => {
          if (!window.confirm('Delete label "' + lbl.name + '" from this root?')) return;
          if (mgrStatus) mgrStatus.textContent = 'Saving…';
          try {
            await saveFull((d) => {
              d.labels = d.labels.filter((x) => x.id !== lbl.id);
            });
            if (mgrStatus) mgrStatus.textContent = 'Label deleted.';
          } catch (err) {
            if (mgrStatus) mgrStatus.textContent = err.message;
          }
        });
        row.append(inp, renameBtn, delBtn);
      }
      const cnt = document.createElement('span');
      cnt.className = 'mgr-lbl-cnt';
      cnt.textContent = lbl.items.length + (lbl.items.length === 1 ? ' item' : ' items');
      row.append(cnt);
      mgrList.append(row);
    }
  }

  function openManagerDialog() {
    if (!mgrDlg) return;
    if (mgrStatus) mgrStatus.textContent = writable ? '' : 'Read-only volume — labels cannot be edited.';
    if (mgrNewInput) { mgrNewInput.value = ''; mgrNewInput.disabled = !writable; }
    renderManagerList();
    mgrDlg.showModal();
    refreshFromServer().catch(() => {});
  }

  // --- Wire UI events ---
  if (favOnlyBtn) favOnlyBtn.addEventListener('click', toggleFavoritesFilter);
  if (labelFilterSel) {
    labelFilterSel.addEventListener('change', () => {
      if (labelFilterSel.value) addFilterLabel(labelFilterSel.value);
      labelFilterSel.blur();
    });
  }
  if (openMgrBtn) openMgrBtn.addEventListener('click', openManagerDialog);
  for (const btn of document.querySelectorAll('[data-close-lbl-dlg]')) {
    btn.addEventListener('click', () => {
      const dlg = btn.closest('dialog');
      if (dlg) dlg.close();
    });
  }
  if (mgrNewForm && mgrNewInput) {
    mgrNewForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const name = mgrNewInput.value.trim();
      if (!name || !writable) return;
      if (mgrStatus) mgrStatus.textContent = 'Saving…';
      try {
        await saveFull((d) => {
          const f = foldName(name);
          if (d.labels.some((x) => foldName(x.name) === f)) throw new Error('A label with that name already exists.');
          const id = (typeof crypto !== 'undefined' && crypto.randomUUID) ? crypto.randomUUID() : ('lbl-' + Date.now() + '-' + Math.random().toString(36).slice(2, 8));
          d.labels.push({id, name, items: []});
        });
        mgrNewInput.value = '';
        if (mgrStatus) mgrStatus.textContent = 'Label created.';
      } catch (err) {
        if (mgrStatus) mgrStatus.textContent = err.message;
      }
    });
  }
  if (itemDlgForm && itemDlgInput) {
    itemDlgForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const name = itemDlgInput.value.trim();
      if (!name || !editingPath || !writable) return;
      if (itemDlgStatus) itemDlgStatus.textContent = 'Saving…';
      try {
        await toggleItem(editingPath, null, true, name);
        itemDlgInput.value = '';
        if (itemDlgStatus) itemDlgStatus.textContent = 'Label added.';
      } catch (err) {
        if (itemDlgStatus) itemDlgStatus.textContent = err.message;
      }
    });
  }
  if (mgrExportBtn) {
    mgrExportBtn.addEventListener('click', () => {
      const blob = new Blob([JSON.stringify(data, null, 2) + '\n'], {type: 'application/json'});
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'mediaserve-labels-backup.json';
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
  }
  if (mgrImportInput) {
    mgrImportInput.addEventListener('change', async () => {
      const file = mgrImportInput.files && mgrImportInput.files[0];
      mgrImportInput.value = '';
      if (!file || !writable) return;
      try {
        const parsed = JSON.parse(await file.text());
        if (!parsed || !Array.isArray(parsed.labels)) throw new Error('Invalid backup file.');
        let addedLabels = 0;
        let addedItems = 0;
        await saveFull((d) => {
          for (const inc of parsed.labels) {
            if (!inc || !inc.name || !Array.isArray(inc.items)) continue;
            const f = foldName(inc.name);
            let target = d.labels.find((x) => x.id === inc.id || foldName(x.name) === f);
            if (!target) {
              const id = inc.id && /^[a-zA-Z0-9_-]{1,100}$/.test(inc.id) ? inc.id : ('lbl-' + Date.now() + '-' + Math.random().toString(36).slice(2, 8));
              target = {id, name: String(inc.name).trim(), items: []};
              d.labels.push(target);
              addedLabels++;
            }
            const existing = new Set(target.items);
            for (const p of inc.items) {
              if (typeof p === 'string' && p.startsWith('/') && !existing.has(p)) {
                existing.add(p);
                target.items.push(p);
                addedItems++;
              }
            }
          }
        });
        if (mgrStatus) mgrStatus.textContent = 'Imported ' + addedLabels + ' labels and ' + addedItems + ' assignments.';
      } catch (err) {
        if (mgrStatus) mgrStatus.textContent = err.message || 'Import failed.';
      }
    });
  }

  // --- HTML Render Helpers for List Rows & Grid Cards ---
  function renderPillsHtml(itemPath) {
    const {direct, inherited, fsDirect, fsInherited} = effectiveForPath(itemPath);
    if (!direct.length && !inherited.length && !fsDirect.length && !fsInherited.length) return '';
    const parts = [];
    for (const lid of direct) {
      const lbl = byId.get(lid);
      if (!lbl) continue;
      const cls = lid === FAVORITES_ID ? 'lbl-pill fav' : 'lbl-pill';
      const xBtn = writable
        ? '<button type="button" class="lbl-pill-x" data-unlabel-path="' + escHtml(itemPath) + '" data-unlabel-id="' + escHtml(lid) + '" aria-label="Remove ' + escHtml(lbl.name) + '" title="Remove ' + escHtml(lbl.name) + '">×</button>'
        : '';
      parts.push(
        '<span class="' + cls + '">' +
        '<button type="button" class="lbl-pill-name" data-filter-label="' + escHtml(lid) + '" title="Filter by ' + escHtml(lbl.name) + '">' + (lid === FAVORITES_ID ? '★ ' : '') + escHtml(lbl.name) + '</button>' +
        xBtn + '</span>'
      );
    }
    for (const lid of inherited) {
      const lbl = byId.get(lid);
      if (!lbl) continue;
      parts.push('<button type="button" class="lbl-pill inherited" data-filter-label="' + escHtml(lid) + '" title="Inherited from parent folder · click to filter by ' + escHtml(lbl.name) + '">' + (lid === FAVORITES_ID ? '★ ' : '') + escHtml(lbl.name) + '</button>');
    }
    for (const ft of fsDirect) {
      parts.push('<button type="button" class="lbl-pill fs-tag" data-filter-label="' + escHtml(ft.id) + '" title="macOS Finder tag · click to filter by ' + escHtml(ft.name) + '"><span class="fs-dot c-' + (ft.color || 0) + '"></span>' + escHtml(ft.name) + '</button>');
    }
    for (const ft of fsInherited) {
      parts.push('<button type="button" class="lbl-pill fs-tag inherited" data-filter-label="' + escHtml(ft.id) + '" title="macOS Finder tag (inherited from folder) · click to filter by ' + escHtml(ft.name) + '"><span class="fs-dot c-' + (ft.color || 0) + '"></span>' + escHtml(ft.name) + '</button>');
    }
    return '<div class="item-labels">' + parts.join('') + '</div>';
  }

  const SVG_STAR_EMPTY = '<svg class="act-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>';
  const SVG_STAR_FULL = '<svg class="act-svg" viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>';
  const SVG_TAG = '<svg class="act-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><circle cx="7" cy="7" r="1.5" fill="currentColor" stroke="none"/></svg>';

  function renderRowButtonsHtml(itemPath, title) {
    const fav = isFavorited(itemPath);
    const dirFav = isDirectlyFavorited(itemPath);
    const favTitle = dirFav ? 'Remove from Favorites' : (fav ? 'Favorited via parent folder (click to also favorite directly)' : 'Add to Favorites');
    return (
      '<button type="button" class="fav-act" data-fav-path="' + escHtml(itemPath) + '" aria-pressed="' + (fav ? 'true' : 'false') + '" title="' + escHtml(favTitle) + '">' + (fav ? SVG_STAR_FULL : SVG_STAR_EMPTY) + '</button>' +
      '<button type="button" class="lbl-act" data-lbl-path="' + escHtml(itemPath) + '" data-lbl-title="' + escHtml(title) + '" title="Edit labels">' + SVG_TAG + '</button>'
    );
  }

  syncUi();

  return {
    FAVORITES_ID,
    getOrderedLabels: orderedLabels,
    getLabelById: (id) => byId.get(id) || null,
    registerItemsFinderTags,
    getActiveLabels: () => [...activeLabels],
    getLabelMode: () => labelMode,
    setActiveLabels,
    addFilterLabel,
    removeFilterLabel,
    isWritable: () => writable,
    isFavorited,
    isDirectlyFavorited,
    effectiveForPath,
    parseSearchQuery,
    matchesSearchAst,
    matchesActiveLabelFilter,
    toggleItem,
    openItemDialog,
    openManagerDialog,
    refreshFromServer,
    renderPillsHtml,
    renderRowButtonsHtml,
    syncUi,
  };
};
