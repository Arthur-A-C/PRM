// Radar de Produtos: cards com foto pequena (nunca como fundo) e detalhe com a comparação ponderada.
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

const PRODUCTS = [
  { id: 'p1', title: 'IHM 7 polegadas touch resistiva', brand: 'Weintek', part_number: 'MT8071', image_url: 'https://loja.example/ihm.jpg',
    comparison_status: 'equivalent', comparison_justification: 'Equivalência funcional com “IHM X”.', novelty_kind: 'equivalent_other_brand',
    novelty_label: 'Equivalente de outro fabricante', relevance_score: 62.5, source_company: 'Loja', source_count: 2, segment_key: 'family:hmi' },
  { id: 'p2', title: 'Relé monitor de tensão 24Vcc', brand: '', image_url: '', comparison_status: 'undetermined', relevance_score: 40,
    source_company: 'Outra loja', source_count: 1, discovery_state: 'new_source', discovery_label: 'Nova fonte encontrada',
    discovery_new_sources: ['loja-b.com.br'] },
];
const DETAIL = { ...PRODUCTS[0], specifications: {}, evidence: [], history: [], description: '', comparison_confidence: 0.89,
  related: [{ item_id: 'c1', name: 'IHM 7" Touch Resistivo', source_id: 'choice', score: 0.89, level: 'functional_equivalence',
    level_label: 'Equivalência funcional', similarity: 0.98, coverage: 0.76, profile_label: 'IHM',
    attributes: [
      { code: 'family', label: 'Tipo/família do equipamento', tier: 'critical', ours: 'IHM', theirs: 'IHM', match: 1, result: 'igual' },
      { code: 'display.touch', label: 'Touchscreen', tier: 'critical', ours: 'Sim', theirs: 'Sim', match: 1, result: 'igual' },
      { code: 'ports.usb', label: 'Portas USB', tier: 'secondary', ours: '1', theirs: '2', match: 0, result: 'diferente' }],
    blockers: [], missing: [{ label: 'Grau de proteção', reason: 'não informado nos dois' }] }] };

const EQUIVALENTS = { page: 1, pages: 1, total: 4, counts: { confirmed: 1, possible: 3, incompatible: 0 }, items: [
  { product: { ...PRODUCTS[0], equivalence_level: 'confirmed', equivalence_label: 'Equivalência confirmada' }, brand_not_sold: true,
    ours: { item_id: 'c1', name: 'IHM 7" Touch Resistivo VISION', sku: '115000000101', source_name: 'Choice', family: 'IHM' },
    comparison: { ...DETAIL.related[0], attributes: [...DETAIL.related[0].attributes,
      { code: 'ports.hdmi', label: 'Portas HDMI', tier: 'secondary', ours: '1', theirs: '1', match: 1, result: 'igual' }] } },
  { product: { ...PRODUCTS[1], id: 'p3', equivalence_level: 'possible', equivalence_label: 'Possível equivalência' }, brand_not_sold: false,
    ours: { item_id: 'c2', name: 'Relé monitor de tensão 24Vcc', sku: '1', source_name: 'Portwell' },
    comparison: { level: 'possible_equivalence', similarity: 1, coverage: 0.4, required_missing: ['Alimentação'],
      attributes: [{ code: 'function.subtype', label: 'Função principal', tier: 'critical', ours: 'Tensão', theirs: 'Tensão', match: 1, result: 'igual' }] } },
  { product: { ...PRODUCTS[1], id: 'p4', equivalence_level: 'possible', equivalence_label: 'Possível equivalência', discovery_state: 'new', discovery_label: 'Novo nesta pesquisa' }, brand_not_sold: true,
    ours: { item_id: 'c3', name: 'Box PC Industrial Fanless i5-1235U', sku: '2', source_name: 'Portwell' },
    comparison: { level: 'possible_equivalence', similarity: 0.95, coverage: 0.5, required_missing: [],
      attributes: [{ code: 'compute.cpu', label: 'Processador', tier: 'critical', ours: 'Core i5-1235U', theirs: 'Core i5-1235U', match: 1, result: 'igual' },
                   { code: 'network.ports', label: 'Portas de rede', tier: 'relevant', ours: '2', theirs: '3', match: 0, result: 'diferente' }],
      missing: [{ code: 'compute.ram', label: 'Memória RAM', tier: 'relevant' }, { code: 'protection.ip', label: 'Grau de proteção', tier: 'relevant' }] } },
  { product: { ...PRODUCTS[1], id: 'p5', equivalence_level: 'possible', equivalence_label: 'Possível equivalência', discovery_state: 'known', discovery_label: 'Já conhecido' }, brand_not_sold: true,
    ours: { item_id: 'c4', name: 'Botão de Pulso 22mm IP65', sku: '3', source_name: 'Choice' },
    comparison: { level: 'possible_equivalence', similarity: 1, coverage: 0.6, required_missing: [],
      attributes: [{ code: 'family', label: 'Tipo/família do equipamento', tier: 'critical', ours: 'Comando', theirs: 'Comando', match: 1, result: 'igual' }],
      attention: ['Grau de proteção inferior ao nosso (IP65 × IP40): confirmar o ambiente de instalação'] } }] };

