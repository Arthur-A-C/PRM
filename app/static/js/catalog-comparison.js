/* Comparador de catálogos: visão geral, pares, cobertura, preços, fila de revisão e famílias. Somente leitura, exceto a
   revisão humana (gestores, com CSRF). Preços ocultos chegam nulos da API para quem não tem permissão. */
(() => {
  const root = document.querySelector('[data-cmp-root]');
  if (!root) return;
  const api = '/api/v1/comparador-catalogos';
  const csrf = document.querySelector('[name=csrf_token]')?.value || '';
  const canReview = root.dataset.canReview === 'true';
  const $ = (sel, scope = root) => scope.querySelector(sel);
  const $$ = (sel, scope = root) => [...scope.querySelectorAll(sel)];
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const safeUrl = (u) => (/^https?:\/\//i.test(String(u || '')) ? String(u) : '');   // nunca javascript:/data: vindos das fontes
  const fmt = (n) => Number(n || 0).toLocaleString('pt-BR');
  const state = { config: null, overview: null, families: null, pages: { pairs: 1, coverage: 1, queue: 1, issues: 1 } };
  const STATE_ORDER = ['coberto_mesmo_item', 'coberto_alternativa', 'candidato_a_validar', 'inconclusivo', 'possivel_lacuna_configuracao',
    'possivel_lacuna_familia', 'sem_candidato', 'classificacao_pendente', 'fora_de_foco', 'excluido'];

  async function request(path, options = {}) {
    if (state.overview?.run?.id && path !== '/config') {
      path += (path.includes('?') ? '&' : '?') + 'run_id=' + encodeURIComponent(state.overview.run.id);
    }
    const response = await fetch(api + path, { credentials: 'same-origin', ...options,
      headers: { 'X-CSRF-Token': csrf, ...(options.body ? { 'Content-Type': 'application/json' } : {}) } });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail ? (typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)) : `Erro ${response.status}`);
    return data;
  }
  function message(text, kind = '') {
    const box = $('[data-cmp-message]');
    box.hidden = !text; box.textContent = text || ''; box.className = 'cmp-message' + (kind ? ` is-${kind}` : '');
  }
  const label = (s) => state.config?.estados?.[s] || s;
  const decisionLabel = (d) => state.config?.decisoes?.[d] || d || '—';
  const badge = (kind, text) => `<span class="cmp-badge cmp-${esc(kind)}">${esc(text)}</span>`;
  const priceCell = (p) => !p ? '—' : p.comparavel ? (p.oculto ? 'oculto' : `${esc(p.delta_pct)}%`)
    : `<span class="cmp-muted" title="${esc((p.bloqueios || []).join(', '))}">bloqueado (${(p.bloqueios || []).length})</span>`;
  const params = (form, extra = {}) => { const q = new URLSearchParams(); new FormData(form).forEach((v, k) => v && q.set(k, v)); Object.entries(extra).forEach(([k, v]) => v && q.set(k, v)); return q; };

  function pagination(target, total, page, per, onPage) {
    const pages = Math.max(1, Math.ceil(total / per));
    target.innerHTML = pages <= 1 ? '' : `<button type="button" ${page <= 1 ? 'disabled' : ''} data-p="${page - 1}">Anterior</button><span>Página ${page} de ${fmt(pages)}</span><button type="button" ${page >= pages ? 'disabled' : ''} data-p="${page + 1}">Próxima</button>`;
    $$('button[data-p]', target).forEach((b) => b.addEventListener('click', () => onPage(Number(b.dataset.p))));
  }

  // ------------------------------------------------------------------ visão geral
  function renderOverview(data) {
    const run = data.run;
    const metrics = $('[data-cmp-coverage-metrics]');
    if (metrics) metrics.innerHTML = (data.coverage_metrics || []).map((m) => {
      const percent = (v) => v == null ? 'Não calculável' : Number(v).toLocaleString('pt-BR', {maximumFractionDigits: 2}) + '%';
      const c = m.counts || {};
      return `<article class="cmp-coverage-tile"><h4>${esc(m.own)} × ${esc(m.competitor)}</h4>
        <div class="cmp-stacked" role="img" aria-label="Validada ${percent(m.validated_pct)}, potencial ${percent(m.potential_pct)}">
          <span class="cmp-valid" style="width:${Number(m.validated_pct || 0)}%"></span><span class="cmp-potential" style="width:${Number(m.potential_pct || 0)}%"></span></div>
        <strong>${percent(m.validated_pct)} validada</strong> · ${percent(m.potential_pct)} potencial
        <p>${fmt(m.eligible)} elegíveis / ${fmt(m.total)} registros · ${fmt(c.excluded)} excluídos</p>
        <p>${percent(m.evaluated_pct)} avaliados · ${fmt((c.inconclusive || 0) + (c.classification_pending || 0))} inconclusivos ou pendentes</p>
        <small>Na parcela avaliada: ${percent(m.validated_among_evaluated_pct)} validada</small></article>`;
    }).join('');
    $('[data-cmp-run]').innerHTML = `Execução <code>${esc(run.id.slice(0, 8))}</code> · ${esc(new Date(run.concluida_em).toLocaleString('pt-BR'))} · ${esc(run.duracao_s)} s<br><small>Perfis ${esc(run.versoes?.perfis)} · classificação ${esc(run.versoes?.classificacao)}</small>`;
    const names = { portwell: 'Portwell', choice: 'Choice', eco: 'Eco Automação', dimensional: 'Dimensional', sincevision: 'SinceVision', 'beasensors-asia': 'BEA Sensors Asia' };
    $('[data-cmp-sources]').innerHTML = Object.entries(data.fontes).map(([code, s]) => `<article><span>${esc(names[code] || code)}</span><strong>${fmt(s.lidos)}</strong><small>lidos · ${fmt(s.aceitos)} aceitos · ${fmt(s.rejeitados)} rejeitados</small><small title="${esc(s.sha256)}">SHA-256 ${esc(String(s.sha256).slice(0, 12))}…</small></article>`).join('')
      + `<article><span>Pares retidos</span><strong>${fmt(data.pares)}</strong><small>${fmt(data.registros_cobertura)} registros com estado final</small></article>`
      + `<article><span>Preço comparável</span><strong>${fmt(data.pares_preco_comparavel)}</strong><small>${data.pares_preco_comparavel ? 'pares elegíveis' : '0 pares com preço comparável'}</small></article>`
      + (data.fontes_ausentes?.length ? `<article class="is-warn"><span>Fontes ausentes</span><strong>${data.fontes_ausentes.length}</strong><small>${esc(data.fontes_ausentes.join(', '))}</small></article>` : '');
    const rows = Object.entries(data.estados);
    const states = [...new Set(rows.flatMap(([, v]) => Object.keys(v)))];
    $('[data-cmp-states]').innerHTML = `<div class="table-scroll"><table class="cmp-table cmp-compact"><thead><tr><th>Sentido:fonte</th>${states.map((s) => `<th>${esc(label(s))}</th>`).join('')}</tr></thead><tbody>${rows.map(([k, v]) => `<tr><th>${esc(k)}</th>${states.map((s) => `<td>${v[s] ? `<a href="#" data-goto-coverage="${esc(k)}|${esc(s)}">${fmt(v[s])}</a>` : '0'}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
    $$('[data-goto-coverage]').forEach((a) => a.addEventListener('click', (e) => { e.preventDefault(); const [ds, st] = a.dataset.gotoCoverage.split('|'); const [dir, src] = ds.split(':'); const f = $('[data-cmp-coverage-filters]'); f.direction.value = dir; f.source.value = src; f.state.value = st; f.family.value = ''; f.q.value = ''; show('coverage'); loadCoverage(1); }));
    $('[data-cmp-checks]').innerHTML = data.verificacoes?.length ? `<ul class="cmp-checks">${data.verificacoes.map((c) => `<li class="${c.confere ? 'ok' : 'bad'}"><strong>${c.confere ? 'Confere' : 'Diverge'}</strong> ${esc(c.caso)}<small>Medido: ${esc(typeof c.medido === 'string' ? c.medido : JSON.stringify(c.medido))}</small></li>`).join('')}</ul>` : '<p class="cmp-muted">Sem verificações registradas nesta execução.</p>';
    $('[data-cmp-legend]').innerHTML = STATE_ORDER.map((s) => `<span><i class="cmp-s-${s}"></i>${esc(label(s))}</span>`).join('');
    renderBars();
    renderQuality(data.qualidade || {});
  }

  // ------------------------------------------------------------------ dados a verificar
  const CATEGORY = { incorreto: 'Dados incorretos', faltante: 'Dados faltantes', nao_verificado: 'Não verificado', pacote: 'Pendência do pacote', corrigido: 'Corrigido na leitura' };
  const SEVERITY = { alta: 'Alta', media: 'Média', baixa: 'Baixa' };
  function gotoIssues(filters) {
    const f = $('[data-cmp-issue-filters]');
    ['q', 'source', 'category', 'severity', 'code'].forEach((k) => { f[k].value = filters[k] || ''; });
    show('issues'); loaded.add('issues'); loadIssues(1);
  }
  function renderQuality(q) {
    const types = q.tipos || [];
    const summary = $('[data-cmp-quality-summary]');
    if (!types.length) { summary.hidden = true; return; }
    const affected = Object.values(q.registros_afetados || {}).reduce((a, b) => a + b, 0);
    summary.hidden = false;
    summary.innerHTML = `<div class="cmp-panel-title"><h3>Dados faltantes ou incorretos a verificar</h3><button type="button" class="button-secondary" data-goto-issues>Ver todos</button></div>
      <p class="cmp-help">${fmt(q.total)} pendências em ${fmt(affected)} registros. ${esc((q.observacoes_gerais || []).join(' '))}</p>
      <div class="cmp-quality-mini">${types.slice(0, 8).map((t) => `<button type="button" class="cmp-quality-chip sev-${esc(t.severidade)}" data-issue-code="${esc(t.code)}"><strong>${fmt(t.registros)}</strong><span>${esc(t.rotulo)}</span><small>${esc(CATEGORY[t.categoria] || t.categoria)} · ${esc(SEVERITY[t.severidade] || t.severidade)}</small></button>`).join('')}</div>`;
    $('[data-goto-issues]', summary).addEventListener('click', () => gotoIssues({}));
    $$('[data-issue-code]', summary).forEach((b) => b.addEventListener('click', () => gotoIssues({ code: b.dataset.issueCode })));
    $('[data-cmp-quality-notes]').innerHTML = (q.observacoes_gerais || []).map((n) => `<p class="cmp-message">${esc(n)}</p>`).join('');
    const byCat = q.por_categoria || {};
    $('[data-cmp-quality-cards]').innerHTML = Object.entries(CATEGORY).filter(([k]) => byCat[k]).map(([k, v]) => `<article><span>${esc(v)}</span><strong>${fmt(byCat[k])}</strong><small><a href="#" data-issue-category="${esc(k)}">ver pendências</a></small></article>`).join('')
      + Object.entries(q.registros_afetados || {}).map(([src, n]) => `<article><span>Registros afetados · ${esc(src)}</span><strong>${fmt(n)}</strong><small>de ${fmt((q.registros_por_fonte || {})[src])} registros</small></article>`).join('');
    $$('[data-issue-category]').forEach((a) => a.addEventListener('click', (e) => { e.preventDefault(); gotoIssues({ category: a.dataset.issueCategory }); }));
    $('[data-cmp-quality-types]').innerHTML = types.map((t) => `<tr><th><button type="button" class="cmp-link" data-issue-type="${esc(t.code)}">${esc(t.rotulo)}</button><small>${esc(t.code)}</small></th><td>${esc(CATEGORY[t.categoria] || t.categoria)}</td><td><span class="cmp-sev sev-${esc(t.severidade)}">${esc(SEVERITY[t.severidade] || t.severidade)}</span></td><td>${fmt(t.registros)}</td><td>${Object.entries(t.fontes).map(([k, v]) => `${esc(k)} ${fmt(v)}`).join(' · ')}</td><td class="cmp-reason">${esc(t.acao)}</td></tr>`).join('');
    $$('[data-issue-type]').forEach((b) => b.addEventListener('click', () => gotoIssues({ code: b.dataset.issueType })));
    const select = $('[data-cmp-issue-codes]');
    select.innerHTML = '<option value="">Todos</option>' + types.map((t) => `<option value="${esc(t.code)}">${esc(t.rotulo)} (${fmt(t.registros)})</option>`).join('');
  }
  async function loadIssues(page = 1) {
    state.pages.issues = page;
    const q = params($('[data-cmp-issue-filters]'), { page });
    try {
      $('[data-cmp-issues-count]').textContent = 'Carregando…';
      const data = await latest('issues', request('/issues?' + q));
      if (!data) return;
      $('[data-cmp-issues-count]').textContent = `${fmt(data.total)} pendências`;
      $('[data-cmp-issues]').innerHTML = data.itens.map((i) => `<tr><td>${safeUrl(i.url) ? `<a href="${esc(safeUrl(i.url))}" target="_blank" rel="noopener noreferrer">${esc(i.chave)}</a>` : esc(i.chave)}<small>${esc(i.titulo)}</small><small>${esc(i.fonte)} · ${esc(i.familia || 'família pendente')}</small></td><td><span class="cmp-sev sev-${esc(i.severidade)}">${esc(SEVERITY[i.severidade] || i.severidade)}</span> ${esc(i.problema)}<small>${esc(CATEGORY[i.categoria] || i.categoria)}</small></td><td class="cmp-reason">${esc(i.detalhe) || '—'}</td><td class="cmp-reason">${esc(i.acao)}</td></tr>`).join('') || '<tr><td colspan="4" class="cmp-empty">Nenhuma pendência com estes filtros.</td></tr>';
      pagination($('[data-cmp-issues-pages]'), data.total, page, data.por_pagina, loadIssues);
    } catch (error) { message(error.message, 'error'); }
  }
  function renderBars() {
    const limit = Number($('[data-cmp-family-limit]').value);
    const families = (state.overview?.familias || []).slice(0, limit);
    $('[data-cmp-bars]').innerHTML = families.map((f) => {
      const segments = STATE_ORDER.filter((s) => f.estados[s]).map((s) => `<i class="cmp-s-${s}" style="width:${(100 * f.estados[s] / f.total).toFixed(2)}%" title="${esc(label(s))}: ${fmt(f.estados[s])}"></i>`).join('');
      return `<div class="cmp-bar-row"><button type="button" class="cmp-link" data-family="${esc(f.family)}">${esc(f.family)}</button><div class="cmp-bar" role="img" aria-label="${esc(f.family)}: ${STATE_ORDER.filter((s) => f.estados[s]).map((s) => `${esc(label(s))} ${f.estados[s]}`).join(', ')}">${segments}</div><small>${fmt(f.total)} · ${Object.entries(f.fontes).map(([k, v]) => `${esc(k)} ${fmt(v)}`).join(' · ')}</small></div>`;
    }).join('');
    $$('[data-family]', $('[data-cmp-bars]')).forEach((b) => b.addEventListener('click', () => { const f = $('[data-cmp-coverage-filters]'); f.family.value = b.dataset.family; f.direction.value = 'externo'; f.state.value = ''; f.source.value = ''; show('coverage'); loadCoverage(1); }));
  }

  // ------------------------------------------------------------------ pares, fila e cobertura
  // Respostas fora de ordem (filtro trocado antes da consulta anterior terminar) são descartadas.
  const tickets = {};
  async function latest(key, promise) {
    const ticket = (tickets[key] = (tickets[key] || 0) + 1);
    const data = await promise;
    return ticket === tickets[key] ? data : null;
  }
  async function loadPairs(page = 1) {
    state.pages.pairs = page;
    const form = $('[data-cmp-pair-filters]');
    const q = params(form, { page });
    try {
      $('[data-cmp-pairs-count]').textContent = 'Carregando…';
      const data = await latest('pairs', request('/pairs?' + q));
      if (!data) return;
      $('[data-cmp-pairs-count]').textContent = `${fmt(data.total)} pares`;
      $('[data-cmp-pairs]').innerHTML = data.itens.map((p) => `<tr><td><button type="button" class="cmp-link" data-pair="${esc(p.id)}">${esc(p.externo)}</button><small>${esc(p.titulo_externo)}</small></td><td>${esc(p.proprio)}<small>${esc(p.titulo_proprio)}</small></td><td>${esc(p.familia)}</td><td>${badge(p.decisao, p.decisao_rotulo)}${p.origem_decisao === 'revisao' ? ' <small>revisão humana</small>' : ''}</td><td class="cmp-reason">${esc(p.motivo)}<small>recuperado por ${esc(p.recuperacao.join(', '))}</small></td><td>${priceCell(p.preco)}</td></tr>`).join('') || '<tr><td colspan="6" class="cmp-empty">Nenhum par com estes filtros.</td></tr>';
      bindPairs($('[data-cmp-pairs]'));
      pagination($('[data-cmp-pairs-pages]'), data.total, page, data.por_pagina, loadPairs);
    } catch (error) { message(error.message, 'error'); }
  }
  async function loadQueue(page = 1) {
    state.pages.queue = page;
    const q = params($('[data-cmp-queue-filters]'), { page, fila: 'true' });
    try {
      $('[data-cmp-queue-count]').textContent = 'Carregando…';
      const data = await latest('queue', request('/pairs?' + q));
      if (!data) return;
      $('[data-cmp-queue-count]').textContent = `${fmt(data.total)} candidatos aguardando revisão`;
      $('[data-cmp-queue]').innerHTML = data.itens.map((p) => `<tr><td>${esc(p.externo)}<small>${esc(p.titulo_externo)}</small></td><td>${esc(p.proprio)}<small>${esc(p.titulo_proprio)}</small></td><td>${esc(p.familia)}</td><td class="cmp-reason">${esc(p.motivo)}</td><td><button type="button" class="button-secondary" data-pair="${esc(p.id)}">${canReview ? 'Revisar' : 'Ver'}</button></td></tr>`).join('') || '<tr><td colspan="5" class="cmp-empty">Fila vazia para estes filtros.</td></tr>';
      bindPairs($('[data-cmp-queue]'));
      pagination($('[data-cmp-queue-pages]'), data.total, page, data.por_pagina, loadQueue);
    } catch (error) { message(error.message, 'error'); }
  }
  async function loadCoverage(page = 1) {
    state.pages.coverage = page;
    const q = params($('[data-cmp-coverage-filters]'), { page });
    try {
      $('[data-cmp-coverage-count]').textContent = 'Carregando…';
      const data = await latest('coverage', request('/coverage?' + q));
      if (!data) return;
      $('[data-cmp-coverage-count]').textContent = `${fmt(data.total)} registros`;
      $('[data-cmp-coverage]').innerHTML = data.itens.map((c) => {
        const best = c.indicadores?.melhor_par;
        const counterpart = Object.entries(c.por_contraparte || {}).map(([k, v]) => `<span>${esc(k)}: ${esc(v ? decisionLabel(v) : 'sem par')}</span>`).join('');
        return `<tr><td>${safeUrl(c.url) ? `<a href="${esc(safeUrl(c.url))}" target="_blank" rel="noopener noreferrer">${esc(c.chave)}</a>` : esc(c.chave)}<small>${esc(c.titulo)}</small></td><td>${esc(c.familia || '(pendente)')}</td><td>${badge(c.estado, c.estado_rotulo)}</td><td class="cmp-reason">${esc(c.motivo)}</td><td class="cmp-counterpart">${counterpart || '—'}</td><td>${best ? `<button type="button" class="cmp-link" data-best="${esc(best.external_key)}|${esc(best.own_key)}">Melhor par</button>` : ''}</td></tr>`;
      }).join('') || '<tr><td colspan="6" class="cmp-empty">Nenhum registro com estes filtros.</td></tr>';
      $$('[data-best]', $('[data-cmp-coverage]')).forEach((b) => b.addEventListener('click', async () => {
        const [ext, own] = b.dataset.best.split('|');
        try { const data = await request('/pairs?' + new URLSearchParams({ q: ext })); const pair = data.itens.find((p) => p.externo === ext && p.proprio === own); if (pair) openPair(pair.id); else message('Par não retido nesta execução (fora das 5 melhores posições de cada lado).'); } catch (error) { message(error.message, 'error'); }
      }));
      pagination($('[data-cmp-coverage-pages]'), data.total, page, data.por_pagina, loadCoverage);
    } catch (error) { message(error.message, 'error'); }
  }
  function bindPairs(scope) { $$('[data-pair]', scope).forEach((b) => b.addEventListener('click', () => openPair(b.dataset.pair))); }

  // ------------------------------------------------------------------ detalhe do par
  // Sinais neutros do pacote (identidade/visibilidade) não são alertas de qualidade.
  const NEUTRAL_FLAGS = new Set(['elegivel_catalogo_comercial', 'visibilidade', 'publicado', 'sku', 'sku_valido', 'jsonl_line',
    'status_comparacao_tecnica', 'gtin_candidato', 'bloqueios_preco', 'texto_institucional_separado']);
  function sideHtml(side, title) {
    const offers = side.ofertas.map((o) => `<li><strong>${esc(o.condicao)}</strong> ${o.oculto ? '<em>preço oculto</em>' : o.preco !== null ? `R$ ${esc(o.preco)}` : `<em>${esc(o.status_preco)}</em>`} · moeda ${esc(o.moeda)} · ${esc(o.disponibilidade_original || o.disponibilidade || 'disponibilidade não informada')}${o.estoque_original ? ` · estoque ${esc(o.estoque_original)}${o.estoque_confiavel ? '' : ' (não verificado)'}` : ''}${o.bloqueios?.length ? `<small>bloqueios: ${esc(o.bloqueios.join(', '))}</small>` : ''}</li>`).join('');
    const flags = Object.entries(side.sinais || {}).filter(([k, v]) => !NEUTRAL_FLAGS.has(k) && v && !(Array.isArray(v) && !v.length)).map(([k, v]) => `<span class="cmp-flag" title="${esc(typeof v === 'object' ? JSON.stringify(v) : v)}">${esc(k)}</span>`).join('');
    const obs = side.observacoes.slice(0, 60).map((o) => `<tr><th>${esc(o.rotulo || o.atributo || '(resíduo)')}</th><td>${esc(o.valor)}<small>${esc(o.estado)} · ${esc(o.regra)}${o.evidencia?.linha || o.evidencia?.registro || o.evidencia?.linha_jsonl ? ` · linha ${esc(o.evidencia.linha || o.evidencia.registro || o.evidencia.linha_jsonl)}` : ''}</small></td></tr>`).join('');
    return `<article class="cmp-side"><span class="cmp-kicker">${esc(title)} · ${esc(side.fonte)}</span><h4>${safeUrl(side.url) ? `<a href="${esc(safeUrl(side.url))}" target="_blank" rel="noopener noreferrer">${esc(side.titulo)}</a>` : esc(side.titulo)}</h4>
      <dl><div><dt>ID</dt><dd>${esc(side.chave)}</dd></div><div><dt>Marca / fabricante</dt><dd>${esc(side.marca || '—')} / ${esc(side.fabricante || 'não confirmado')} (${esc(side.status_fabricante)})</dd></div><div><dt>Modelos candidatos</dt><dd>${esc((side.modelos_candidatos || []).join(', ') || '—')}</dd></div><div><dt>EAN</dt><dd>${esc(side.ean || '—')} (${esc(side.status_ean)})</dd></div><div><dt>Família / subtipo / papel</dt><dd>${esc(side.familia || 'pendente')} / ${esc(side.subtipo || '—')} / ${esc(side.papel || '—')}</dd></div><div><dt>Regra de classificação</dt><dd><small>${esc(side.regra_classificacao)}</small></dd></div></dl>
      <h5>Ofertas e condições</h5><ul class="cmp-offers">${offers || '<li>Sem oferta.</li>'}</ul>${flags ? `<div class="cmp-flags">${flags}</div>` : ''}
      <details><summary>Observações técnicas (${side.observacoes.length})</summary><table class="cmp-obs">${obs}</table></details>
      ${side.descricao ? `<details><summary>Descrição</summary><p>${esc(side.descricao)}</p></details>` : ''}</article>`;
  }
  async function openPair(id) {
    const dialog = $('[data-cmp-dialog]');
    $('[data-cmp-detail]').innerHTML = '<p>Carregando…</p>';
    if (!dialog.open) dialog.showModal();
    try {
      const p = await request('/pairs/' + id);
      $('[data-cmp-dialog-title]').textContent = `${p.externo} × ${p.proprio}`;
      const reqs = (p.requisitos || []).map((r) => `<tr class="cmp-r-${esc(r.result)}"><th>${esc(r.label)}<small>${esc(r.tier)}</small></th><td>${esc(r.ours)}<small>${esc(r.ours_source || '')}</small></td><td>${esc(r.theirs)}<small>${esc(r.theirs_source || '')}</small></td><td>${esc(r.result)}</td></tr>`).join('');
      const ident = p.identidade || {};
      const price = p.preco || {};
      const score = (v) => v == null ? 'Não calculável' : `${esc(v)}/100`;
      const scores = `<div class="cmp-metrics"><article><span>Similaridade técnica</span><strong>${score(p.metrics?.technical_similarity)}</strong></article><article><span>Confiança das evidências</span><strong>${score(p.metrics?.evidence_confidence)}</strong></article><article><span>Cobertura dos atributos</span><strong>${score(p.metrics?.attribute_coverage)}</strong></article></div><p class="cmp-help">Índices provisórios, não probabilidades. Pesos: obrigatórios/impeditivos 4, relevantes 2, descritivos 1. Ausências críticas limitam a conclusão. ${esc(p.metrics?.not_calculable_reason || '')}</p>`;
      $('[data-cmp-detail]').innerHTML = `<div class="cmp-decision">${badge(p.decisao, p.decisao_rotulo)} <span>${esc(p.motivo)}</span></div>
        ${scores}
        <p class="cmp-help">Recuperado por: ${esc(p.recuperacao.join(', '))} · sentidos: ${esc((ident.sentidos || []).join(', '))} · códigos iguais: ${esc((ident.codigos_iguais || []).join(', ') || 'nenhum')} · ${esc(ident.fabricante || '')}${ident.ean ? ' · ' + esc(ident.ean) : ''}${ident.linha ? ' · ' + esc(ident.linha) : ''}${ident.conflito ? ' · ' + esc(ident.conflito) : ''}</p>
        <div class="cmp-sides">${sideHtml(p.externo_detalhe, 'Concorrente')}${sideHtml(p.proprio_detalhe, 'Nosso item')}</div>
        <h4>Requisitos (perfil da família ${esc(p.familia)})</h4>${reqs ? `<div class="table-scroll"><table class="cmp-table cmp-reqs"><thead><tr><th>Atributo</th><th>Nosso</th><th>Concorrente</th><th>Resultado</th></tr></thead><tbody>${reqs}</tbody></table></div>` : '<p class="cmp-muted">Perfil técnico pendente para esta família: sem requisitos definidos, decisão inconclusiva.</p>'}
        <h4>Preço</h4><p>${price.comparavel ? (price.oculto ? 'Diferença oculta para o seu nível de acesso.' : `Diferença: <strong>${esc(price.delta_pct)}%</strong> (condição do concorrente: ${esc(price.condicao_concorrente)})`) : `Bloqueado: ${esc((price.bloqueios || []).join(', '))}`}</p>
        ${p.revisoes?.length ? `<h4>Histórico de revisão</h4><ul>${p.revisoes.map((r) => `<li>${esc(r.decisao)} — ${esc(r.justificativa)} <small>${esc(new Date(r.em).toLocaleString('pt-BR'))}${r.substituida ? ' · substituída' : ''}</small></li>`).join('')}</ul>` : ''}
        ${canReview ? `<form class="cmp-review" data-cmp-review><h4>Revisão humana</h4><label><input type="radio" name="decision" value="mesmo_item" required> Mesmo item</label><label><input type="radio" name="decision" value="alternativa_validada"> Alternativa técnica validada</label><label><input type="radio" name="decision" value="rejeitado"> Rejeitar</label><label class="cmp-wide">Justificativa<textarea name="justification" minlength="5" maxlength="2000" required></textarea></label><button type="submit" class="button-primary">Registrar decisão</button></form>` : ''}`;
      const form = $('[data-cmp-review]');
      if (form) form.addEventListener('submit', async (e) => {
        e.preventDefault();
        const body = { pair_id: id, decision: form.decision.value, justification: form.justification.value.trim() };
        try { await request('/reviews', { method: 'POST', body: JSON.stringify(body) }); message('Decisão registrada. Ela prevalece nas próximas execuções.', 'success'); openPair(id); loadQueue(state.pages.queue); } catch (error) { message(error.message, 'error'); }
      });
    } catch (error) { $('[data-cmp-detail]').innerHTML = `<p class="cmp-muted">${esc(error.message)}</p>`; }
  }

  // ------------------------------------------------------------------ preços e famílias
  async function loadPrices() {
    try {
      const data = await request('/prices');
      $('[data-cmp-price-summary]').innerHTML = data.pares_comparaveis ? `<p><strong>${fmt(data.pares_comparaveis)}</strong> pares com preço comparável (${fmt(data.visiveis)} visíveis no seu nível de acesso).</p>` : '<p class="cmp-zero"><strong>0 pares com preço comparável</strong></p>';
      const deltas = data.deltas || [];
      if (deltas.length) {
        const buckets = [-50, -25, -10, -5, 0, 5, 10, 25, 50];
        const counts = new Array(buckets.length + 1).fill(0);
        deltas.forEach((d) => { let i = buckets.findIndex((b) => d < b); counts[i < 0 ? buckets.length : i] += 1; });
        const max = Math.max(...counts);
        $('[data-cmp-histogram]').innerHTML = counts.map((n, i) => `<div><i style="height:${max ? 100 * n / max : 0}%"></i><small>${i === 0 ? `< ${buckets[0]}%` : i === buckets.length ? `≥ ${buckets.at(-1)}%` : `${buckets[i - 1]}…${buckets[i]}%`}</small><b>${n}</b></div>`).join('');
      } else $('[data-cmp-histogram]').innerHTML = '';
      $('[data-cmp-price-blocks]').innerHTML = `<table class="cmp-table cmp-compact"><tbody>${Object.entries(data.bloqueios || {}).map(([k, v]) => `<tr><th>${esc(k)}</th><td>${fmt(v)}</td></tr>`).join('')}</tbody></table>`;
    } catch (error) { message(error.message, 'error'); }
  }
  async function loadFamilies() {
    try {
      const data = state.families || (state.families = await request('/families'));
      $('[data-cmp-matrix]').innerHTML = data.matriz.map((m) => `<tr><td>${esc(m.direction)}</td><td>${esc(m.source)}</td><td>${esc(m.family)}</td><td>${fmt(m.total)}</td><td>${fmt(m.classificacao_pendente)}</td><td>${fmt(m.pesquisados)}</td><td>${fmt(m.com_candidato)}</td><td>${fmt(m.confirmados)}</td><td>${fmt(m.inconclusivos)}</td><td>${fmt(m.sem_candidato)}</td><td>${fmt(m.elegiveis_preco)}</td><td>${esc(data.perfis[m.family]?.status || '—')}</td></tr>`).join('');
      $('[data-cmp-requirements]').innerHTML = `<p class="cmp-help">Perfis em versão ${esc(data.versao_perfis)}. Famílias sem regra técnica confiável ficam inconclusivas até a definição dos requisitos.</p><div class="table-scroll"><table class="cmp-table cmp-compact"><thead><tr><th>Família</th><th>Perfil</th><th>Registros</th><th>Requisitos ausentes frequentes</th><th>Ação</th></tr></thead><tbody>${data.fila_requisitos.sort((a, b) => b.registros - a.registros).map((q) => `<tr><td>${esc(q.family)}</td><td>${esc(q.status_perfil)}</td><td>${fmt(q.registros)}</td><td>${esc(Object.entries(q.requisitos_ausentes_frequentes || {}).map(([k, v]) => `${k} (${v})`).join(', '))}</td><td>${esc(q.acao)}</td></tr>`).join('')}</tbody></table></div>`;
    } catch (error) { message(error.message, 'error'); }
  }

  // ------------------------------------------------------------------ navegação
  const loaders = { pairs: () => loadPairs(state.pages.pairs), coverage: () => loadCoverage(state.pages.coverage), prices: loadPrices, queue: () => loadQueue(state.pages.queue), families: loadFamilies, issues: () => loadIssues(state.pages.issues) };
  const loaded = new Set();
  function show(view) {
    $$('[data-cmp-view]').forEach((b) => { const on = b.dataset.cmpView === view; b.classList.toggle('is-active', on); b.setAttribute('aria-selected', on); });
    $$('[data-cmp-panel]').forEach((p) => { p.hidden = p.dataset.cmpPanel !== view; });
    if (loaders[view] && !loaded.has(view)) { loaded.add(view); loaders[view](); }
    try { history.replaceState(null, '', '#' + view); } catch (e) { /* sem histórico */ }
  }
  $$('[data-cmp-view]').forEach((b) => b.addEventListener('click', () => show(b.dataset.cmpView)));
  $('[data-cmp-close]').addEventListener('click', () => $('[data-cmp-dialog]').close());
  $('[data-cmp-family-limit]').addEventListener('change', renderBars);
  $('[data-cmp-pair-filters]').addEventListener('submit', (e) => { e.preventDefault(); loaded.add('pairs'); loadPairs(1); });
  $('[data-cmp-queue-filters]').addEventListener('submit', (e) => { e.preventDefault(); loaded.add('queue'); loadQueue(1); });
  $('[data-cmp-coverage-filters]').addEventListener('submit', (e) => { e.preventDefault(); loaded.add('coverage'); loadCoverage(1); });
  $('[data-cmp-issue-filters]').addEventListener('submit', (e) => { e.preventDefault(); loaded.add('issues'); loadIssues(1); });
  $$('[data-cmp-export]').forEach((a) => a.addEventListener('click', (e) => {
    e.preventDefault();
    const kind = a.dataset.cmpExport;
    const form = kind === 'pares' ? $('[data-cmp-pair-filters]') : kind === 'cobertura' ? $('[data-cmp-coverage-filters]') : kind === 'fila' ? $('[data-cmp-queue-filters]') : kind === 'pendencias' ? $('[data-cmp-issue-filters]') : null;
    const q = form ? params(form) : new URLSearchParams();
    q.set('tipo', kind === 'fila' ? 'pares' : kind);
    if (state.overview?.run?.id) q.set('run_id', state.overview.run.id);
    if (kind === 'fila') q.set('fila', 'true');
    window.location.href = `${api}/export.csv?${q}`;
  }));

  (async () => {
    try {
      state.config = await request('/config');
      $$('[data-cmp-decisions]').forEach((s) => { s.innerHTML += Object.entries(state.config.decisoes).map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join(''); });
      $$('[data-cmp-states-select]').forEach((s) => { s.innerHTML += Object.entries(state.config.estados).map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join(''); });
      $$('[data-cmp-groups]').forEach((s) => { s.innerHTML += Object.entries(state.config.grupos || {}).map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join(''); });
      state.overview = await request('/overview');
      const fams = state.overview.familias.map((f) => f.family).sort();
      $$('[data-cmp-families]').forEach((s) => { s.innerHTML += fams.map((f) => `<option value="${esc(f)}">${esc(f)}</option>`).join(''); });
      // fontes da execução (inclui catálogos de fabricantes quando presentes)
      const runSources = Object.keys(state.overview.fontes || {});
      $$('[data-cmp-source-select]').forEach((s) => {
        const have = new Set([...s.options].map((o) => o.value));
        runSources.filter((c) => !have.has(c)).forEach((c) => s.insertAdjacentHTML('beforeend', `<option value="${esc(c)}">${esc(state.config.fontes?.[c] || c)}</option>`));
      });
      renderOverview(state.overview);
      // atalho do Dashboard (mapa competitivo): ?direction=externo&source=eco&grupo=lacuna&family=...#coverage
      const query = new URLSearchParams(location.search);
      const keys = ['direction', 'source', 'grupo', 'family', 'state', 'q'];
      if (keys.some((k) => query.has(k))) {
        const form = $('[data-cmp-coverage-filters]');
        keys.forEach((k) => {
          const field = form.elements[k];
          if (!field || !query.has(k)) return;
          const value = query.get(k);
          if (field.tagName === 'SELECT' && ![...field.options].some((o) => o.value === value)) field.insertAdjacentHTML('beforeend', `<option value="${esc(value)}">${esc(value)}</option>`);
          field.value = value;
        });
        show('coverage');
        return;
      }
      const initial = (location.hash || '').slice(1);
      if (loaders[initial]) show(initial);
    } catch (error) {
      $('[data-cmp-run]').textContent = '';
      message(error.message, 'error');
    }
  })();
})();
