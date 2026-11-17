// Radar de Produtos — resultados separados por pesquisa (DOM simulado, sem rede).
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


// Resultados separados por pesquisa: seleção no histórico, título, "Ver todas as pesquisas", abas e exportações.
const HISTORY = [
  { id: 's3', status: 'completed', created_at: '2026-11-04T13:00:00Z', metrics: { queries: 8, errors: 0 }, criteria: { mode: 'auto', segment_labels: { 'family:switch': 'Switch' } } },
  { id: 's2', status: 'completed', created_at: '2026-11-04T12:00:00Z', metrics: { queries: 8, errors: 2, limitations: ['loja-z: HTTP 403'] }, criteria: { mode: 'auto', segment_labels: { 'family:box_pc': 'Box PC', 'family:switch': 'Switch' } } },
  { id: 's1', status: 'cancelled', created_at: '2026-11-04T11:00:00Z', metrics: { queries: 4 }, criteria: { mode: 'auto', segments: [] } }];
const BY_SEARCH = {
  s2: [{ id: 'a', title: 'Box PC A', discovery_state: 'new_source', discovery_label: 'Nova fonte encontrada', discovery_new_sources: ['loja-y.com.br'],
         source_company: 'loja-x.com.br', source_url: 'https://loja-x.com.br/a', search_evidence: [{ url: 'https://loja-y.com.br/a-y', source_company: 'loja-y.com.br' }] },
       { id: 'c', title: 'Switch C', discovery_state: 'new', discovery_label: 'Novo nesta pesquisa', search_evidence: [] }],
  s3: [], all: [{ id: 'a', title: 'Box PC A' }, { id: 'b', title: 'Box PC B' }, { id: 'c', title: 'Switch C' }, { id: 'd', title: 'Switch D' }] };

