// Dashboard: resumo a partir de endpoints de leitura existentes. Nenhuma escrita; dados renderizados como texto.
(() => {
  "use strict";
  const root = document.querySelector("[data-overview]");
  if (!root) return;
  const get = url => fetch(url, {credentials: "same-origin", cache: "no-store"}).then(r => r.ok ? r.json() : Promise.reject(r.status));
  const el = (tag, text, className) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (className) n.className = className; return n; };
  const fmt = new Intl.NumberFormat("pt-BR");
  const num = value => fmt.format(Number(value) || 0);
  const plural = (n, one, many) => `${num(n)} ${n === 1 ? one : many}`;
  const now = Date.now();
  const toDate = value => typeof value === "number" ? new Date(value * 1000) : new Date(value);
  const when = value => {
    const date = toDate(value);
    if (Number.isNaN(date.getTime())) return "";
    const diff = Math.round((now - date.getTime()) / 60000);
    if (diff >= 0 && diff < 60) return diff <= 1 ? "agora" : `há ${diff} min`;
    if (diff >= 0 && diff < 1440) return `há ${Math.round(diff / 60)} h`;
    return date.toLocaleDateString("pt-BR", {day: "2-digit", month: "short"}).replace(".", "");
  };
  const dayBR = iso => iso ? new Date(iso.slice(0, 10) + "T12:00:00").toLocaleDateString("pt-BR", {day: "2-digit", month: "2-digit"}) : "";
  const today = new Intl.DateTimeFormat("en-CA", {timeZone: "America/Sao_Paulo"}).format(new Date());
  const COMPANY = {choice: "Choice", sag: "SAG", portwell: "Portwell"};
  const REMOVAL_MODE = {main: "foto principal", gallery: "galeria", documents: "documentos", all: "tudo"};
  const RUN_STATUS = {draft: ["Aguardando revisão", "is-warn"], approved: ["Aprovado", "is-info"], validated: ["Concluído", "is-ok"]};
  const SCORE = {quente: "is-alert", morno: "is-warn", frio: "is-info"};

  const card = name => root.querySelector(`[data-overview-block="${name}"]`);
  const body = name => card(name)?.querySelector("[data-body]");
  const hide = name => card(name)?.setAttribute("hidden", "");
  const fill = (name, ...nodes) => body(name)?.replaceChildren(...nodes);
  const empty = (text, action) => {
    const box = el("div", null, "dash-empty"); box.append(el("p", text));
    if (action) { const a = el("a", action[0]); a.href = action[1]; box.append(a); }
    return box;
  };
  // Lista curta: selo, título (link), detalhe à direita.
  const list = rows => {
    const ul = el("ul", null, "dash-list");
    rows.forEach(({badge, tone, title, meta, href}) => {
      const li = el("li");
      li.append(badge ? el("span", badge, "prm-badge " + (tone || "")) : el("span"));
      const main = el(href ? "a" : "span", title, "dash-list-title"); if (href) main.href = href;
      li.append(main, el("small", meta || "")); ul.append(li);
    });
    return ul;
  };
  // Números grandes com legenda; cada um pode abrir uma tela.
  const stats = (items, cols) => {
    const dl = el("dl", null, "dash-stats" + (cols ? " dash-cols-" + cols : ""));
    items.forEach(({label, value, note, href, tone}) => {
      const box = el("div", null, tone ? "is-" + tone : "");
      const dd = el("dd");
      if (href) { const a = el("a", value); a.href = href; dd.append(a); } else dd.textContent = value;
      box.append(el("dt", label), dd); if (note) box.append(el("small", note));
      dl.append(box);
    });
    return dl;
  };
  const note = (text, tone) => { const p = el("p", null, "dash-note"); if (tone) p.append(el("span", null, "dash-dot is-" + tone)); p.append(text); return p; };
  const links = pairs => { const p = el("p", null, "dash-links"); pairs.forEach(([t, h]) => { const a = el("a", t); a.href = h; p.append(a); }); return p; };

  const kpi = (key, value, detail, href, tone) => {
    const tile = root.querySelector(`[data-kpi="${key}"]`); if (!tile) return;
    const box = el(href ? "a" : "div", null, "dash-kpi" + (tone ? " " + tone : ""));
    if (href) box.href = href;
    box.dataset.kpi = key;
    box.append(el("span", tile.querySelector(".dash-kpi-label").textContent, "dash-kpi-label"), el("strong", value),
               el("small", detail || " "), el("p", tile.querySelector(".dash-kpi-help").textContent, "dash-kpi-help"));
    tile.replaceWith(box);
  };

  Promise.allSettled([
    get("/api/v1/planner/summary"), get("/api/v1/planner/alerts"), get("/api/v1/fornecedores"), get("/api/v1/fornecedores/config"),
    get("/api/v1/radar/overview"), get("/api/v1/comercial/concorrentes"), get("/api/v1/operations/overview"),
    get("/api/v1/cadastro-api"), get("/api/v1/remocao-arquivos"),
  ]).then(results => {
    const [ex, a, s, sc, radar, comp, o, r, m] = results.map(x => x.status === "fulfilled" ? x.value : null);

    // 1 · Hoje
    if (ex) {
      const overdueFollow = ex.followups_overdue ?? ex.followups ?? 0, todayFollow = ex.followups_today ?? 0;
      kpi("overdue", num(ex.overdue_tasks), ex.overdue_tasks ? "Resolver ou reagendar" : "Nada vencido", "/planner?type=task&due=overdue", ex.overdue_tasks ? "is-alert" : "is-ok");
      kpi("followups", num(overdueFollow), todayFollow ? `+ ${plural(todayFollow, "para hoje", "para hoje")}` : "Nenhum para hoje", "/planner?type=followup&due=overdue", overdueFollow ? "is-alert" : "is-ok");
      kpi("review", num(ex.cards_review), ex.cards_review ? "Aprovar ou descartar" : "Nada pendente", "/planner?view=revisao", ex.cards_review ? "is-warn" : "is-ok");
      kpi("meetings", num(ex.meetings_today), ex.meetings_today ? "Ver agenda do dia" : "Agenda livre", "/planner?type=meeting&period=today");
    } else ["overdue", "followups", "review", "meetings"].forEach(k => kpi(k, "—", "Sem acesso"));
    const alertItems = a ? a.items || [] : [];
    const unread = alertItems.filter(x => !x.read_at).length;
    if (a) kpi("alerts", num(unread), alertItems.length ? `de ${plural(alertItems.length, "alerta", "alertas")}` : "Nada pendente", "/alertas", unread ? "is-warn" : "is-ok");
    else kpi("alerts", "—", "Sem acesso");

    if (!a) hide("alerts");
    else if (!alertItems.length) fill("alerts", empty("Nenhum alerta pendente."));
    else fill("alerts", list(alertItems.slice(0, 5).map(x => ({
      badge: x.read_at ? "Lido" : "Novo", tone: x.read_at ? "" : "is-warn", title: x.title, href: "/alertas",
      meta: x.due_date ? `prazo ${dayBR(x.due_date)}` : ""}))));

    const supplierItems = s ? s.items || [] : [];
    if (!s) hide("followups");
    else {
      const next = supplierItems.filter(x => x.data?.next_action).sort((x, y) => (x.data.next_action_date || "9999").localeCompare(y.data.next_action_date || "9999")).slice(0, 5);
      if (!next.length) fill("followups", empty(supplierItems.length ? "Nenhum fornecedor com próxima ação definida." : "Nenhum fornecedor cadastrado.", ["Abrir funil", "/fornecedores"]));
      else fill("followups", list(next.map(x => {
        const d = x.data.next_action_date, late = d && d < today, isToday = d === today;
        return {badge: late ? "Vencido" : isToday ? "Hoje" : d ? dayBR(d) : "Sem data", tone: late ? "is-alert" : isToday ? "is-warn" : "",
                title: `${x.name} · ${x.data.next_action}`, href: `/fornecedores?fornecedor=${encodeURIComponent(x.id)}`, meta: ""};
      })));
    }

    // 2 · Fornecedores
    if (!s) hide("suppliers");
    else if (!supplierItems.length) fill("suppliers", empty("Nenhum fornecedor cadastrado.", ["Cadastrar fornecedor", "/fornecedores"]));
    else {
      const stages = sc?.stages || {}, counts = {};
      supplierItems.forEach(x => { counts[x.stage] = (counts[x.stage] || 0) + 1; });
      const max = Math.max(1, ...Object.values(counts));
      const funnel = el("ol", null, "dash-funnel");
      Object.entries(stages).forEach(([key, label]) => {
        const n = counts[key] || 0;
        const li = el("li", null, n ? "" : "is-zero"), bar = el("span", null, "dash-bar"), fillBar = el("i");
        fillBar.style.width = n ? `${Math.max(4, Math.round(100 * n / max))}%` : "0";
        bar.append(fillBar);
        const name = el("a", label); name.href = "/fornecedores";
        li.append(name, bar, el("strong", num(n))); funnel.append(li);
      });
      const hot = supplierItems.filter(x => x.score === "quente").length;
      const late = supplierItems.filter(x => x.data?.next_action_date && x.data.next_action_date < today).length;
      const noNext = supplierItems.filter(x => !x.data?.next_action).length;
      const side = stats([
        {label: "Fornecedores ativos", value: num(supplierItems.length), href: "/fornecedores"},
        {label: "Quentes", value: num(hot), note: "maior chance de fechar", tone: hot ? "alert" : ""},
        {label: "Próxima ação vencida", value: num(late), tone: late ? "alert" : "", href: "/fornecedores"},
        {label: "Sem próxima ação", value: num(noNext), note: "precisam de um próximo passo", tone: noNext ? "warn" : ""},
        ...(ex ? [{label: "Sem interação recente", value: num(ex.suppliers_inactive ?? 0), note: "3 dias ou mais sem contato", tone: ex.suppliers_inactive ? "warn" : ""},
                  {label: "Quentes sem próxima ação", value: num(ex.hot_no_next ?? 0), tone: ex.hot_no_next ? "alert" : ""}] : []),
      ]);
      side.classList.add("dash-stats-side");
      const layout = el("div", null, "dash-split"); layout.append(funnel, side);
      fill("suppliers", layout);
    }

    // 3 · Mercado
    if (!radar) hide("radar");
    else {
      const parts = [stats([
        {label: "Equivalentes encontrados", value: num(radar.equivalents), note: `${num(radar.equivalents_confirmed)} confirmados · ${num(radar.equivalents_new_brand)} de outras marcas`, href: "/radar-produtos"},
        {label: "Potenciais novidades", value: num(radar.novelties), note: "produtos que ainda não vendemos", href: "/radar-produtos", tone: radar.novelties ? "info" : ""},
        {label: "Oportunidades salvas", value: num(radar.opportunities), note: "em acompanhamento", href: "/radar-produtos"},
        {label: "Produtos encontrados", value: num(radar.products), note: `em ${plural((radar.discovered_sites || 0) + (radar.sources || 0), "site", "sites")}`},
      ], 2)];
      parts.push(note(radar.last_update ? `Última pesquisa ${when(radar.last_update)} · ${plural(radar.searches || 0, "pesquisa", "pesquisas")} · ${num(radar.catalog_items)} produtos do nosso catálogo como referência`
                                        : "Nenhuma pesquisa feita ainda.", radar.last_update ? "ok" : ""));
      fill("radar", ...parts);
    }

    const sites = comp ? comp.items || [] : [];
    if (!comp) hide("scraping");
    else if (!sites.length) fill("scraping", empty("Nenhum site cadastrado.", ["Cadastrar site", "/concorrentes"]));
    else {
      const rivals = sites.filter(x => x.kind !== "fornecedor").length, running = sites.filter(x => x.running).length;
      const total = sites.reduce((t, x) => t + (x.products || 0), 0);
      const parts = [stats([
        {label: "Sites cadastrados", value: num(sites.length), note: `${num(rivals)} concorrentes · ${num(sites.length - rivals)} fornecedores`},
        {label: "Produtos coletados", value: num(total), href: "/concorrentes"},
        {label: "Coletas em andamento", value: num(running), tone: running ? "info" : ""},
      ], 3)];
      const top = [...sites].sort((x, y) => (y.products || 0) - (x.products || 0)).slice(0, 4);
      parts.push(list(top.map(x => ({badge: x.kind === "fornecedor" ? "Fornecedor" : "Concorrente", tone: x.kind === "fornecedor" ? "is-info" : "",
        title: x.name, href: `/concorrentes?concorrente=${encodeURIComponent(x.id)}`,
        meta: `${plural(x.products || 0, "produto", "produtos")}${x.last_seen_at ? " · " + when(x.last_seen_at) : ""}`}))));
      fill("scraping", ...parts);
    }

    // 4 · Operação
    const runs = o && Array.isArray(o.items) ? o.items : [];
    if (!o) hide("digitalization");
    else if (!runs.length) fill("digitalization", empty(o.status === "storage_misconfigured" ? "Armazenamento da digitalização não configurado." : "Nenhuma digitalização registrada.", ["Nova digitalização", "/digitalizacao"]));
    else {
      const by = status => runs.filter(x => x.status === status).length;
      const recent = [...runs].sort((x, y) => Date.parse(y.updated_at || y.created_at) - Date.parse(x.updated_at || x.created_at)).slice(0, 3);
      fill("digitalization", stats([
        {label: "Aguardando revisão", value: num(by("draft")), tone: by("draft") ? "warn" : ""},
        {label: "Aprovados, sem pacote", value: num(by("approved"))},
        {label: "Concluídos", value: num(by("validated")), tone: "ok"},
      ], 3), list(recent.map(x => ({badge: (RUN_STATUS[x.status] || [x.status])[0], tone: (RUN_STATUS[x.status] || [])[1],
        title: x.name || x.sku || "Execução", href: "/digitalizacao", meta: when(x.updated_at || x.created_at)}))));
    }

    if (!r && !m) hide("stores");
    else {
      const weekAgo = now / 1000 - 7 * 86400;
      const reg = r ? r.items || [] : [], rem = m ? m.items || [] : [];
      const batches = [
        ...reg.map(x => ({at: x.created, badge: "Cadastro", tone: "is-info", title: `${COMPANY[x.company] || x.company} · fotos e documentos`, href: `/digitalizacao/cadastro-api?lote=${encodeURIComponent(x.id)}`})),
        ...rem.map(x => ({at: x.created, badge: "Remoção", tone: "is-warn", title: `${COMPANY[x.company] || x.company} · ${REMOVAL_MODE[x.mode] || x.mode}`, href: `/digitalizacao/remocao-arquivos?lote=${encodeURIComponent(x.id)}`})),
      ].filter(x => Number.isFinite(x.at)).sort((x, y) => y.at - x.at);
      const parts = [stats([
        {label: "Lotes de cadastro (7 dias)", value: num(reg.filter(x => x.created >= weekAgo).length), href: "/digitalizacao/cadastro-api"},
        {label: "Lotes de remoção (7 dias)", value: num(rem.filter(x => x.created >= weekAgo).length), href: "/digitalizacao/remocao-arquivos"},
      ], 2)];
      parts.push(batches.length ? list(batches.slice(0, 3).map(x => ({...x, meta: when(x.at)}))) : empty("Nenhum lote enviado ainda."));
      fill("stores", ...parts);
    }
  });
})();
