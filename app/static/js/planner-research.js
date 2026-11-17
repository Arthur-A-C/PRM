/* Tarefa de pesquisa vinda do Web Scraping de Concorrentes (detalhe da atividade no Planner):
   produtos investigados com vínculo real (foto, marca, modelo, part number, especificações, link e data da coleta),
   acompanhamento (observação, fornecedor existente ou novo em Em análise, conclusão) e andamento.
   Chamado por meetings.js ao abrir a atividade. Usa só APIs existentes do Planner e do fluxo comercial. */
(() => {
  'use strict';
  if (typeof document === 'undefined') return;
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
  const safe = url => /^https?:\/\//i.test(String(url || '')) ? String(url) : '';
  const when = v => v ? new Date(v).toLocaleDateString('pt-BR') : '';
  const csrf = () => document.querySelector('[name=csrf_token]')?.value || '';
  async function call(path, method = 'GET', body) {
    const r = await fetch(path, {method, credentials: 'same-origin', headers: {'X-CSRF-Token': csrf(), ...(body ? {'Content-Type': 'application/json'} : {})}, body: body ? JSON.stringify(body) : undefined});
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw Error(typeof data.detail === 'string' ? data.detail : data.detail?.message || 'Falha ' + r.status);
    return data;
  }
  // crypto.randomUUID só existe em contexto seguro (https/localhost); o PRM também é acessado por http na rede local.
  const uuid = () => (window.crypto?.randomUUID ? crypto.randomUUID() : 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => { const r = crypto.getRandomValues(new Uint8Array(1))[0] & 15; return (c === 'x' ? r : (r & 3) | 8).toString(16); }));
  const reopen = id => document.dispatchEvent(new CustomEvent('prm:open-activity', {detail: {id}}));

  function product(p) {
    const li = el('li', null, 'pr-product');
    const src = safe(p.image_url);
    if (src) { const img = el('img', null, 'pr-thumb'); img.src = src; img.alt = ''; img.loading = 'lazy'; img.referrerPolicy = 'no-referrer'; img.onerror = () => img.remove(); li.append(img); }
    const copy = el('div');
    const title = el('a', p.title || 'Produto'); title.href = p.radar_url; title.title = 'Abrir os detalhes do produto'; copy.append(title);
    copy.append(el('small', [p.brand && 'Marca ' + p.brand, p.model && 'Modelo ' + p.model, p.part_number && 'Part number ' + p.part_number, p.category].filter(Boolean).join(' · ')));
    const specs = Object.entries(p.specifications || {});
    if (specs.length) copy.append(el('small', specs.slice(0, 4).map(([k, v]) => `${k}: ${v}`).join(' · '), 'pr-specs'));
    if (specs.length > 4 || p.description) {
      const more = el('details', null, 'pr-more'); more.append(el('summary', `Detalhes (${p.specifications_total || specs.length} especificação(ões))`));
      if (p.description) more.append(el('p', p.description, 'pr-desc'));
      const dl = el('dl'); specs.forEach(([k, v]) => { const d = el('div'); d.append(el('dt', k), el('dd', String(v))); dl.append(d); }); more.append(dl);
      copy.append(more);
    }
    const sources = el('div', null, 'pr-sources');
    (p.sources || []).slice(0, 3).forEach(s => { const a = el('a', `${s.name || 'Fonte'} ↗`); a.href = safe(s.url) || '#'; a.target = '_blank'; a.rel = 'noopener noreferrer'; a.title = s.url; sources.append(a); });
    if (p.collected_at) sources.append(el('small', 'Coletado em ' + when(p.collected_at)));
    copy.append(sources);
    if (!p.available) copy.append(el('small', 'Produto não está mais no Radar; dados do momento do envio.', 'cc-caption'));
    li.append(copy); return li;
  }

  async function render(activity, host) {
    host.hidden = false; host.replaceChildren(el('h3', 'Produtos investigados'), el('p', 'Carregando produtos e fontes…', 'cc-caption'));
    let data;
    try { data = await call('/api/v1/comercial/tarefas/' + activity.id + '/vinculos'); }
    catch (error) { host.replaceChildren(el('h3', 'Produtos investigados'), el('p', error.message, 'cc-caption')); return; }
    const p = data.progress;
    host.replaceChildren(el('h3', `Produtos investigados (${data.products.length})`));
    const progress = el('div', null, 'pr-progress');
    [[data.status_label, 'Situação'], [String(p.products), 'Produtos'], [String(p.suppliers), 'Fornecedores identificados'], [String(p.approved), 'Aprovados p/ Base ativa']]
      .forEach(([v, k]) => { const c = el('div'); c.append(el('strong', v), el('small', k)); progress.append(c); });
    host.append(progress);
    if (data.objective) host.append(el('p', 'Objetivo: ' + data.objective, 'pr-objective'));
    if (data.notes) host.append(el('p', 'Observações do gestor: ' + data.notes, 'cc-caption'));
    const list = el('ul', null, 'pr-products'); data.products.forEach(x => list.append(product(x))); host.append(list);

    const found = el('div', null, 'pr-suppliers'); found.append(el('h4', 'Fornecedores identificados'));
    if (!data.suppliers.length) found.append(el('p', 'Nenhum fornecedor vinculado ainda.', 'cc-caption'));
    data.suppliers.forEach(s => {
      const row = el('div', null, 'pr-supplier');
      if (s.id) { const a = el('a', s.name); a.href = s.url; row.append(a); } else row.append(el('span', s.name));
      if (s.stage_label) row.append(el('span', s.stage_label + (s.approved_at ? ` · aprovado em ${when(s.approved_at)} por ${s.approved_by}` : ''), 'pr-stage' + (s.approved_at ? ' is-approved' : '')));
      found.append(row);
    });
    const message = el('p', null, 'cc-caption'); message.setAttribute('role', 'status');
    if (data.can_edit) {
      const actions = el('div', null, 'pr-actions');
      const create = el('a', '+ Cadastrar fornecedor em análise', 'cc-btn cc-btn-primary');
      create.href = '/fornecedores?novo=analise&tarefa=' + encodeURIComponent(activity.id) + '&titulo=' + encodeURIComponent(activity.title);
      create.title = 'Abre o cadastro na etapa Em análise, vinculado a esta tarefa e aos produtos investigados.';
      const pick = el('select', null, 'pr-link-select'); pick.setAttribute('aria-label', 'Fornecedor já cadastrado'); pick.add(new Option('Vincular fornecedor já cadastrado…', ''));
      const link = el('button', 'Vincular', 'cc-btn'); link.type = 'button'; link.disabled = true;
      call('/api/v1/fornecedores').then(r => r.items.filter(s => !data.suppliers.some(x => x.id === s.id)).sort((a, b) => a.name.localeCompare(b.name, 'pt-BR'))
        .forEach(s => pick.add(new Option(s.name, s.id)))).catch(() => {});
      pick.onchange = () => { link.disabled = !pick.value; };
      link.onclick = async () => { link.disabled = true; try { await call(`/api/v1/comercial/tarefas/${activity.id}/fornecedores`, 'POST', {supplier_id: pick.value}); reopen(activity.id); } catch (e) { message.textContent = e.message; link.disabled = false; } };
      actions.append(create, pick, link); found.append(actions);
      found.append(el('small', 'O fornecedor só é criado quando você confirmar o cadastro; ele não vira ativo sem aprovação.', 'cc-caption'));
    }
    host.append(found);
    if (data.can_edit) {
      const follow = el('form', null, 'pr-follow'); follow.append(el('h4', 'Acompanhamento'));
      const note = el('textarea'); note.rows = 2; note.maxLength = 2000; note.placeholder = 'Registrar observação (ex.: fabricantes contatados, MOQ, prazos)'; note.setAttribute('aria-label', 'Observação');
      const save = el('button', 'Registrar observação', 'cc-btn'); save.type = 'submit';
      const finish = el('button', 'Concluir tarefa', 'cc-btn cc-btn-primary'); finish.type = 'button';
      follow.onsubmit = async event => { event.preventDefault(); if (!note.value.trim()) return; save.disabled = true;
        try { await call(`/api/v1/planner/activities/${activity.id}/comments`, 'POST', {request_id: uuid(), text: note.value.trim()}); note.value = ''; message.textContent = 'Observação registrada no histórico da tarefa.'; }
        catch (e) { message.textContent = e.message; } finally { save.disabled = false; } };
      finish.onclick = async () => { finish.disabled = true;
        try { await call(`/api/v1/planner/activities/${activity.id}`, 'PATCH', {version: data.version, status: 'done', reason: 'Pesquisa de fornecedores concluída'}); reopen(activity.id); document.dispatchEvent(new CustomEvent('prm:planner-changed')); document.dispatchEvent(new CustomEvent('prm:planner-refresh')); }
        catch (e) { message.textContent = e.message; finish.disabled = false; } };
      const row = el('div', null, 'pr-actions'); row.append(save, finish);
      follow.append(note, row); host.append(follow);
    }
    host.append(message);
  }
  window.PRMResearch = {render};
})();
