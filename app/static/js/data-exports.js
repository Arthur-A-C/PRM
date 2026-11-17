/* Central de Exportações. A tela só monta o pedido; o backend valida permissões, campos e filtros. */
function expBuildRequest(selection, period, format, zipInner, all) {
  const datasets = Object.entries(selection).filter(([, s]) => s.on).map(([key, s]) => ({key, fields: s.fields, filters: s.filters}));
  const body = {datasets: all ? [] : datasets, all: Boolean(all), format, zip_inner: zipInner};
  if (period.from || period.to) body.period = {...(period.from ? {from: period.from} : {}), ...(period.to ? {to: period.to} : {})};
  return body;
}
function expSize(bytes) { if (!bytes) return ''; const units = ['B', 'KB', 'MB', 'GB']; let n = bytes, i = 0; while (n >= 1024 && i < 3) { n /= 1024; i++; } return `${n.toFixed(i ? 1 : 0)} ${units[i]}`; }
if (typeof module !== 'undefined') module.exports = {expBuildRequest, expSize};

(() => {
  'use strict';
  if (typeof document === 'undefined') return;
  const root = document.querySelector('[data-exp-root]'); if (!root) return;
  const q = s => root.querySelector(s);
  const api = '/api/v1/exportacoes';
  const csrf = () => document.querySelector('[name=csrf_token]')?.value || '';
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
  const STATUS = {queued: 'Na fila', running: 'Gerando', completed: 'Pronto', failed: 'Falhou', expired: 'Expirado'};
  let catalog, selection = {}, poll = null, counts = {};

  async function call(path, method = 'GET', body) {
    const response = await fetch(api + path, {method, credentials: 'same-origin', headers: {'X-CSRF-Token': csrf(), ...(body ? {'Content-Type': 'application/json'} : {})}, body: body ? JSON.stringify(body) : undefined});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw Error(typeof data.detail === 'string' ? data.detail : data.detail?.message || 'Falha ' + response.status);
    return data;
  }
  function say(text, tone = 'info') { const box = q('[data-exp-message]'); box.hidden = !text; box.textContent = text || ''; box.dataset.tone = tone; }
  const when = v => v ? new Date(v).toLocaleString('pt-BR', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'}) : '—';
  const format = () => root.querySelector('[name=exp-format]:checked').value;
  const request = () => expBuildRequest(selection, {from: q('[data-exp-from]').value, to: q('[data-exp-to]').value}, format(), q('[data-exp-zip-inner]').value, q('[data-exp-all-check]').checked);

  function filterControls(d, state) {
    const box = el('div', null, 'exp-filters'); const o = d.options || {};
    const check = (label, key, initial) => { const l = el('label', null, 'cmp-check'); const i = el('input'); i.type = 'checkbox'; i.checked = initial; state.filters[key] = initial; i.onchange = () => { state.filters[key] = i.checked; counts = {}; paintEstimate(); }; l.append(i, el('span', label)); box.append(l); };
    if (o.stage) { const l = el('label', 'Etapa'); const s = el('select'); s.add(new Option('Todas', '')); Object.entries(o.stage).forEach(([k, v]) => s.add(new Option(v, k))); s.onchange = () => { state.filters.stage = s.value; counts = {}; paintEstimate(); }; l.append(s); box.append(l); }
    if (o.include_archived) check('Incluir arquivados', 'include_archived', true);
    if (o.only_interactions) check('Somente interações (sem eventos do sistema)', 'only_interactions', false);
    if (o.status) { const l = el('label', 'Situação'); const s = el('select'); [['', 'Todas'], ['open', 'Abertas'], ['done', 'Concluídas']].forEach(([k, v]) => s.add(new Option(v, k))); s.onchange = () => { state.filters.status = s.value; counts = {}; paintEstimate(); }; l.append(s); box.append(l); }
    if (Array.isArray(o.sources)) {
      if (!o.sources.length) box.append(el('small', 'Nenhuma base publicada nesta organização.', 'cmp-muted'));
      else { const f = el('fieldset'); f.append(el('legend', 'Catálogos (vazio = todos os autorizados)')); state.filters.sources = [];
        o.sources.forEach(src => { const l = el('label', null, 'cmp-check'); const i = el('input'); i.type = 'checkbox'; i.value = src.code; i.onchange = () => { state.filters.sources = i.checked ? [...state.filters.sources, src.code] : state.filters.sources.filter(x => x !== src.code); counts = {}; paintEstimate(); }; l.append(i, el('span', src.name + (src.kind === 'own' ? ' (nosso)' : ''))); f.append(l); });
        box.append(f); }
    }
    if (Array.isArray(o.companies) && o.companies.length) { const f = el('fieldset'); f.append(el('legend', 'Empresas (vazio = todas)')); state.filters.companies = [];
      o.companies.forEach(c => { const l = el('label', null, 'cmp-check'); const i = el('input'); i.type = 'checkbox'; i.value = c.code; i.onchange = () => { state.filters.companies = i.checked ? [...state.filters.companies, c.code] : state.filters.companies.filter(x => x !== c.code); counts = {}; paintEstimate(); }; l.append(i, el('span', c.name)); f.append(l); });
      box.append(f); }
    if (o.problem && typeof o.problem === 'object') { const l = el('label', 'Problema'); const s = el('select'); s.add(new Option('Todos', '')); Object.entries(o.problem).forEach(([k, v]) => s.add(new Option(v, k))); s.onchange = () => { state.filters.problem = s.value; counts = {}; paintEstimate(); }; l.append(s); box.append(l); }
    // Ficha comercial dos fornecedores: BU, país, região, status do relacionamento e grau de importância.
    const pick = (key, label, entries, all) => { const l = el('label', label); const s = el('select'); s.dataset.expFilter = key; s.add(new Option(all, ''));
      entries.forEach(([k, v]) => s.add(new Option(v, k))); s.onchange = () => { state.filters[key] = s.value; counts = {}; paintEstimate(); }; l.append(s); box.append(l); };
    if (o.bu && typeof o.bu === 'object') pick('bu', 'BU direcionada', Object.entries(o.bu), 'Todas');
    if (Array.isArray(o.country_code)) pick('country_code', 'País', o.country_code.map(c => [c.code, c.name]), 'Todos');
    if (Array.isArray(o.region) && o.region.length) pick('region', 'Região', o.region.map(r => [r, r]), 'Todas');
    if (o.relationship_status && typeof o.relationship_status === 'object') pick('relationship_status', 'Status do relacionamento', Object.entries(o.relationship_status), 'Todos');
    if (o.importance && typeof o.importance === 'object') pick('importance', 'Grau de importância', Object.entries(o.importance), 'Todos');
    if (Array.isArray(o.source_id) && o.source_id.length) { const l = el('label', 'Somente de um concorrente'); const s = el('select'); s.dataset.expSource = ''; s.add(new Option('Todas as fontes', '')); o.source_id.forEach(c => s.add(new Option(c.name, c.id))); s.onchange = () => { state.filters.source_id = s.value; counts = {}; paintEstimate(); }; l.append(s); box.append(l); }
    return box;
  }
  function paintDatasets() {
    const host = q('[data-exp-datasets]'); host.replaceChildren();
    const groups = {};
    catalog.datasets.forEach(d => (groups[d.group] = groups[d.group] || []).push(d));
    Object.entries(groups).forEach(([group, items]) => {
      const section = el('section', null, 'exp-group'); section.append(el('h3', group));
      items.forEach(d => {
        const state = selection[d.key] = selection[d.key] || {on: false, fields: d.fields.map(f => f.key), filters: {}};
        const card = el('article', null, 'exp-dataset'); card.dataset.key = d.key;
        const head = el('label', null, 'exp-dataset-head'); const box = el('input'); box.type = 'checkbox'; box.checked = state.on;
        box.onchange = () => { state.on = box.checked; card.classList.toggle('is-on', box.checked); counts = {}; paintEstimate(); };
        const title = el('span'); title.append(el('strong', d.label), el('small', d.description + (d.period ? ` Período: ${d.period.toLowerCase()}.` : '')));
        head.append(box, title, el('span', counts[d.key] != null ? counts[d.key].toLocaleString('pt-BR') + ' linhas' : '', 'exp-count'));
        card.append(head); card.classList.toggle('is-on', state.on);
        const more = el('details', null, 'exp-more'); more.append(el('summary', `Campos (${d.fields.length}) e filtros`));
        const fields = el('div', null, 'exp-fields');
        d.fields.forEach(f => { const l = el('label', null, 'cmp-check'); const i = el('input'); i.type = 'checkbox'; i.checked = state.fields.includes(f.key);
          i.onchange = () => { state.fields = i.checked ? d.fields.map(x => x.key).filter(k => k === f.key || state.fields.includes(k)) : state.fields.filter(k => k !== f.key); }; l.append(i, el('span', f.label)); fields.append(l); });
        more.append(fields, filterControls(d, state)); card.append(more); section.append(card);
      });
      host.append(section);
    });
  }
  function paintEstimate() {
    const box = q('[data-exp-estimate]'); box.replaceChildren();
    const on = q('[data-exp-all-check]').checked ? catalog.datasets.map(d => d.key) : Object.entries(selection).filter(([, s]) => s.on).map(([k]) => k);
    if (!on.length) { box.append(el('small', 'Selecione conjuntos para ver a contagem estimada.')); return; }
    if (!Object.keys(counts).length) { box.append(el('small', `${on.length} conjunto(s) selecionado(s). Use “Estimar linhas” para ver a contagem.`)); return; }
    const total = on.reduce((n, k) => n + (counts[k] || 0), 0);
    box.append(el('strong', `${total.toLocaleString('pt-BR')} linha(s) estimada(s)`));
    on.forEach(k => box.append(el('small', `${catalog.datasets.find(d => d.key === k)?.label}: ${(counts[k] || 0).toLocaleString('pt-BR')}`)));
    root.querySelectorAll('.exp-dataset').forEach(card => { const c = card.querySelector('.exp-count'); if (c) c.textContent = counts[card.dataset.key] != null ? counts[card.dataset.key].toLocaleString('pt-BR') + ' linhas' : ''; });
  }
  async function estimate() { const data = await call('/estimativa', 'POST', request()); counts = data.counts; paintEstimate(); return data; }
  async function create() {
    const button = q('[data-exp-create]'); button.disabled = true;
    try { await estimate(); const job = await call('/jobs', 'POST', request()); say(`Exportação solicitada (${job.datasets.length} conjunto(s)). Ela aparece abaixo; o download libera quando estiver pronta.`, 'success'); await loadJobs(); }
    catch (error) { say(error.message, 'error'); } finally { button.disabled = false; }
  }
  async function loadJobs() {
    const audit = q('[data-exp-audit]').checked;
    const data = await call('/jobs' + (audit ? '?scope=organization' : ''));
    const body = q('[data-exp-jobs]'); body.replaceChildren();
    if (!data.items.length) { const tr = el('tr'); const td = el('td', 'Nenhuma exportação ainda.', 'cmp-empty-row'); td.colSpan = 7; tr.append(td); body.append(tr); }
    data.items.forEach(j => {
      const tr = el('tr');
      const who = el('td'); who.append(el('strong', when(j.created_at)), el('small', (audit ? j.actor + ' · ' : '') + (j.all ? 'Tudo autorizado' : 'Seleção'), 'cmp-muted'));
      const sets = el('td'); sets.append(el('span', j.datasets.map(d => d.label).join(', '))); if (j.period.from || j.period.to) sets.append(el('small', `Período ${j.period.from || '…'} a ${j.period.to || '…'}`, 'cmp-muted'));
      const fmt = el('td', j.format.toUpperCase() + (j.file_size ? ' · ' + expSize(j.file_size) : ''));
      const st = el('td'); st.append(el('span', STATUS[j.status] || j.status, 'cmp-badge is-' + j.status)); if (j.error) st.append(el('small', j.error, 'cmp-muted'));
      if (j.status === 'running' && j.progress.current) st.append(el('small', j.progress.current, 'cmp-muted'));
      const total = j.estimate?.total; const rows = el('td', `${(j.progress.rows || 0).toLocaleString('pt-BR')}${total != null ? ' / ' + total.toLocaleString('pt-BR') : ''}`);
      if (['queued', 'running'].includes(j.status) && total) { const bar = el('progress'); bar.max = total; bar.value = j.progress.rows || 0; rows.append(bar); }
      const exp = el('td', j.status === 'completed' ? when(j.expires_at) : '—');
      const act = el('td', null, 'exp-row-actions');
      if (j.can_download) { const a = el('a', 'Baixar', 'button-primary'); a.href = `${api}/jobs/${j.id}/download`; act.append(a); }
      if (!audit && ['completed', 'failed'].includes(j.status)) { const del = el('button', 'Apagar arquivo', 'button-secondary'); del.type = 'button'; del.onclick = async () => { await call(`/jobs/${j.id}`, 'DELETE'); await loadJobs(); }; act.append(del); }
      if (audit) act.append(el('small', `${j.downloads} download(s)`, 'cmp-muted'));
      tr.append(who, sets, fmt, st, rows, exp, act); body.append(tr);
    });
    clearTimeout(poll); if (data.items.some(j => ['queued', 'running'].includes(j.status))) poll = setTimeout(() => loadJobs().catch(() => {}), 3000);
  }

  async function init() {
    catalog = await call('/catalogo');
    q('[data-exp-retention]').textContent = String(catalog.retention_hours);
    const org = q('[data-exp-org]'); catalog.organizations.forEach(o => org.add(new Option(o.name, o.id)));
    q('[data-exp-all-wrap]').hidden = !catalog.can_export_all; q('[data-exp-audit-wrap]').hidden = !catalog.can_export_all; q('[data-exp-all]').hidden = !catalog.can_export_all;
    const params = new URLSearchParams(location.search);
    if (params.get('conjunto')) { const d = catalog.datasets.find(x => x.key === params.get('conjunto')); if (d) selection[d.key] = {on: true, fields: d.fields.map(f => f.key), filters: {}}; }
    paintDatasets();
    if (params.get('concorrente')) { const s = root.querySelector('[data-exp-source]'); if (s) { s.value = params.get('concorrente'); s.dispatchEvent(new Event('change')); s.closest('details').open = true; } }
    root.querySelectorAll('[name=exp-format]').forEach(r => r.addEventListener('change', () => { q('[data-exp-inner]').hidden = format() !== 'zip'; }));
    q('[data-exp-all-check]').onchange = () => { q('[data-exp-datasets]').classList.toggle('is-disabled', q('[data-exp-all-check]').checked); counts = {}; paintEstimate(); };
    q('[data-exp-all]').onclick = () => { q('[data-exp-all-check]').checked = true; q('[data-exp-all-check]').onchange(); };
    [q('[data-exp-from]'), q('[data-exp-to]')].forEach(i => i.addEventListener('change', () => { counts = {}; paintEstimate(); }));
    q('[data-exp-estimate-btn]').onclick = () => estimate().catch(e => say(e.message, 'error'));
    q('[data-exp-create]').onclick = create; q('[data-exp-refresh]').onclick = () => loadJobs().catch(e => say(e.message, 'error'));
    q('[data-exp-audit]').onchange = () => loadJobs().catch(e => say(e.message, 'error'));
    paintEstimate(); await loadJobs();
  }
  init().catch(error => say(error.message, 'error'));
})();
