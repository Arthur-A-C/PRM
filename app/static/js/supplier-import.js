/* Importação de fornecedores por CSV ou Excel (painel lateral em etapas). Todo conteúdo vindo da planilha usa textContent. */
function supplierImportDecisionDefaults(rows) {
  const decisions = {};
  for (const row of rows) {
    if (row.errors.length) decisions[row.row] = {action: 'skip'};
    else if (row.duplicates.length) decisions[row.row] = {action: 'skip'};
    else decisions[row.row] = {action: 'create'};
  }
  return decisions;
}

function supplierImportOpen(ctx) {
  'use strict';
  const dialog = document.getElementById('supplier-import-dialog');
  if (!dialog) return;
  const body = dialog.querySelector('[data-import-body]');
  const foot = dialog.querySelector('[data-import-foot]');
  const steps = dialog.querySelectorAll('[data-import-step]');
  const api = '/api/v1/fornecedores/importacao';
  const csrf = () => document.querySelector('[name=csrf_token]')?.value || '';
  const node = (tag, text, cls) => { const el = document.createElement(tag); if (text != null) el.textContent = text; if (cls) el.className = cls; return el; };
  const state = {run: null, analysis: null, mapping: {}, validation: null, decisions: {}, filter: 'problems', sheetStage: false, file: null, delimiter: '', ignored: []};

  async function call(path, method = 'GET', payload) {
    const form = payload instanceof FormData;
    const response = await fetch(api + path, {method, credentials: 'same-origin',
      headers: {'X-CSRF-Token': csrf(), ...(!form && payload ? {'Content-Type': 'application/json'} : {})},
      body: payload ? (form ? payload : JSON.stringify(payload)) : undefined});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) { const error = Error(typeof data.detail === 'string' ? data.detail : data.detail?.message || 'Falha ' + response.status); error.detail = data.detail; throw error; }
    return data;
  }
  function step(index) { steps.forEach((s, i) => { s.classList.toggle('is-current', i === index); s.classList.toggle('is-done', i < index); }); }
  function actions(...buttons) { foot.replaceChildren(...buttons); }
  function btn(text, onClick, cls = 'button-secondary') {
    const b = node('button', text, cls); b.type = 'button';
    b.onclick = async () => { if (b.disabled) return; b.disabled = true; b.setAttribute('aria-busy', 'true');
      try { await onClick(); } catch (error) { showError(error); } finally { b.disabled = false; b.removeAttribute('aria-busy'); } };
    return b;
  }
  function showError(error) {
    let box = body.querySelector('.imp-error');
    if (!box) { box = node('div', '', 'imp-error'); box.setAttribute('role', 'alert'); body.prepend(box); }
    box.replaceChildren(node('strong', error.message));
    const problems = error.detail?.problems || [];
    if (problems.length) { const list = node('ul'); problems.slice(0, 30).forEach(p => list.append(node('li', `Linha ${p.row}: ${p.error}${p.details ? ' (' + p.details.join('; ') + ')' : ''}`))); box.append(list); }
    box.scrollIntoView?.({block: 'nearest'});
  }

  // 1 · envio -------------------------------------------------------------------------------------------
  function upload() {
    step(0); body.replaceChildren();
    const intro = node('p', 'Envie a planilha em Excel (.xlsx) ou CSV. No modelo PPRM03 - CARDS só a aba Analítico Geral é lida (Plano de Ação e Legenda são referência). Nada é gravado até a confirmação final; novos fornecedores entram em Em análise e nenhuma tarefa é criada no Planner.', 'imp-intro');
    const template = node('a', 'Baixar CSV modelo', 'button-secondary'); template.href = api + '/modelo.csv';
    const form = node('form', null, 'imp-upload');
    const drop = node('label', null, 'imp-drop');
    const input = node('input'); input.type = 'file'; input.name = 'file'; input.accept = '.xlsx,.csv,text/csv,.txt'; input.required = true;
    drop.append(node('strong', 'Escolha o arquivo (.xlsx ou .csv)'), node('small', 'Excel até 5 MiB, CSV até 2 MiB; até 2.000 linhas. Fórmulas e macros não são executadas.'), input);
    const sep = node('label', null, 'imp-inline'); sep.append(node('span', 'Separador'));
    const select = node('select'); select.name = 'delimiter';
    [['', 'Detectar automaticamente'], [';', 'Ponto e vírgula (;)'], [',', 'Vírgula (,)'], ['\t', 'Tabulação'], ['|', 'Barra vertical (|)']].forEach(([v, t]) => { const o = node('option', t); o.value = v; select.append(o); });
    sep.append(select);
    form.append(drop, sep);
    body.append(intro, template, form);
    input.addEventListener('change', () => { drop.querySelector('strong').textContent = input.files[0]?.name || 'Escolha o arquivo (.xlsx ou .csv)'; });
    actions(btn('Cancelar', () => dialog.close()), btn('Analisar planilha', async () => {
      if (!input.files[0]) throw Error('Escolha o arquivo.');
      state.file = input.files[0]; state.delimiter = select.value; await send();
    }, 'button-primary'));
  }

  async function send(sheet = '') {
    const data = new FormData(); data.append('file', state.file); if (state.delimiter) data.append('delimiter', state.delimiter); if (sheet) data.append('sheet', sheet);
    state.analysis = await call('/analisar', 'POST', data); state.run = state.analysis.run_id; state.mapping = {...state.analysis.mapping}; state.ignored = [];
    mapping();
  }

  // 2 · prévia e mapeamento ------------------------------------------------------------------------------
  function mapping() {
    step(1); body.replaceChildren();
    const a = state.analysis;
    const facts = node('div', null, 'imp-facts');
    const facts_list = a.format === 'xlsx'
      ? [['Arquivo', a.file_name], ['Aba lida', a.sheet], ['Cabeçalho na linha', String(a.header_row)], ['Linhas de fornecedores', String(a.rows_total)], ['Colunas', String(a.headers.length)]]
      : [['Arquivo', a.file_name], ['Linhas de dados', String(a.rows_total)], ['Codificação', a.encoding], ['Separador', a.delimiter], ['Colunas', String(a.headers.length)]];
    facts_list.forEach(([k, v]) => { const f = node('div'); f.append(node('small', k), node('strong', v)); facts.append(f); });
    body.append(facts);
    if (a.format === 'xlsx' && a.sheets.length > 1) {
      const pick = node('label', null, 'imp-inline'); pick.append(node('span', 'Aba de origem dos fornecedores'));
      const sel = node('select'); a.sheets.forEach(n => { const o = node('option', n); o.value = n; sel.append(o); }); sel.value = a.sheet;
      sel.onchange = async () => { try { await send(sel.value); } catch (error) { sel.value = a.sheet; showError(error); } };
      pick.append(sel); body.append(pick, node('small', 'As outras abas (ex.: Plano de Ação, Legenda) são referência e não viram fornecedores.', 'imp-intro'));
    }
    if (a.skipped_rows?.length) {
      const sk = node('details', null, 'imp-preview'); sk.append(node('summary', `${a.skipped_rows.length} linha(s) ignorada(s): títulos, subtítulos e seções`));
      const ul = node('ul'); a.skipped_rows.slice(0, 30).forEach(r => ul.append(node('li', `Linha ${r.row} · ${r.reason}: ${r.text}`))); sk.append(ul); body.append(sk);
    }
    if (a.previous_imports.length) {
      const warn = node('div', null, 'imp-warning');
      warn.append(node('strong', 'Este mesmo arquivo já foi importado.'), node('p', 'As linhas já importadas serão reconhecidas como duplicadas e ignoradas por padrão; nada é criado em dobro.'));
      body.append(warn);
    }
    const preview = node('details', null, 'imp-preview'); preview.open = true;
    preview.append(node('summary', `Prévia (${Math.min(a.sample.length, 20)} primeiras linhas)`));
    const scroll = node('div', null, 'imp-table-scroll'); const table = node('table', null, 'imp-table');
    const head = node('tr'); a.headers.forEach(h => head.append(node('th', h))); const thead = node('thead'); thead.append(head); table.append(thead);
    const tbody = node('tbody'); a.sample.forEach(r => { const tr = node('tr'); r.forEach(c => tr.append(node('td', c))); tbody.append(tr); }); table.append(tbody);
    scroll.append(table); preview.append(scroll); body.append(preview);
    // Coluna "Fase": em CSVs antigos era a etapa do Kanban; no PPRM03 é a fase comercial. Sem certeza, a escolha é obrigatória.
    (a.ambiguous || []).forEach(item => {
      const box = node('div', null, item.required ? 'imp-warning imp-ambiguous' : 'imp-intro imp-ambiguous');
      box.append(node('strong', item.required ? `Escolha o que a coluna “${item.header}” representa` : `Coluna “${item.header}”: ${item.suggestion === 'stage' ? 'etapa do Kanban' : 'fase comercial'} (${item.reason})`));
      if (item.examples?.length) box.append(node('small', 'Exemplos: ' + item.examples.join(' · ')));
      const pick = node('select'); pick.setAttribute('aria-label', 'Uso da coluna ' + item.header); pick.dataset.ambiguous = item.header;
      [['', '— escolha —'], ['stage', 'Etapa do Kanban (só vale com a opção de gestor; nunca move fornecedor existente)'], ['phase', 'Fase comercial (ficha)'], ['__ignore', 'Não importar esta coluna']]
        .forEach(([v, t]) => { const o = node('option', t); o.value = v; pick.append(o); });
      const currentField = Object.keys(state.mapping).find(k => state.mapping[k] === item.header);
      pick.value = currentField || (state.ignored.includes(item.header) ? '__ignore' : '');
      pick.onchange = () => {
        Object.keys(state.mapping).forEach(k => { if (state.mapping[k] === item.header) delete state.mapping[k]; });
        state.ignored = state.ignored.filter(h => h !== item.header);
        if (pick.value === '__ignore') state.ignored.push(item.header); else if (pick.value) state.mapping[pick.value] = item.header;
        mapping();
      };
      box.append(pick); body.append(box);
    });
    const grid = node('div', null, 'imp-mapping'); body.append(node('h3', 'Associe as colunas aos campos do PRM'), grid);
    Object.entries(a.fields).forEach(([field, label]) => {
      const wrap = node('label'); wrap.append(node('span', label + (a.required.includes(field) ? ' *' : '')));
      const select = node('select'); select.dataset.field = field;
      const none = node('option', '— não importar —'); none.value = ''; select.append(none);
      a.headers.forEach(h => { const o = node('option', h); o.value = h; select.append(o); });
      select.value = state.mapping[field] || ''; select.onchange = () => { state.mapping[field] = select.value; };
      wrap.append(select); grid.append(wrap);
    });
    if (ctx.cfg.manager) {
      const stage = node('label', null, 'imp-check'); const box = node('input'); box.type = 'checkbox'; box.checked = state.sheetStage;
      box.onchange = () => { state.sheetStage = box.checked; };
      stage.append(box, node('span', 'Usar a etapa do Kanban informada na planilha (sem esta opção, todos entram em Em análise).'));
      body.append(stage);
    }
    actions(btn('Voltar', upload), btn('Validar registros', validate, 'button-primary'));
  }

  // 3 · validação e duplicidades ---------------------------------------------------------------------------
  async function validate() {
    const mapping = Object.fromEntries(Object.entries(state.mapping).filter(([, v]) => v));
    state.validation = await call(`/${state.run}/validar`, 'POST', {mapping, use_sheet_stage: state.sheetStage, ignored_headers: state.ignored});
    state.decisions = supplierImportDecisionDefaults(state.validation.rows);
    review();
  }
  function decisionControl(row) {
    const box = node('div', null, 'imp-decision');
    const current = state.decisions[row.row];
    const select = node('select'); select.setAttribute('aria-label', `Decisão da linha ${row.row}`);
    const choices = row.errors.length ? [['skip', 'Ignorar linha (com erro)']] :
      [['skip', 'Ignorar'], ['create', row.duplicates.length ? 'Criar novo (empresa distinta)' : 'Criar'], ...(row.duplicates.some(d => d.can_update) ? [['update', 'Atualizar existente…']] : [])];
    choices.forEach(([v, t]) => { const o = node('option', t); o.value = v; select.append(o); });
    select.value = current.action;
    const extra = node('div', null, 'imp-decision-extra');
    const paint = () => {
      extra.replaceChildren();
      const d = state.decisions[row.row];
      if (d.action === 'create' && row.duplicates.some(x => x.strong)) {
        const c = node('label', null, 'imp-check'); const i = node('input'); i.type = 'checkbox'; i.checked = !!d.confirm_distinct;
        i.onchange = () => { d.confirm_distinct = i.checked; }; c.append(i, node('span', 'Confirmo que é uma empresa diferente do registro semelhante.')); extra.append(c);
      }
      if (d.action === 'update') {
        const target = node('select'); row.duplicates.filter(x => x.can_update).forEach(x => { const o = node('option', `${x.name} · ${x.stage}`); o.value = x.id; target.append(o); });
        d.target_id = d.target_id || target.value; target.value = d.target_id; target.onchange = () => { d.target_id = target.value; };
        extra.append(target, node('small', 'Atualizar somente os campos marcados (os demais dados, contatos e documentos ficam como estão):'));
        const fields = node('div', null, 'imp-fields'); d.fields = d.fields || [];
        const options = Object.entries(state.validation.updatable_fields).filter(([k]) => row.values[k]);
        if (row.values.contact_name || row.values.email_commercial) options.push(['contact', 'Adicionar contato (se ainda não existir)']);
        options.forEach(([k, label]) => { const l = node('label', null, 'imp-check'); const i = node('input'); i.type = 'checkbox'; i.checked = d.fields.includes(k);
          i.onchange = () => { d.fields = i.checked ? [...new Set([...d.fields, k])] : d.fields.filter(f => f !== k); }; l.append(i, node('span', label)); fields.append(l); });
        extra.append(fields);
      }
    };
    select.onchange = () => { state.decisions[row.row] = {action: select.value}; paint(); };
    paint(); box.append(select, extra); return box;
  }
  function review() {
    step(2); body.replaceChildren();
    const v = state.validation, s = v.summary;
    const chips = node('div', null, 'imp-summary');
    [['Linhas', v.rows_total, ''], ['Válidas', s.valid, 'is-ok'], ['Com erro', s.errors, s.errors ? 'is-alert' : ''], ['Possíveis duplicados', s.duplicates, s.duplicates ? 'is-warn' : ''], ['Com avisos', s.warnings, ''], ['Valores para revisão', s.unrecognized || 0, s.unrecognized ? 'is-warn' : '']]
      .forEach(([k, n, cls]) => { const c = node('div', null, 'imp-chip ' + cls); c.append(node('strong', String(n)), node('small', k)); chips.append(c); });
    body.append(chips, node('p', 'Nada foi gravado ainda. Linhas com erro só podem ser ignoradas; possíveis duplicados exigem a sua decisão. Nomes parecidos não são tratados como a mesma empresa automaticamente.', 'imp-intro'));
    const filter = node('div', null, 'imp-filter'); [['problems', 'Somente erros e duplicados'], ['all', 'Todas as linhas']].forEach(([k, t]) => {
      const b = node('button', t); b.type = 'button'; b.setAttribute('aria-pressed', String(state.filter === k)); b.onclick = () => { state.filter = k; review(); }; filter.append(b); });
    body.append(filter);
    const list = node('div', null, 'imp-rows');
    const rows = v.rows.filter(r => state.filter === 'all' || r.errors.length || r.duplicates.length);
    if (!rows.length) list.append(node('p', 'Nenhum erro ou duplicado encontrado. Todas as linhas estão prontas para importar.', 'imp-empty'));
    rows.slice(0, 500).forEach(row => {
      const card = node('article', null, 'imp-row' + (row.errors.length ? ' has-error' : row.duplicates.length ? ' has-duplicate' : ''));
      const head = node('header'); head.append(node('span', 'Linha ' + row.row, 'imp-row-n'), node('strong', row.values.name || '(sem nome)'),
        node('small', [row.values.website, row.values.city, row.values.country, 'Etapa: ' + (ctx.cfg.stages[row.stage] || row.stage), 'Resp.: ' + row.responsible].filter(Boolean).join(' · ')));
      card.append(head);
      const v = ctx.cfg.commercial, cm = row.commercial || {};
      const profile = v ? [cm.target_bus && 'BU: ' + cm.target_bus.map(b => v.bus[b] || b).join(', '), cm.classification && 'Classificação: ' + cm.classification,
        cm.importance && 'Grau: ' + cm.importance, cm.relationship_status && 'Status: ' + v.status[cm.relationship_status], cm.partner_score != null && 'Score: ' + cm.partner_score,
        cm.phase && 'Fase: ' + cm.phase].filter(Boolean) : [];
      if (profile.length) card.append(node('small', profile.join(' · '), 'imp-profile'));
      row.errors.forEach(e => card.append(node('p', '✕ ' + e, 'imp-msg is-alert')));
      row.warnings.forEach(w => card.append(node('p', '⚠ ' + w, 'imp-msg is-warn')));
      if (row.duplicates.length) {
        const dup = node('ul', null, 'imp-dups');
        row.duplicates.forEach(d => { const li = node('li'); li.append(node('strong', d.name), node('span', [d.stage, d.responsible].filter(Boolean).join(' · ')), node('small', d.labels.join(' · '), d.strong ? 'is-strong' : '')); dup.append(li); });
        card.append(dup);
      }
      card.append(decisionControl(row)); list.append(card);
    });
    if (rows.length > 500) list.append(node('p', `Mostrando 500 de ${rows.length}. As demais seguem a decisão sugerida (ignorar).`, 'imp-empty'));
    body.append(list);
    const creating = () => Object.values(state.decisions).filter(d => d.action === 'create').length;
    actions(btn('Voltar ao mapeamento', mapping), btn(`Confirmar importação`, confirm, 'button-primary'));
    foot.prepend(node('small', `${creating()} novo(s) · ${Object.values(state.decisions).filter(d => d.action === 'update').length} atualização(ões) · ${Object.values(state.decisions).filter(d => d.action === 'skip').length} ignorada(s)`, 'imp-foot-count'));
  }

  // 4 · confirmação e relatório -----------------------------------------------------------------------------
  async function confirm() {
    const mapping = Object.fromEntries(Object.entries(state.mapping).filter(([, v]) => v));
    const report = await call(`/${state.run}/confirmar`, 'POST', {mapping, decisions: state.decisions, use_sheet_stage: state.sheetStage, ignored_headers: state.ignored});
    finish(report);
    await ctx.refresh();
  }
  function finish(report) {
    step(3); body.replaceChildren();
    const s = report.summary || {};
    if (report.already_imported) body.append(node('div', 'Esta importação já tinha sido concluída; nada foi gravado de novo.', 'imp-warning'));
    const chips = node('div', null, 'imp-summary');
    [['Criados', s.created, 'is-ok'], ['Atualizados', s.updated, ''], ['Ignorados', s.skipped, ''], ['Contatos criados', s.contacts_created, '']]
      .forEach(([k, n, cls]) => { const c = node('div', null, 'imp-chip ' + cls); c.append(node('strong', String(n || 0)), node('small', k)); chips.append(c); });
    body.append(chips, node('p', `Arquivo ${report.file_name} · concluído em ${new Date(report.completed_at).toLocaleString('pt-BR')} por ${report.actor}. Cada fornecedor criado ou atualizado registra a importação no próprio histórico.`, 'imp-intro'));
    const table = node('table', null, 'imp-table'); const head = node('tr'); ['Linha', 'Resultado', 'Fornecedor', 'Etapa'].forEach(h => head.append(node('th', h)));
    const thead = node('thead'); thead.append(head); table.append(thead); const tbody = node('tbody');
    (report.rows || []).forEach(r => { const tr = node('tr'); tr.append(node('td', String(r.row)), node('td', {created: 'Criado', updated: 'Atualizado', skipped: 'Ignorado'}[r.action] || r.action));
      const cell = node('td'); if (r.supplier_id) { const a = node('a', r.name); a.href = '/fornecedores?fornecedor=' + r.supplier_id; cell.append(a); } else cell.textContent = r.name || ''; tr.append(cell, node('td', r.stage || '')); tbody.append(tr); });
    table.append(tbody); const scroll = node('div', null, 'imp-table-scroll'); scroll.append(table); body.append(scroll);
    actions(btn('Fechar', () => dialog.close(), 'button-primary'));
  }

  dialog.querySelector('[data-import-close]').onclick = () => dialog.close();
  upload();
  dialog.showModal();
}
if (typeof module !== 'undefined') module.exports = {supplierImportDecisionDefaults};
