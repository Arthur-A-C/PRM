/* Ficha comercial do fornecedor (modelo PPRM03 - CARDS). Todo conteúdo do usuário via textContent.
   Vazio = ainda não avaliado; nada aqui muda etapa do Kanban, aprova fornecedor ou calcula prioridade. */
function supplierProfileDiff(before, form) {
  const out = {};
  for (const [key, value] of Object.entries(form)) {
    const old = before[key] ?? null;
    const same = Array.isArray(value) ? JSON.stringify(value) === JSON.stringify(old || []) : (value ?? null) === old || (value === '' && old == null);
    if (!same) out[key] = value === '' ? null : value;
  }
  return out;
}

function supplierProfileChips(commercial, vocab) {
  const c = commercial || {}, chips = [];
  if (c.relationship_status) chips.push({text: vocab.status[c.relationship_status], tone: 'status-' + c.relationship_status, title: 'Status do relacionamento'});
  if (c.importance) chips.push({text: 'Grau ' + c.importance, tone: 'importance-' + c.importance, title: vocab.importance[String(c.importance)]});
  if (c.classification) chips.push({text: c.classification, tone: 'classification', title: 'Classificação (código da planilha)'});
  (c.target_bus || []).forEach(b => chips.push({text: vocab.bus[b] || b, tone: 'bu', title: 'BU direcionada'}));
  return chips;
}