function harness() {
  const root = new Element('main'); root.dataset.radarRoot = '';
  const registry = new Map();
  const node = sel => { if (!registry.has(sel)) { const tag = /dialog\]$/.test(sel) ? 'dialog' : sel.includes('form') ? 'form' : sel.includes('export') ? 'a' : 'div';
    const e = new Element(tag); registry.set(sel, e); root.append(e);
    for (const [, key, val] of sel.matchAll(/\[data-([\w-]+)(?:="([^"]*)")?\]/g)) e.dataset[key.replace(/-([a-z])/g, (_, x) => x.toUpperCase())] = val ?? ''; } return registry.get(sel); };
  ['overview', 'equivalents', 'products', 'opportunities', 'profile', 'search'].forEach(v => { const tab = node(`[data-radar-view="${v}"]`); tab.tag = 'button'; if (v === 'overview') tab.className = 'is-active'; });
  node('[data-radar-export="csv"]'); node('[data-radar-export="xlsx"]'); node('.radar-metrics');
  const realQuery = root.querySelector.bind(root);
  const fresh = ['[data-radar-searches]', '[data-radar-products]', '[data-radar-equivalents]', '[data-radar-opportunities]'];
  root.querySelector = sel => fresh.some(f => sel.startsWith(f)) ? node(sel) : realQuery(sel) || node(sel);
  root.querySelectorAll = sel => Element.prototype.querySelectorAll.call(root, sel);
  const calls = [];
  const fetch = async url => { calls.push(url); let data = {};
    const sid = new URL('http://x' + url.replace('/api/v1/radar', '')).searchParams.get('search_id');
    if (url.endsWith('/config')) data = { manager: true, users: [], coverage_message: 'Cobertura', search_provider: { configured: false }, novelty_labels: {}, phases: [] };
    else if (url.includes('/overview')) data = sid ? { scope: 'search', products: (BY_SEARCH[sid] || []).length, new_products: 1, new_sources: 1, known_products: 0 } : { scope: 'all', products: 4 };
    else if (url.includes('/products?')) data = { items: url.includes('opportunity_status') ? [] : BY_SEARCH[sid || 'all'] || [], page: 1, pages: 1 };
    else if (url.includes('/equivalents?')) data = { items: [], counts: {}, page: 1, pages: 1 };
    else if (url.includes('/searches')) data = { items: HISTORY };
    else if (url.includes('/profile')) data = { profile: null };
    else if (url.includes('/sources')) data = { items: [] };
    return { ok: true, headers: { get: () => 'application/json' }, json: async () => JSON.parse(JSON.stringify(data)) }; };
  const document = { querySelector: sel => sel === '[data-radar-root]' ? root : (sel === '[name=csrf_token]' ? { value: 'csrf' } : null),
    createElement: tag => new Element(tag), createElementNS: (ns, tag) => new Element(tag, ns) };
  const context = vm.createContext({ document, fetch, setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
    URLSearchParams, URL, Intl, Promise, JSON, Math, Number, String, Object, Array, Map, Set, Date, Error,
    CSS: { escape: v => v }, DOMParser: class { parseFromString(t) { return { body: { textContent: t } }; } } });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../../app/static/js/product-radar.js'), 'utf8'), context);
  return { root, node, calls };
}
const settle = async (n = 4) => { for (let i = 0; i < n; i++) await new Promise(r => setImmediate(r)); };
const items = h => h.node('[data-radar-searches]').querySelectorAll('div.radar-list-item');
const since = (h, mark) => h.calls.slice(mark);

test('selecionar uma pesquisa destaca o item, mostra o título e filtra produtos, indicadores e exportações', async () => {
  const h = harness(); await settle();
  const mark = h.calls.length;
  items(h)[1].events.click(); await settle();
  const list = items(h);
  assert.equal(list[1].classList.contains('is-selected'), true);
  assert.equal(list[1].attributes['aria-pressed'], 'true');
  assert.equal(list[0].classList.contains('is-selected'), false);
  assert.equal(h.node('[data-radar-scope]').hidden, false);
  assert.equal(h.node('[data-radar-scope-title]').textContent, 'Resultados da pesquisa: Box PC, Switch');
  const calls = since(h, mark);
  assert.ok(calls.some(u => u.includes('/products?') && u.includes('search_id=s2')));
  assert.ok(calls.some(u => u.includes('/overview?search_id=s2')));
  assert.match(h.node('[data-radar-export="csv"]').href, /export\.csv\?.*search_id=s2/);
  assert.match(h.node('[data-radar-metrics-scope]').textContent, /Indicadores da pesquisa selecionada \(Box PC, Switch\)/);
  const cards = h.node('[data-radar-products]').querySelectorAll('article.radar-card');
  assert.match(cards[0].text(), /Nova fonte encontrada/);
  assert.match(cards[0].querySelector('dl.radar-card-facts').text(), /loja-y\.com\.br/, 'empresa DAQUELA pesquisa');
  assert.match(cards[1].text(), /Novo nesta pesquisa/);
  assert.match(h.node('[data-radar-progress-notes]').text(), /loja-z: HTTP 403/, 'progresso e erros da execução selecionada');
});

test('trocar de aba preserva a pesquisa e mostra estados vazios específicos', async () => {
  const h = harness(); await settle();
  items(h)[0].events.click(); await settle();             // s3: sem produtos
  assert.match(h.node('[data-radar-products]').text(), /Esta pesquisa não encontrou produtos/);
  let mark = h.calls.length;
  await h.node('[data-radar-view="equivalents"]').events.click(); await settle();
  assert.ok(since(h, mark).some(u => u.includes('/equivalents?') && u.includes('search_id=s3')));
  assert.match(h.node('[data-radar-equivalents]').text(), /Esta pesquisa não encontrou produtos equivalentes/);
  mark = h.calls.length;
  await h.node('[data-radar-view="opportunities"]').events.click(); await settle();
  assert.ok(since(h, mark).filter(u => u.includes('opportunity_status')).every(u => u.includes('search_id=s3')));
  assert.match(h.node('[data-radar-opportunities]').text(), /Nenhuma oportunidade salva entre os produtos desta pesquisa/);
});

test('"Ver todas as pesquisas" volta à visão acumulada; teclado também seleciona', async () => {
  const h = harness(); await settle();
  items(h)[2].events.keydown({ key: 'Enter', preventDefault() {} }); await settle();
  assert.equal(h.node('[data-radar-scope-title]').textContent, 'Resultados da pesquisa: todos os segmentos (pesquisa anterior à seleção)');
  assert.match(h.node('[data-radar-products]').text(), /Esta pesquisa foi cancelada antes de encontrar produtos/);
  const mark = h.calls.length;
  h.node('[data-radar-scope-clear]').events.click(); await settle();
  assert.equal(h.node('[data-radar-scope]').hidden, true);
  assert.ok(since(h, mark).every(u => !u.includes('search_id=')));
  assert.equal(h.node('[data-radar-export="xlsx"]').href.includes('search_id'), false);
  assert.ok(items(h).every(i => !i.classList.contains('is-selected')));
});
