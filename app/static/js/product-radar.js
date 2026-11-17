(() => {
  'use strict';
  const root = document.querySelector('[data-radar-root]');
  if (!root) return;
  const api = '/api/v1/radar';
  const csrf = document.querySelector('[name=csrf_token]')?.value || '';
  let config = {}, profile = null, page = 1, poll = null, detailToken = 0, currentSearchId = '';
  // Pesquisa escolhida no histórico: TODAS as abas, indicadores, exportações e o painel de progresso usam só ela.
  let scope = null;
  const scoped = params => { if (scope) params.set('search_id', scope.id); return params; };
  const $ = (s, c = root) => c.querySelector(s);
  const $$ = (s, c = root) => [...c.querySelectorAll(s)];
  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text !== undefined) n.textContent = text; return n; };
  const number = v => new Intl.NumberFormat('pt-BR').format(Number(v) || 0);
  const date = v => v ? new Intl.DateTimeFormat('pt-BR', { dateStyle: 'short', timeStyle: 'short' }).format(new Date(v)) : '—';
  const percent = v => new Intl.NumberFormat('pt-BR', { style: 'percent', maximumFractionDigits: 0 }).format(Number(v) || 0);
  const safeUrl = v => /^https?:\/\//i.test(String(v || '')) ? String(v) : '';
  const statusLabels = { queued: 'Na fila', running: 'Em andamento', completed: 'Concluída', failed: 'Falhou', cancelled: 'Cancelada',
    registered: 'Já cadastrado', possible_duplicate: 'Possível duplicado', equivalent: 'Produto equivalente',
    potential_novelty: 'Potencial novidade', undetermined: 'Não foi possível determinar' };
  const historyLabels = { opportunity_created: 'Oportunidade criada', opportunity_updated: 'Oportunidade atualizada' };
  const segmentLabel = key => (profile?.segments || []).find(s => s.key === key)?.label || '';

  async function request(path = '', options = {}) {
    const response = await fetch(api + path, { credentials: 'same-origin', ...options,
      headers: { 'X-CSRF-Token': csrf, ...(options.body ? { 'Content-Type': 'application/json' } : {}), ...(options.headers || {}) } });
    const type = response.headers.get('content-type') || '';
    const data = type.includes('json') ? await response.json().catch(() => ({})) : await response.text();
    if (!response.ok) throw Error(typeof data?.detail === 'string' ? data.detail : typeof data === 'string' && data ? data : `Erro HTTP ${response.status}`);
    return data;
  }
  function message(text, kind = '') {
    const box = $('[data-radar-message]');
    box.textContent = text; box.className = 'radar-message' + (kind ? ' is-' + kind : ''); box.hidden = !text;
    if (text) setTimeout(() => { if (box.textContent === text) box.hidden = true; }, 8000);
  }
  function show(name) {
    $$('[data-radar-panel]').forEach(n => { n.hidden = n.dataset.radarPanel !== name; n.classList.toggle('is-active', n.dataset.radarPanel === name); });
    $$('.radar-tabs [data-radar-view]').forEach(n => n.classList.toggle('is-active', n.dataset.radarView === name));
    if (name === 'products') loadProducts().catch(e => message(e.message, 'error'));
    if (name === 'opportunities') loadOpportunities().catch(e => message(e.message, 'error'));
    if (name === 'equivalents') loadEquivalents().catch(e => message(e.message, 'error'));
    if (name === 'profile') renderProfile();
  }
  $$('[data-radar-view]').forEach(n => n.addEventListener('click', () => show(n.dataset.radarView)));
  function listItem(title, subtitle, side) {
    const item = el('div', 'radar-list-item'), copy = el('div');
    copy.append(el('strong', '', title), el('small', '', subtitle)); item.append(copy, el('small', '', side)); return item;
  }

  // ------------------------------------------------------------------ visão geral, perfil e provedor
  async function loadOverview() {
    const value = await request('/overview' + (scope ? '?search_id=' + encodeURIComponent(scope.id) : ''));
    const caption = $('[data-radar-metrics-scope]');
    caption.hidden = !scope;
    caption.textContent = scope ? `Indicadores da pesquisa selecionada (${scope.title}): ${number(value.new_products)} novos · ${number(value.new_sources)} com nova fonte · ${number(value.known_products)} já conhecidos. Catálogo e segmentos são do perfil.` : '';
    $('.radar-metrics').classList.toggle('is-scoped', !!scope);
    Object.entries(value).forEach(([k, v]) => { const n = $(`[data-radar-metric="${k}"]`); if (n) n.textContent = Number.isFinite(v) ? number(v) : (v || '—'); });
    $('[data-radar-last]').textContent = value.last_update ? 'Atualizado em ' + date(value.last_update) : 'Sem atualização';
    const note = $('[data-radar-metric-note="equivalents"]');
    if (note) note.textContent = `${number(value.equivalents_confirmed)} confirmados · ${number(value.equivalents_new_brand)} de marcas que não vendemos`;
  }
  function providerText(p) {
    if (!p) return '';
    if (!p.configured) return p.message;
    return `${p.name} configurado · até ${p.max_queries_per_search} consultas por busca · ${number(p.used_today)} de ${number(p.daily_query_limit)} consultas usadas hoje.`;
  }
  async function loadProfile() {
    const data = await request('/profile');
    profile = data.profile; config.search_provider = data.search_provider || config.search_provider;
    const select = $('[data-radar-filter="segment"]'), keep = select.value;
    select.replaceChildren(new Option('Todos', ''));
    (profile?.segments || []).forEach(s => select.append(new Option(s.label, s.key)));
    select.value = keep;
    renderProfile();
  }
  function renderProfile() {
    const box = $('[data-radar-segments]'), summary = $('[data-radar-profile-summary]');
    box.replaceChildren();
    $('[data-radar-profile-refresh]').hidden = !config.manager;
    $('[data-radar-profile-save]').hidden = !config.manager || !profile;
    if (!profile) { summary.textContent = 'Ainda não há catálogo próprio publicado para gerar o perfil de mercado.'; return; }
    summary.textContent = `${number(profile.catalog_items)} produtos do catálogo próprio publicado analisados · ${profile.segments.length} segmentos · gerado em ${date(profile.generated_at)}. Desmarque segmentos que não devem orientar a busca automática.`;
    profile.segments.forEach(seg => {
      const card = el('article', 'radar-segment' + (seg.excluded ? ' is-excluded' : ''));
      const head = el('label', 'radar-segment-head'), check = el('input');
      check.type = 'checkbox'; check.value = seg.key; check.checked = !seg.excluded; check.disabled = !config.manager; check.dataset.radarSegment = '';
      check.addEventListener('change', () => card.classList.toggle('is-excluded', !check.checked));
      head.append(check, el('strong', '', seg.label), el('small', '', `${number(seg.count)} produtos`));
      const facts = el('dl', 'radar-detail-facts');
      [['Tipos de produto', seg.phrases.join(' · ')], ['Características', seg.modifiers.join(', ')],
       ['Atributos técnicos', seg.attributes.slice(0, 5).join(', ')], ['Categorias da loja', seg.categories.slice(0, 2).join(' | ')],
       ['Busca de equivalentes', (seg.equivalence_queries || []).join(' · ')],
       ['Busca de novidades', seg.queries.slice(0, 3).join(' · ')]].forEach(([k, v]) => { if (v) facts.append(el('dt', '', k), el('dd', '', v)); });
      card.append(head, facts); box.append(card);
    });
    $('[data-radar-profile-brands]').textContent = profile.brands.length
      ? 'Marcas/linhas citadas nos títulos do nosso catálogo (não entram nas pesquisas): ' + profile.brands.join(', ') + '.' : '';
  }
  $('[data-radar-profile-refresh]').addEventListener('click', async () => {
    try { const data = await request('/profile/refresh', { method: 'POST' }); profile = data.profile; renderProfile(); message('Perfil atualizado a partir do catálogo publicado.', 'success'); await loadOverview(); }
    catch (e) { message(e.message, 'error'); }
  });
  $('[data-radar-profile-save]').addEventListener('click', async () => {
    const excluded = $$('[data-radar-segment]').filter(x => !x.checked).map(x => x.value);
    try { const data = await request('/profile/exclusions', { method: 'PUT', body: JSON.stringify({ excluded }) }); profile = data.profile; renderProfile(); message('Segmentos da busca automática atualizados.', 'success'); await loadOverview(); }
    catch (e) { message(e.message, 'error'); }
  });

  // ------------------------------------------------------------------ busca automática
  const autoDialog = $('[data-radar-auto-dialog]'), autoForm = $('[data-radar-auto-form]');
  // Seleção obrigatória de segmentos → prévia do planejamento (sem consumir a Brave) → confirmação.
  const seg = { selected: new Set(), filter: '' };
  let currentPlan = null;
  const plainText = v => String(v || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  const segmentChoices = () => (profile?.segments || []).filter(s => !s.excluded);
  // Busca por palavras (prefixo, sem acento): "placa mae" encontra "Placas Mãe Industriais".
  const visibleSegments = () => { const terms = plainText(seg.filter).split(/\s+/).filter(Boolean);
    return segmentChoices().filter(s => { const words = plainText(`${s.label} ${s.group} ${(s.categories || []).join(' ')}`).split(/[^a-z0-9]+/);
      return terms.every(t => words.some(w => w.startsWith(t))); }); };
  function autoStep(n) {
    $$('[data-radar-step]', autoForm).forEach(x => { x.hidden = x.dataset.radarStep !== String(n); });
    $$('[data-radar-step-label]', autoForm).forEach(x => x.classList.toggle('is-current', x.dataset.radarStepLabel === String(n)));
  }
  function blockedReason() {
    const provider = config.search_provider;
    if (!config.manager) return 'Somente gestores iniciam pesquisas.';
    if (!provider?.configured) return provider?.message || 'Busca automática indisponível.';
    if (!profile) return 'Ainda não há catálogo próprio publicado.';
    return '';
  }
  function updateSegmentCount() {
    const total = segmentChoices().length, n = seg.selected.size;
    $('[data-radar-seg-count]').textContent = `${n} de ${total} ${n === 1 ? 'segmento selecionado' : 'segmentos selecionados'}`;
    // A prévia não consome a Brave: fica disponível mesmo sem provedor configurado (o início é que é bloqueado).
    const reason = !config.manager ? 'Somente gestores iniciam pesquisas.' : !profile ? 'Ainda não há catálogo próprio publicado.' : '';
    const button = $('[data-radar-plan-open]');
    button.disabled = !n || !!reason; button.title = reason || (!n ? 'Selecione ao menos um segmento.' : '');
    if (n) $('[data-radar-seg-error]').hidden = true;
  }
  function renderSegmentPicker() {
    const box = $('[data-radar-auto-segments]'); box.replaceChildren();
    const term = plainText(seg.filter), groups = new Map();
    visibleSegments().forEach(s => { if (!groups.has(s.group || 'Outros')) groups.set(s.group || 'Outros', []); groups.get(s.group || 'Outros').push(s); });
    if (!groups.size) { box.append(el('p', 'radar-empty', term ? `Nenhum segmento encontrado para “${seg.filter}”.` : 'Nenhum segmento ativo no perfil de mercado.')); return; }
    [...groups.entries()].sort((a, b) => b[1].reduce((t, s) => t + s.count, 0) - a[1].reduce((t, s) => t + s.count, 0)).forEach(([name, items]) => {
      const group = el('section', 'radar-segment-group'), list = el('div', 'radar-segment-list');
      group.append(el('h5', '', name));
      items.sort((a, b) => b.count - a.count).forEach(s => {
        const option = el('label', 'radar-segment-option'), input = el('input'), text = el('span', 'radar-segment-text');
        input.type = 'checkbox'; input.name = 'segments'; input.value = s.key; input.checked = seg.selected.has(s.key);
        input.addEventListener('change', () => { input.checked ? seg.selected.add(s.key) : seg.selected.delete(s.key); currentPlan = null; updateSegmentCount(); });
        text.append(el('strong', '', s.label), el('small', '', `${number(s.count)} ${s.count === 1 ? 'produto' : 'produtos'} no catálogo`));
        if (!s.equivalence_ready) { const tag = el('span', 'radar-segment-tag', 'sem perfil de equivalência'); tag.title = 'Sem arquétipo técnico: as consultas usam o tipo de produto do segmento.'; text.append(tag); }
        option.append(input, text);
        list.append(option);
      });
      group.append(list); box.append(group);
    });
  }
  function openAuto() {
    const provider = config.search_provider, reason = blockedReason();
    $('[data-radar-auto-provider]').textContent = providerText(provider);
    seg.selected = new Set(); seg.filter = ''; currentPlan = null;        // a seleção é obrigatória a cada nova pesquisa
    $('[data-radar-seg-search]').value = '';
    const perSearch = config.max_queries_per_search || provider?.max_queries_per_search || 8;
    autoForm.max_queries.max = perSearch; autoForm.max_queries.value = perSearch;
    $('[data-radar-queries-hint]').textContent = provider?.configured
      ? `Até ${perSearch} por pesquisa · ${number(Math.max(0, (provider.daily_query_limit || 0) - (provider.used_today || 0)))} disponíveis hoje` : '';
    autoForm.max_products.max = config.max_products || 50; autoForm.max_products.value = config.max_products || 50;
    renderSegmentPicker(); updateSegmentCount(); autoStep(1);
    $('[data-radar-auto-submit]').title = reason;
    autoDialog.showModal();
  }
  $('[data-radar-auto-open]').addEventListener('click', openAuto);
  $('[data-radar-seg-search]').addEventListener('input', event => { seg.filter = event.target.value; renderSegmentPicker(); });
  $('[data-radar-seg-all]').addEventListener('click', () => {
    visibleSegments().forEach(s => seg.selected.add(s.key));          // os visíveis (respeita a busca)
    currentPlan = null; renderSegmentPicker(); updateSegmentCount();
  });
  $('[data-radar-seg-none]').addEventListener('click', () => { seg.selected.clear(); currentPlan = null; renderSegmentPicker(); updateSegmentCount(); });
  const planBody = () => ({ segments: [...seg.selected], strategy: autoForm.strategy.value || 'mixed',
    max_queries: Number(autoForm.max_queries.value) || undefined, max_products: Number(autoForm.max_products.value) || 50 });
  function renderPlan(p) {
    const box = $('[data-radar-plan]'); box.replaceChildren();
    const facts = el('dl', 'radar-plan-facts');
    const covered = p.segments.filter(s => s.queries);
    [['Segmentos selecionados', p.segments.map(s => s.label).join(', ')], ['Objetivo', p.strategy_label],
     ['Consultas planejadas', `${number(p.total)} de ${number(p.requested)} solicitadas`],
     ['Distribuição', covered.map(s => `${s.label}: ${s.queries}`).join(' · ') || '—'],
     ['Quantidade máxima de produtos', number(p.max_products)],
     ['Consumo estimado da Brave', `${number(p.total)} ${p.total === 1 ? 'request' : 'requests'} (≈ US$ ${Number(p.estimated_cost_usd || 0).toFixed(3).replace('.', ',')})`],
     ['Limite diário restante', `${number(p.remaining_today)} de ${number(p.daily_limit)} hoje · após esta pesquisa: ${number(p.remaining_after)}`]]
      .forEach(([k, v]) => { const row = el('div'); row.append(el('dt', '', k), el('dd', '', v)); facts.append(row); });
    const wrap = el('div', 'radar-attr-wrap'), table = el('table', 'radar-attr-table radar-plan-table'), thead = el('thead'), tbody = el('tbody'), head = el('tr');
    ['Segmento', 'Consultas', 'Equivalência', 'Novidades', 'Consultas que serão feitas'].forEach(h => { const th = el('th', '', h); th.scope = 'col'; head.append(th); });
    thead.append(head);
    p.segments.forEach(s => {
      const row = el('tr', s.queries ? '' : 'is-uncovered'), name = el('th', '', s.label); name.scope = 'row';
      const examples = el('td', '', s.queries ? s.examples.join(' · ') : 'Sem consulta nesta pesquisa');
      if (s.fallback && s.queries) examples.append(el('small', 'radar-plan-note', ' (sem perfil de equivalência: consultas pelo tipo de produto)'));
      row.append(name, el('td', '', String(s.queries)), el('td', '', String(s.equivalence)), el('td', '', String(s.discovery)), examples);
      tbody.append(row);
    });
    const total = el('tr', 'radar-plan-total'), label = el('th', '', 'Total'); label.scope = 'row';
    total.append(label, el('td', '', `${p.total} ${p.total === 1 ? 'request' : 'requests'}`), el('td', '', String(p.segments.reduce((t, s) => t + s.equivalence, 0))),
      el('td', '', String(p.segments.reduce((t, s) => t + s.discovery, 0))), el('td', '', ''));
    tbody.append(total); table.append(thead, tbody); wrap.append(table);
    box.append(facts, wrap);
    if ((p.warnings || []).length) { const list = el('ul', 'radar-plan-warnings'); p.warnings.forEach(w => list.append(el('li', '', w))); box.append(list); }
    const ack = $('[data-radar-plan-ack]'); ack.hidden = !p.requires_confirmation; $('[data-radar-plan-ack-input]').checked = false;
    syncStart();
  }
  function syncStart() {
    const p = currentPlan, submit = $('[data-radar-auto-submit]'), reason = blockedReason();
    submit.disabled = !p || !p.can_start || !!reason || (p.requires_confirmation && !$('[data-radar-plan-ack-input]').checked);
    submit.title = reason || (!p?.can_start ? 'Não há consultas disponíveis para este planejamento.' : '');
  }
  $('[data-radar-plan-ack-input]').addEventListener('change', syncStart);
  async function reviewPlan() {
    if (!seg.selected.size) { $('[data-radar-seg-error]').hidden = false; return; }
    try { currentPlan = await request('/searches/plan', { method: 'POST', body: JSON.stringify(planBody()) }); renderPlan(currentPlan); autoStep(2); }
    catch (e) { message(e.message, 'error'); }
  }
  $('[data-radar-plan-open]').addEventListener('click', reviewPlan);
  $('[data-radar-plan-back]').addEventListener('click', () => { currentPlan = null; autoStep(1); });
  autoForm.addEventListener('submit', async event => {
    event.preventDefault();
    if (!currentPlan) { await reviewPlan(); return; }
    try {
      const data = await request('/searches', { method: 'POST', body: JSON.stringify({ mode: 'auto', region: 'Brasil', use_ai: false, ...planBody(),
        plan_id: currentPlan.plan_id, confirm_uncovered: !!$('[data-radar-plan-ack-input]').checked }) });
      autoDialog.close(); currentSearchId = data.id;
      message(data.created ? 'Pesquisa iniciada com o planejamento confirmado.' : 'Uma pesquisa idêntica já está na fila.', 'success');
      await loadSearches();
    } catch (e) {
      message(e.message, 'error');
      if (/planejamento mudou/i.test(e.message)) await reviewPlan();      // mostra o plano atualizado para nova confirmação
    }
  });
  const searchSegments = criteria => {
    const labels = Object.values(criteria?.segment_labels || {});
    return labels.length ? labels.join(', ') : 'todos os segmentos (pesquisa anterior à seleção)';
  };

  function renderProgress(search) {
    const panel = $('[data-radar-progress]');
    if (!search || (search.criteria || {}).mode !== 'auto') { panel.hidden = true; return; }
    panel.hidden = false;
    const m = search.metrics || {}, running = ['queued', 'running'].includes(search.status);
    const order = (config.phases || []).map(p => p[0]);
    const current = search.status === 'completed' ? 'done' : (m.phase || 'queued');
    $('[data-radar-progress-title]').textContent = running ? 'Em andamento' : `${statusLabels[search.status] || search.status} · ${date(search.finished_at)}`;
    const list = $('[data-radar-phases]'); list.replaceChildren();
    (config.phases || []).forEach(([key, label]) => {
      const idx = order.indexOf(key), cur = order.indexOf(current);
      const state = search.status === 'completed' || idx < cur ? 'is-done' : idx === cur && running ? 'is-current' : '';
      list.append(el('li', state, label));
    });
    const counts = $('[data-radar-progress-counts]'); counts.replaceChildren();
    [['Produtos do catálogo', m.catalog_items], ['Segmentos', m.segments], ['Consultas', m.queries_planned ? `${m.queries || 0}/${m.queries_planned}` : m.queries],
     ['Resultados', m.results], ['Sites', m.sites_found], ['Páginas lidas', m.pages], ['Produtos extraídos', m.extracted],
     ['Segmentos pesquisados', (search.criteria.segments || []).length || undefined],
     ['Fora dos segmentos (descartados)', m.out_of_scope_discarded], ['Segmento a confirmar', m.scope_ambiguous],
     ['Novos nesta pesquisa', m.new_products], ['Nova fonte encontrada', m.new_sources], ['Já conhecidos', m.known_products],
     ['Páginas já vistas (deixadas por último)', m.known_urls_deferred],
     ['Consultas de equivalência', m.equivalence_queries], ['Equivalentes confirmados', m.equivalents_confirmed],
     ['Possíveis equivalentes', m.equivalents_possible],
     ['Potenciais novidades (só os novos)', m.novelties], ['Fora do Brasil (descartados)', m.foreign_discarded], ['Erros', m.errors]]
      .forEach(([k, v]) => { if (v !== undefined && v !== null && v !== '') { const b = el('div'); b.append(el('strong', '', typeof v === 'number' ? number(v) : String(v)), el('span', '', k)); counts.append(b); } });
    const notes = $('[data-radar-progress-notes]'); notes.replaceChildren();
    if (search.error) notes.append(el('li', 'is-error', search.error));
    const distribution = ((search.criteria || {}).plan || {}).distribution || [];
    notes.append(el('li', '', 'Segmentos: ' + (distribution.length
      ? distribution.map(d => `${d.label} (${d.queries} ${d.queries === 1 ? 'consulta' : 'consultas'})`).join(' · ') : searchSegments(search.criteria))));
    [...new Set(m.limitations || [])].slice(-5).forEach(t => notes.append(el('li', '', t)));
    const cancel = $('[data-radar-progress-cancel]'); cancel.hidden = !(running && config.manager); cancel.onclick = () => cancelSearch(search.id);
  }
  async function cancelSearch(id) {
    try { await request(`/searches/${id}/cancel`, { method: 'POST' }); message('Cancelamento solicitado.', 'success'); await loadSearches(); }
    catch (e) { message(e.message, 'error'); }
  }

  const catalogTitle = search => 'Catálogo completo · ' + (Object.keys((search.metrics || {}).catalog || {}).join(', ') || 'fabricante');
  const searchTitle = search => (search.criteria || {}).mode === 'auto' ? searchSegments(search.criteria)
    : (search.criteria || {}).full_catalog ? catalogTitle(search)
    : Object.values(search.criteria || {}).filter(v => typeof v === 'string' && v && v !== 'Brasil').slice(0, 3).join(' · ') || 'Sites específicos';
  function renderScope() {
    const bar = $('[data-radar-scope]'); bar.hidden = !scope;
    if (!scope) return;
    $('[data-radar-scope-title]').textContent = 'Resultados da pesquisa: ' + scope.title;
    const s = scope.search || {}, m = s.metrics || {};
    $('[data-radar-scope-meta]').textContent = [date(s.created_at), statusLabels[s.status] || s.status, m.queries !== undefined ? `${number(m.queries)} consultas` : '']
      .filter(Boolean).join(' · ');
  }
  const activeView = () => $$('.radar-tabs [data-radar-view]').find(n => n.classList.contains('is-active'))?.dataset.radarView || 'overview';
  async function reloadScoped() {
    page = 1; eqPage = 1; renderScope(); updateExports();
    const view = activeView();
    await Promise.all([loadOverview(), loadSearches(),
      view === 'products' ? loadProducts() : view === 'equivalents' ? loadEquivalents() : view === 'opportunities' ? loadOpportunities() : null]);
  }
  function selectSearch(search) {
    scope = { id: search.id, title: searchTitle(search), search }; currentSearchId = search.id;
    renderProgress(search); show('products'); reloadScoped().catch(e => message(e.message, 'error'));
  }
  $('[data-radar-scope-clear]').addEventListener('click', () => { scope = null; currentSearchId = ''; reloadScoped().catch(e => message(e.message, 'error')); });

  async function loadSearches() {
    const data = await request('/searches?limit=12'), box = $('[data-radar-searches]');
    box.replaceChildren(); let active = false;
    if (!data.items.length) box.append(el('div', 'radar-empty', 'Nenhuma pesquisa executada. Clique em “Buscar novos produtos automaticamente”.'));
    data.items.forEach(search => {
      const running = ['queued', 'running'].includes(search.status); active ||= running;
      const m = search.metrics || {}, auto = (search.criteria || {}).mode === 'auto';
      const title = auto ? 'Busca automática · ' + searchSegments(search.criteria) : searchTitle(search);
      const catalog = Object.values(m.catalog || {});
      const sum = key => catalog.reduce((total, c) => total + (Number(c[key]) || 0), 0);
      const equivalents = (m.equivalents_confirmed || 0) + (m.equivalents_possible || 0);
      const fresh = m.new_products !== undefined ? ` (${m.new_products} novos · ${m.new_sources || 0} com nova fonte · ${m.known_products || 0} já conhecidos)` : '';
      const detail = auto ? `${m.queries || 0} consultas · ${m.sites_found || 0} sites · ${m.extracted || 0} produtos${fresh} · ${equivalents} equivalentes · ${m.novelties || 0} novidades · ${m.errors || 0} erros`
        : catalog.length ? `${number(sum('paginas_processadas'))} páginas · ${number(sum('produtos_encontrados'))} encontrados · ${number(sum('produtos_unicos'))} únicos · ${number(sum('duplicidades_descartadas'))} duplicidades descartadas · ${m.errors || 0} erros`
        : `${m.pages || 0} páginas · ${m.extracted || 0} produtos · ${m.discarded || 0} descartados · ${m.errors || 0} erros`;
      const item = listItem(title, `${detail} · ${date(search.created_at)}`, statusLabels[search.status] || search.status);
      const selected = scope?.id === search.id;
      item.classList.toggle('is-selected', selected); item.tabIndex = 0; item.setAttribute('role', 'button');
      item.setAttribute('aria-pressed', selected ? 'true' : 'false');
      if (selected) scope = { ...scope, search, title: searchTitle(search) };
      item.addEventListener('click', () => selectSearch(search));
      item.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); selectSearch(search); } });
      if (running && config.manager) {
        const cancel = el('button', 'button-secondary', 'Cancelar'); cancel.type = 'button';
        cancel.addEventListener('click', event => { event.stopPropagation(); cancelSearch(search.id); }); item.append(cancel);
      }
      box.append(item);
    });
    const focus = data.items.find(s => s.id === currentSearchId) || data.items.find(s => (s.criteria || {}).mode === 'auto' && ['queued', 'running'].includes(s.status))
      || data.items.find(s => (s.criteria || {}).mode === 'auto');
    renderProgress(focus);
    if (scope) renderScope();
    if (active && !poll) poll = setInterval(() => Promise.all([loadSearches(), loadOverview()]).catch(() => {}), 4000);
    if (!active && poll) { clearInterval(poll); poll = null; loadOverview().catch(() => {}); }
  }

  // ------------------------------------------------------------------ fontes (modo secundário)
  async function loadSources() {
    const data = await request('/sources'), box = $('[data-radar-sources]'), found = $('[data-radar-discovered]'), options = $('[data-radar-source-options]');
    box.replaceChildren(); found.replaceChildren(); options.replaceChildren();
    // Fabricantes com catálogo completo ficam no próprio painel (não entram na pesquisa por palavra-chave).
    const manual = data.items.filter(s => s.source_type !== 'discovered' && !(s.config || {}).catalog_adapter),
      discovered = data.items.filter(s => s.source_type === 'discovered');
    if (!manual.length) { box.append(el('div', 'radar-empty', 'Nenhum site cadastrado. Isso não impede a busca automática.')); options.append(el('span', '', 'Nenhum site cadastrado.')); }
    manual.forEach(source => {
      box.append(listItem(source.name, source.base_url, source.active ? 'Ativa' : 'Pausada'));
      const label = el('label'), input = el('input'); input.type = 'checkbox'; input.name = 'source_id'; input.value = source.id;
      input.checked = source.active; input.disabled = !source.active; label.append(input, document.createTextNode(' ' + source.name)); options.append(label);
    });
    if (!discovered.length) found.append(el('div', 'radar-empty', 'Os sites encontrados pela busca automática aparecem aqui.'));
    discovered.slice(0, 60).forEach(s => found.append(listItem(s.name, s.base_url, s.last_checked_at ? 'Lido em ' + date(s.last_checked_at) : 'Descoberto')));
  }
  // ------------------------------------------------------------------ catálogo completo de fabricantes
  async function loadManufacturers() {
    const data = await request('/manufacturers'), box = $('[data-radar-manufacturers]');
    if (!box) return;
    box.replaceChildren();
    $('[data-radar-manufacturers-limit]').textContent = `Até ${number(data.max_products)} produtos e ${number(data.max_pages)} páginas por coleta.`;
    data.items.forEach(item => {
      const row = listItem(item.name, `${item.description} · ${item.base_url}`, item.source
        ? (item.source.active ? (item.source.last_checked_at ? 'Coletado em ' + date(item.source.last_checked_at) : 'Fonte ativa') : 'Fonte pausada')
        : 'Não cadastrado');
      const action = el('button', item.source ? '' : 'button-secondary', item.source ? 'Coletar catálogo completo' : 'Cadastrar fabricante');
      action.type = 'button'; action.disabled = !config.manager;
      action.addEventListener('click', async event => {
        event.stopPropagation(); action.disabled = true;
        try {
          if (!item.source || !item.source.active) { await request(`/manufacturers/${item.code}/source`, { method: 'POST', body: '{}' }); }
          if (item.source) {
            const search = await request('/searches', { method: 'POST', body: JSON.stringify({ mode: 'sites', full_catalog: true, region: 'Global',
              max_products: 50, source_ids: [item.source.id] }) });
            currentSearchId = search.id;
            message(search.created ? `Coleta do catálogo ${item.name} adicionada à fila.` : 'Esta coleta já está em andamento.', 'success');
            show('overview'); await loadSearches();
          } else { message(`${item.name} cadastrado. Clique em “Coletar catálogo completo”.`, 'success'); }
          await Promise.all([loadManufacturers(), loadSources()]);
        } catch (e) { message(e.message, 'error'); } finally { action.disabled = !config.manager; }
      });
      row.append(action);
      // Coleta ≠ publicação: os produtos coletados só entram no catálogo depois de prévia e confirmação.
      if (item.source && config.manager && window.PRMCatalogPublish) {
        const publish = el('button', 'button-secondary', 'Publicar produtos no catálogo'); publish.type = 'button';
        publish.addEventListener('click', event => { event.stopPropagation(); window.PRMCatalogPublish.open(item, message); });
        const file = el('a', 'button-secondary', 'Arquivo para o Comparador'); file.href = `/api/v1/radar/manufacturers/${encodeURIComponent(item.code)}/catalogo-comparador.csv`;
        file.title = 'Entrada do Comparador de catálogos (formato prm-catalogo-fabricante-1)';
        row.append(publish, file);
      }
      box.append(row);
    });
  }
  $('[data-radar-source-form]').addEventListener('submit', async event => {
    event.preventDefault(); const f = new FormData(event.currentTarget);
    try {
      await request('/sources', { method: 'POST', body: JSON.stringify({ name: f.get('name'), base_url: f.get('base_url'), region: f.get('region'),
        rate_limit_seconds: Number(f.get('rate_limit_seconds')), active: true,
        seed_urls: String(f.get('seed_urls') || '').split(/\r?\n/).map(x => x.trim()).filter(Boolean), sitemap_url: '' }) });
      event.currentTarget.reset(); message('Fonte cadastrada.', 'success'); await loadSources();
    } catch (e) { message(e.message, 'error'); }
  });
  $('[data-radar-search-form]').addEventListener('submit', async event => {
    event.preventDefault(); const f = new FormData(event.currentTarget), sources = $$('input[name=source_id]:checked', $('[data-radar-source-options]')).map(x => x.value);
    try {
      const data = await request('/searches', { method: 'POST', body: JSON.stringify({ mode: 'sites', keyword: f.get('keyword'), brand: f.get('brand'),
        region: f.get('region'), max_products: Number(f.get('max_products')), source_ids: sources }) });
      currentSearchId = data.id; message(data.created ? 'Pesquisa adicionada à fila.' : 'Uma pesquisa idêntica já está em andamento.', 'success');
      show('overview'); await loadSearches();
    } catch (e) { message(e.message, 'error'); }
  });
  $('[data-radar-refresh]').addEventListener('click', () => Promise.all([loadOverview(), loadSearches()]).catch(e => message(e.message, 'error')));

  // ------------------------------------------------------------------ produtos e oportunidades
  // Ícone discreto (SVG estático, sem foto fictícia) para produto sem imagem pública ou imagem que não carregou.
  function photoIcon(label) {
    const box = el('span', 'radar-thumb-empty'); box.title = label; box.setAttribute('role', 'img'); box.setAttribute('aria-label', label);
    const ns = 'http://www.w3.org/2000/svg', svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24'); svg.setAttribute('aria-hidden', 'true');
    [['rect', { x: 3, y: 4, width: 18, height: 16, rx: 2.5 }], ['circle', { cx: 9, cy: 10, r: 1.8 }], ['path', { d: 'M4 18l5.2-5.2 3.6 3.6 2.7-2.7L20 18' }]]
      .forEach(([tag, attrs]) => { const n = document.createElementNS(ns, tag); Object.entries(attrs).forEach(([k, v]) => n.setAttribute(k, v)); svg.append(n); });
    box.append(svg); return box;
  }
  function productThumb(product, cls = 'radar-card-thumb') {
    const frame = el('figure', cls);
    if (safeUrl(product.image_url)) {
      const img = el('img'); img.src = product.image_url; img.alt = product.title ? `Foto: ${product.title}` : ''; img.loading = 'lazy';
      img.decoding = 'async'; img.referrerPolicy = 'no-referrer';
      img.onerror = () => frame.replaceChildren(photoIcon('Imagem indisponível')); frame.append(img);
    } else frame.append(photoIcon('Sem foto pública'));
    return frame;
  }
  // "Novo nesta pesquisa" / "Já conhecido" / "Nova fonte encontrada": situação do produto na pesquisa exibida
  // (filtrada pelo histórico) ou na mais recente que o encontrou.
  function discoveryBadge(product) {
    if (!product.discovery_state) return null;
    const badge = el('span', 'radar-badge discovery-' + product.discovery_state, product.discovery_label);
    const when = product.discovery_seen_at ? date(product.discovery_seen_at) : '';
    badge.title = product.discovery_state === 'new_source'
      ? `Já conhecido; nesta pesquisa apareceu também em: ${(product.discovery_new_sources || []).join(', ')}`
      : product.discovery_state === 'known' ? `Encontrado antes, nas mesmas fontes${when ? ' · visto de novo em ' + when : ''}`
      : `Primeira vez que o Radar encontrou este produto${when ? ' · ' + when : ''}`;
    return badge;
  }
  function productCard(product) {
    const card = el('article', 'radar-card'), head = el('header', 'radar-card-head'), heading = el('div', 'radar-card-heading');
    const badges = el('div', 'radar-card-badges'), discovery = discoveryBadge(product);
    if (discovery) badges.append(discovery);
    if (product.segment_scope === 'ambiguous') { const b = el('span', 'radar-badge scope-ambiguous', 'Segmento a confirmar'); b.title = 'Não foi possível confirmar que o produto pertence aos segmentos escolhidos na pesquisa.'; badges.append(b); }
    if (product.novelty_label) badges.append(el('span', 'radar-badge novelty-' + product.novelty_kind, product.novelty_label));
    const statusText = statusLabels[product.comparison_status] || product.comparison_status;
    // "Equivalente de outro fabricante"/"Produto equivalente" já dizem a situação: não repetir o selo.
    if (!(product.comparison_status === 'equivalent' && /^equivalent/.test(product.novelty_kind || '')) && !/^possible_equiv/.test(product.novelty_kind || '')
        && statusText !== product.novelty_label)
      badges.append(el('span', 'radar-badge status-' + product.comparison_status, statusText));
    heading.append(badges, el('h3', '', product.title));
    head.append(heading, productThumb(product));
    const body = el('div', 'radar-card-body'), facts = el('dl', 'radar-card-facts');
    [['Marca', product.brand || product.manufacturer], ['Modelo', product.part_number || product.model],
     ['Categoria', product.category || segmentLabel(product.segment_key)], ['Empresa', (product.search_evidence || [])[0]?.source_company || product.source_company]]
      .forEach(([k, v]) => { if (v) { const row = el('div'); row.append(el('dt', '', k), el('dd', '', v)); facts.append(row); } });
    if (product.relevance_score !== null && product.relevance_score !== undefined) {
      const score = Math.max(0, Math.min(100, Math.round(product.relevance_score))), bar = el('div', 'radar-card-relevance');
      const meter = el('span', 'radar-meter'), fill = el('span'); fill.style.width = score + '%'; meter.append(fill);
      meter.setAttribute('role', 'meter'); meter.setAttribute('aria-valuemin', '0'); meter.setAttribute('aria-valuemax', '100'); meter.setAttribute('aria-valuenow', String(score));
      meter.setAttribute('aria-label', 'Relevância');
      bar.append(el('span', 'radar-card-relevance-label', 'Relevância'), meter, el('strong', '', String(score)));
      if (product.source_count) bar.append(el('small', '', `${product.source_count} ${product.source_count > 1 ? 'fontes' : 'fonte'}`));
      body.append(facts, bar);
    } else body.append(facts);
    const why = el('p', 'radar-card-why', product.comparison_justification || 'Sem justificativa disponível.');
    const actions = el('div', 'radar-card-actions'), origin = el('a', '', 'Abrir fonte');
    origin.href = safeUrl((product.search_evidence || [])[0]?.url || product.source_url) || '#'; origin.target = '_blank'; origin.rel = 'noopener noreferrer';
    const details = el('button', 'button-secondary', 'Ver detalhes'); details.type = 'button'; details.dataset.radarDetailOpen = product.id; details.addEventListener('click', () => openDetail(product));
    const save = el('button', 'button-secondary', product.opportunity ? 'Editar oportunidade' : 'Salvar oportunidade'); save.type = 'button'; save.addEventListener('click', () => openOpportunity(product));
    actions.append(details, save, origin);
    body.append(why, actions); card.append(head, body); return card;
  }
  const productFilters = () => { const params = new URLSearchParams();
    ['q', 'comparison_status', 'novelty_kind', 'segment', 'order'].forEach(k => { const v = $(`[data-radar-filter="${k}"]`).value; if (v) params.set(k, v); });
    return scoped(params); };
  function updateExports() {
    const query = productFilters().toString();
    $$('[data-radar-export]').forEach(a => { a.href = `${api}/export.${a.dataset.radarExport}${query ? '?' + query : ''}`; });
  }
  const scopeRunning = () => scope && ['queued', 'running'].includes(scope.search?.status);
  // Pesquisa cancelada/falha sem resultados: diz por quê, em vez de "não encontrou".
  const scopeEnded = what => ({ cancelled: `Esta pesquisa foi cancelada antes de encontrar ${what}.`,
    failed: `Esta pesquisa falhou antes de encontrar ${what}. Veja o motivo no painel de progresso.` })[scope?.search?.status] || '';
  async function loadProducts() {
    const params = productFilters(); params.set('page', String(page)); params.set('page_size', '24');
    updateExports();
    const data = await request('/products?' + params), box = $('[data-radar-products]');
    box.replaceChildren();
    if (!data.items.length) box.append(el('div', 'radar-empty', !scope ? 'Nenhum produto corresponde aos filtros.'
      : scopeRunning() ? 'Esta pesquisa ainda está em andamento; os produtos aparecem aqui conforme forem encontrados.'
      : scopeEnded('produtos') || 'Esta pesquisa não encontrou produtos com estes filtros.'));
    data.items.forEach(x => box.append(productCard(x)));
    const pages = $('[data-radar-pagination]'); pages.replaceChildren();
    if (data.pages > 1) {
      const prev = el('button', 'button-secondary', 'Anterior'), next = el('button', 'button-secondary', 'Próxima');
      prev.disabled = data.page <= 1; next.disabled = data.page >= data.pages;
      prev.onclick = () => { page--; loadProducts(); }; next.onclick = () => { page++; loadProducts(); };
      pages.append(prev, el('span', '', `Página ${data.page} de ${data.pages}`), next);
    }
  }
  $('[data-radar-apply]').addEventListener('click', () => { page = 1; loadProducts().catch(e => message(e.message, 'error')); });
  ['q', 'comparison_status', 'novelty_kind', 'segment', 'order'].forEach(k => $(`[data-radar-filter="${k}"]`).addEventListener?.('change', updateExports));
  async function loadOpportunities() {
    const status = $('[data-radar-filter-opportunity="status"]').value, priority = $('[data-radar-filter-opportunity="priority"]').value;
    const statuses = status ? [status] : ['new', 'analyzing', 'interesting', 'quotation', 'approved'];
    const results = await Promise.all(statuses.map(s => request('/products?' + scoped(new URLSearchParams({ page_size: '100', opportunity_status: s, priority, order: 'relevance' })))));
    const box = $('[data-radar-opportunities]'), items = results.flatMap(x => x.items);
    box.replaceChildren();
    if (!items.length) box.append(el('div', 'radar-empty', scope ? 'Nenhuma oportunidade salva entre os produtos desta pesquisa.' : 'Nenhuma oportunidade salva para estes filtros.'));
    items.forEach(x => box.append(productCard(x)));
  }
  $('[data-radar-opportunity-apply]').addEventListener('click', () => loadOpportunities().catch(e => message(e.message, 'error')));

  // ------------------------------------------------------------------ produtos equivalentes encontrados
  let eqPage = 1;
  const levelBadge = level => ({ confirmed: 'level-functional_equivalence', possible: 'level-possible_equivalence', incompatible: 'level-incompatible' })[level] || '';
  function pairSide(kind, title, rows, extra) {
    const side = el('section', 'radar-pair-side is-' + kind), head = el('div', 'radar-pair-side-head'), heading = el('div');
    heading.append(el('span', 'radar-kicker', kind === 'ours' ? 'Nosso catálogo' : 'Produto descoberto'), el('h4', '', title || '—'));
    head.append(heading);
    if (extra) head.append(extra);
    side.append(head);
    const dl = el('dl', 'radar-card-facts');
    rows.forEach(([k, v]) => { if (v) { const row = el('div'); row.append(el('dt', '', k), el('dd', '', String(v))); dl.append(row); } });
    side.append(dl); return side;
  }
  function pairCard(entry) {
    const p = entry.product, ours = entry.ours || {}, cmp = entry.comparison || {};
    const card = el('article', 'radar-pair'), top = el('header', 'radar-pair-top'), badges = el('div', 'radar-card-badges');
    const discovery = discoveryBadge(p);
    if (discovery) badges.append(discovery);
    badges.append(el('span', 'radar-badge ' + levelBadge(p.equivalence_level), p.equivalence_label || cmp.level_label || 'Comparação'));
    if (entry.brand_not_sold) badges.append(el('span', 'radar-badge novelty-new_brand', 'Marca que não vendemos'));
    badges.append(el('span', 'radar-badge novelty-new_model', 'Modelo que não vendemos'));
    const score = el('span', 'radar-pair-score', [cmp.similarity !== null && cmp.similarity !== undefined ? `similaridade ${percent(cmp.similarity)}` : '',
      cmp.coverage ? `cobertura ${percent(cmp.coverage)}` : '', cmp.profile_label ? `perfil ${cmp.profile_label}` : ''].filter(Boolean).join(' · '));
    top.append(badges, score);
    const sides = el('div', 'radar-pair-sides');
    sides.append(pairSide('ours', ours.name, [['Código interno', ours.sku], ['Catálogo', ours.source_name || ours.source_id], ['Marca', ours.brand],
      ['Família', ours.family]]),
      pairSide('found', p.title, [['Marca', p.brand || p.manufacturer], ['Modelo', p.part_number || p.model], ['Empresa', (entry.search_evidence || [])[0]?.source_company || p.source_company],
        ['Preço publicado', money(p.price, p.currency)]], productThumb(p)));
    card.append(top, sides);
    const main = (cmp.attributes || []).filter(a => a.tier !== 'secondary' || a.match < 1).slice(0, 7);
    if (main.length) {
      const wrap = el('div', 'radar-attr-wrap'), table = el('table', 'radar-attr-table'), thead = el('thead'), tbody = el('tbody'), tr = el('tr');
      ['Atributo principal', 'Peso', 'Nosso item', 'Produto descoberto', 'Resultado'].forEach(h => { const th = el('th', '', h); th.scope = 'col'; tr.append(th); });
      thead.append(tr);
      main.forEach(a => {
        const row = el('tr', 'tier-' + a.tier), name = el('th', '', a.label); name.scope = 'row';
        const kind = a.match >= 1 ? 'equal' : a.match > 0 ? 'close' : a.result === 'impede equivalência' ? 'blocker' : 'different';
        const result = el('td'); result.append(el('span', 'radar-attr-result is-' + kind, a.result));
        row.append(name, el('td', '', tierLabels[a.tier] || a.tier), el('td', '', a.ours), el('td', '', a.theirs), result); tbody.append(row);
      });
      table.append(thead, tbody); wrap.append(table); card.append(wrap);
    }
    const pending = (cmp.required_missing || []).length ? cmp.required_missing : (cmp.missing || []).filter(m => m.tier === 'critical').map(m => m.label);
    const close = (cmp.attributes || []).filter(a => a.tier === 'critical' && a.match > 0 && a.match < 1).map(a => `${a.label} (${a.ours} × ${a.theirs})`);
    const toCheck = [...pending.map(x => x + ' — não informado'), ...close.map(x => x + ' — valores próximos')];
    const attention = cmp.attention || [];
    if (!toCheck.length && !attention.length) {   // possível sem crítico pendente: diz o que impede a confirmação (busca real 04/11)
      const attrs = cmp.attributes || [];
      if (!attrs.some(a => a.code === 'family')) toCheck.push('tipo do equipamento não identificado na página');
      attrs.filter(a => a.tier === 'relevant' && a.match < 1).forEach(a => toCheck.push(`${a.label} (${a.ours} × ${a.theirs}) — diferente`));
      const absent = (cmp.missing || []).filter(m => m.tier === 'relevant').map(m => m.label).slice(0, 6);
      if (absent.length) toCheck.push(absent.join(', ') + ' — não informado' + (absent.length > 1 ? 's' : ''));
    }
    if (attention.length) card.append(el('p', 'radar-pair-attention', 'Atenção ao ambiente de uso: ' + attention.join('; ') + '.'));
    if (p.equivalence_level === 'possible' && toCheck.length) card.append(el('p', 'radar-pair-validate', 'Validar antes de decidir: ' + toCheck.join('; ') + '.'));
    if ((cmp.blockers || []).length) card.append(el('p', 'radar-pair-blocker', cmp.blockers.join(' ')));
    const actions = el('div', 'radar-card-actions'), details = el('button', 'button-secondary', 'Ver detalhes'), save = el('button', 'button-secondary', p.opportunity ? 'Editar oportunidade' : 'Salvar oportunidade');
    details.type = save.type = 'button'; details.dataset.radarDetailOpen = p.id;
    details.addEventListener('click', () => openDetail(p)); save.addEventListener('click', () => openOpportunity(p));
    actions.append(details, save, link((entry.search_evidence || [])[0]?.url || p.source_url, 'Abrir fonte')); card.append(actions);
    return card;
  }
  async function loadEquivalents() {
    const params = new URLSearchParams({ page: String(eqPage), page_size: '12' });
    const level = $('[data-radar-eq-filter="level"]').value, q = $('[data-radar-eq-filter="q"]').value;
    if (level) params.set('level', level);
    if (q) params.set('q', q);
    if ($('[data-radar-eq-filter="new_brand"]').checked) params.set('new_brand', 'true');
    const data = await request('/equivalents?' + scoped(params)), box = $('[data-radar-equivalents]');
    const c = data.counts || {};
    $('[data-radar-eq-counts]').textContent = `${number(c.confirmed)} equivalências confirmadas · ${number(c.possible)} possíveis (validar) · ${number(c.incompatible)} incompatibilidades técnicas. Atributos secundários iguais ficam ocultos; diferenças aparecem.`;
    box.replaceChildren();
    if (!data.items.length) box.append(el('div', 'radar-empty', !scope ? 'Nenhum produto equivalente para estes filtros. Rode a busca automática com o objetivo “Equivalentes e novidades”.'
      : scopeRunning() ? 'Esta pesquisa ainda está em andamento; os equivalentes aparecem aqui conforme forem comparados.'
      : scopeEnded('equivalentes') || 'Esta pesquisa não encontrou produtos equivalentes com estes filtros.'));
    data.items.forEach(x => box.append(pairCard(x)));
    const pages = $('[data-radar-eq-pagination]'); pages.replaceChildren();
    if (data.pages > 1) {
      const prev = el('button', 'button-secondary', 'Anterior'), next = el('button', 'button-secondary', 'Próxima');
      prev.disabled = data.page <= 1; next.disabled = data.page >= data.pages;
      prev.onclick = () => { eqPage--; loadEquivalents(); }; next.onclick = () => { eqPage++; loadEquivalents(); };
      pages.append(prev, el('span', '', `Página ${data.page} de ${data.pages}`), next);
    }
  }
  $('[data-radar-eq-apply]').addEventListener('click', () => { eqPage = 1; loadEquivalents().catch(e => message(e.message, 'error')); });

  // ------------------------------------------------------------------ detalhes (somente leitura)
  function money(value, currency) { if (value === null || value === undefined) return ''; try { return new Intl.NumberFormat('pt-BR', { style: 'currency', currency: currency || 'BRL' }).format(value); } catch { return `${value} ${currency || ''}`.trim(); } }
  function link(url, text) { const href = safeUrl(url); if (!href) return el('span', '', text || url || '—'); const a = el('a', '', text || href); a.href = href; a.target = '_blank'; a.rel = 'noopener noreferrer'; return a; }
  const tierLabels = { critical: 'Crítico', relevant: 'Relevante', secondary: 'Secundário' };
  // Atributos que justificam a classificação do item mais próximo (peso por categoria; ausentes não contam).
  function comparisonBreakdown(best) {
    if (!best || (!(best.attributes || []).length && !best.identity)) return [];
    const nodes = [], head = el('div', 'radar-attr-head');
    head.append(el('span', 'radar-badge level-' + (best.level || 'insufficient'), best.level_label || 'Comparação'));
    head.append(el('span', '', [`Item mais próximo: ${best.name || best.item_id}`, best.profile_label ? `perfil ${best.profile_label}` : '',
      best.similarity !== null && best.similarity !== undefined ? `similaridade ponderada ${percent(best.similarity)}` : '',
      best.coverage ? `cobertura ${percent(best.coverage)}` : ''].filter(Boolean).join(' · ')));
    nodes.push(head);
    if (best.identity) nodes.push(el('p', 'radar-detail-text', best.identity));
    if ((best.attributes || []).length) {
      const wrap = el('div', 'radar-attr-wrap'), table = el('table', 'radar-attr-table'), thead = el('thead'), tbody = el('tbody'), tr = el('tr');
      ['Atributo', 'Peso', 'Nosso item', 'Produto encontrado', 'Resultado'].forEach(h => { const th = el('th', '', h); th.scope = 'col'; tr.append(th); });
      thead.append(tr);
      best.attributes.forEach(a => {
        const row = el('tr', 'tier-' + a.tier), name = el('th', '', a.label); name.scope = 'row';
        row.append(name, el('td', '', tierLabels[a.tier] || a.tier), el('td', '', a.ours), el('td', '', a.theirs));
        const kind = a.match >= 1 ? 'equal' : a.match > 0 ? 'close' : a.result === 'impede equivalência' ? 'blocker' : 'different';
        const result = el('td'); result.append(el('span', 'radar-attr-result is-' + kind, a.result));
        row.append(result); tbody.append(row);
      });
      table.append(thead, tbody); wrap.append(table); nodes.push(wrap);
    }
    if ((best.blockers || []).length) {
      const list = el('ul', 'radar-attr-blockers'); best.blockers.forEach(b => list.append(el('li', '', b)));
      nodes.push(el('p', 'radar-attr-note', 'Impede equivalência, mesmo com pontuação alta:'), list);
    }
    if ((best.attention || []).length)
      nodes.push(el('p', 'radar-pair-attention', 'Atenção ao ambiente de uso: ' + best.attention.join('; ') + '.'));
    if ((best.missing || []).length)
      nodes.push(el('p', 'radar-attr-note', 'Não comparados (não contam como iguais nem diferentes): ' + best.missing.map(m => `${m.label} — ${m.reason}`).join('; ') + '.'));
    return nodes;
  }
  function detailSection(title, ...nodes) { const box = el('section', 'radar-detail-section'); box.append(el('h4', '', title), ...nodes); return box; }
  const optionLabel = (name, value) => $(`[data-radar-opportunity-form] [name=${name}] option[value="${CSS.escape(String(value))}"]`)?.textContent || value;
  async function openDetail(product) {
    const dialog = $('[data-radar-detail]'), body = $('[data-radar-detail-body]');
    $('[data-radar-detail-title]').textContent = product.title; body.replaceChildren(el('div', 'radar-empty', 'Carregando detalhes…'));
    if (!dialog.open) dialog.showModal();
    const token = ++detailToken; let d;
    try { d = await request('/products/' + encodeURIComponent(product.id) + (scope ? '?search_id=' + encodeURIComponent(scope.id) : '')); } catch (e) { if (token === detailToken) body.replaceChildren(el('div', 'radar-empty', e.message)); return; }
    if (token !== detailToken) return;
    const media = productThumb(d, 'radar-detail-media');
    const facts = el('dl', 'radar-detail-facts');
    [['Marca', d.brand], ['Fabricante', d.manufacturer], ['Modelo', d.model], ['Código', d.part_number], ['Categoria', d.category],
     ['Segmento nosso', segmentLabel(d.segment_key)], ['Empresa', d.source_company], ['Fontes comerciais', d.source_count],
     ['Na pesquisa mais recente', d.discovery_label ? d.discovery_label + (d.discovery_state === 'new_source' && (d.discovery_new_sources || []).length
       ? ' (' + d.discovery_new_sources.join(', ') + ')' : '') + (d.discovery_searches > 1 ? ` · visto em ${d.discovery_searches} pesquisas` : '') : ''],
     ['Preço publicado', money(d.price, d.currency)], ['Primeira detecção', d.first_seen_at && date(d.first_seen_at)], ['Última detecção', d.last_seen_at && date(d.last_seen_at)]]
      .forEach(([k, v]) => { if (v) facts.append(el('dt', '', k), el('dd', '', String(v))); });
    const summary = el('div', 'radar-detail-summary'); summary.append(media, facts);
    const sections = [summary];
    if (d.novelty_label || d.relevance_score !== null) {
      const verdict = el('div', 'radar-detail-verdict');
      if (d.novelty_label) verdict.append(el('span', 'radar-badge novelty-' + d.novelty_kind, d.novelty_label));
      if (d.relevance_score !== null && d.relevance_score !== undefined) verdict.append(el('strong', '', `Relevância ${Math.round(d.relevance_score)} de 100`));
      const reasons = el('ul', 'radar-detail-list');
      (d.relevance_reasons || []).forEach(r => { const li = el('li'); li.append(el('strong', '', r.text), el('small', '', r.points ? `+${r.points}` : 'informativo')); reasons.append(li); });
      sections.push(detailSection('Oportunidade comercial', verdict, reasons));
    }
    const status = el('div', 'radar-detail-verdict');
    status.append(el('span', 'radar-badge status-' + d.comparison_status, statusLabels[d.comparison_status] || d.comparison_status), el('strong', '', `Confiança ${percent(d.comparison_confidence)}`));
    const related = el('ul', 'radar-detail-list');
    (d.related || []).forEach(r => {
      const li = el('li'), line = [r.level_label, r.similarity !== null && r.similarity !== undefined ? `similaridade ${percent(r.similarity)}` : '',
        r.coverage ? `cobertura ${percent(r.coverage)}` : '', `catálogo ${r.source_id || '—'}`].filter(Boolean).join(' · ');
      li.append(el('strong', '', r.name || r.item_id), el('small', '', line || `Catálogo ${r.source_id || '—'} · semelhança ${percent(r.score)}`)); related.append(li);
    });
    if (!related.children.length) related.append(el('li', 'radar-detail-muted', 'Nenhum item do catálogo com semelhança relevante.'));
    sections.push(detailSection('Comparação com o nosso catálogo', status, el('p', '', d.comparison_justification || 'Sem justificativa disponível.'),
      ...comparisonBreakdown((d.related || [])[0]), el('h5', 'radar-detail-subtitle', 'Itens do catálogo analisados'), related));
    const description = d.description ? (new DOMParser().parseFromString(d.description, 'text/html').body.textContent || '').replace(/\s+/g, ' ').trim() : '';
    if (description) sections.push(detailSection('Descrição publicada', el('p', 'radar-detail-text', description)));
    const specs = Object.entries(d.specifications || {});
    if (specs.length) { const dl = el('dl', 'radar-detail-facts'); specs.forEach(([k, v]) => dl.append(el('dt', '', k), el('dd', '', typeof v === 'string' ? v : JSON.stringify(v)))); sections.push(detailSection('Especificações', dl)); }
    const seen = new Map();
    (d.evidence || []).forEach(x => { const item = seen.get(x.url) || { ...x, count: 0 }; item.count++; if (x.last_seen_at > item.last_seen_at) item.last_seen_at = x.last_seen_at; seen.set(x.url, item); });
    if (!seen.size && d.source_url) seen.set(d.source_url, { url: d.source_url, source_company: d.source_company, count: 0 });
    const sources = el('ul', 'radar-detail-list');
    seen.forEach(x => { const li = el('li'); li.append(link(x.url, x.url), el('small', '', [x.source_company, x.count ? `vista em ${x.count} pesquisa${x.count > 1 ? 's' : ''}` : '', x.last_seen_at ? 'última em ' + date(x.last_seen_at) : ''].filter(Boolean).join(' · '))); sources.append(li); });
    sections.push(detailSection('Fontes originais', sources));
    const discovery = el('ul', 'radar-detail-list');
    (d.evidence || []).slice(0, 12).forEach(x => discovery.append(el('li', x.in_selected_search ? 'is-selected-search' : '', [x.in_selected_search ? 'nesta pesquisa' : '', date(x.first_seen_at || x.last_seen_at),
      x.search_mode === 'auto' ? (x.query_kind === 'equivalence' ? 'busca de equivalentes' : 'busca automática') : 'site específico',
      x.query ? `consulta “${x.query}”` : '', segmentLabel(x.segment)].filter(Boolean).join(' · '))));
    if (discovery.children.length) sections.push(detailSection('Histórico da descoberta', discovery));
    if (d.opportunity) sections.push(detailSection('Oportunidade salva', el('p', '', `Situação: ${optionLabel('status', d.opportunity.status)} · prioridade: ${optionLabel('priority', d.opportunity.priority)}`), ...(d.opportunity.notes ? [el('p', 'radar-detail-text', d.opportunity.notes)] : [])));
    if ((d.history || []).length) { const list = el('ul', 'radar-detail-list'); d.history.forEach(h => list.append(el('li', '', `${historyLabels[h.event] || h.event} · ${date(h.created_at)}`))); sections.push(detailSection('Histórico da oportunidade', list)); }
    const actions = el('div', 'radar-card-actions'), edit = el('button', 'button-secondary', d.opportunity ? 'Editar oportunidade' : 'Salvar oportunidade');
    edit.type = 'button'; edit.addEventListener('click', () => { dialog.close(); openOpportunity(d); }); actions.append(edit, link(d.source_url, 'Abrir fonte'));
    sections.push(actions); body.replaceChildren(...sections);
  }
  function openOpportunity(product) {
    const dialog = $('[data-radar-dialog]'), form = $('[data-radar-opportunity-form]'), op = product.opportunity || {};
    $('[data-radar-dialog-title]').textContent = product.title; form.product_id.value = product.id; form.status.value = op.status || 'new';
    form.priority.value = op.priority || 'normal'; form.responsible_user_id.value = op.responsible_user_id || ''; form.notes.value = op.notes || ''; dialog.showModal();
  }
  $('[data-radar-opportunity-form]').addEventListener('submit', async event => {
    event.preventDefault(); const f = new FormData(event.currentTarget), id = f.get('product_id');
    try {
      await request(`/products/${id}/opportunity`, { method: 'PUT', body: JSON.stringify({ status: f.get('status'), priority: f.get('priority'), responsible_user_id: f.get('responsible_user_id') || null, notes: f.get('notes') }) });
      $('[data-radar-dialog]').close(); message('Oportunidade salva.', 'success'); await Promise.all([loadOverview(), loadProducts()]);
    } catch (e) { message(e.message, 'error'); }
  });

  async function boot() {
    try {
      config = await request('/config');
      $('[data-radar-coverage]').textContent = config.coverage_message + (config.search_provider?.configured ? ' ' + providerText(config.search_provider) : '');
      $('[data-radar-coverage]').classList.toggle('is-warning', !config.search_provider?.configured);
      $('[data-radar-source-form]').hidden = !config.manager;
      $('[data-radar-search-form] button[type=submit]').disabled = !config.manager;
      $('[data-radar-auto-open]').disabled = !config.manager;
      $('[data-radar-auto-open]').title = config.manager ? '' : 'Somente gestores iniciam pesquisas.';
      const select = $('[data-radar-opportunity-form] [name=responsible_user_id]');
      config.users.forEach(user => { const option = el('option', '', `${user.name} · ${user.role}`); option.value = user.id; select.append(option); });
      $('[data-radar-filter="order"]').value = 'relevance';
      await Promise.all([loadProfile().catch(e => message(e.message, 'error')), loadOverview(), loadSources(), loadSearches(),
        loadManufacturers().catch(e => message(e.message, 'error'))]);
    } catch (e) { message(e.message, 'error'); }
  }
  boot();
})();