function supplierProfileRender(ctx) {
  'use strict';
  const {current, cfg, node, button, request, message, reload} = ctx;
  const vocab = cfg.commercial;
  const c = {...((current.data || {}).commercial || {})};
  const base = {...c, segment: current.data.segment || '', website: current.data.website || '', email: current.data.email || ''};
  const body = ctx.body;
  const uid = Math.random().toString(36).slice(2, 8);
  const values = {};
  const readers = [];

  const section = (title, hint) => { const s = node('section'); s.className = 'spf-section'; const h = node('header'); h.append(node('h4', title)); if (hint) h.append(node('small', hint)); s.append(h); const grid = node('div'); grid.className = 'spf-grid'; s.append(grid); body.append(s); return grid; };
  const wrap = (grid, label, control, help, wide) => { const l = node('label'); l.className = 'spf-field' + (wide ? ' is-wide' : ''); l.append(node('span', label), control); if (help) { const h = node('small', help); h.className = 'spf-help'; l.append(h); } grid.append(l); return l; };
  const empty = '— não avaliado —';
  const select = (key, options, label, grid, help) => { const s = node('select'); s.name = key; const o = node('option', empty); o.value = ''; s.append(o);
    Object.entries(options).forEach(([k, v]) => { const opt = node('option', v); opt.value = k; s.append(opt); }); s.value = base[key] == null ? '' : String(base[key]);
    readers.push(() => { values[key] = s.value === '' ? null : (key === 'importance' ? Number(s.value) : s.value); }); return wrap(grid, label, s, help); };
  const text = (key, label, grid, opts = {}) => { const i = node(opts.multiline ? 'textarea' : 'input'); i.name = key; if (!opts.multiline) i.type = opts.type || 'text';
    i.value = base[key] == null ? '' : String(base[key]); if (opts.max) i.maxLength = opts.max; if (opts.list) { const id = `spf-${key}-${uid}`; const dl = node('datalist'); dl.id = id; opts.list.forEach(v => { const o = node('option'); o.value = v; dl.append(o); }); i.setAttribute('list', id); grid.append(dl); }
    if (opts.placeholder) i.placeholder = opts.placeholder;
    readers.push(() => { const v = i.value.trim(); values[key] = opts.type === 'number' ? (v === '' ? null : Number(v.replace(',', '.'))) : (key === 'classification' ? v.toUpperCase() : v); });
    return wrap(grid, label, i, opts.help, opts.wide); };

  // cabeçalho da ficha
  const intro = node('div'); intro.className = 'spf-intro';
  intro.append(node('p', 'Campos vazios ficam como “não avaliado”. Status do relacionamento, grau, score e fase são independentes da etapa do Kanban e não aprovam o fornecedor.'));
  const src = c.source;
  if (src) intro.append(node('small', `Importado de ${src.file || 'planilha'}${src.sheet ? ' · aba ' + src.sheet : ''} · linha ${src.row} · ${new Date(src.imported_at).toLocaleDateString('pt-BR')}`));
  if (c.updated_at) intro.append(node('small', `Última edição da ficha: ${new Date(c.updated_at).toLocaleString('pt-BR')} por ${(Object.fromEntries(cfg.users.map(u => [u.id, u.name])))[c.updated_by] || 'usuário'}`));
  body.append(intro);

  // A. Dados gerais
  let g = section('Dados gerais', 'Empresa, localização, BU e origem');
  const name = node('input'); name.value = current.name; name.disabled = true; wrap(g, 'Nome da empresa', name, 'Renomeie em Visão geral → Editar');
  const country = node('input'); const listId = 'spf-countries-' + uid; country.setAttribute('list', listId); country.placeholder = 'Digite para buscar (lista ISO 3166)';
  const dl = node('datalist'); dl.id = listId; vocab.countries.forEach(item => { const o = node('option'); o.value = item.name; dl.append(o); }); g.append(dl);
  const byName = Object.fromEntries(vocab.countries.map(item => [item.name.toLocaleLowerCase('pt-BR'), item.code]));
  const named = vocab.countries.find(item => item.code === base.country_code);
  country.value = named ? named.name : '';
  const countryHelp = !named && current.data.country ? `Texto atual sem país ISO correspondente: “${current.data.country}”` : 'País da lista ISO; o código é guardado junto';
  wrap(g, 'País', country, countryHelp);
  readers.push(() => { const v = country.value.trim(); values.country_code = v ? (byName[v.toLocaleLowerCase('pt-BR')] || '__invalid__') : null; });
  text('region', 'Região', g, {list: vocab.regions, max: 100, help: 'Livre (ex.: valores da planilha); revise quando precisar'});
  const bus = node('div'); bus.className = 'spf-chips'; bus.setAttribute('role', 'group'); bus.setAttribute('aria-label', 'BU direcionada');
  const chosen = new Set(base.target_bus || []);
  Object.entries(vocab.bus).forEach(([key, label]) => { const l = node('label'); l.className = 'spf-chip'; const i = node('input'); i.type = 'checkbox'; i.value = key; i.checked = chosen.has(key);
    i.onchange = () => { if (i.checked && key === 'a_definir') bus.querySelectorAll('input').forEach(x => { if (x !== i) x.checked = false; }); if (i.checked && key !== 'a_definir') { const ad = bus.querySelector('input[value="a_definir"]'); if (ad) ad.checked = false; } };
    l.append(i, node('span', label)); bus.append(l); });
  wrap(g, 'BU direcionada', bus, 'Classificação comercial: não muda organização, responsável nem permissões', true);
  readers.push(() => { const list = [...bus.querySelectorAll('input:checked')].map(i => i.value); values.target_bus = list.length ? list : null; });
  text('segment', 'Principal produto / segmento', g, {max: 4000});
  text('website', 'Website', g, {type: 'text', max: 4000, placeholder: 'empresa.com'});
  text('source_event', 'Fonte / evento de origem', g, {max: 200, placeholder: 'Ex.: SPS, Computex 2025, Pesquisa'});
  const primary = (current.contacts || []).find(x => x.data?.is_primary) || (current.contacts || [])[0];
  const contact = node('input'); contact.disabled = true; contact.value = primary ? [primary.data.name, primary.data.email].filter(Boolean).join(' · ') : 'Nenhum contato';
  wrap(g, 'Contato principal', contact, 'Gerencie na aba Contatos');
  text('email', 'E-mail', g, {type: 'email', max: 4000});
  text('source_ref', 'Identificador original da planilha (#)', g, {max: 50});

  // B. Classificação comercial
  g = section('Classificação comercial', 'Códigos e escalas da planilha PPRM03');
  text('classification', 'Classificação', g, {list: vocab.classifications, max: 10, help: 'Código como na planilha (P, I, R, VIP…). A legenda não define as siglas.'});
  select('importance', vocab.importance, 'Grau de importância', g, '1 = máxima prioridade · 4 e 5 = importância menor');
  select('giro_nicho', vocab.giro, 'Giro/Nicho', g);
  select('software', vocab.tristate, 'Software', g);
  select('market_potential', vocab.potential, 'Potencial de mercado', g, base.market_potential ? vocab.potential_legend[base.market_potential] : '');
  text('programming', 'Programação', g, {max: 100, help: ctx.hints?.programming || 'Significado não documentado na planilha: o valor é guardado como veio.'});
  select('brazil_presence', vocab.tristate, 'Presença no Brasil', g);
  text('partner_score', 'Score do parceiro (0–100)', g, {type: 'number', help: 'Informação independente: não define prioridade nem fase.'});
  select('maturity', vocab.maturity, 'Maturidade da empresa', g);
  if (c.source?.original && Object.keys(c.source.original).length) {
    const box = node('div'); box.className = 'spf-original'; box.append(node('strong', 'Valores da planilha não reconhecidos (guardados como vieram):'));
    const ul = node('ul'); Object.entries(c.source.original).forEach(([k, v]) => ul.append(node('li', `${vocab.labels[k] || k}: ${v}`))); box.append(ul); g.append(box);
  }

  // C. Relacionamento e plano de ação
  g = section('Relacionamento e plano de ação', 'Independente da etapa do Kanban');
  select('relationship_status', vocab.status, 'Status do relacionamento', g, base.relationship_status ? vocab.status_legend[base.relationship_status] : '');
  const owner = node('input'); owner.disabled = true; owner.value = (Object.fromEntries(cfg.users.map(u => [u.id, u.name])))[current.responsible_user_id] || '—';
  wrap(g, 'Responsável', owner, c.responsible_label ? `Na planilha: ${c.responsible_label}. Altere o responsável no topo da ficha.` : 'Altere no topo da ficha');
  text('phase', 'Fase de atuação', g, {list: vocab.phases, max: 200, help: 'Nome da fase como na planilha. Não é calculada pelo grau nem pelo score.', wide: true});
  text('next_actions', 'Próximas ações', g, {multiline: true, max: 4000, wide: true});
  text('comments', 'Comentários', g, {multiline: true, max: 4000, wide: true});
  const next = node('input'); next.disabled = true;
  next.value = current.data.next_action ? `${current.data.next_action}${current.data.next_action_date ? ' · ' + current.data.next_action_date.split('-').reverse().join('/') : ''}` : 'Sem próxima ação com data';
  wrap(g, 'Data da próxima ação', next, 'Defina em “Próximos passos” (aparece no Planner)', true);

  // salvar
  const bar = node('div'); bar.className = 'spf-save'; const error = node('p'); error.className = 'spf-error'; error.setAttribute('role', 'alert');
  const save = button('Salvar ficha comercial', async () => {
    error.textContent = ''; readers.forEach(r => r());
    if (values.country_code === '__invalid__') { error.textContent = 'Escolha um país da lista.'; return; }
    const changes = supplierProfileDiff(base, values);
    if (!Object.keys(changes).length) { message('Nada alterado na ficha comercial.'); return; }
    try { await request('/' + current.id + '/comercial', 'PATCH', {expected_updated_at: current.updated_at, ...changes}); message('Ficha comercial salva', 'success'); await reload('Ficha comercial'); }
    catch (problem) { error.textContent = problem.message; throw problem; }
  }, 'button-primary');
  if (current.archived_at) { save.disabled = true; save.title = 'Fornecedor arquivado'; }
  bar.append(error, save); body.append(bar);

  // Planner: tarefas reais ligadas ao fornecedor
  const pl = node('section'); pl.className = 'spf-section spf-planner'; const ph = node('header'); ph.append(node('h4', 'Tarefas no Planner'), node('small', 'Criadas só quando você pede; ficam ligadas a este fornecedor'));
  pl.append(ph);
  const tasks = current.planner_tasks || [];
  if (!tasks.length) pl.append(node('p', 'Nenhuma tarefa do Planner ligada a este fornecedor.'));
  const list = node('ul'); list.className = 'spf-tasks';
  tasks.forEach(t => { const li = node('li'); const a = node('a', t.title); a.href = '/planner?activity=' + encodeURIComponent(t.id); li.append(a,
    node('small', [{todo: 'A fazer', in_progress: 'Em andamento', done: 'Concluída', cancelled: 'Cancelada', waiting_external: 'Aguardando', blocked: 'Bloqueada'}[t.status] || t.status,
      t.due_date ? t.due_date.slice(0, 10).split('-').reverse().join('/') : 'sem prazo'].join(' · '))); list.append(li); });
  if (tasks.length) pl.append(list);
  const quick = node('div'); quick.className = 'spf-quick';
  vocab.action_templates.forEach(title => quick.append(button('+ ' + title, () => title === 'Agendar reunião' ? ctx.scheduleMeeting() : taskForm(title))));
  quick.append(button('Associar tarefa existente…', linkForm));
  pl.append(quick); const composer = node('div'); pl.append(composer); body.append(pl);

  function taskForm(title) {
    composer.replaceChildren(); const box = node('form'); box.className = 'spf-composer';
    const t = node('input'); t.value = `${title} — ${current.name}`; t.maxLength = 240; t.required = true;
    const d = node('input'); d.type = 'date'; d.value = new Date(Date.now() + 2 * 864e5).toLocaleDateString('en-CA');
    const who = node('select'); (cfg.manager ? cfg.users : cfg.users.filter(u => u.id === cfg.user_id)).forEach(u => { const o = node('option', u.name); o.value = u.id; who.append(o); }); who.value = current.responsible_user_id;
    const none = node('input'); none.type = 'checkbox';
    const lab = (txt, el) => { const l = node('label'); l.append(node('span', txt), el); return l; };
    const nl = node('label'); nl.className = 'spf-chip'; nl.append(none, node('span', 'Sem prazo'));
    const err = node('p'); err.className = 'spf-error'; err.setAttribute('role', 'alert');
    const ok = node('button', 'Criar no Planner'); ok.type = 'submit'; ok.className = 'button-primary';
    box.append(lab('Título', t), lab('Prazo', d), lab('Responsável', who), nl, err, ok, button('Cancelar', () => composer.replaceChildren()));
    box.onsubmit = async event => { event.preventDefault(); ok.disabled = true; err.textContent = '';
      try { const r = await fetch('/api/v1/planner/items', {method: 'POST', credentials: 'same-origin', headers: {'X-CSRF-Token': document.querySelector('[name=csrf_token]')?.value || '', 'Content-Type': 'application/json'},
          body: JSON.stringify({type: 'task', origin: 'supplier', supplier_id: current.id, title: t.value.trim(), date: none.checked ? null : d.value || null, assignee_user_id: who.value, no_deadline_accepted: none.checked})});
        const data = await r.json().catch(() => ({})); if (!r.ok) throw Error(typeof data.detail === 'string' ? data.detail : 'Não foi possível criar a tarefa.');
        message('Tarefa criada no Planner e ligada ao fornecedor', 'success'); await reload('Ficha comercial'); }
      catch (problem) { err.textContent = problem.message; } finally { ok.disabled = false; } };
    composer.append(box); t.focus();
  }
  async function linkForm() {
    composer.replaceChildren(); const box = node('div'); box.className = 'spf-composer';
    const q = node('input'); q.type = 'search'; q.placeholder = 'Buscar tarefa aberta do Planner'; const results = node('ul'); results.className = 'spf-tasks';
    const load = async () => { const data = await request('/' + current.id + '/planner/candidatos?q=' + encodeURIComponent(q.value)); results.replaceChildren();
      if (!data.items.length) results.append(node('li', 'Nenhuma tarefa aberta sem fornecedor.'));
      data.items.forEach(item => { const li = node('li'); li.append(node('span', item.title + (item.due_date ? ' · ' + item.due_date.split('-').reverse().join('/') : '')),
        button('Associar', async () => { await request('/' + current.id + '/planner/vincular', 'POST', {activity_id: item.id}); message('Tarefa associada ao fornecedor', 'success'); await reload('Ficha comercial'); })); results.append(li); }); };
    let timer; q.oninput = () => { clearTimeout(timer); timer = setTimeout(() => load().catch(e => message(e.message, 'error')), 250); };
    box.append(q, results, button('Fechar', () => composer.replaceChildren())); composer.append(box); await load(); q.focus();
  }

  // D. Histórico comercial (resumo; o histórico completo segue na aba Histórico)
  const hist = node('section'); hist.className = 'spf-section'; const hh = node('header'); hh.append(node('h4', 'Histórico da ficha'), node('small', 'Classificação, responsável, status, aprovação e tarefas'));
  hist.append(hh);
  const relevant = (current.history || []).filter(h => ['commercial_updated', 'responsible_changed', 'stage_changed', 'supplier_approved', 'supplier_imported', 'supplier_import_updated', 'planner_task_created', 'planner_task_linked', 'meeting_scheduled', 'task_created', 'document_uploaded', 'interaction_created'].includes(h.event)).slice(0, 12);
  if (!relevant.length) hist.append(node('p', 'Sem alterações registradas ainda.'));
  const ul = node('ul'); ul.className = 'spf-history';
  relevant.forEach(h => { const li = node('li'); li.append(node('strong', supplierHistoryText(h, cfg).split('\n')[0]), node('small', ((Object.fromEntries(cfg.users.map(u => [u.id, u.name])))[h.actor_id] || 'Usuário') + ' · ' + new Date(h.created_at).toLocaleString('pt-BR'))); ul.append(li); });
  hist.append(ul); const all = button('Ver histórico completo', () => ctx.drawTab('Histórico')); all.className = 'supplier-summary-link'; hist.append(all); body.append(hist);
}

if (typeof module !== 'undefined') module.exports = {supplierProfileDiff, supplierProfileChips};
