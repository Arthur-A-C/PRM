// PRM Intelligence: conversa com streaming (SSE via fetch), histórico individual e cartões de confirmação.
// O texto da IA é montado como DOM (nunca innerHTML); links só para caminhos internos do PRM.
(() => {
  "use strict";
  const root = document.querySelector("[data-intel]");
  if (!root) return;
  const $ = s => root.querySelector(s);
  const API = "/api/v1/intelligence";
  const csrf = () => root.querySelector("[name=csrf_token]")?.value || "";
  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  const thread = $("[data-intel-thread]"), scroller = $("[data-intel-scroll]"), input = $("[data-intel-input]"), form = $("[data-intel-form]");
  const welcome = $("[data-intel-welcome]"), notice = $("[data-intel-notice]"), title = $("[data-intel-title]");
  let current = null, busy = false, cards = new Map(), config = null;

  async function api(path, options = {}) {
    const response = await fetch(API + path, {credentials: "same-origin", cache: "no-store", ...options,
      headers: {"X-CSRF-Token": csrf(), ...(options.body ? {"Content-Type": "application/json"} : {}), ...(options.headers || {})}});
    if (!response.ok) {
      let detail = response.status >= 500
        ? `Erro interno no servidor (HTTP ${response.status}). Tente novamente em instantes.`
        : `Erro ${response.status}`;
      try { const data = await response.json(); detail = typeof data.detail === "string" && data.detail ? data.detail : detail; } catch (_) { /* corpo não JSON */ }
      throw new Error(detail);
    }
    return response.status === 204 ? null : response.json();
  }
  const say = (text, tone) => { notice.hidden = !text; notice.textContent = text || ""; notice.className = "intel-notice" + (tone ? " is-" + tone : ""); };
  const toBottom = () => { scroller.scrollTop = scroller.scrollHeight; };

  // ---------------------------------------------------------------- Markdown seguro (subconjunto)
  function inline(text, parent) {
    const pattern = /(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)\s]+\)|\*[^*\s][^*]*\*)/g;
    let last = 0, match;
    while ((match = pattern.exec(text))) {
      if (match.index > last) parent.append(text.slice(last, match.index));
      const token = match[0];
      if (token.startsWith("**")) parent.append(inline(token.slice(2, -2), el("strong")));
      else if (token.startsWith("`")) parent.append(el("code", null, token.slice(1, -1)));
      else if (token.startsWith("[")) {
        const label = token.slice(1, token.indexOf("]")), href = token.slice(token.indexOf("(") + 1, -1);
        if (/^\/(?!\/)[\w\-./?=&%#:~]*$/.test(href)) { const a = el("a", null, label); a.href = href; parent.append(a); }
        else parent.append(label);
      } else parent.append(inline(token.slice(1, -1), el("em")));
      last = match.index + token.length;
    }
    if (last < text.length) parent.append(text.slice(last));
    return parent;
  }
  function markdown(source) {
    const box = el("div", "intel-md"), lines = source.replace(/\r/g, "").split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) { i++; continue; }
      if (line.startsWith("```")) {
        const code = []; i++;
        while (i < lines.length && !lines[i].startsWith("```")) code.push(lines[i++]);
        i++; box.append(el("pre", null, code.join("\n"))); continue;
      }
      const heading = /^(#{1,4})\s+(.*)$/.exec(line);
      if (heading) { box.append(inline(heading[2], el("h4"))); i++; continue; }
      if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
        const cells = row => row.trim().replace(/^\||\|$/g, "").split("|").map(c => c.trim());
        const table = el("table"), head = el("thead"), body = el("tbody"), tr = el("tr");
        cells(line).forEach(c => tr.append(inline(c, el("th"))));
        head.append(tr); i += 2;
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) {
          const r = el("tr"); cells(lines[i]).forEach(c => r.append(inline(c, el("td")))); body.append(r); i++;
        }
        table.append(head, body);
        const wrap = el("div", "intel-table"); wrap.append(table); box.append(wrap); continue;
      }
      if (/^\s*([-*•]|\d+[.)])\s+/.test(line)) {
        const ordered = /^\s*\d+[.)]/.test(line), list = el(ordered ? "ol" : "ul");
        while (i < lines.length && /^\s*([-*•]|\d+[.)])\s+/.test(lines[i])) {
          list.append(inline(lines[i].replace(/^\s*([-*•]|\d+[.)])\s+/, ""), el("li"))); i++;
        }
        box.append(list); continue;
      }
      const para = [];
      while (i < lines.length && lines[i].trim() && !/^(#{1,4}\s|```|\s*([-*•]|\d+[.)])\s+|\s*\|)/.test(lines[i])) para.push(lines[i++]);
      if (!para.length) para.push(lines[i++]);
      const p = el("p"); para.forEach((t, k) => { if (k) p.append(el("br")); inline(t, p); }); box.append(p);
    }
    return box;
  }

  // ---------------------------------------------------------------- cartões de ação
  const TOOL_LABELS = {alterar_score_fornecedor: "Alterar score", registrar_interacao: "Registrar interação", criar_tarefa: "Criar tarefa",
    atualizar_tarefa: "Atualizar tarefa", concluir_tarefa: "Concluir tarefa", outlook_enviar_email: "Enviar e-mail",
    outlook_responder_email: "Responder e-mail", outlook_encaminhar_email: "Encaminhar e-mail",
    calendario_criar: "Criar compromisso", calendario_atualizar: "Alterar compromisso",
    outlook_salvar_assinatura: "Salvar assinatura", outlook_gerenciar_assinatura: "Configurar assinatura",
    contatos_criar: "Cadastrar contato", agendar_reuniao: "Agendar reunião", remarcar_ou_cancelar_reuniao: "Reunião (remarcar/cancelar)",
    cadastrar_fornecedor: "Cadastrar fornecedor", editar_fornecedor: "Editar fornecedor",
    atualizar_ficha_comercial_fornecedor: "Atualizar ficha comercial", gerenciar_contato_fornecedor: "Gerenciar contato",
    gerenciar_tarefa_fornecedor: "Tarefa de fornecedor", atualizar_etapa_ou_responsavel_fornecedor: "Etapa / responsável",
    avaliar_ou_aprovar_fornecedor: "Avaliação / aprovação", arquivar_ou_restaurar_fornecedor: "Arquivar / restaurar",
    organizar_documento_fornecedor: "Organizar documento", vincular_tarefa_planner_fornecedor: "Vincular tarefa",
    revisar_par_concorrencia: "Revisar par", iniciar_coleta_scraping: "Iniciar coleta",
    iniciar_lote_datasheets: "Gerar datasheets", adicionar_anotacao_pauta: "Anotação na Pauta",
    comentar_tarefa_planner: "Comentar no Planner", revisar_card_planner: "Revisar card",
    microsoft_status_conexao: "Conta Microsoft", consultar_historico_acoes: "Histórico de ações",
    calcular_data_horario: "Datas e horários", carregar_ferramentas: "Capacidades do PRM"};
  let pendingFiles = [];
  const attachBox = $("[data-intel-attachments]"), fileInput = $("[data-intel-file]");
  function paintFiles() {
    attachBox.replaceChildren(); attachBox.hidden = !pendingFiles.length;
    pendingFiles.forEach(f => {
      const chip = el("span", "intel-file" + (f.error ? " is-error" : f.id ? "" : " is-busy"), f.name + (f.error ? " — " + f.error : f.id ? "" : " (enviando…)"));
      const x = el("button", "intel-file-x", "×"); x.type = "button"; x.setAttribute("aria-label", "Remover " + f.name);
      x.onclick = () => { pendingFiles = pendingFiles.filter(p => p !== f); paintFiles(); };
      chip.append(x); attachBox.append(chip);
    });
  }
  async function ensureConversation() {
    if (!current) { const created = await api("/conversations", {method: "POST"}); current = created.id; }
    return current;
  }
  async function uploadFiles(list) {
    const max = (config && config.files && config.files.max_per_message) || 5;
    for (const file of list) {
      if (pendingFiles.length >= max) { say(`No máximo ${max} arquivos por mensagem.`, "warn"); break; }
      const entry = {name: file.name}; pendingFiles.push(entry); paintFiles();
      try {
        const id = await ensureConversation();
        const form = new FormData(); form.append("file", file);
        const response = await fetch(`${API}/conversations/${id}/files`, {method: "POST", credentials: "same-origin", headers: {"X-CSRF-Token": csrf()}, body: form});
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Erro ${response.status}`);
        entry.id = data.id;
      } catch (error) { entry.error = error.message; }
      paintFiles();
    }
  }
  function card(action) {
    let node = cards.get(action.id);
    if (!node) { node = el("div", "intel-card"); cards.set(action.id, node); }
    node.replaceChildren();
    node.dataset.status = action.status;
    const head = el("div", "intel-card-head");
    head.append(el("span", "intel-card-tool", TOOL_LABELS[action.tool] || action.tool), el("span", "intel-card-status", action.status_label));
    node.append(head, el("p", "intel-card-summary", action.summary || ""));
    const pv = action.result && action.result.preview;
    if (pv && (pv.kind === "email" || pv.kind === "signature")) {
      const box = el("div", "intel-preview");
      const meta = el("div", "intel-preview-meta");
      const addMeta = (label, val) => { if (!val) return; const row = el("div"); row.append(el("strong", null, label + ": "), document.createTextNode(val)); meta.append(row); };
      if (pv.kind === "email") {
        addMeta("Remetente", pv.from);
        addMeta("Para", (pv.to || []).join(", "));
        if ((pv.cc || []).length) addMeta("CC", pv.cc.join(", "));
        addMeta("Assunto", pv.subject);
        if ((pv.attachments || []).length) addMeta("Anexos", pv.attachments.join(", "));
        addMeta("Assinatura", pv.has_signature ? (pv.signature_name + (pv.inline_count ? ` (${pv.inline_count} imagem inline)` : "")) : "Sem assinatura automática");
      } else {
        addMeta("Assinatura", pv.name + (pv.company ? ` (${pv.company})` : ""));
        if (pv.account_email) addMeta("Conta", pv.account_email);
        const rules = [];
        if (pv.use_for_new) rules.push("novos e-mails");
        if (pv.use_for_replies) rules.push("respostas");
        rules.push(pv.auto_include ? "automática" : "manual");
        addMeta("Regras", rules.join(" · "));
      }
      box.append(meta);
      if (pv.html_doc) {
        const frame = document.createElement("iframe");
        frame.className = "intel-preview-frame";
        frame.setAttribute("sandbox", "");
        frame.setAttribute("referrerpolicy", "no-referrer");
        frame.title = pv.kind === "email" ? "Prévia do e-mail e assinatura" : "Prévia da assinatura";
        frame.srcdoc = pv.html_doc;
        box.append(frame);
      }
      node.append(box);
    }
    const link = action.result && action.result.link;
    if (link && /^\/(?!\/)/.test(link)) { const a = el("a", "intel-card-link", "Abrir no PRM"); a.href = link; node.append(a); }
    if (action.error) node.append(el("p", "intel-card-error", action.error));
    if (action.status === "aguardando_confirmacao") {
      const bar = el("div", "intel-card-actions");
      const yes = el("button", "intel-btn is-primary", "Confirmar"), no = el("button", "intel-btn", "Cancelar");
      yes.type = no.type = "button";
      const decide = async verb => {
        yes.disabled = no.disabled = true;
        try { card(await api(`/actions/${action.id}/${verb}`, {method: "POST"})); }
        catch (error) { node.append(el("p", "intel-card-error", error.message)); yes.disabled = no.disabled = false; }
      };
      yes.onclick = () => decide("confirm"); no.onclick = () => decide("reject");
      bar.append(yes, no); node.append(bar);
    }
    return node;
  }

  // ---------------------------------------------------------------- mensagens
  function bubble(role) {
    const li = el("li", "intel-msg is-" + role);
    const body = el("div", "intel-body"); li.append(body); thread.append(li);
    welcome.hidden = true;
    return {li, body};
  }
  function renderMessage(m) {
    if (m.role === "event") { const li = el("li", "intel-event", m.text); thread.append(li); return; }
    const {li, body} = bubble(m.role);
    if (m.role === "user") {
      body.textContent = m.text;
      if ((m.files || []).length) { const row = el("div", "intel-msg-files"); m.files.forEach(f => row.append(el("span", "intel-file", f.name))); li.append(row); }
    }
    else {
      if (m.text) body.append(markdown(m.text));
      const actions = el("div", "intel-cards"); (m.actions || []).forEach(a => actions.append(card(a)));
      if (actions.childElementCount) li.append(actions);
      if (m.error) li.append(el("p", "intel-error", m.error));
    }
  }

  async function loadList() {
    const list = $("[data-intel-list]");
    try {
      const data = await api("/conversations");
      list.replaceChildren();
      if (!data.items.length) list.append(el("li", "intel-list-empty", "Nenhuma conversa ainda."));
      data.items.forEach(c => {
        const li = el("li"), open = el("button", "intel-list-item" + (c.id === current ? " is-active" : ""), c.title);
        open.type = "button"; open.title = c.title; open.onclick = () => openConversation(c.id);
        const remove = el("button", "intel-list-remove", "×"); remove.type = "button";
        remove.setAttribute("aria-label", "Arquivar conversa " + c.title);
        remove.onclick = async () => {
          if (!confirm("Arquivar esta conversa? Ela sai da sua lista.")) return;
          try { await api(`/conversations/${c.id}`, {method: "DELETE"}); if (c.id === current) reset(); loadList(); } catch (e) { say(e.message, "error"); }
        };
        li.append(open, remove); list.append(li);
      });
    } catch (error) { list.replaceChildren(el("li", "intel-list-empty", error.message)); }
  }
  function reset() {
    current = null; cards = new Map(); thread.replaceChildren(); welcome.hidden = false; title.textContent = "Nova conversa";
    loadList(); input.focus();
  }
  async function openConversation(id) {
    if (busy) return;
    try {
      const data = await api(`/conversations/${id}`);
      current = id; cards = new Map(); thread.replaceChildren(); title.textContent = data.title;
      welcome.hidden = !!data.messages.length;
      data.messages.forEach(renderMessage);
      root.classList.remove("is-side-open");
      loadList(); toBottom();
    } catch (error) { say(error.message, "error"); }
  }

  // ---------------------------------------------------------------- envio com streaming
  async function send(text) {
    const ready = pendingFiles.filter(f => f.id);
    if (busy || (!text.trim() && !ready.length)) return;
    if (pendingFiles.some(f => !f.id && !f.error)) { say("Aguarde o envio dos anexos.", "warn"); return; }
    if (pendingFiles.some(f => f.error)) { say("Um anexo não foi enviado. Remova-o (×) ou tente de novo antes de mandar a mensagem.", "warn"); return; }
    busy = true; form.classList.add("is-busy"); say("");
    const fileIds = ready.map(f => f.id), names = ready.map(f => f.name);
    pendingFiles = []; paintFiles();
    try {
      await ensureConversation();
      const mine = bubble("user"); mine.body.textContent = text || "Analise o(s) arquivo(s) anexado(s).";
      if (names.length) { const row = el("div", "intel-msg-files"); names.forEach(n => row.append(el("span", "intel-file", n))); mine.li.append(row); }
      const answer = bubble("assistant"), status = el("div", "intel-status"), actions = el("div", "intel-cards");
      status.append(el("span", "intel-dots"), el("span", null, "Pensando…"));
      answer.li.append(status, actions);
      let raw = "", pending = false;
      const paint = () => { pending = false; answer.body.replaceChildren(markdown(raw)); toBottom(); };
      const response = await fetch(`${API}/conversations/${current}/messages`, {method: "POST", credentials: "same-origin",
        headers: {"X-CSRF-Token": csrf(), "Content-Type": "application/json", Accept: "text/event-stream"}, body: JSON.stringify({text, file_ids: fileIds})});
      if (!response.ok || !response.body) {
        let detail = `Erro ${response.status}`; try { detail = (await response.json()).detail || detail; } catch (_) { /* ignora */ }
        throw new Error(detail);
      }
      const reader = response.body.getReader(), decoder = new TextDecoder();
      let buffer = "";
      const handle = (kind, data) => {
        if (kind === "start" && data.title) title.textContent = data.title;
        else if (kind === "text") { raw += data.delta; if (!pending) { pending = true; requestAnimationFrame(paint); } }
        else if (kind === "status") status.lastChild.textContent = data.label + "…";
        else if (kind === "action") { actions.append(card(data.action)); toBottom(); }
        else if (kind === "error") answer.li.append(el("p", "intel-error", data.message));
        else if (kind === "done" && data.cost_usd != null) usageToday(data.cost_usd);
      };
      for (;;) {
        const {value, done} = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, {stream: true});
        let cut;
        while ((cut = buffer.indexOf("\n\n")) >= 0) {
          const block = buffer.slice(0, cut); buffer = buffer.slice(cut + 2);
          let kind = "message", data = "";
          block.split("\n").forEach(line => { if (line.startsWith("event: ")) kind = line.slice(7); else if (line.startsWith("data: ")) data += line.slice(6); });
          try { handle(kind, data ? JSON.parse(data) : {}); } catch (_) { /* bloco inválido é ignorado */ }
        }
      }
      status.remove(); paint();
      if (!raw && !actions.childElementCount && !answer.li.querySelector(".intel-error")) answer.body.append(el("p", "intel-muted", "Sem resposta."));
      loadList();
    } catch (error) {
      say(error.message, "error");
    } finally {
      busy = false; form.classList.remove("is-busy"); input.focus();
    }
  }

  form.addEventListener("submit", event => {
    event.preventDefault();
    const text = input.value; input.value = ""; input.style.height = "";
    send(text);
  });
  input.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); form.requestSubmit(); }
  });
  input.addEventListener("input", () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 220) + "px"; });
  $("[data-intel-new]").onclick = () => { if (!busy) { pendingFiles = []; paintFiles(); reset(); } };
  $("[data-intel-attach]").onclick = () => fileInput.click();
  fileInput.addEventListener("change", () => { uploadFiles([...fileInput.files]); fileInput.value = ""; });
  root.addEventListener("dragover", event => { if (event.dataTransfer?.types?.includes("Files")) event.preventDefault(); });
  root.addEventListener("drop", event => { if (event.dataTransfer?.files?.length) { event.preventDefault(); uploadFiles([...event.dataTransfer.files]); } });
  let spent = 0, asked = 0;
  const money = v => "US$ " + v.toLocaleString("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 4});
  function usageToday(add) {
    if (add != null) { spent += add; asked += 1; }
    $("[data-intel-usage]").textContent = `Hoje: ${asked} pergunta(s) · custo estimado ${money(spent)}`;
  }
  function paintMicrosoft(ms) {
    const box = $("[data-intel-ms]");
    if (!ms || !ms.configured) { box.hidden = true; return; }
    box.hidden = false;
    $("[data-intel-ms-label]").textContent = ms.connected ? `Microsoft: ${ms.email || "conectada"}` : "Microsoft não conectada";
    $("[data-intel-ms-connect]").hidden = !!ms.connected;
    const reauthBtn = $("[data-intel-ms-reauth]");
    if (reauthBtn) {
      reauthBtn.hidden = !ms.connected;
      reauthBtn.textContent = ms.needs_reauth ? "Atualizar permissões" : "Renovar acesso";
      reauthBtn.classList.toggle("is-warn", !!ms.needs_reauth);
      reauthBtn.title = (ms.missing_scopes || []).length ? `Permissões pendentes: ${ms.missing_scopes.join(", ")}` : "Reautorizar conta Microsoft mantendo seu histórico e assinatura";
    }
    $("[data-intel-ms-disconnect]").hidden = !ms.connected;
    if (ms.connected && ms.needs_reauth && (ms.missing_scopes || []).length && !notice.textContent) {
      say(`Permissão Microsoft pendente (${ms.missing_scopes.join(", ")}). Clique em "Atualizar permissões" no topo para habilitar logotipos inline e encaminhamentos completos.`, "warn");
    }
  }
  const msDisconnectBtn = $("[data-intel-ms-disconnect]");
  if (msDisconnectBtn) msDisconnectBtn.onclick = async () => {
    if (!confirm("Desconectar sua conta Microsoft do PRM Intelligence? Os tokens de acesso serão apagados; suas assinaturas, conversas, memórias e e-mails do Outlook não serão apagados.")) return;
    msDisconnectBtn.disabled = true;
    try {
      await api("/microsoft/disconnect", {method: "POST"});
      paintMicrosoft(await api("/microsoft/status"));
      await loadSignatures();
      say("Conta Microsoft desconectada com segurança. Suas assinaturas, conversas e memórias foram preservadas; você já pode conectar outra conta.", "ok");
    } catch (e) {
      say(`Não foi possível desconectar a conta Microsoft: ${e.message}`, "error");
    } finally {
      msDisconnectBtn.disabled = false;
    }
  };
  $("[data-intel-toggle]").onclick = () => root.classList.toggle("is-side-open");
  const proBox = $("[data-intel-proactive]");
  async function loadProactive(refresh = false) {
    if (!proBox) return;
    try {
      const data = await api(`/proactive?atualizar=${refresh ? "true" : "false"}`);
      proBox.replaceChildren();
      if (!data.items || !data.items.length) { proBox.hidden = true; return; }
      proBox.hidden = false;
      const head = el("div", "intel-proactive-head");
      head.append(el("strong", null, `Acontecimentos e avisos (${data.items.length})`));
      proBox.append(head);
      const list = el("div", "intel-proactive-list");
      data.items.forEach(ev => {
        const cardNode = el("article", "intel-proactive-card is-" + (ev.prioridade || "normal"));
        const titleRow = el("div", "intel-proactive-top");
        titleRow.append(el("span", "intel-proactive-title", ev.titulo));
        cardNode.append(titleRow, el("p", "intel-proactive-msg", ev.mensagem));
        const bar = el("div", "intel-proactive-actions");
        if (ev.conversa_id) {
          const openBtn = el("button", "intel-btn is-primary", "Abrir e responder");
          openBtn.type = "button";
          openBtn.onclick = async () => {
            openBtn.disabled = true;
            try {
              await api(`/proactive/${ev.id}/open`, {method: "POST"}).catch(() => {});
              await openConversation(ev.conversa_id);
              loadList();
              input.focus();
            } finally {
              openBtn.disabled = false;
            }
          };
          bar.append(openBtn);
        }
        (ev.acoes || []).forEach(act => {
          if (act.prompt) {
            const b = el("button", ev.conversa_id ? "intel-btn" : "intel-btn is-primary", act.label); b.type = "button";
            b.onclick = async () => {
              if (ev.conversa_id && current !== ev.conversa_id) await openConversation(ev.conversa_id);
              send(act.prompt);
            };
            bar.append(b);
          } else if (act.href && /^\/(?!\/)/.test(act.href)) {
            const a = el("a", "intel-btn", act.label); a.href = act.href;
            bar.append(a);
          }
        });
        const snooze = el("button", "intel-btn", "Lembrar depois"); snooze.type = "button";
        snooze.onclick = async () => { await api(`/proactive/${ev.id}/snooze`, {method: "POST", body: JSON.stringify({minutos: 60})}); cardNode.remove(); if (!list.childElementCount) proBox.hidden = true; };
        const dismiss = el("button", "intel-btn", "Dispensar"); dismiss.type = "button";
        dismiss.onclick = async () => { await api(`/proactive/${ev.id}/dismiss`, {method: "POST"}); cardNode.remove(); if (!list.childElementCount) proBox.hidden = true; };
        bar.append(snooze, dismiss);
        cardNode.append(bar);
        list.append(cardNode);
      });
      proBox.append(list);
    } catch (_) { /* mantém chat utilizável mesmo se atualização proativa falhar */ }
  }
  const memBtn = $("[data-intel-mem-open]"), memDialog = $("[data-intel-mem-dialog]"), memList = $("[data-intel-mem-list]");
  const updateMemCount = n => { if (memBtn) memBtn.textContent = `Minha memória (${n})`; };
  async function loadMemories() {
    if (!memList) return;
    memList.replaceChildren(el("li", "intel-list-empty", "Carregando…"));
    try {
      const data = await api("/memories");
      updateMemCount(data.items.length);
      memList.replaceChildren();
      if (!data.items.length) { memList.append(el("li", "intel-list-empty", "Nenhuma memória salva ainda.")); return; }
      data.items.forEach(m => {
        const li = el("li", "intel-mem-item"), info = el("div", "intel-mem-info");
        info.append(el("span", "intel-mem-cat", m.categoria_rotulo), el("strong", null, m.assunto), el("p", null, m.conteudo));
        const del = el("button", "intel-mem-del", "Apagar"); del.type = "button";
        del.onclick = async () => {
          del.disabled = true;
          try { await api(`/memories/${m.id}`, {method: "DELETE"}); await loadMemories(); }
          catch (e) { say(e.message, "error"); del.disabled = false; }
        };
        li.append(info, del); memList.append(li);
      });
    } catch (e) { memList.replaceChildren(el("li", "intel-list-empty", e.message)); }
  }
  if (memBtn && memDialog) {
    memBtn.onclick = () => { memDialog.showModal(); loadMemories(); };
    $("[data-intel-mem-close]").onclick = () => memDialog.close();
  }

  // ---------------------------------------------------------------- assinaturas de e-mail (Outlook)
  const sigBtn = $("[data-intel-sig-open]"), sigDialog = $("[data-intel-sig-dialog]"), sigList = $("[data-intel-sig-list]");
  const sigStatus = $("[data-intel-sig-status]"), sigSentList = $("[data-intel-sig-sent-list]"), sigExtracted = $("[data-intel-sig-extracted]");
  const sigForm = $("[data-intel-sig-form]"), sigFormTitle = $("[data-intel-sig-form-title]");
  const sigName = $("[data-intel-sig-name]"), sigCompany = $("[data-intel-sig-company]"), sigAccount = $("[data-intel-sig-account]");
  const sigHtml = $("[data-intel-sig-html]"), sigLogo = $("[data-intel-sig-logo]"), sigAssetsLbl = $("[data-intel-sig-assets-label]");
  const sigNewChk = $("[data-intel-sig-new]"), sigReplyChk = $("[data-intel-sig-replies]"), sigAutoChk = $("[data-intel-sig-auto]");
  const sigCancelBtn = $("[data-intel-sig-cancel]");
  let editingSigId = null, draftAssets = [], draftSourceKind = "manual", draftSourceRef = "";
  const updateSigCount = n => { if (sigBtn) sigBtn.textContent = `Minha assinatura (${n})`; };
  const saySig = (msg, tone) => {
    if (!sigStatus) return;
    sigStatus.hidden = !msg;
    sigStatus.textContent = msg || "";
    sigStatus.className = "intel-sig-status" + (tone ? " is-" + tone : "");
  };
  const resetSigForm = () => {
    editingSigId = null; draftAssets = []; draftSourceKind = "manual"; draftSourceRef = "";
    if (sigFormTitle) sigFormTitle.textContent = "Nova assinatura manual";
    if (sigName) sigName.value = "";
    if (sigCompany) sigCompany.value = "";
    if (sigAccount) sigAccount.value = "";
    if (sigHtml) sigHtml.value = "";
    if (sigNewChk) sigNewChk.checked = true;
    if (sigReplyChk) sigReplyChk.checked = true;
    if (sigAutoChk) sigAutoChk.checked = true;
    if (sigCancelBtn) sigCancelBtn.hidden = true;
    if (sigAssetsLbl) sigAssetsLbl.textContent = "Nenhuma imagem inline adicional";
  };
  async function loadSignatures() {
    if (!sigList) return;
    sigList.replaceChildren(el("li", "intel-list-empty", "Carregando…"));
    try {
      const data = await api("/signatures");
      updateSigCount(data.items.length);
      sigList.replaceChildren();
      if (!data.items.length) { sigList.append(el("li", "intel-list-empty", "Nenhuma assinatura salva ainda.")); return; }
      data.items.forEach(s => {
        const li = el("li", "intel-sig-item");
        const top = el("div", "intel-sig-item-head");
        const titleBox = el("div", null);
        titleBox.append(el("strong", null, s.nome + (s.empresa ? ` · ${s.empresa}` : "")));
        if (s.conta_email) titleBox.append(el("span", "intel-side-note", " (" + s.conta_email + ")"));
        const btns = el("div", "intel-card-actions");
        const edit = el("button", "intel-btn", "Editar"); edit.type = "button";
        edit.onclick = () => {
          editingSigId = s.id; draftAssets = []; draftSourceKind = s.origem || "manual"; draftSourceRef = "";
          sigFormTitle.textContent = `Editando “${s.nome}”`;
          sigName.value = s.nome || ""; sigCompany.value = s.empresa || ""; sigAccount.value = s.conta_email || "";
          sigHtml.value = s.html || s.texto || "";
          sigNewChk.checked = !!s.usar_novos; sigReplyChk.checked = !!s.usar_respostas; sigAutoChk.checked = !!s.incluir_automaticamente;
          sigCancelBtn.hidden = false;
          sigAssetsLbl.textContent = (s.imagens_inline || []).length ? `${s.imagens_inline.length} imagem(ns) inline preservada(s)` : "Nenhuma imagem inline";
          sigName.focus();
        };
        const del = el("button", "intel-mem-del", "Remover"); del.type = "button";
        del.onclick = async () => {
          del.disabled = true;
          try { await api(`/signatures/${s.id}`, {method: "DELETE"}); if (editingSigId === s.id) resetSigForm(); saySig("Assinatura removida.", "ok"); await loadSignatures(); }
          catch (e) { saySig(e.message, "error"); del.disabled = false; }
        };
        btns.append(edit, del);
        top.append(titleBox, btns);
        li.append(top);
        const toggles = el("div", "intel-sig-checks");
        const mkChk = (labelText, checked, key) => {
          const lbl = document.createElement("label"), inp = document.createElement("input");
          inp.type = "checkbox"; inp.checked = !!checked;
          inp.onchange = async () => {
            try { await api(`/signatures/${s.id}`, {method: "PATCH", body: JSON.stringify({[key]: inp.checked})}); saySig("Preferência atualizada.", "ok"); }
            catch (e) { inp.checked = !inp.checked; saySig(e.message, "error"); }
          };
          lbl.append(inp, document.createTextNode(" " + labelText));
          return lbl;
        };
        toggles.append(
          mkChk("Novos e-mails", s.usar_novos, "usar_novos"),
          mkChk("Respostas", s.usar_respostas, "usar_respostas"),
          mkChk("Automática", s.incluir_automaticamente, "incluir_automaticamente"),
        );
        li.append(toggles);
        if (s.html_doc) {
          const frame = document.createElement("iframe");
          frame.className = "intel-preview-frame";
          frame.setAttribute("sandbox", "");
          frame.setAttribute("referrerpolicy", "no-referrer");
          frame.title = "Assinatura " + s.nome;
          frame.srcdoc = s.html_doc;
          li.append(frame);
        }
        sigList.append(li);
      });
    } catch (e) { sigList.replaceChildren(el("li", "intel-list-empty", e.message)); }
  }
  if (sigBtn && sigDialog) {
    sigBtn.onclick = () => { saySig(""); sigDialog.showModal(); loadSignatures(); };
    $("[data-intel-sig-close]").onclick = () => sigDialog.close();
    if (sigCancelBtn) sigCancelBtn.onclick = resetSigForm;
    if (sigLogo) sigLogo.onchange = () => {
      const f = sigLogo.files && sigLogo.files[0]; sigLogo.value = "";
      if (!f) return;
      if (f.size > 2 * 1024 * 1024) { saySig("Imagem maior que 2 MB.", "error"); return; }
      const reader = new FileReader();
      reader.onload = () => {
        const res = String(reader.result || ""), idx = res.indexOf(",");
        if (idx < 0) return;
        const cid = `logo-${Date.now()}@prm.local`;
        draftAssets.push({content_id: cid, name: f.name, content_type: f.type || "image/png", content_base64: res.slice(idx + 1)});
        sigHtml.value += (sigHtml.value ? "\n" : "") + `<p><img src="cid:${cid}" alt="Logo"></p>`;
        sigAssetsLbl.textContent = `${draftAssets.length} imagem(ns) inline pronta(s)`;
      };
      reader.readAsDataURL(f);
    };
    const loadSentBtn = $("[data-intel-sig-load-sent]");
    if (loadSentBtn) loadSentBtn.onclick = async () => {
      saySig(""); sigSentList.replaceChildren(el("li", "intel-list-empty", "Buscando Itens Enviados no Outlook…"));
      sigExtracted.hidden = true; sigExtracted.replaceChildren();
      try {
        const data = await api("/signatures/sent-items");
        sigSentList.replaceChildren();
        if (!data.enviados.length) { sigSentList.append(el("li", "intel-list-empty", "Nenhum e-mail enviado encontrado.")); return; }
        data.enviados.forEach(item => {
          const li = el("li", "intel-sig-sent-item");
          const btn = el("button", "intel-btn", "Extrair assinatura"); btn.type = "button";
          btn.onclick = async () => {
            btn.disabled = true; saySig("Analisando mensagem selecionada…");
            try {
              const ext = await api("/signatures/extract", {method: "POST", body: JSON.stringify({email_id: item.id})});
              sigExtracted.replaceChildren(); sigExtracted.hidden = false;
              if (!ext.detectada) {
                sigExtracted.append(el("p", "intel-card-error", (ext.avisos || []).join(" ") || "Assinatura não detectada nessa mensagem. Cole manualmente abaixo."));
                return;
              }
              sigExtracted.append(el("p", "intel-side-note", `Detectada (confiança ${ext.confianca}) em “${ext.assunto_origem}” · ${(ext.imagens_inline || []).length} imagem(ns) inline`));
              const fr = document.createElement("iframe");
              fr.className = "intel-preview-frame"; fr.setAttribute("sandbox", ""); fr.setAttribute("referrerpolicy", "no-referrer"); fr.srcdoc = ext.html_doc;
              const useBtn = el("button", "intel-btn is-primary", "Carregar no formulário para revisar e salvar"); useBtn.type = "button";
              useBtn.onclick = () => {
                editingSigId = null; sigFormTitle.textContent = "Revisar assinatura importada do Outlook";
                sigName.value = ext.conta_email ? `Outlook (${ext.conta_email})` : "Outlook";
                sigAccount.value = ext.conta_email || "";
                sigHtml.value = ext.html || ext.texto || "";
                draftAssets = (ext.assets || []).map(a => ({content_id: a.content_id, name: a.name, content_type: a.content_type, content_base64: a.content_base64}));
                draftSourceKind = "outlook_sent"; draftSourceRef = ext.referencia || "";
                sigAssetsLbl.textContent = `${draftAssets.length} imagem(ns) inline importada(s)`;
                sigCancelBtn.hidden = false;
                saySig("Prévia carregada abaixo. Confira e clique em Salvar assinatura.", "ok");
              };
              sigExtracted.append(fr, useBtn);
              saySig("");
            } catch (e) { saySig(e.message, "error"); }
            finally { btn.disabled = false; }
          };
          const meta = el("div", "intel-sig-sent-meta");
          meta.append(el("strong", null, item.assunto), el("span", "intel-side-note", item.previa || ""));
          li.append(meta, btn); sigSentList.append(li);
        });
      } catch (e) { sigSentList.replaceChildren(el("li", "intel-list-empty", e.message)); }
    };
    const importFileInput = $("[data-intel-sig-import-file]");
    if (importFileInput) importFileInput.onchange = async () => {
      const f = importFileInput.files && importFileInput.files[0]; importFileInput.value = "";
      if (!f) return;
      saySig(`Processando ${f.name}…`); sigExtracted.replaceChildren(); sigExtracted.hidden = true;
      try {
        const fd = new FormData(); fd.append("file", f);
        const resp = await fetch(`${API}/signatures/import-file`, {method: "POST", credentials: "same-origin", headers: {"X-CSRF-Token": csrf()}, body: fd});
        const ext = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(typeof ext.detail === "string" ? ext.detail : `Erro ${resp.status}`);
        sigExtracted.hidden = false;
        sigExtracted.append(el("p", "intel-side-note", `Pacote pronto: ${ext.nome_sugerido || f.name} · ${(ext.imagens_inline || []).length} imagem(ns) inline CID`));
        if ((ext.avisos || []).length) sigExtracted.append(el("p", "intel-side-note", ext.avisos.join(" ")));
        const fr = document.createElement("iframe");
        fr.className = "intel-preview-frame"; fr.setAttribute("sandbox", ""); fr.setAttribute("referrerpolicy", "no-referrer"); fr.srcdoc = ext.html_doc;
        const bar = el("div", "intel-card-actions");
        const saveNowBtn = el("button", "intel-btn is-primary", "Confirmar e salvar assinatura"); saveNowBtn.type = "button";
        saveNowBtn.onclick = async () => {
          saveNowBtn.disabled = true;
          try {
            await api("/signatures", {method: "POST", body: JSON.stringify({
              nome: ext.nome_sugerido || "Outlook",
              empresa: ext.empresa_sugerida || "",
              conta_email: ext.conta_email_sugerida || "",
              html: ext.html || "",
              texto: ext.texto || "",
              assets: (ext.assets || []).map(a => ({content_id: a.content_id, name: a.name, content_type: a.content_type, content_base64: a.content_base64})),
              origem: "upload",
              referencia: f.name.slice(0, 150),
            })});
            sigExtracted.hidden = true; sigExtracted.replaceChildren();
            saySig("Assinatura importada e salva com as imagens inline.", "ok");
            await loadSignatures();
          } catch (e) { saySig(e.message, "error"); saveNowBtn.disabled = false; }
        };
        const editBtn = el("button", "intel-btn", "Ajustar no formulário antes de salvar"); editBtn.type = "button";
        editBtn.onclick = () => {
          editingSigId = null; sigFormTitle.textContent = "Revisar assinatura importada do arquivo";
          sigName.value = ext.nome_sugerido || "Outlook"; sigCompany.value = ext.empresa_sugerida || "";
          sigAccount.value = ext.conta_email_sugerida || ""; sigHtml.value = ext.html || ext.texto || "";
          draftAssets = (ext.assets || []).map(a => ({content_id: a.content_id, name: a.name, content_type: a.content_type, content_base64: a.content_base64}));
          draftSourceKind = "upload"; draftSourceRef = f.name.slice(0, 150);
          sigAssetsLbl.textContent = `${draftAssets.length} imagem(ns) inline extraída(s)`; sigCancelBtn.hidden = false;
          saySig("Assinatura carregada no formulário abaixo. Clique em Salvar assinatura para confirmar.", "ok");
        };
        bar.append(saveNowBtn, editBtn);
        sigExtracted.append(fr, bar);
        saySig("");
      } catch (e) { saySig(e.message, "error"); }
    };
    const checkUpdateBtn = $("[data-intel-sig-check-update]");
    if (checkUpdateBtn) checkUpdateBtn.onclick = async () => {
      checkUpdateBtn.disabled = true; saySig("Comparando assinatura salva com os e-mails recentes do Outlook…");
      sigExtracted.replaceChildren(); sigExtracted.hidden = true;
      try {
        const res = await api("/signatures/check-update", {method: "POST", body: JSON.stringify({})});
        if (!res.atualizacao_disponivel) {
          saySig(res.mensagem || "Sua assinatura salva já está atualizada.", "ok");
          return;
        }
        sigExtracted.hidden = false;
        const diff = res.diferencas || {};
        sigExtracted.append(el("p", "intel-side-note", `Nova assinatura detectada em “${res.assunto_origem}” (confiança ${res.confianca}) · ${diff.imagens_antes ?? 0} → ${diff.imagens_depois ?? 0} imagem(ns) inline`));
        const fr = document.createElement("iframe");
        fr.className = "intel-preview-frame"; fr.setAttribute("sandbox", ""); fr.setAttribute("referrerpolicy", "no-referrer"); fr.srcdoc = res.html_doc;
        const confirmUpdBtn = el("button", "intel-btn is-primary", res.assinatura_atual_id ? "Confirmar atualização da assinatura salva" : "Salvar como nova assinatura");
        confirmUpdBtn.type = "button";
        confirmUpdBtn.onclick = async () => {
          confirmUpdBtn.disabled = true;
          try {
            const payloadAssets = (res.assets || []).map(a => ({content_id: a.content_id, name: a.name, content_type: a.content_type, content_base64: a.content_base64}));
            if (res.assinatura_atual_id) {
              await api(`/signatures/${res.assinatura_atual_id}`, {method: "PATCH", body: JSON.stringify({
                html: res.html || "",
                texto: res.texto || "",
                assets: payloadAssets,
              })});
            } else {
              await api("/signatures", {method: "POST", body: JSON.stringify({
                nome: res.conta_email ? `Outlook (${res.conta_email})` : "Outlook",
                conta_email: res.conta_email || "",
                html: res.html || "",
                texto: res.texto || "",
                assets: payloadAssets,
                origem: "outlook_sent",
                referencia: res.referencia || "",
              })});
            }
            sigExtracted.hidden = true; sigExtracted.replaceChildren();
            saySig("Assinatura atualizada após sua confirmação.", "ok");
            await loadSignatures();
          } catch (e) { saySig(e.message, "error"); confirmUpdBtn.disabled = false; }
        };
        sigExtracted.append(fr, confirmUpdBtn);
        saySig("");
      } catch (e) { saySig(e.message, "error"); }
      finally { checkUpdateBtn.disabled = false; }
    };
    if (sigForm) sigForm.onsubmit = async event => {
      event.preventDefault(); saySig("");
      const content = sigHtml.value.trim();
      if (!content) { saySig("Informe o HTML ou texto da assinatura.", "error"); return; }
      const isHtml = /<[a-z!/]/i.test(content);
      const body = {
        nome: sigName.value.trim() || "Principal",
        empresa: sigCompany.value.trim(),
        conta_email: sigAccount.value.trim(),
        html: isHtml ? content : "",
        texto: isHtml ? "" : content,
        usar_novos: sigNewChk.checked,
        usar_respostas: sigReplyChk.checked,
        incluir_automaticamente: sigAutoChk.checked,
      };
      try {
        if (editingSigId) {
          await api(`/signatures/${editingSigId}`, {method: "PATCH", body: JSON.stringify(body)});
          saySig("Assinatura atualizada.", "ok");
        } else {
          await api("/signatures", {method: "POST", body: JSON.stringify({...body, assets: draftAssets, origem: draftSourceKind, referencia: draftSourceRef})});
          saySig("Assinatura salva.", "ok");
        }
        resetSigForm();
        await loadSignatures();
      } catch (e) { saySig(e.message, "error"); }
    };
  }

  (async () => {
    try {
      config = await api("/config");
      input.maxLength = config.max_message_chars;
      const box = $("[data-intel-suggestions]");
      config.suggestions.forEach(s => {
        const b = el("button", "intel-chip", s); b.type = "button";
        b.onclick = () => { if (s.includes("…")) { input.value = s.replace(/…/, ""); input.focus(); } else send(s); };
        box.append(b);
      });
      fileInput.accept = config.files.accept;
      spent = config.usage_today.custo_usd || 0; asked = config.usage_today.perguntas || 0; usageToday();
      updateMemCount(config.memories_count || 0);
      updateSigCount(config.signatures_count || 0);
      paintMicrosoft(config.microsoft);
      const qs = new URLSearchParams(location.search);
      const flag = qs.get("microsoft");
      if (flag) {
        say({conectado: "Conta Microsoft conectada.", recusado: "Conexão Microsoft cancelada.", erro: "Não foi possível conectar a conta Microsoft. Tente de novo."}[flag] || "", flag === "conectado" ? "" : "warn");
        history.replaceState(null, "", location.pathname);
      }
      const openConvId = qs.get("conversa");
      const mode = $("[data-intel-mode]");
      mode.hidden = false; mode.textContent = config.confirm_writes ? "Alterações pedem confirmação" : "Alterações simples sem confirmação";
      if (!config.configured) say("A IA ainda não foi configurada pelo administrador (chave da API ou modelo). As conversas ficam salvas, mas não haverá resposta.", "warn");
      loadList();
      if (openConvId) {
        openConversation(openConvId);
        history.replaceState(null, "", location.pathname);
      }
      loadProactive(true);
      setInterval(() => { if (!document.hidden && !busy) loadProactive(false); }, 60000);
    } catch (error) {
      say(error.message, "error");
      loadList();
      loadProactive(false);
    }
  })();
})();
