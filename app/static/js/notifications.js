/* Central de notificações: sino do cabeçalho, painel compacto e avisos flutuantes.
 *
 * Fonte oficial: /api/v1/planner/notifications (avisos de Meus alertas por pessoa). Este arquivo só lê e marca leitura.
 * - Uma consulta ao carregar, depois a cada 30 s com a aba visível (5 min oculta); revalida ao voltar para a aba.
 * - Um único temporizador e uma requisição por vez. `stamp` evita montar a lista quando nada mudou.
 * - Aviso flutuante só para o que surgiu depois de a pessoa já estar no PRM. O estado local (localStorage) apenas
 *   evita repetir avisos entre recarregamentos e abas; a leitura oficial fica no servidor.
 * - Sessão expirada (401) para o polling e avisa uma vez.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root && root.document && root.document.querySelector && !root.PRM_NOTIFY_NO_BOOT) {
    if (root.document.readyState === "loading") root.document.addEventListener("DOMContentLoaded", () => api.boot(root));
    else api.boot(root);
  }
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";
  const BASE = "/api/v1/planner/notifications";
  const VISIBLE_MS = 30000, HIDDEN_MS = 300000, FULL_MS = 300000, MEMORY_MS = 900000, SLACK_MS = 120000, MAX_TOASTS = 3;

  /* Núcleo sem DOM (testável): polling, assinatura, memória entre abas e escolha do que vira aviso flutuante. */
  function createNotifier(env) {
    const state = {items: [], unread: 0, stamp: "", limit: 20, status: "loading", serverNow: "", lastPoll: 0, lastFull: 0, failures: 0};
    let timer = null, inFlight = null, stopped = false, loaded = false;

    const memoryKey = () => "prm-notify:v1:" + env.user;
    const readMemory = () => { try { const value = JSON.parse(env.storage.getItem(memoryKey()) || "null"); return value && Array.isArray(value.known) ? value : null; } catch (error) { return null; } };
    const writeMemory = value => { try { env.storage.setItem(memoryKey(), JSON.stringify(value)); } catch (error) { /* armazenamento indisponível: só perde a deduplicação */ } };

    function schedule(delay) {
      if (stopped) return;
      if (timer !== null) env.cancel(timer);
      const base = env.hidden() ? HIDDEN_MS : VISIBLE_MS;
      timer = env.schedule(() => { timer = null; poll(); }, delay ?? Math.min(base * Math.pow(2, state.failures), HIDDEN_MS));
    }

    // Novidades = não lidas, com aviso, fora do que esta pessoa já viu (nesta aba ou em outra) e recentes.
    function pickFresh(items, serverNow) {
      if (env.hidden()) return [];
      const memory = readMemory(), now = env.now();
      const ids = items.map(item => item.id);
      if (!memory || now - memory.at > MEMORY_MS) {
        writeMemory({known: ids, shown: memory ? memory.shown || [] : [], at: now, serverAt: serverNow});
        return [];  // primeira visita (ou depois de muito tempo): o que já existia não é "novo"
      }
      const known = new Set(memory.known), shown = new Set(memory.shown || []);
      const since = Date.parse(memory.serverAt || "") - SLACK_MS;
      const fresh = items.filter(item => item.unread && item.toast && !known.has(item.id) && !shown.has(item.id)
                                        && !(Date.parse(item.at) < since));
      writeMemory({known: ids, shown: [...shown, ...fresh.map(item => item.id)].slice(-200), at: now, serverAt: serverNow});
      return fresh;
    }

    async function poll(options = {}) {
      if (stopped) return state;
      if (inFlight) return inFlight;
      const full = options.force || !state.stamp || env.now() - state.lastFull > FULL_MS;
      const query = `?limit=${state.limit}` + (full ? "" : `&stamp=${encodeURIComponent(state.stamp)}`);
      inFlight = (async () => {
        try {
          const response = await env.request(BASE + query);
          state.lastPoll = env.now();
          if (response.status === 401) { stop("expired"); return state; }
          if (response.status === 403) { stop("forbidden"); return state; }
          if (response.status >= 400) throw new Error("HTTP " + response.status);
          const data = response.data || {};
          state.failures = 0;
          if (data.unchanged && loaded) { state.status = "ready"; schedule(); return state; }
          state.items = data.items || []; state.unread = data.unread || 0; state.stamp = data.stamp || "";
          state.serverNow = data.now || ""; state.lastFull = env.now(); state.status = "ready"; loaded = true;
          const fresh = pickFresh(state.items, state.serverNow);
          env.render(state);
          if (fresh.length) env.toast(fresh.slice(0, MAX_TOASTS), Math.max(0, fresh.length - MAX_TOASTS));
          schedule();
        } catch (error) {
          state.failures = Math.min(state.failures + 1, 4);
          if (!loaded) state.status = "error";
          env.render(state);
          schedule();
        } finally {
          inFlight = null;
        }
        return state;
      })();
      return inFlight;
    }

    function stop(reason) {
      stopped = true;
      if (timer !== null) env.cancel(timer);
      timer = null;
      state.status = reason;
      env.render(state);
      if (reason === "expired" && env.expired) env.expired();
    }

    async function markRead(key) {
      const response = await env.request(`${BASE}/${encodeURIComponent(key)}/read`, {method: "POST"});
      if (response.status === 401) { stop("expired"); return false; }
      if (response.status >= 400) return false;
      const wasUnread = state.items.some(item => item.key === key && item.unread);
      state.items = state.items.map(item => item.key === key ? {...item, unread: false, toast: false} : item);
      state.unread = Math.max(0, state.unread - (wasUnread ? 1 : 0));
      state.stamp = "";  // a próxima consulta busca a lista inteira
      env.render(state);
      return true;
    }

    async function markAll() {
      const response = await env.request(`${BASE}/read-all`, {method: "POST"});
      if (response.status === 401) { stop("expired"); return false; }
      if (response.status >= 400) return false;
      state.items = state.items.map(item => ({...item, unread: false})); state.unread = 0; state.stamp = "";
      env.render(state);
      return true;
    }

    function visibilityChanged() {
      if (stopped) return;
      if (!env.hidden() && env.now() - state.lastPoll > 10000) poll();
      else schedule();
    }

    return {state, poll, markRead, markAll, visibilityChanged, stop, more() { state.limit = Math.min(100, state.limit + 20); return poll({force: true}); },
            get active() { return !stopped; }};
  }

  /* ------------------------------------------------------------------------------ interface (sino, painel, avisos) */

  function boot(win) {
    const doc = win.document, PRM = win.PRM = win.PRM || {};
    if (PRM.notifications) return PRM.notifications;  // nunca dois temporizadores na mesma página
    const host = doc.querySelector("[data-prm-notify]");
    if (!host) return null;
    const bell = host.querySelector("[data-notify-toggle]"), badge = host.querySelector("[data-notify-badge]");
    const panel = host.querySelector("#prm-notify-panel"), body = host.querySelector("[data-notify-body]");
    const readAll = host.querySelector("[data-notify-readall]"), more = host.querySelector("[data-notify-more]");
    const toasts = doc.querySelector("[data-notify-toasts]"), icons = host.querySelector("template[data-notify-icons]");
    const csrf = () => doc.querySelector('input[name="csrf_token"]')?.value || "";
    const reduced = () => win.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

    const el = (tag, className, text) => { const node = doc.createElement(tag); if (className) node.className = className; if (text != null) node.textContent = text; return node; };
    const icon = name => { const source = icons?.content.querySelector(`[data-icon="${name}"] svg`) || icons?.content.querySelector('[data-icon="bell"] svg'); return source ? source.cloneNode(true) : el("span"); };
    const zone = {timeZone: "America/Sao_Paulo"};
    const dayKey = date => date.toLocaleDateString("pt-BR", zone);
    function when(iso) {
      const date = new Date(iso), now = new Date();
      const time = date.toLocaleTimeString("pt-BR", {...zone, hour: "2-digit", minute: "2-digit"});
      if (dayKey(date) === dayKey(now)) return "Hoje, " + time;
      if (dayKey(date) === dayKey(new Date(now.getTime() - 86400000))) return "Ontem, " + time;
      return date.toLocaleDateString("pt-BR", {...zone, day: "2-digit", month: "2-digit"}) + ", " + time;
    }
    function detail(item) {
      if (item.kind !== "starts_soon" || !item.starts_at) return item.text;
      const minutes = Math.round((Date.parse(item.starts_at) - Date.now()) / 60000);
      return item.text + (minutes > 0 ? ` · começa em ${minutes} min` : " · começando agora");
    }

    async function request(url, options = {}) {
      try {
        const response = await win.fetch(url, {credentials: "same-origin", cache: "no-store", ...options,
          headers: {Accept: "application/json", ...(options.method && options.method !== "GET" ? {"X-CSRF-Token": csrf()} : {})}});
        let data = null;
        try { data = await response.json(); } catch (error) { data = null; }
        return {status: response.status, data};
      } catch (error) {
        return {status: 599, data: null};
      }
    }

    let notifier = null, expiredShown = false;
    const pending = [];

    function setBadge(state) {
      const count = state.unread || 0;
      badge.hidden = !count || state.status === "expired";
      badge.textContent = count > 9 ? "9+" : String(count);
      const label = state.status === "expired" ? "Notificações indisponíveis: sessão expirada"
        : count ? `Notificações: ${count} não lida${count > 1 ? "s" : ""}` : "Notificações: nenhuma não lida";
      bell.setAttribute("aria-label", label); bell.title = label;
      bell.classList.toggle("has-unread", Boolean(count));
      readAll.disabled = !count || state.status === "expired" || state.status === "forbidden";
    }

    function itemNode(item) {
      const li = el("li", "prm-notify-item tone-" + item.tone + (item.unread ? " is-unread" : "") + (item.resolved ? " is-resolved" : ""));
      const link = el("a", "prm-notify-link"); link.href = item.url; link.dataset.key = item.key;
      const mark = el("span", "prm-notify-icon"); mark.append(icon(item.icon));
      const copy = el("span", "prm-notify-copy");
      const meta = el("span", "prm-notify-meta"); meta.append(el("span", null, item.category), el("span", null, "·"));
      const time = el("time", null, when(item.at)); time.dateTime = item.at; meta.append(time);
      copy.append(meta, el("strong", "prm-notify-title", item.title), el("span", "prm-notify-text", detail(item)));
      const chips = el("span", "prm-notify-chips");
      if (item.priority === "alta") chips.append(el("span", "prm-notify-chip is-high", "Prioridade alta"));
      if (item.resolved) chips.append(el("span", "prm-notify-chip", "Resolvido"));
      else if (!item.unread && item.tone !== "info" && item.kind !== "cancelled") chips.append(el("span", "prm-notify-chip", "Ainda pendente"));  // lida ≠ concluída
      if (chips.childNodes.length) copy.append(chips);
      if (item.unread) { const dot = el("span", "prm-notify-dot"); dot.setAttribute("aria-hidden", "true"); link.append(dot); }
      link.append(mark, copy);
      link.setAttribute("aria-label", `${item.unread ? "Não lida. " : ""}${item.title}. ${detail(item)}. ${when(item.at)}`);
      link.addEventListener("click", event => openItem(event, item));
      li.append(link);
      if (item.unread) {
        const read = el("button", "prm-notify-mark"); read.type = "button"; read.append(icon("check"));
        read.setAttribute("aria-label", "Marcar como lida: " + item.title); read.title = "Marcar como lida";
        read.addEventListener("click", async () => { read.disabled = true; if (!await notifier.markRead(item.key)) read.disabled = false; else focusNext(li); });
        li.append(read);
      }
      return li;
    }

    function focusNext(li) {
      requestAnimationFrame(() => (body.querySelector(".prm-notify-link") || panel).focus());
    }

    function section(label, items) {
      const wrap = el("section", "prm-notify-section"), id = "prm-notify-" + label.normalize("NFD").replace(/[^a-z]/gi, "").toLowerCase();
      const heading = el("h3", null, label); heading.id = id;
      const list = el("ul", "prm-notify-list"); list.setAttribute("aria-labelledby", id);
      list.append(...items.map(itemNode));
      wrap.append(heading, list);
      return wrap;
    }

    function render(state) {
      setBadge(state);
      body.setAttribute("aria-busy", state.status === "loading" ? "true" : "false");
      if (state.status === "loading") return;
      if (state.status === "expired" || state.status === "forbidden") {
        const box = el("div", "prm-notify-empty");
        box.append(icon("alert"), el("strong", null, state.status === "expired" ? "Sua sessão expirou" : "Notificações indisponíveis"),
                   el("span", null, state.status === "expired" ? "Entre novamente para voltar a receber avisos." : "Seu acesso não inclui a central de notificações."));
        if (state.status === "expired") { const login = el("a", "button-secondary", "Entrar novamente"); login.href = "/login"; box.append(login); }
        body.replaceChildren(box); more.hidden = true; return;
      }
      if (state.status === "error" && !state.items.length) {
        const box = el("div", "prm-notify-empty"); box.append(icon("info"), el("strong", null, "Não foi possível carregar"), el("span", null, "Tentaremos de novo em instantes."));
        body.replaceChildren(box); return;
      }
      const unread = state.items.filter(item => item.unread), seen = state.items.filter(item => !item.unread);
      if (!state.items.length) {
        const box = el("div", "prm-notify-empty"); box.append(icon("bell"), el("strong", null, "Tudo em dia"), el("span", null, "Quando algo precisar da sua atenção, aparece aqui."));
        body.replaceChildren(box);
      } else {
        body.replaceChildren(...[unread.length && section(`Não lidas (${state.unread})`, unread), seen.length && section("Anteriores", seen)].filter(Boolean));
      }
      more.hidden = !(state.items.length >= state.limit && state.limit < 100);
    }

    /* Avisos flutuantes: não roubam foco, esperam diálogos/painéis abertos fecharem e somem sozinhos (pausa no hover/foco). */
    function toast(items, extra) {
      pending.push(...items.map(item => ({item})), ...(extra ? [{summary: extra}] : []));
      flush();
    }
    let waiting = null;
    function flush() {
      if (doc.querySelector("dialog[open]") || !panel.hidden) {
        if (!waiting) waiting = win.setInterval(() => { if (!doc.querySelector("dialog[open]") && panel.hidden) { win.clearInterval(waiting); waiting = null; flush(); } }, 1500);
        return;
      }
      while (pending.length) showToast(pending.shift());
    }
    function showToast(entry) {
      const card = el("article", "prm-ntoast" + (entry.item ? " tone-" + entry.item.tone : ""));
      const mark = el("span", "prm-ntoast-icon"); mark.append(icon(entry.item ? entry.item.icon : "bell"));
      const copy = el("div", "prm-ntoast-copy");
      const actions = el("div", "prm-ntoast-actions");
      if (entry.item) {
        copy.append(el("strong", null, entry.item.title), el("p", null, detail(entry.item)));
        const open = el("a", "prm-ntoast-open", entry.item.action || "Abrir"); open.href = entry.item.url;
        open.addEventListener("click", event => { dismiss(); openItem(event, entry.item); });
        actions.append(open);
      } else {
        copy.append(el("strong", null, `Mais ${entry.summary} notificaç${entry.summary > 1 ? "ões" : "ão"} nova${entry.summary > 1 ? "s" : ""}`), el("p", null, "Veja todas no sino de notificações."));
        const open = el("button", "prm-ntoast-open", "Ver"); open.type = "button";
        open.addEventListener("click", () => { dismiss(); toggle(true); });
        actions.append(open);
      }
      const close = el("button", "prm-ntoast-close", "×"); close.type = "button";
      close.setAttribute("aria-label", "Dispensar aviso" + (entry.item ? ": " + entry.item.title : ""));
      close.addEventListener("click", () => dismiss());  // só esconde o aviso; a notificação continua no sino
      actions.append(close);
      card.append(mark, copy, actions);
      card.addEventListener("keydown", event => { if (event.key === "Escape") { event.stopPropagation(); dismiss(); bell.focus(); } });
      let timeout = null, removed = false;
      const arm = () => { timeout = win.setTimeout(dismiss, 10000); };
      card.addEventListener("mouseenter", () => win.clearTimeout(timeout)); card.addEventListener("mouseleave", arm);
      card.addEventListener("focusin", () => win.clearTimeout(timeout)); card.addEventListener("focusout", event => { if (!card.contains(event.relatedTarget)) arm(); });
      function dismiss() {
        if (removed) return; removed = true; win.clearTimeout(timeout);
        if (reduced()) { card.remove(); return; }
        card.classList.add("is-leaving"); win.setTimeout(() => card.remove(), 180);
      }
      toasts.append(card);
      while (toasts.children.length > MAX_TOASTS + 1) toasts.firstElementChild.remove();
      arm();
    }

    async function openItem(event, item) {
      if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey) {  // nova aba: só registra a leitura
        if (item.unread) notifier.markRead(item.key);
        return;
      }
      event.preventDefault();
      if (item.unread) await Promise.race([notifier.markRead(item.key), new Promise(resolve => win.setTimeout(resolve, 1500))]);
      win.location.assign(item.url);
    }

    /* Painel: alinhado ao sino, não modal. ESC e clique fora fecham; o foco volta ao sino. */
    function toggle(open = panel.hidden) {
      if (open === !panel.hidden) return;
      panel.hidden = !open; bell.setAttribute("aria-expanded", String(open)); host.classList.toggle("is-open", open);
      if (open) {
        toasts.querySelectorAll(".prm-ntoast").forEach(card => card.remove());  // o painel já mostra tudo
        notifier.poll({force: true}).then(() => (body.querySelector(".prm-notify-link") || panel).focus());
      }
      else flush();
    }
    bell.addEventListener("click", () => toggle());
    panel.addEventListener("keydown", event => {
      if (event.key === "Escape") { event.preventDefault(); toggle(false); bell.focus(); return; }
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        const links = [...body.querySelectorAll(".prm-notify-link")], index = links.indexOf(doc.activeElement);
        if (!links.length) return;
        event.preventDefault();
        links[(index + (event.key === "ArrowDown" ? 1 : -1) + links.length) % links.length].focus();
      }
    });
    doc.addEventListener("click", event => { if (!panel.hidden && !host.contains(event.target)) toggle(false); });
    host.addEventListener("focusout", event => { if (!panel.hidden && event.relatedTarget && !host.contains(event.relatedTarget)) toggle(false); });
    readAll.addEventListener("click", async () => { readAll.disabled = true; await notifier.markAll(); (body.querySelector(".prm-notify-link") || panel).focus(); });
    more.addEventListener("click", () => notifier.more());

    notifier = createNotifier({
      user: host.dataset.user || "anon", storage: win.localStorage, now: () => Date.now(),
      schedule: (fn, ms) => win.setTimeout(fn, ms), cancel: handle => win.clearTimeout(handle),
      hidden: () => doc.visibilityState === "hidden", request, render, toast,
      expired: () => { if (expiredShown) return; expiredShown = true; pending.length = 0;
        showToast({item: {title: "Sua sessão expirou", text: "Entre novamente para continuar recebendo notificações.", url: "/login", icon: "alert", tone: "alert", key: "", action: "Entrar"}}); },
    });
    doc.addEventListener("visibilitychange", () => notifier.visibilityChanged());
    PRM.notifications = notifier;
    notifier.poll();
    return notifier;
  }

  return {createNotifier, boot, BASE};
});