function harness() {
  const root = new Element('main'); root.dataset.radarRoot = '';
  const registry = new Map();
  const node = sel => { if (!registry.has(sel)) { const tag = sel.startsWith('dialog') || /detail\]$|dialog\]$/.test(sel) ? 'dialog' : sel.includes('form') ? 'form' : 'div'; const e = new Element(tag); registry.set(sel, e); root.append(e);
    for (const [, key, val] of sel.matchAll(/\[data-([\w-]+)(?:="([^"]*)")?\]/g)) e.dataset[key.replace(/-([a-z])/g, (_, x) => x.toUpperCase())] = val ?? ''; } return registry.get(sel); };
  const realQuery = root.querySelector.bind(root);
  root.querySelector = sel => (sel.startsWith('[data-radar-detail-body]') || sel.startsWith('[data-radar-products]')) ? node(sel) : realQuery(sel) || node(sel);
  root.querySelectorAll = sel => Element.prototype.querySelectorAll.call(root, sel);
  const calls = [];
  const fetch = async url => { calls.push(url); let data = {};
    if (url.endsWith('/config')) data = { manager: true, users: [], coverage_message: 'Cobertura', search_provider: { configured: false }, novelty_labels: {}, phases: [] };
    else if (url.includes('/products?')) data = { items: PRODUCTS, page: 1, pages: 1 };
    else if (url.includes('/products/p1')) data = DETAIL;
    else if (url.includes('/equivalents?')) data = EQUIVALENTS;
    else if (url.includes('/searches')) data = { items: [] };
    else if (url.includes('/sources')) data = { items: [] };
    else if (url.includes('/profile')) data = { segments: [], excluded: [] };
    else if (url.includes('/overview')) data = { metrics: {} };
    return { ok: true, headers: { get: () => 'application/json' }, json: async () => JSON.parse(JSON.stringify(data)) }; };
  const document = { querySelector: sel => sel === '[data-radar-root]' ? root : (sel === '[name=csrf_token]' ? { value: 'csrf' } : null),
    createElement: tag => new Element(tag), createElementNS: (ns, tag) => new Element(tag, ns) };
  const context = vm.createContext({ document, fetch, setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
    URLSearchParams, Intl, Promise, JSON, Math, Number, String, Object, Array, Map, Date, Error,
    CSS: { escape: v => v }, DOMParser: class { parseFromString(t) { return { body: { textContent: t } }; } } });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../../app/static/js/product-radar.js'), 'utf8'), context);
  return { root, node, calls };
}
const settle = () => new Promise(r => setImmediate(r));

test('cards mostram foto pequena em moldura própria e ícone discreto sem foto fictícia', async () => {
  const h = harness(); await settle(); await settle();
  await h.node('[data-radar-apply]').events.click(); await settle(); await settle();
  const cards = h.node('[data-radar-products]').querySelectorAll('article.radar-card');
  assert.equal(cards.length, 2);
  for (const card of cards) {
    assert.deepEqual(card.style, {}, 'o card não recebe estilo inline (nenhuma foto como fundo)');
    const head = card.children[0]; assert.equal(head.tag, 'header');
    assert.equal(head.children[1].className, 'radar-card-thumb', 'foto no canto superior, depois do título');
    assert.ok(card.querySelector('h3').text().trim());
  }
  const [withPhoto, without] = cards;
  const img = withPhoto.querySelector('figure.radar-card-thumb').querySelector('img');
  assert.equal(img.src, 'https://loja.example/ihm.jpg'); assert.equal(img.referrerPolicy, 'no-referrer'); assert.equal(img.loading, 'lazy');
  assert.equal(withPhoto.querySelector('.radar-card-thumb').style.backgroundImage, undefined);
  const empty = without.querySelector('.radar-thumb-empty');
  assert.ok(empty && empty.querySelector('svg'), 'sem imagem: ícone SVG');
  assert.equal(empty.attributes['aria-label'], 'Sem foto pública');
  assert.equal(without.querySelector('img'), null, 'nunca usa imagem substituta');
  const facts = withPhoto.querySelector('dl.radar-card-facts').text();
  for (const expected of ['Marca', 'Weintek', 'Modelo', 'MT8071']) assert.match(facts, new RegExp(expected));
  const meter = withPhoto.querySelector('.radar-meter');
  assert.equal(meter.attributes['aria-valuenow'], '63'); assert.equal(meter.children[0].style.width, '63%');
  assert.match(withPhoto.querySelector('.radar-card-badges').text(), /Equivalente de outro fabricante/);
  assert.equal(withPhoto.querySelector('.radar-card-badges').children.length, 1, 'situação "equivalente" não se repete');
  assert.match(without.querySelector('.radar-card-badges').text(), /Não foi possível determinar/);
});

test('imagem que falha vira ícone, sem quebrar o card', async () => {
  const h = harness(); await settle(); await settle();
  await h.node('[data-radar-apply]').events.click(); await settle(); await settle();
  const frame = h.node('[data-radar-products]').querySelectorAll('figure.radar-card-thumb')[0];
  frame.querySelector('img').onerror();
  assert.equal(frame.querySelector('img'), null);
  assert.equal(frame.querySelector('.radar-thumb-empty').attributes['aria-label'], 'Imagem indisponível');
});

test('detalhe mostra os atributos ponderados que justificam a semelhança e os não comparados', async () => {
  const h = harness(); await settle(); await settle();
  await h.node('[data-radar-apply]').events.click(); await settle(); await settle();
  const button = h.node('[data-radar-products]').querySelectorAll('button').find(b => b.textContent === 'Ver detalhes');
  await button.events.click(); await settle(); await settle(); await settle();
  const body = h.node('[data-radar-detail-body]');
  const rows = body.querySelectorAll('table.radar-attr-table')[0].querySelectorAll('tr').slice(1);
  assert.equal(rows.length, 3);
  assert.match(rows[0].text(), /Tipo\/família do equipamento .*Crítico .*IHM .*IHM .*igual/);
  assert.equal(rows[2].className, 'tier-secondary'); assert.match(rows[2].text(), /Portas USB .*Secundário .*diferente/);
  assert.match(body.querySelector('.radar-attr-head').text(), /Equivalência funcional .*similaridade ponderada 98\s?%/);
  assert.ok(body.querySelectorAll('.radar-attr-note').some(n => /Não comparados .*Grau de proteção/.test(n.text())));
  assert.equal(body.querySelector('figure.radar-detail-media').querySelector('img').src, 'https://loja.example/ihm.jpg');
});

test('seção "Produtos equivalentes encontrados" põe nosso item ao lado do descoberto com os atributos principais', async () => {
  const h = harness(); await settle(); await settle();
  await h.node('[data-radar-eq-apply]').events.click(); await settle(); await settle();
  assert.ok(h.calls.some(u => u.includes('/equivalents?')));
  const pairs = h.node('[data-radar-equivalents]').querySelectorAll('article.radar-pair');
  assert.equal(pairs.length, 4);
  const [confirmed, possible, unidentified, lowerIp] = pairs;
  assert.match(lowerIp.querySelector('.radar-pair-attention').text(), /Atenção ao ambiente de uso: Grau de proteção inferior ao nosso \(IP65 × IP40\)/);
  assert.equal(lowerIp.querySelector('.radar-pair-validate'), null, 'a atenção já diz o que validar');
  assert.equal(confirmed.querySelector('.radar-pair-attention'), null);
  assert.equal(confirmed.querySelector('.radar-badge.discovery-new'), null, 'sem histórico, sem selo de situação');
  assert.match(unidentified.querySelector('.radar-badge.discovery-new').text(), /Novo nesta pesquisa/);
  assert.match(lowerIp.querySelector('.radar-badge.discovery-known').text(), /Já conhecido/);
  const sides = confirmed.querySelectorAll('section.radar-pair-side');
  assert.equal(sides.length, 2);
  assert.match(sides[0].text(), /Nosso catálogo .*IHM 7" Touch Resistivo VISION .*115000000101/);
  assert.match(sides[1].text(), /Produto descoberto/); assert.ok(sides[1].querySelector('figure.radar-card-thumb img'));
  assert.match(confirmed.querySelector('.radar-card-badges').text(), /Equivalência confirmada .*Marca que não vendemos .*Modelo que não vendemos/);
  const rows = confirmed.querySelectorAll('table.radar-attr-table')[0].querySelectorAll('tr').slice(1).map(r => r.text());
  assert.ok(rows.some(r => /Touchscreen .*Crítico/.test(r)));
  assert.ok(rows.some(r => /Portas USB .*diferente/.test(r)), 'diferença secundária aparece');
  assert.ok(!rows.some(r => /Portas HDMI/.test(r)), 'secundário igual fica oculto');
  assert.match(possible.querySelector('.radar-pair-validate').text(), /Validar antes de decidir: Alimentação — não informado/);
  assert.doesNotMatch(possible.querySelector('.radar-card-badges').text(), /Marca que não vendemos/);
  assert.match(unidentified.querySelector('.radar-pair-validate').text(),
    /tipo do equipamento não identificado na página; Portas de rede \(2 × 3\) — diferente; Memória RAM, Grau de proteção — não informados/);
  assert.match(h.node('[data-radar-eq-counts]').textContent, /1 equivalências confirmadas · 3 possíveis/);
});


test('cards distinguem "Novo nesta pesquisa", "Já conhecido" e "Nova fonte encontrada"', async () => {
  const h = harness(); await settle(); await settle();
  await h.node('[data-radar-apply]').events.click(); await settle(); await settle();
  const [first, second] = h.node('[data-radar-products]').querySelectorAll('article.radar-card');
  assert.equal(first.querySelector('.radar-badge.discovery-new_source'), null);
  const badge = second.querySelector('.radar-badge.discovery-new_source');
  assert.match(badge.text(), /Nova fonte encontrada/);
  assert.match(badge.title, /loja-b\.com\.br/);
  assert.equal(second.querySelector('.radar-card-badges').children[0], badge, 'situação vem primeiro');
});
