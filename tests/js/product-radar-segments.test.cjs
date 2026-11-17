// Radar de Produtos — seleção de segmentos antes da pesquisa automática (DOM simulado, sem rede).
const {test} = require('node:test'), assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs'), path = require('node:path');

class Element {
  constructor(tag, ns) { this.tag = tag; this.ns = ns || ''; this.children = []; this.dataset = {}; this.attributes = {}; this.events = {}; this.style = {};
    this.hidden = false; this.value = ''; this._class = ''; this.textContent = ''; this.parent = null; this.disabled = false; this.open = false;
    const self = this; this.classList = { add: c => { if (!self.classes().includes(c)) self.className = (self.className + ' ' + c).trim(); },
      remove: c => { self.className = self.classes().filter(x => x !== c).join(' '); },
      toggle: (c, on) => { (on === undefined ? !self.classes().includes(c) : on) ? self.classList.add(c) : self.classList.remove(c); },
      contains: c => self.classes().includes(c) }; }
  get className() { return this._class; } set className(v) { this._class = String(v || ''); }
  classes() { return this._class.split(/\s+/).filter(Boolean); }
  append(...items) { items.forEach(i => { if (i && typeof i === 'object') { i.parent = this; this.children.push(i); } else if (i !== undefined && i !== null) this.children.push(String(i)); }); }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  setAttribute(k, v) { this.attributes[k] = String(v); } getAttribute(k) { return this.attributes[k]; }
  addEventListener(type, fn) { this.events[type] = fn; } showModal() { this.open = true; } close() { this.open = false; } reset() {}
  all() { return this.children.filter(c => typeof c === 'object').flatMap(c => [c, ...c.all()]); }
  matches(sel) {
    const m = /^([a-z0-9]*)((?:\.[\w-]+)*)((?:\[[^\]]+\])*)$/i.exec(sel.trim()); if (!m) return false;
    if (m[1] && m[1] !== this.tag) return false;
    if (m[2] && !m[2].split('.').filter(Boolean).every(c => this.classes().includes(c))) return false;
    for (const [, key, val] of m[3].matchAll(/\[([\w-]+)(?:="?([^"\]]*)"?)?\]/g)) {
      const name = key.replace(/^data-/, '').replace(/-([a-z])/g, (_, x) => x.toUpperCase());
      const has = key.startsWith('data-') ? this.dataset[name] : this.attributes[key];
      if (has === undefined || (val !== undefined && String(has) !== val)) return false;
    }
    return true;
  }
  querySelectorAll(sel) { const last = sel.split(/\s+/).pop(); return this.all().filter(e => e.matches(last)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  text() { return [this.textContent, ...this.children.map(c => typeof c === 'object' ? c.text() : c)].join(' '); }
}


// Diálogo "Buscar novos produtos": seleção obrigatória de segmentos, busca, todos/limpar, prévia e confirmação.
const SEGMENTS = [
  { key: 'family:box_pc', label: 'Box PC', count: 140, group: 'Pcs Industriais', equivalence_ready: true, categories: ['Pcs Industriais > Box PC'] },
  { key: 'family:panel_pc', label: 'Painel PC', count: 121, group: 'Pcs Industriais', equivalence_ready: true, categories: ['Pcs Industriais > Painel PC'] },
  { key: 'family:hmi', label: 'IHM', count: 131, group: 'IHM & Monitores', equivalence_ready: true, categories: [] },
  { key: 'cat:placas', label: 'Placas Mãe Industriais', count: 58, group: 'Pcs Industriais', equivalence_ready: false, categories: [] },
  { key: 'family:switch', label: 'Switch', count: 57, group: 'Switches e Firewalls', equivalence_ready: true, categories: [], excluded: true },
];
const PLAN = { plan_id: 'abc123', strategy: 'equivalents', strategy_label: 'Somente equivalentes', total: 8, requested: 8, budget: 8,
  max_products: 20, daily_limit: 20, used_today: 0, reserved: 0, remaining_today: 20, remaining_after: 12, estimated_cost_usd: 0.04,
  can_start: true, requires_confirmation: false, warnings: [], uncovered: [],
  segments: [{ key: 'family:box_pc', label: 'Box PC', queries: 4, equivalence: 4, discovery: 0, fallback: false, examples: ['box pc industrial fanless core i5-1235u'] },
             { key: 'family:panel_pc', label: 'Painel PC', queries: 4, equivalence: 4, discovery: 0, fallback: false, examples: ['painel pc industrial touch capacitivo 15 polegadas'] }],
  queries: [] };

function harness(responses = {}) {
  const root = new Element('main'); root.dataset.radarRoot = '';
  const registry = new Map();
  const node = sel => { if (!registry.has(sel)) { const tag = /dialog\]$/.test(sel) ? 'dialog' : sel.includes('form') ? 'form' : 'div'; const e = new Element(tag); registry.set(sel, e); root.append(e);
    for (const [, key, val] of sel.matchAll(/\[data-([\w-]+)(?:="([^"]*)")?\]/g)) e.dataset[key.replace(/-([a-z])/g, (_, x) => x.toUpperCase())] = val ?? ''; } return registry.get(sel); };
  const realQuery = root.querySelector.bind(root);
  root.querySelector = sel => sel.startsWith('[data-radar-auto-segments]') || sel.startsWith('[data-radar-plan]') ? node(sel) : realQuery(sel) || node(sel);
  root.querySelectorAll = sel => Element.prototype.querySelectorAll.call(root, sel);
  const calls = [];
  const fetch = async (url, options = {}) => { calls.push({ url, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : null });
    let data = {}, status = 200;
    if (url.endsWith('/config')) data = { manager: true, users: [], coverage_message: 'Cobertura', max_products: 50, max_queries_per_search: 8,
      search_provider: { configured: true, name: 'Brave Search', max_queries_per_search: 8, daily_query_limit: 20, used_today: 0 }, novelty_labels: {}, phases: [] };
    else if (url.endsWith('/searches/plan')) data = responses.plan || PLAN;
    else if (url.endsWith('/searches') && options.method === 'POST') { const r = responses.start || { id: 's1', created: true }; data = r.data || r; status = r.status || 202; }
    else if (url.includes('/searches')) data = { items: responses.history || [] };
    else if (url.includes('/profile')) data = { profile: { segments: SEGMENTS, brands: [], catalog_items: 3747, generated_at: '2026-11-04T10:00:00Z' },
      search_provider: { configured: true, max_queries_per_search: 8, daily_query_limit: 20, used_today: 0 } };
    else if (url.includes('/sources')) data = { items: [] };
    else if (url.includes('/overview')) data = {};
    else if (url.includes('/products?')) data = { items: [], page: 1, pages: 1 };
    return { ok: status < 400, status, headers: { get: () => 'application/json' }, json: async () => JSON.parse(JSON.stringify(data)) }; };
  const document = { querySelector: sel => sel === '[data-radar-root]' ? root : (sel === '[name=csrf_token]' ? { value: 'csrf' } : null),
    createElement: tag => new Element(tag), createElementNS: (ns, tag) => new Element(tag, ns) };
  const form = node('[data-radar-auto-form]');
  form.max_queries = new Element('input'); form.max_products = new Element('input'); form.strategy = { value: 'equivalents' };
  const context = vm.createContext({ document, fetch, setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
    URLSearchParams, Intl, Promise, JSON, Math, Number, String, Object, Array, Map, Set, Date, Error,
    CSS: { escape: v => v }, DOMParser: class { parseFromString(t) { return { body: { textContent: t } }; } } });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../../app/static/js/product-radar.js'), 'utf8'), context);
  return { root, node, calls, form };
}
const settle = async (n = 3) => { for (let i = 0; i < n; i++) await new Promise(r => setImmediate(r)); };
const options = h => h.node('[data-radar-auto-segments]').querySelectorAll('label.radar-segment-option');
const check = (option, on = true) => { const input = option.children.find(c => c.tag === 'input'); input.checked = on; input.events.change(); };

test('diálogo lista os segmentos reais do perfil, agrupados, com contagem e sem os desativados', async () => {
  const h = harness(); await settle();
  h.node('[data-radar-auto-open]').events.click();
  const groups = h.node('[data-radar-auto-segments]').querySelectorAll('section.radar-segment-group');
  assert.deepEqual(groups.map(g => g.querySelector('h5').text().trim()), ['Pcs Industriais', 'IHM & Monitores']);
  const labels = options(h).map(o => o.text().replace(/\s+/g, ' ').trim());
  assert.equal(labels.length, 4, 'segmento desativado no perfil não aparece');
  assert.match(labels[0], /Box PC .*140 produtos no catálogo/);
  assert.ok(labels.some(l => /Placas Mãe Industriais .*sem perfil de equivalência/.test(l)));
  assert.equal(h.node('[data-radar-plan-open]').disabled, true, 'sem segmento não há como seguir');
  assert.match(h.node('[data-radar-seg-count]').textContent, /0 de 4 segmentos selecionados/);
});

test('busca textual, selecionar todos (visíveis) e limpar seleção', async () => {
  const h = harness(); await settle();
  h.node('[data-radar-auto-open]').events.click();
  h.node('[data-radar-seg-search]').events.input({ target: { value: 'placa mae' } });   // sem acento também encontra
  assert.deepEqual(options(h).map(o => o.querySelector('strong').text().trim()), ['Placas Mãe Industriais']);
  h.node('[data-radar-seg-all]').events.click();
  assert.match(h.node('[data-radar-seg-count]').textContent, /^1 de 4 segmento selecionado/);
  h.node('[data-radar-seg-search]').events.input({ target: { value: '' } });
  h.node('[data-radar-seg-all]').events.click();
  assert.match(h.node('[data-radar-seg-count]').textContent, /^4 de 4/);
  assert.equal(h.node('[data-radar-plan-open]').disabled, false);
  h.node('[data-radar-seg-none]').events.click();
  assert.match(h.node('[data-radar-seg-count]').textContent, /^0 de 4/);
  assert.equal(h.node('[data-radar-plan-open]').disabled, true);
});

test('a prévia mostra distribuição, consumo e limite diário antes de iniciar; iniciar envia o plano confirmado', async () => {
  const h = harness(); await settle();
  h.node('[data-radar-auto-open]').events.click();
  h.form.max_queries.value = '8'; h.form.max_products.value = '20';
  const [box, panel] = options(h); check(box); check(panel);
  await h.node('[data-radar-plan-open]').events.click(); await settle();
  const planCall = h.calls.find(c => c.url.endsWith('/searches/plan'));
  assert.deepEqual(planCall.body, { segments: ['family:box_pc', 'family:panel_pc'], strategy: 'equivalents', max_queries: 8, max_products: 20 });
  assert.equal(h.calls.filter(c => c.url.endsWith('/searches') && c.method === 'POST').length, 0, 'a prévia não inicia nada');
  const plan = h.node('[data-radar-plan]').text().replace(/\s+/g, ' ');
  for (const expected of [/Segmentos selecionados Box PC, Painel PC/, /Objetivo Somente equivalentes/, /Distribuição Box PC: 4 · Painel PC: 4/,
    /Quantidade máxima de produtos 20/, /Consumo estimado da Brave 8 requests \(≈ US\$ 0,040\)/, /Limite diário restante 20 de 20 hoje · após esta pesquisa: 12/,
    /Total 8 requests/]) assert.match(plan, expected);
  assert.equal(h.node('[data-radar-auto-submit]').disabled, false);
  await h.form.events.submit({ preventDefault() {} }); await settle();
  const start = h.calls.find(c => c.url.endsWith('/searches') && c.method === 'POST');
  assert.equal(start.body.plan_id, 'abc123'); assert.deepEqual(start.body.segments, ['family:box_pc', 'family:panel_pc']);
  assert.equal(start.body.mode, 'auto'); assert.equal(start.body.confirm_uncovered, false);
});

test('orçamento menor que os segmentos exige confirmação explícita antes de iniciar', async () => {
  const uncovered = { ...PLAN, total: 2, requires_confirmation: true, uncovered: ['IHM', 'Placas Mãe Industriais'],
    warnings: ['O orçamento de 2 consulta(s) não alcança os 4 segmentos escolhidos'],
    segments: [...PLAN.segments.map(s => ({ ...s, queries: 1 })), { key: 'family:hmi', label: 'IHM', queries: 0, equivalence: 0, discovery: 0, fallback: false, examples: [] }] };
  const h = harness({ plan: uncovered }); await settle();
  h.node('[data-radar-auto-open]').events.click();
  options(h).forEach(o => check(o));
  await h.node('[data-radar-plan-open]').events.click(); await settle();
  assert.match(h.node('[data-radar-plan]').text(), /não alcança/);
  assert.match(h.node('[data-radar-plan]').text(), /Sem consulta nesta pesquisa/);
  assert.equal(h.node('[data-radar-plan-ack]').hidden, false);
  assert.equal(h.node('[data-radar-auto-submit]').disabled, true, 'sem confirmar, não inicia');
  const ack = h.node('[data-radar-plan-ack-input]'); ack.checked = true; ack.events.change();
  assert.equal(h.node('[data-radar-auto-submit]').disabled, false);
});

test('histórico mostra os segmentos usados e pesquisas antigas continuam legíveis', async () => {
  const history = [
    { id: 'n1', status: 'completed', created_at: '2026-11-05T10:00:00Z', metrics: {}, criteria: { mode: 'auto', segments: ['family:box_pc'],
      segment_labels: { 'family:box_pc': 'Box PC' }, plan: { distribution: [{ label: 'Box PC', queries: 8 }] } } },
    { id: 'o1', status: 'completed', created_at: '2026-11-03T10:00:00Z', metrics: {}, criteria: { mode: 'auto', segments: [] } }];
  const h = harness({ history }); await settle(4);
  const items = h.node('[data-radar-searches]').querySelectorAll('div.radar-list-item').map(i => i.text().replace(/\s+/g, ' '));
  assert.match(items[0], /Busca automática · Box PC/);
  assert.match(items[1], /todos os segmentos \(pesquisa anterior à seleção\)/);
  assert.match(h.node('[data-radar-progress-notes]').text(), /Segmentos: Box PC \(8 consultas\)/);
});
