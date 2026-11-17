/* Mapa competitivo do Dashboard — presença do nosso catálogo em cada empresa externa (concorrentes e fabricantes).
   Lê somente o JSON embutido (#market-map-data), agregado da execução publicada do Comparador. Nunca grava. */
(() => {
  'use strict';
  const root = document.querySelector('[data-mm]');
  const dataNode = document.getElementById('market-map-data');
  if (!root || !dataNode) return;
  let data;
  try { data = JSON.parse(dataNode.textContent); } catch (_) { return; }
  const $ = (s, scope = root) => scope.querySelector(s);
  const $$ = (s, scope = root) => [...scope.querySelectorAll(s)];

  /* Fora do Dashboard (topo do Comparador de catálogos) não há command-center.js: dica própria, mesmo visual. */
  const host = document.querySelector('[data-mm-host]');
  if (host && !document.getElementById('cc-tooltip')) {
    const tip = document.createElement('div');
    tip.className = 'cc-tooltip'; tip.id = 'cc-tooltip'; tip.setAttribute('role', 'tooltip'); tip.hidden = true;
    const parts = ['strong', 'span', 'small'].map(tag => tip.appendChild(document.createElement(tag)));
    document.body.append(tip);
    const show = target => {
      parts[0].textContent = target.dataset.tipValue || ''; parts[1].textContent = target.dataset.tipTitle || ''; parts[2].textContent = target.dataset.tipNote || '';
      tip.hidden = false;
      const r = target.getBoundingClientRect(), box = tip.getBoundingClientRect();
      const left = Math.min(Math.max(8, r.left + r.width / 2 - box.width / 2), window.innerWidth - box.width - 8);
      const top = r.top - box.height - 8 < 8 ? r.bottom + 8 : r.top - box.height - 8;
      tip.style.transform = `translate(${Math.round(left)}px, ${Math.round(top)}px)`;
    };
    const hide = () => { tip.hidden = true; };
    host.addEventListener('mouseover', e => { const t = e.target.closest?.('[data-tip-title]'); if (t) show(t); else hide(); });
    host.addEventListener('mouseleave', hide);
    host.addEventListener('focusin', e => { if (e.target.matches?.('[data-tip-title]')) show(e.target); });
    host.addEventListener('focusout', hide);
    document.addEventListener('scroll', hide, { passive: true, capture: true });
  }
  const number = new Intl.NumberFormat('pt-BR');
  const decimal = new Intl.NumberFormat('pt-BR', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  const BUCKETS = ['temos', 'lacuna', 'pendente'];
  const LABELS = { temos: 'Temos igual ou equivalente', lacuna: 'Não temos · lacuna', pendente: 'Inconclusivo ou pendente' };
  const PENDING_FAMILY = '(classificação pendente)';
  const sources = Object.fromEntries((data.sources || []).map(s => [s.code, s]));
  const nameOf = code => code === 'all' ? 'Todas as empresas' : (sources[code]?.name || code);
  const ownNames = (data.own_names || []).join(' + ') || 'Grupo';
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  };
  const coverageUrl = (source, extra = {}) => {
    const q = new URLSearchParams({ direction: 'externo' });
    if (source && source !== 'all') q.set('source', source);
    Object.entries(extra).forEach(([k, v]) => v && q.set(k, v));
    return `/comparador/catalogos?${q}#coverage`;
  };

  /* ---------- seleção de empresa (mapa + detalhe) ---------- */
  const familySelect = $('[data-mm-family-source]');
  const picker = $('[data-mm-pick]');
  function pick(code, { syncFamilies = true } = {}) {
    if (picker && picker.value !== code) picker.value = code;
    $$('[data-mm-source]').forEach(r => { const on = r.dataset.mmSource === code; r.classList.toggle('is-active', on); r.setAttribute('aria-pressed', String(on)); });
    $$('[data-mm-detail]').forEach(p => { p.hidden = p.dataset.mmDetail !== code; });
    if (syncFamilies && familySelect && familySelect.value !== code) { familySelect.value = code; renderFamilies(); }
  }
  picker?.addEventListener('change', () => pick(picker.value));
  $$('[data-mm-source]').forEach(r => r.addEventListener('click', () => pick(r.dataset.mmSource === picker?.value ? 'all' : r.dataset.mmSource)));

  /* ---------- composição por família ---------- */
  const panel = $('[data-mm-families]');
  let showAll = false;
  const sumCells = cells => {
    const out = { total: 0, temos: 0, lacuna: 0, pendente: 0, confirmado: 0 };
    cells.forEach(c => { if (c) { out.total += c.total; out.confirmado += c.partes?.temos?.confirmado || 0; BUCKETS.forEach(b => { out[b] += c[b]; }); } });
    return out;
  };
  const cellFor = (family, source) => source === 'all' ? sumCells(Object.values(family.ext || {})) : sumCells([family.ext?.[source]]);
  const totalFor = source => source === 'all' ? (data.all?.total || 0) : (sources[source]?.total || 0);

  function renderFamilies() {
    if (!panel) return;
    const source = familySelect?.value || 'all';
    const show = $('[data-mm-family-show]', panel)?.value || '';
    const sort = $('[data-mm-family-sort]', panel)?.value || 'max';
    const companyTotal = totalFor(source);
    const ownTotal = data.own_total || 0;
    $('[data-mm-family-label]', panel).textContent = nameOf(source);
    const all = (data.families || []).filter(f => f.id !== PENDING_FAMILY).map(f => {
      const cell = cellFor(f, source);
      return { ...f, cell, groupShare: ownTotal ? 100 * f.own / ownTotal : 0, otherShare: companyTotal ? 100 * cell.total / companyTotal : 0,
        appGap: !f.own && cell.total > 0 };
    });
    const appGaps = all.filter(r => r.appGap);
    const appGapProducts = appGaps.reduce((t, r) => t + r.cell.total, 0);
    const pendingFamily = (data.families || []).find(f => f.id === PENDING_FAMILY);
    const unclassified = pendingFamily ? cellFor(pendingFamily, source).total : 0;
    const summary = $('[data-mm-gap-summary]', panel);
    summary.replaceChildren();
    if (appGaps.length) {
      summary.append(el('b', 'mm-badge is-app', `${number.format(appGaps.length)} ${appGaps.length === 1 ? 'lacuna' : 'lacunas'} de aplicação`),
        el('span', '', ` ${nameOf(source)} tem ${number.format(appGapProducts)} produtos (${decimal.format(companyTotal ? 100 * appGapProducts / companyTotal : 0)}% do catálogo) em famílias nas quais não temos nenhum produto.`));
    } else {
      summary.append(el('span', '', `${nameOf(source)}: todas as famílias identificadas têm ao menos um produto nosso.`));
    }
    let rows = all.filter(r => r.own || r.cell.total);
    if (show === 'gap_app') rows = rows.filter(r => r.appGap);
    if (show === 'gap_any') rows = rows.filter(r => r.cell.lacuna > 0);
    if (show === 'shared') rows = rows.filter(r => r.own && r.cell.total);
    const key = { group: r => r.groupShare, rival: r => r.otherShare, gap: r => r.cell.lacuna }[sort] || (r => Math.max(r.groupShare, r.otherShare));
    rows.sort((a, b) => key(b) - key(a) || b.cell.lacuna - a.cell.lacuna || a.label.localeCompare(b.label, 'pt-BR'));
    const totalRows = rows.length;
    if (!showAll) rows = rows.slice(0, 12);
    const scale = Math.max(1, ...rows.map(r => Math.max(r.groupShare, r.otherShare)));
    const chart = $('[data-mm-family-chart]', panel);
    chart.replaceChildren();
    if (!rows.length) chart.append(el('p', 'cc-caption', 'Nenhuma família corresponde ao filtro selecionado.'));
    rows.forEach((row, index) => {
      const item = el('div', 'cc-bf-row mm-bf-row' + (row.appGap ? ' is-app-gap' : ''));
      item.setAttribute('role', 'listitem');
      item.style.setProperty('--i', index);
      item.setAttribute('aria-label', `${row.label}: ${ownNames} ${decimal.format(row.groupShare)}% (${number.format(row.own)} produtos); ${nameOf(source)} ${decimal.format(row.otherShare)}% (${number.format(row.cell.total)} produtos: ${BUCKETS.map(b => `${number.format(row.cell[b])} ${LABELS[b].toLowerCase()}`).join(', ')})${row.appGap ? '; lacuna de aplicação' : ''}`);
      // lado do grupo
      const left = el('div', 'cc-bf-side is-group');
      const bar = el('span', 'cc-bf-bar');
      bar.style.setProperty('--w', (100 * row.groupShare / scale) + '%');
      bar.tabIndex = 0;
      bar.dataset.tipTitle = `${ownNames} · ${row.label}`;
      bar.dataset.tipValue = decimal.format(row.groupShare) + '%';
      bar.dataset.tipNote = `${number.format(row.own)} produtos nossos`;
      if (row.own) left.append(bar);
      left.append(el('span', 'cc-bf-value', row.own ? decimal.format(row.groupShare) + '%' : 'nenhum'));
      // rótulo
      const label = el('div', 'cc-bf-label');
      const link = el('a', 'mm-family-link', row.label);
      link.href = coverageUrl(source, { family: row.id, grupo: row.appGap || row.cell.lacuna ? 'lacuna' : '' });
      label.append(link);
      if (row.appGap) label.append(el('small', 'mm-badge is-app', 'Lacuna de aplicação'));
      else if (row.cell.lacuna) label.append(el('small', 'mm-badge is-part', `${number.format(row.cell.lacuna)} em lacuna`));
      else if (row.own && !row.cell.total) label.append(el('small', 'mm-badge', 'Só nós'));
      // lado da empresa, dividido nas três parcelas
      const right = el('div', 'cc-bf-side is-rival mm-bf-mix');
      const mix = el('span', 'mm-bf-stack');
      mix.style.setProperty('--w', (100 * row.otherShare / scale) + '%');
      [['temos', row.cell.confirmado, 'is-temos', 'Temos · confirmado'], ['temos', row.cell.temos - row.cell.confirmado, 'is-temos is-provavel', 'Temos · provável, a validar'],
       ['lacuna', row.cell.lacuna, 'is-lacuna', LABELS.lacuna], ['pendente', row.cell.pendente, 'is-pendente', LABELS.pendente]].forEach(([, n, cls, title]) => {
        if (!n) return;
        const seg = el('span', 'mm-seg ' + cls);
        seg.style.setProperty('--w', (100 * n / row.cell.total) + '%');
        seg.tabIndex = 0;
        seg.dataset.tipTitle = `${nameOf(source)} · ${row.label} · ${title}`;
        seg.dataset.tipValue = number.format(n);
        seg.dataset.tipNote = `${decimal.format(100 * n / row.cell.total)}% da família`;
        mix.append(seg);
      });
      right.append(mix, el('span', 'cc-bf-value', row.cell.total ? decimal.format(row.otherShare) + '%' : '—'));
      item.append(left, label, right);
      chart.append(item);
    });
    const more = $('[data-mm-family-more]', panel);
    if (more) {
      more.hidden = totalRows <= 12;
      more.setAttribute('aria-expanded', String(showAll));
      more.textContent = showAll ? 'Mostrar as 12 principais' : `Mostrar todas as famílias (${totalRows})`;
    }
    $('[data-mm-family-status]', panel).textContent = `${rows.length} de ${totalRows} famílias · escala até ${decimal.format(scale)}%`
      + (unclassified ? ` · ${number.format(unclassified)} produtos sem família identificada` : '');
  }
  if (panel) {
    familySelect?.addEventListener('change', () => { renderFamilies(); pick(familySelect.value, { syncFamilies: false }); });
    $('[data-mm-family-show]', panel)?.addEventListener('change', renderFamilies);
    $('[data-mm-family-sort]', panel)?.addEventListener('change', renderFamilies);
    $('[data-mm-family-more]', panel)?.addEventListener('click', () => { showAll = !showAll; renderFamilies(); });
  }
  pick('all', { syncFamilies: false });
  renderFamilies();
})();
