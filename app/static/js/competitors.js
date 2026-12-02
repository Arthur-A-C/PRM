/* Web Scraping de Concorrentes. Dados de sites externos são sempre renderizados com textContent;
   fotos só de URLs http(s), carregadas sob demanda e sem enviar referer. */
function cmpSafeImage(url) { return /^https?:\/\//i.test(String(url || '')) ? String(url) : ''; }
function cmpSpecPreview(specs, limit = 3) { return Object.entries(specs || {}).slice(0, limit).map(([k, v]) => `${k}: ${v}`); }
function cmpMixes(selected, items) {
  // Mistura = outro concorrente, ou outra coleta quando as duas seleções vieram de coletas específicas.
  if (!selected.length) return null;
  const comps = new Set(selected.map(p => p.competitor_id)), searches = new Set(selected.map(p => p.search_id || '').filter(Boolean));
  if (items.some(p => !comps.has(p.competitor_id))) return 'concorrente';
  if (searches.size && items.some(p => p.search_id && !searches.has(p.search_id))) return 'coleta';
  return null;
}
function cmpTaskPayload(values, ids) {
  return {product_ids: ids, assignee_user_id: values.assignee_user_id || null, due_date: values.due_date || null,
          no_deadline_accepted: Boolean(values.no_deadline_accepted), priority: values.priority || 'normal',
          objective: (values.objective || '').trim(), notes: (values.notes || '').trim(), mode: values.mode || 'grouped',
          title: (values.title || '').trim()};
}
if (typeof module !== 'undefined') module.exports = {cmpSafeImage, cmpSpecPreview, cmpTaskPayload, cmpMixes};

(() => {
  'use strict';
  if (typeof document === 'undefined') return;
  const root = document.querySelector('[data-cmp-root]'); if (!root) return;
  const q = (sel, scope = root) => scope.querySelector(sel);
  const api = '/api/v1/comercial';
  const csrf = () => document.querySelector('[name=csrf_token]')?.value || '';
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
  let cfg, list = [], current = null, page = 1, selected = new Map(), poll = null, pollTicks = 0, lastTaskProducts = [];

  async function call(path, method = 'GET', body) {
    const response = await fetch(api + path, {method, credentials: 'same-origin', headers: {'X-CSRF-Token': csrf(), ...(body ? {'Content-Type': 'application/json'} : {})}, body: body ? JSON.stringify(body) : undefined});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) { const error = Error(typeof data.detail === 'string' ? data.detail : data.detail?.message || 'Falha ' + response.status); error.status = response.status; error.detail = data.detail; throw error; }
    return data;
  }
  function say(text, tone = 'info') { const box = q('[data-cmp-message]'); box.hidden = !text; box.textContent = text || ''; box.dataset.tone = tone; }
  const when = v => v ? new Date(v).toLocaleString('pt-BR', {day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit'}) : '—';
  const day = v => v ? new Date(v.length === 10 ? v + 'T12:00:00' : v).toLocaleDateString('pt-BR') : '';
  const KIND = {concorrente: 'Concorrente', fornecedor: 'Fornecedor'};
  let kindFilter = '';
  const STATUS = {queued: 'Na fila', running: 'Coletando', completed: 'Concluída', failed: 'Falhou', cancelled: 'Cancelada'};
  function closeAll(dialog) { (window.PRM?.sheet ? window.PRM.sheet.requestClose(dialog) : dialog.close()); }
  root.querySelectorAll('dialog').forEach(d => d.querySelectorAll('[data-cmp-close]').forEach(b => b.addEventListener('click', () => closeAll(d))));

  // ---------------------------------------------------------------------------------------------- concorrentes
  async function loadCompetitors(keep = true) {
    list = (await call('/concorrentes')).items;
    q('[data-cmp-count]').textContent = String(list.length);
    const box = q('[data-cmp-competitors]'); box.replaceChildren();
    if (!list.length) {
      const empty = el('div', null, 'cmp-empty'); empty.append(el('strong', 'Nenhum concorrente cadastrado'), el('p', cfg.manager ? 'Cadastre o site do concorrente e as páginas de catálogo que interessam.' : 'Peça a um gestor para cadastrar o concorrente.'));
      box.append(empty);
    }
    list.filter(c => !kindFilter || (c.kind || 'concorrente') === kindFilter).forEach(c => {
      const card = el('button', null, 'cmp-competitor' + (current?.id === c.id ? ' is-active' : '') + (c.active ? '' : ' is-inactive')); card.type = 'button';
      const top = el('span', null, 'cmp-competitor-top'); top.append(el('strong', c.name), el('span', String(c.products), 'cmp-count-pill'));
      const kind = el('span', KIND[c.kind] || 'Concorrente', 'cmp-kind-pill is-' + (c.kind || 'concorrente')); top.append(kind);
      const status = c.last_search ? `${STATUS[c.last_search.status] || c.last_search.status} · ${when(c.last_search.finished_at || c.last_search.created_at)}` : 'Nenhuma coleta ainda';
      card.append(top, el('small', c.base_url.replace(/^https?:\/\//, '')), el('small', [c.region, c.segment].filter(Boolean).join(' · ') || 'Sem segmento definido'), el('small', status, 'cmp-competitor-status' + (c.running ? ' is-running' : '')));
      card.addEventListener('click', () => openCompetitor(c.id));
      box.append(card);
    });
    if (keep && current) { const fresh = list.find(c => c.id === current.id); if (fresh) { current = {...current, ...fresh}; paintHeader(); } }
  }
  function paintHeader() {
    q('[data-cmp-placeholder]').hidden = true; q('[data-cmp-detail]').hidden = false;
    q('[data-cmp-detail-name]').textContent = current.name;
    q('[data-cmp-detail-region]').textContent = [KIND[current.kind] || 'Concorrente', current.region, current.segment].filter(Boolean).join(' · ');
    const site = q('[data-cmp-detail-site]'); site.textContent = current.base_url; site.href = cmpSafeImage(current.base_url) || '#';
    q('[data-cmp-edit]').hidden = !cfg.manager; const collect = q('[data-cmp-collect]'); collect.hidden = !cfg.manager; collect.disabled = current.running || !current.active;
    collect.textContent = current.running ? 'Coleta em andamento…' : 'Coletar produtos agora';
    const stop = q('[data-cmp-cancel]'); stop.hidden = !(cfg.manager && current.running && current.last_search); stop.disabled = false;
    q('[data-cmp-export]').href = '/exportacoes?conjunto=radar_produtos&concorrente=' + encodeURIComponent(current.id);
    const status = q('[data-cmp-status]'); status.replaceChildren();
    const s = current.last_search;
    if (s) {
      const line = el('div', null, 'cmp-status-line is-' + s.status);
      const live = s.live;
      const counts = live ? `${live.pages} página(s) lida(s) · ${live.products} produto(s) · ${live.discarded} descartada(s) · ${live.errors} erro(s)`
        : `${s.pages} página(s) · ${s.extracted} produto(s) · ${s.discarded || 0} descartada(s) · ${s.errors} erro(s)`;
      line.append(el('strong', `${live || s.status === 'running' || s.status === 'queued' ? 'Coleta atual' : 'Última coleta'}: ${STATUS[s.status] || s.status}`), el('span', `${when(s.created_at)} · ${counts}`));
      status.append(line);
      if (s.status === 'queued') status.append(el('small', 'Aguardando o worker do Radar pegar a coleta (alguns segundos).', 'cmp-limitation'));
      if (live) {
        (live.notes || []).forEach(t => status.append(el('small', t, 'cmp-limitation')));
        if (live.url) status.append(el('small', 'Lendo agora: ' + live.url, 'cmp-limitation cmp-live-url'));
        if (live.at) status.append(el('small', 'Atualizado ' + when(live.at), 'cmp-limitation'));
      } else if (s.status === 'running') status.append(el('small', 'Preparando (robots.txt e sitemap) ou gravando os produtos encontrados…', 'cmp-limitation'));
      (s.notes || []).forEach(t => status.append(el('small', t, 'cmp-limitation')));
      (s.limitations || []).slice(0, 4).forEach(t => status.append(el('small', t, 'cmp-limitation')));
      if (s.error) status.append(el('small', s.error, 'cmp-limitation'));
      if ((s.discard_reasons || []).length || (s.source_errors || []).length) {
        const box = el('details', null, 'cmp-collect-detail');
        box.append(el('summary', 'Por que páginas foram descartadas'));
        (s.discard_reasons || []).forEach(r => {
          const item = el('div', null, 'cmp-reason');
          item.append(el('small', `${r.count} · ${r.reason}`));
          (r.examples || []).forEach(u => item.append(el('small', 'ex.: ' + u, 'cmp-limitation cmp-live-url')));
          box.append(item);
        });
        (s.source_errors || []).forEach(e => box.append(el('small', `Erro: ${e.url || e.source || ''} — ${e.error || ''}`, 'cmp-limitation cmp-live-url')));
        status.append(box);
      }
    } else status.append(el('small', 'Nenhuma coleta ainda. ' + (cfg.manager ? 'Use “Coletar produtos agora”.' : 'Um gestor inicia a coleta.'), 'cmp-limitation'));
    if (current.paused_until) status.append(el('small', 'Fonte em espera até ' + when(current.paused_until) + ' (o site pediu pausa).', 'cmp-limitation'));
    clearInterval(poll); if (current.running) poll = setInterval(async () => { await loadCompetitors(); if (!current.running) { clearInterval(poll); await loadProducts(); say('Coleta concluída.', 'success'); } else if (++pollTicks % 5 === 0) await loadProducts(); }, 6000);
  }
  async function openCompetitor(id) {
    const detail = await call('/concorrentes/' + id); current = detail; page = 1;
    const select = q('[data-cmp-search]'); select.replaceChildren(new Option('Todas as coletas', ''));
    (detail.searches || []).forEach(s => select.add(new Option(`${when(s.created_at)} · ${STATUS[s.status] || s.status} · ${s.extracted} produto(s)`, s.id)));
    paintHeader(); await loadCompetitors(); await loadProducts();
    history.replaceState(null, '', '/concorrentes?concorrente=' + encodeURIComponent(id));
  }

  // -------------------------------------------------------------------------------------------------- produtos
  function correspondence(p) {
    const box = el('div', null, 'cmp-match');
    const tone = {registered: 'is-ok', possible_duplicate: 'is-warn', equivalent: 'is-ok', potential_novelty: 'is-new', undetermined: ''}[p.comparison_status] || '';
    box.append(el('span', p.comparison_label, 'cmp-badge ' + tone));
    if (p.equivalence_label) box.append(el('small', p.equivalence_label));
    if (p.ours?.name) box.append(el('small', 'Nosso: ' + p.ours.name + (p.ours.sku ? ' · ' + p.ours.sku : '')));
    return box;
  }
  function trace(p) {
    const box = el('div', null, 'cmp-trace');
    if (!p.tasks.length && !p.suppliers.length) { box.append(el('small', 'Sem tarefa', 'cmp-muted')); return box; }
    p.tasks.slice(0, 3).forEach(t => { const a = el('a', `${t.open ? '☐' : '☑'} ${t.assignee || 'Sem responsável'}${t.due_date ? ' · ' + day(t.due_date) : ''}`, 'cmp-chip' + (t.open ? '' : ' is-done')); a.href = t.url; a.title = t.title + ' · ' + t.status_label; box.append(a); });
    p.suppliers.slice(0, 3).forEach(s => { const a = el('a', `🏭 ${s.name} · ${s.stage_label}${s.approved_at ? ' ✓' : ''}`, 'cmp-chip is-supplier'); a.href = s.url; box.append(a); });
    return box;
  }
  function photo(p, size = 'cmp-thumb') {
    const src = cmpSafeImage(p.image_url);
    if (!src) return el('span', '—', size + ' is-empty');
    const img = el('img', null, size); img.src = src; img.alt = 'Foto de ' + p.title; img.loading = 'lazy'; img.referrerPolicy = 'no-referrer'; img.decoding = 'async';
    img.onerror = () => img.replaceWith(el('span', '—', size + ' is-empty'));
    return img;
  }
  function selectionBar() {
    const bar = q('[data-cmp-selection]'); bar.hidden = !selected.size; q('[data-cmp-selected]').textContent = String(selected.size);
    const groups = {}; selected.forEach(p => { groups[p.competitor_name || 'Concorrente'] = (groups[p.competitor_name || 'Concorrente'] || 0) + 1; });
    q('[data-cmp-groups]').textContent = Object.keys(groups).length > 1 ? '· ' + Object.entries(groups).map(([n, c]) => `${c} de ${n}`).join(', ') : (selected.size ? '· ' + Object.keys(groups)[0] : '');
    root.querySelectorAll('[data-cmp-pick]').forEach(box => { box.checked = selected.has(box.value); });
    const page = [...root.querySelectorAll('[data-cmp-pick]')]; const all = q('[data-cmp-select-page]');
    if (all) all.checked = page.length > 0 && page.every(b => b.checked);
  }
  function askMix(kind, items) {
    // Seleção de outro concorrente/coleta: nunca mistura sem uma escolha explícita.
    const box = q('[data-cmp-mix]'); box.hidden = false; box.replaceChildren();
    const names = [...new Set([...selected.values()].map(p => p.competitor_name))].join(', ');
    box.append(el('strong', kind === 'concorrente' ? `A seleção já tem produtos de ${names}. Os novos são de ${items[0].competitor_name}.` : 'A seleção já tem produtos de outra coleta deste concorrente.'));
    return new Promise(resolve => {
      const done = value => { box.hidden = true; box.replaceChildren(); resolve(value); };
      const mix = el('button', 'Manter os dois na seleção', 'button-secondary'); mix.type = 'button'; mix.onclick = () => done('mix');
      const swap = el('button', 'Substituir a seleção', 'button-primary'); swap.type = 'button'; swap.onclick = () => done('replace');
      const cancel = el('button', 'Cancelar', 'button-link'); cancel.type = 'button'; cancel.onclick = () => done('cancel');
      box.append(el('span', ' Deseja misturar?'), mix, swap, cancel);
    });
  }
  async function addItems(items) {
    const fresh = items.filter(p => !selected.has(p.id)); if (!fresh.length) return true;
    const kind = cmpMixes([...selected.values()], fresh);
    if (kind) { const choice = await askMix(kind, fresh); if (choice === 'cancel') { selectionBar(); return false; } if (choice === 'replace') selected.clear(); }
    fresh.forEach(p => selected.set(p.id, p)); selectionBar(); return true;
  }
  function filterParams() {
    const params = new URLSearchParams();
    const term = q('[data-cmp-q]').value.trim(); if (term) params.set('q', term);
    if (q('[data-cmp-search]').value) params.set('search_id', q('[data-cmp-search]').value);
    if (q('[data-cmp-only-new]').checked) params.set('only_new', 'true');
    return params;
  }
  async function selectAll() {
    const data = await call(`/concorrentes/${current.id}/produtos/ids?` + filterParams());
    if (await addItems(data.items)) say(data.truncated ? `${data.items.length} de ${data.total} produtos selecionados (limite de ${data.limit} por envio).` : `${data.items.length} produto(s) do filtro atual selecionados.`, data.truncated ? 'info' : 'success');
  }
  async function loadProducts() {
    if (!current) return;
    const params = filterParams(); params.set('page', String(page)); params.set('page_size', '24');
    const body = q('[data-cmp-products]'); body.setAttribute('aria-busy', 'true');
    const data = await call(`/concorrentes/${current.id}/produtos?` + params);
    body.replaceChildren(); body.removeAttribute('aria-busy');
    if (!data.items.length) { const tr = el('tr'); const td = el('td', current.products ? 'Nenhum produto corresponde aos filtros.' : 'Nenhum produto coletado ainda.', 'cmp-empty-row'); td.colSpan = 9; tr.append(td); body.append(tr); }
    data.items.forEach(p => {
      const tr = el('tr');
      const pick = el('input'); pick.type = 'checkbox'; pick.value = p.id; pick.dataset.cmpPick = ''; pick.setAttribute('aria-label', 'Selecionar ' + p.title); pick.checked = selected.has(p.id);
      pick.addEventListener('change', async () => { if (pick.checked) { if (!(await addItems([p]))) pick.checked = false; } else { selected.delete(p.id); selectionBar(); } });
      const c0 = el('td'); c0.append(pick);
      const c1 = el('td'); c1.append(photo(p));
      const c2 = el('td'); const open = el('button', p.title, 'cmp-link'); open.type = 'button'; open.addEventListener('click', () => openProduct(p.id)); c2.append(open);
      if (p.description) c2.append(el('small', p.description.slice(0, 140) + (p.description.length > 140 ? '…' : ''), 'cmp-muted'));
      const c3 = el('td'); [p.brand && 'Marca: ' + p.brand, p.model && 'Modelo: ' + p.model, p.part_number && 'Código: ' + p.part_number].filter(Boolean).forEach(t => c3.append(el('div', t, 'cmp-code')));
      if (!c3.children.length) c3.append(el('small', 'Não informado', 'cmp-muted'));
      const c4 = el('td', p.category || '—');
      const c5 = el('td'); const specs = cmpSpecPreview(p.specifications); specs.forEach(t => c5.append(el('div', t, 'cmp-spec')));
      if (p.specifications_total > specs.length) c5.append(el('small', `+${p.specifications_total - specs.length} especificação(ões)`, 'cmp-muted')); if (!specs.length) c5.append(el('small', '—', 'cmp-muted'));
      const c6 = el('td'); const link = el('a', 'Página original', 'cmp-source'); link.href = cmpSafeImage(p.source_url) || '#'; link.target = '_blank'; link.rel = 'noopener noreferrer'; c6.append(link, el('small', 'Coletado em ' + when(p.collected_at), 'cmp-muted'));
      const c7 = el('td'); c7.append(correspondence(p));
      const c8 = el('td'); c8.append(trace(p));
      tr.append(c0, c1, c2, c3, c4, c5, c6, c7, c8); body.append(tr);
    });
    const nav = q('[data-cmp-pagination]'); nav.replaceChildren(el('span', `${data.total} produto(s) · página ${data.page} de ${data.pages}`));
    if (data.page > 1) { const b = el('button', '← Anterior', 'button-secondary'); b.type = 'button'; b.onclick = () => { page--; loadProducts(); }; nav.append(b); }
    if (data.page < data.pages) { const b = el('button', 'Próxima →', 'button-secondary'); b.type = 'button'; b.onclick = () => { page++; loadProducts(); }; nav.append(b); }
    q('[data-cmp-select-page]').onchange = async event => { if (event.target.checked) { if (!(await addItems(data.items))) event.target.checked = false; } else { data.items.forEach(p => selected.delete(p.id)); selectionBar(); } };
    selectionBar();
  }

  // --------------------------------------------------------------------------------------- detalhe do produto
  async function openProduct(id) {
    const p = await call('/produtos/' + id);
    const dialog = q('[data-cmp-product-dialog]');
    q('[data-cmp-product-title]', dialog).textContent = p.title;
    q('[data-cmp-product-sub]', dialog).textContent = [p.brand, p.model, p.part_number].filter(Boolean).join(' · ');
    const body = q('[data-cmp-product-body]', dialog); body.replaceChildren();
    const top = el('div', null, 'cmp-product-top'); top.append(photo(p, 'cmp-photo'));
    const facts = el('dl', null, 'cmp-facts');
    [['Marca', p.brand], ['Fabricante', p.manufacturer], ['Modelo', p.model], ['Código do fabricante', p.part_number], ['Categoria', p.category],
     ['Preço publicado', p.price != null ? `${p.currency} ${p.price.toLocaleString('pt-BR', {minimumFractionDigits: 2})}` : ''], ['Primeira coleta', when(p.collected_first_at)], ['Última coleta', when(p.collected_at)]]
      .forEach(([k, v]) => { if (!v) return; const d = el('div'); d.append(el('dt', k), el('dd', v)); facts.append(d); });
    top.append(facts); body.append(top);
    if (p.description) body.append(el('p', p.description, 'cmp-description'));
    const match = el('section', null, 'prm-sheet-section'); match.append(el('h3', 'Correspondência com o nosso catálogo'), correspondence(p)); if (p.comparison_justification) match.append(el('p', p.comparison_justification, 'cmp-muted')); body.append(match);
    const specs = el('section', null, 'prm-sheet-section'); specs.append(el('h3', `Especificações (${p.specifications_total})`));
    const dl = el('dl', null, 'cmp-specs'); Object.entries(p.specifications).forEach(([k, v]) => { const d = el('div'); d.append(el('dt', k), el('dd', String(v))); dl.append(d); });
    specs.append(Object.keys(p.specifications).length ? dl : el('p', 'Nenhuma especificação publicada na página.', 'cmp-muted')); body.append(specs);
    const sources = el('section', null, 'prm-sheet-section'); sources.append(el('h3', 'Fontes (concorrentes brasileiros)'));
    const ul = el('ul', null, 'cmp-sources'); p.evidence.forEach(e => { const li = el('li'); const a = el('a', e.competitor + ' — ' + e.url); a.href = cmpSafeImage(e.url) || '#'; a.target = '_blank'; a.rel = 'noopener noreferrer'; li.append(a, el('small', 'Coletado em ' + when(e.last_seen_at), 'cmp-muted')); ul.append(li); });
    sources.append(ul); body.append(sources);
    const flow = el('section', null, 'prm-sheet-section'); flow.append(el('h3', 'Andamento comercial'), trace(p)); body.append(flow);
    q('[data-cmp-product-send]', dialog).onclick = async () => { closeAll(dialog); const tagged = {...p, competitor_id: p.evidence[0]?.source_id || current?.id, competitor_name: p.evidence[0]?.competitor || current?.name, search_id: ''};
      if (await addItems([tagged])) openTask(); };
    dialog.showModal();
  }

  // -------------------------------------------------------------------------------------- envio ao Planner
  function openTask() {
    if (!selected.size) return say('Selecione ao menos um produto.', 'error');
    const dialog = q('[data-cmp-task-dialog]'), form = q('[data-cmp-task-form]', dialog);
    form.reset(); q('[data-cmp-task-error]', dialog).textContent = ''; q('[data-cmp-duplicates]', dialog).hidden = true; q('[data-cmp-task-done]', dialog).hidden = true;
    q('[data-cmp-task-submit]', dialog).hidden = false; q('[data-cmp-task-submit]', dialog).textContent = 'Criar card no Planner';
    const people = form.elements.assignee_user_id; people.replaceChildren(); cfg.users.forEach(u => people.add(new Option(u.name, u.id))); people.value = cfg.user_id;
    people.disabled = !cfg.manager && cfg.users.length <= 1;
    const items = [...selected.values()]; lastTaskProducts = items;
    const names = [...new Set(items.map(p => p.competitor_name || current?.name).filter(Boolean))];
    form.elements.title.value = items.length === 1 ? 'Pesquisar fornecedor internacional: ' + items[0].title : `Pesquisar fornecedores internacionais para ${items.length} produtos de ${names.length === 1 ? names[0] : names.length + ' concorrentes'}`;
    form.elements.title.maxLength = 240;
    q('[data-cmp-task-sub]', dialog).textContent = `${items.length} produto(s) · ${[...new Set(items.flatMap(p => (p.evidence || []).map(e => e.competitor)))].join(', ') || current?.name || ''}`;
    q('[data-cmp-mode]', dialog).hidden = items.length < 2;
    if (items.length > cfg.max_tasks_per_request) form.querySelector('[name=mode][value=per_product]').disabled = true;
    const ul = q('[data-cmp-task-products]', dialog); ul.replaceChildren();
    items.forEach(p => { const li = el('li'); const remove = el('button', '×', 'cmp-remove'); remove.type = 'button'; remove.setAttribute('aria-label', 'Tirar ' + p.title + ' da seleção');
      remove.onclick = () => { selected.delete(p.id); selectionBar(); if (!selected.size) closeAll(dialog); else openTask(); };
      li.append(photo(p, 'cmp-mini'), el('strong', p.title), el('small', [p.competitor_name, p.brand, p.model, p.part_number].filter(Boolean).join(' · ')), remove); ul.append(li); });
    form.onsubmit = event => { event.preventDefault(); submitTask('review'); };
    dialog.showModal();
  }
  async function submitTask(policy) {
    const dialog = q('[data-cmp-task-dialog]'), form = q('[data-cmp-task-form]', dialog), error = q('[data-cmp-task-error]', dialog), submit = q('[data-cmp-task-submit]', dialog);
    const values = Object.fromEntries(new FormData(form)); values.no_deadline_accepted = form.elements.no_deadline_accepted.checked;
    if (form.elements.assignee_user_id.disabled) values.assignee_user_id = cfg.user_id;
    if (!values.due_date && !values.no_deadline_accepted) { error.textContent = 'Informe o prazo ou marque “Criar sem prazo”.'; return; }
    error.textContent = ''; submit.disabled = true; submit.setAttribute('aria-busy', 'true');
    try {
      const result = await call('/planner/tarefas', 'POST', {...cmpTaskPayload(values, [...selected.keys()]), duplicate_policy: policy});
      const done = q('[data-cmp-task-done]', dialog); done.hidden = false; done.replaceChildren(el('strong', `${result.created.length} tarefa(s) criada(s) para ${result.assignee}. A pessoa recebe a notificação no PRM.`));
      const ul = el('ul'); result.created.forEach(t => { const li = el('li'); const a = el('a', t.title); a.href = t.url; li.append(a, el('small', ` · ${t.products} produto(s)`)); ul.append(li); }); done.append(ul);
      if (result.skipped_product_ids.length) done.append(el('p', `${result.skipped_product_ids.length} produto(s) ficaram de fora porque já têm tarefa aberta com esta pessoa.`, 'cmp-muted'));
      q('[data-cmp-duplicates]', dialog).hidden = true; submit.hidden = true;
      selected.clear(); selectionBar(); await loadProducts();
    } catch (problem) {
      if (problem.status === 409 && problem.detail?.duplicates) return showDuplicates(problem.detail);
      error.textContent = problem.message;
    } finally { submit.disabled = false; submit.removeAttribute('aria-busy'); }
  }
  function showDuplicates(detail) {
    const dialog = q('[data-cmp-task-dialog]'), box = q('[data-cmp-duplicates]', dialog);
    box.hidden = false; box.replaceChildren(el('strong', detail.message));
    const names = Object.fromEntries(lastTaskProducts.map(p => [p.id, p.title]));
    const ul = el('ul'); detail.duplicates.forEach(d => { const li = el('li'); const a = el('a', d.title); a.href = d.url; a.target = '_blank'; li.append(a, el('small', ` · ${d.product_ids.map(id => names[id] || 'produto').join(', ')}${d.due_date ? ' · prazo ' + day(d.due_date) : ''}`)); ul.append(li); });
    const actions = el('div', null, 'cmp-dup-actions');
    detail.duplicates.slice(0, 3).forEach(d => { const reuse = el('button', `Reaproveitar “${d.title.slice(0, 50)}${d.title.length > 50 ? '…' : ''}”`, 'button-primary'); reuse.type = 'button';
      reuse.title = 'Acrescenta os produtos selecionados a esta tarefa aberta (sem criar outra)';
      reuse.onclick = async () => { reuse.disabled = true; try { const r = await call(`/tarefas/${d.activity_id}/produtos`, 'POST', {product_ids: [...selected.keys()]});
        const done = q('[data-cmp-task-done]', dialog); done.hidden = false; done.replaceChildren(el('strong', `Tarefa reaproveitada: ${r.added} produto(s) acrescentado(s); ela tem ${r.products} produto(s).`));
        const a = el('a', 'Abrir no Planner'); a.href = r.url; done.append(a); box.hidden = true; q('[data-cmp-task-submit]', dialog).hidden = true; selected.clear(); selectionBar(); await loadProducts();
      } catch (e) { q('[data-cmp-task-error]', dialog).textContent = e.message; reuse.disabled = false; } };
      actions.append(reuse); });
    if (detail.code !== 'all_duplicates') { const skip = el('button', 'Criar só para os produtos sem tarefa', 'button-secondary'); skip.type = 'button'; skip.onclick = () => submitTask('skip'); actions.append(skip); }
    const confirmWrap = el('label', null, 'cmp-check'); const confirmBox = el('input'); confirmBox.type = 'checkbox';
    confirmWrap.append(confirmBox, el('span', 'Confirmo que quero outra tarefa para os mesmos produtos e responsável'));
    const force = el('button', 'Criar outra tarefa', 'button-secondary'); force.type = 'button'; force.disabled = true;
    confirmBox.onchange = () => { force.disabled = !confirmBox.checked; }; force.onclick = () => submitTask('create');
    const back = el('button', 'Revisar seleção', 'button-link'); back.type = 'button'; back.onclick = () => closeAll(dialog);
    actions.append(back); box.append(ul, actions, confirmWrap, force);
  }

  // ---------------------------------------------------------------------------------------- cadastro/coleta
  function openSource(source = null) {
    const dialog = q('[data-cmp-source-dialog]'), form = q('[data-cmp-source-form]', dialog);
    form.reset(); q('[data-cmp-source-error]', dialog).textContent = '';
    q('#cmp-source-title', dialog).textContent = source ? 'Editar site' : 'Cadastrar site';
    if (source) { form.elements.id.value = source.id; form.elements.name.value = source.name; form.elements.base_url.value = source.base_url; form.elements.region.value = source.region || '';
      form.elements.segment.value = source.segment || ''; form.elements.catalog_urls.value = (source.catalog_urls || []).join('\n'); form.elements.rate_limit_seconds.value = source.rate_limit_seconds || 3;
      form.elements.notes.value = source.notes || ''; form.elements.active.checked = source.active; } else form.elements.id.value = '';
    form.querySelectorAll('input[name="kind"]').forEach(r => { r.checked = r.value === ((source && source.kind) || 'concorrente'); });
    form.onsubmit = async event => {
      event.preventDefault(); const v = Object.fromEntries(new FormData(form));
      const payload = {name: v.name.trim(), base_url: v.base_url.trim(), region: v.region.trim() || 'Brasil', segment: v.segment.trim(), notes: v.notes.trim(),
        catalog_urls: v.catalog_urls.split(/\n+/).map(s => s.trim()).filter(Boolean), rate_limit_seconds: Number(v.rate_limit_seconds) || 3, active: form.elements.active.checked, kind: v.kind === 'fornecedor' ? 'fornecedor' : 'concorrente'};
      try { const saved = await call('/concorrentes' + (v.id ? '/' + v.id : ''), v.id ? 'PUT' : 'POST', payload); closeAll(dialog); say(v.id ? 'Cadastro atualizado.' : (payload.kind === 'fornecedor' ? 'Fornecedor' : 'Concorrente') + ' cadastrado. Inicie a coleta quando quiser.', 'success'); await loadCompetitors(); await openCompetitor(saved.id); }
      catch (problem) { q('[data-cmp-source-error]', dialog).textContent = problem.detail?.code === 'exists' ? 'Este site já está cadastrado no Radar' + (problem.detail.competitor ? ' como concorrente.' : ' (como fonte de outro tipo).') : problem.message; }
    };
    dialog.showModal();
  }
  async function collect() {
    const button = q('[data-cmp-collect]'); button.disabled = true;
    // Sem max_products: a coleta lê o site inteiro (todos os produtos publicados), respeitando robots.txt e intervalos.
    try { const s = await call(`/concorrentes/${current.id}/coletas`, 'POST', {}); say(s.created ? `Coleta do site inteiro iniciada. O worker do Radar visita as páginas públicas respeitando os limites do site; sites grandes levam de minutos a horas (máximo ${Math.round((cfg.max_collect_minutes || 480) / 60)} h). Os produtos aparecem enquanto a coleta anda.` : 'Já existe uma coleta igual em andamento.', 'success'); await openCompetitor(current.id); }
    catch (problem) { say(problem.message, 'error'); button.disabled = false; }
  }
  async function stopCollect() {
    const s = current && current.last_search; if (!s) return;
    const button = q('[data-cmp-cancel]'); button.disabled = true;
    try {
      const response = await fetch(`/api/v1/radar/searches/${s.id}/cancel`, {method: 'POST', credentials: 'same-origin', headers: {'X-CSRF-Token': csrf()}});
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw Error(typeof data.detail === 'string' ? data.detail : 'Falha ' + response.status);
      say('Parando a coleta: os produtos já encontrados ficam salvos.', 'success'); await loadCompetitors();
    } catch (problem) { say(problem.message, 'error'); button.disabled = false; }
  }

  async function init() {
    cfg = await call('/config');
    q('[data-cmp-new]').hidden = !cfg.manager; q('[data-cmp-new]').onclick = () => openSource();
    root.querySelectorAll('[data-cmp-kind-filter]').forEach(b => b.addEventListener('click', () => {
      kindFilter = b.dataset.cmpKindFilter; root.querySelectorAll('[data-cmp-kind-filter]').forEach(x => x.classList.toggle('is-active', x === b)); loadCompetitors();
    }));
    q('[data-cmp-edit]').onclick = () => openSource(current); q('[data-cmp-collect]').onclick = collect; q('[data-cmp-cancel]').onclick = stopCollect;
    q('[data-cmp-apply]').onclick = () => { page = 1; loadProducts().catch(e => say(e.message, 'error')); };
    q('[data-cmp-q]').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); q('[data-cmp-apply]').click(); } });
    q('[data-cmp-send]').onclick = openTask; q('[data-cmp-clear]').onclick = () => { selected.clear(); selectionBar(); };
    q('[data-cmp-clear-top]').onclick = () => { selected.clear(); selectionBar(); };
    q('[data-cmp-select-all]').onclick = () => selectAll().catch(e => say(e.message, 'error'));
    await loadCompetitors(false);
    const params = new URLSearchParams(location.search);
    const wanted = params.get('concorrente') || (list.length === 1 ? list[0].id : null);
    if (wanted && list.some(c => c.id === wanted)) await openCompetitor(wanted);
    if (params.get('produto')) await openProduct(params.get('produto')).catch(e => say(e.message, 'error'));
  }
  init().catch(error => say(error.message, 'error'));
})();
