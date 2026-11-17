/* Radar → Catálogos: "Publicar produtos no catálogo" (prévia obrigatória, depois confirmação). Só adiciona produtos
   novos (nada existente é sobrescrito); a base publicada de Catálogos continua sendo atualizada em "Publicar base". */
(() => {
  'use strict';
  if (typeof document === 'undefined') return;
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
  const csrf = () => document.querySelector('[name=csrf_token]')?.value || '';
  async function call(path, method = 'GET', body) {
    const r = await fetch('/api/v1/radar' + path, {method, credentials: 'same-origin', headers: {'X-CSRF-Token': csrf(), ...(body ? {'Content-Type': 'application/json'} : {})}, body: body ? JSON.stringify(body) : undefined});
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw Error(typeof data.detail === 'string' ? data.detail : data.detail?.message || 'Falha ' + r.status);
    return data;
  }
  const LABELS = {available: 'Disponíveis no Radar', valid: 'Válidos (com código)', duplicates_in_catalog: 'Já no catálogo', duplicates_other_catalogs: 'Código em outro catálogo',
                  to_add: 'Seriam adicionados', rejected: 'Rejeitados'};
  const MISSING = {sem_codigo: 'sem código do fabricante', sem_descricao: 'sem descrição', sem_categoria: 'sem categoria', sem_especificacoes: 'sem especificações',
                   sem_foto: 'sem foto', sem_url: 'sem URL'};
  function table(title, rows, columns) {
    const box = el('details', null, 'rcp-list'); box.append(el('summary', `${title} (${rows.length}${rows.length >= 30 ? '+' : ''})`));
    if (!rows.length) { box.append(el('p', 'Nenhum.', 'cmp-muted')); return box; }
    const t = el('table', null, 'imp-table'); const head = el('tr'); columns.forEach(([, label]) => head.append(el('th', label)));
    const thead = el('thead'); thead.append(head); t.append(thead); const tbody = el('tbody');
    rows.forEach(r => { const tr = el('tr'); columns.forEach(([key]) => tr.append(el('td', Array.isArray(r[key]) ? r[key].join(', ') : String(r[key] ?? '')))); tbody.append(tr); });
    t.append(tbody); const wrap = el('div', null, 'imp-table-scroll'); wrap.append(t); box.append(wrap); return box;
  }
  async function open(item, notify) {
    const dialog = document.querySelector('[data-radar-catalog-dialog]'); if (!dialog) return;
    const body = dialog.querySelector('[data-rcp-body]'), confirm = dialog.querySelector('[data-rcp-confirm]'), error = dialog.querySelector('[data-rcp-error]');
    dialog.querySelector('[data-rcp-title]').textContent = 'Publicar produtos no catálogo · ' + item.name;
    body.replaceChildren(el('p', 'Gerando a prévia (nada é gravado)…', 'cmp-muted')); error.textContent = ''; confirm.disabled = true; confirm.hidden = false;
    dialog.showModal();
    let preview;
    try { preview = await call(`/manufacturers/${encodeURIComponent(item.code)}/catalogo/previa`); }
    catch (e) { body.replaceChildren(el('p', e.message, 'imp-error')); return; }
    body.replaceChildren();
    body.append(el('p', `Origem no catálogo: ${preview.company.name}${preview.company.exists ? '' : ' (será criada como catálogo externo)'} · modo “somente adicionar”: produtos já existentes não são alterados.`, 'imp-intro'));
    const chips = el('div', null, 'imp-summary');
    Object.entries(LABELS).forEach(([k, label]) => { const c = el('div', null, 'imp-chip' + (k === 'to_add' ? ' is-ok' : k === 'rejected' && preview.counts[k] ? ' is-alert' : '')); c.append(el('strong', String(preview.counts[k])), el('small', label)); chips.append(c); });
    body.append(chips);
    const missing = Object.entries(preview.missing).filter(([, n]) => n).map(([k, n]) => `${n} ${MISSING[k] || k}`);
    body.append(el('p', 'Dados ausentes: ' + (missing.join(' · ') || 'nenhum'), 'cmp-muted'));
    if (Object.keys(preview.rejection_reasons).length) {
      const why = el('div', null, 'imp-warning'); why.append(el('strong', 'Rejeitados'));
      Object.entries(preview.rejection_reasons).forEach(([reason, n]) => why.append(el('p', `${n} · ${reason}`)));
      const types = Object.entries(preview.rejected_by_type).map(([t, n]) => `${n} ${t}`).join(', ');
      if (types) why.append(el('p', 'Por tipo de registro: ' + types + '. Eles continuam no Radar.'));
      body.append(why);
    }
    body.append(table('Seriam adicionados', preview.to_add_sample, [['sku', 'SKU'], ['name', 'Produto'], ['category', 'Categoria'], ['attributes', 'Atributos'], ['elsewhere', 'Também em']]),
                table('Já no catálogo (não alterados)', preview.already_sample, [['sku', 'SKU'], ['name', 'Produto']]),
                table('Código também presente em outro catálogo', preview.elsewhere_sample, [['sku', 'SKU'], ['catalogs', 'Catálogos']]),
                table('Rejeitados (sem código)', preview.rejected_sample, [['name', 'Produto'], ['model', 'Modelo'], ['record_type', 'Tipo']]));
    body.append(el('p', preview.next_step, 'cmp-muted'));
    confirm.disabled = !preview.counts.to_add;
    confirm.textContent = preview.counts.to_add ? `Adicionar ${preview.counts.to_add} produto(s) ao catálogo` : 'Nada para adicionar';
    confirm.onclick = async () => {
      confirm.disabled = true; error.textContent = '';
      try {
        const done = await call(`/manufacturers/${encodeURIComponent(item.code)}/catalogo/publicar`, 'POST', {preview_token: preview.preview_token});
        body.replaceChildren(el('div', `${done.inserted} produto(s) adicionados ao catálogo ${done.company.name}${done.idempotent ? ' (esta publicação já tinha sido feita; nada foi gravado de novo)' : ''}.`, 'cmp-task-done'),
                             el('p', done.next_step, 'imp-intro'));
        const link = el('a', 'Ver no catálogo', 'button-secondary'); link.href = done.catalog_url; body.append(link);
        confirm.hidden = true; notify?.(`${item.name}: ${done.inserted} produto(s) adicionados ao catálogo.`, 'success');
      } catch (e) { error.textContent = e.message; confirm.disabled = false; }
    };
  }
  document.addEventListener('click', event => { const b = event.target.closest?.('[data-rcp-close]'); if (b) b.closest('dialog')?.close(); });
  window.PRMCatalogPublish = {open};
})();
