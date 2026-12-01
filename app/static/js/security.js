/* Meu perfil → Segurança e Administração → Segurança.
 * Todo conteúdo vindo do servidor entra por textContent (nunca innerHTML). O QR Code é uma imagem data: SVG
 * gerada pelo servidor e só existe na memória da página durante o cadastro.
 */
(function () {
  "use strict";
  const csrf = () => document.querySelector('input[name="csrf_token"]')?.value || "";
  const $ = (root, sel) => root.querySelector(sel);
  const fmt = (iso) => (iso ? new Date(iso).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" }) : "—");
  const ROLE = { desenvolvedor: "Desenvolvedor", gestor: "Gestor", vendedor: "Vendedor" };

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (v === false || v == null) return;
      if (k === "text") node.textContent = v;
      else if (k === "on") Object.entries(v).forEach(([ev, fn]) => node.addEventListener(ev, fn));
      else node.setAttribute(k, v === true ? "" : v);
    });
    children.forEach((c) => node.append(c));
    return node;
  }

  async function call(url, method = "GET", body) {
    const response = await fetch(url, {
      method, credentials: "same-origin",
      headers: method === "GET" ? {} : { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = data.detail;
      throw new Error(typeof detail === "string" ? detail : detail?.message || "Operação não concluída.");
    }
    return data;
  }

  function toast(message, error) {
    const box = el("p", { class: error ? "sec-toast sec-toast-error" : "sec-toast", role: error ? "alert" : "status", text: message });
    document.body.append(box);
    setTimeout(() => box.remove(), 5000);
  }

  function describe(details) {
    return Object.entries(details || {}).filter(([, v]) => v !== null && v !== "").map(([k, v]) => `${k}: ${v}`).join(" · ");
  }

  function origin(s) {
    const agent = (s.user_agent || "").replace(/\s*\(.*?\)\s*/g, " ").slice(0, 60);
    return [s.ip || "?", agent].filter(Boolean).join(" · ");
  }

  // --- Meu perfil ------------------------------------------------------------------------------------
  function profile(root) {
    let state = null;
    const show = (sel, on) => { const n = $(root, sel); if (n) n.hidden = !on; };

    function renderCodes(codes) {
      const list = $(root, "[data-sec-codes-list]");
      list.replaceChildren(...codes.map((c) => el("li", {}, el("code", { text: c }))));
      show("[data-sec-codes]", true);
      show("[data-sec-enroll]", false);
    }

    function render(data) {
      state = data;
      const m = data.mfa;
      const badge = $(root, "[data-sec-mfa-badge]");
      badge.textContent = m.active ? "Ativo" : m.required ? "Obrigatório" : "Inativo";
      badge.dataset.state = m.active ? "ok" : m.required || m.grace_until ? "warn" : "off";
      let text;
      if (m.active) text = `Ativo desde ${fmt(m.since)}. Códigos de recuperação restantes: ${m.recovery_left}.`;
      else if (!m.keys_configured) text = "O 2FA ainda não está disponível neste servidor (chave de cifra não configurada).";
      else if (m.grace_until) text = `Seu cargo passará a exigir 2FA em ${fmt(m.grace_until)}. Ative agora para não ser interrompido.`;
      else if (m.can_enroll) text = "Proteja sua conta com um código do aplicativo autenticador além da senha.";
      else text = "A autenticação em duas etapas ainda não foi liberada para a sua conta.";
      if (m.active && m.recovery_left <= 2) text += " Gere novos códigos de recuperação.";
      $(root, "[data-sec-mfa-text]").textContent = text;
      show('[data-sec-action="enable"]', !m.active && m.can_enroll);
      show('[data-sec-action="replace"]', m.active);
      show('[data-sec-action="codes"]', m.active);
      show('[data-sec-action="disable"]', m.active && !m.required);

      const notices = $(root, "[data-sec-notices]");
      notices.replaceChildren(...data.notices.map((n) => el("p", { class: "sec-alert", role: "status", text: `${n.label} — ${fmt(n.at)}${n.ip ? " · IP " + n.ip : ""}. Se não foi você, troque a senha e avise a administração.` })));
      if (data.notices.length) {
        notices.append(el("button", { type: "button", class: "button-secondary", text: "Ciente", on: { click: async () => { await call("/api/v1/seguranca/avisos/lidos", "POST", {}); load(); } } }));
      }
      notices.hidden = !data.notices.length;

      $(root, "[data-sec-sessions]").replaceChildren(...data.sessions.map((s) => el("tr", {},
        el("td", { text: fmt(s.created_at) }), el("td", { text: fmt(s.last_seen_at) }), el("td", { text: fmt(s.expires_at) }),
        el("td", { text: origin(s) }), el("td", { text: s.mfa ? "Sim" : "Não" }),
        el("td", {}, s.current ? el("span", { class: "sec-badge", "data-state": "ok", text: "Esta sessão" })
          : el("button", { type: "button", class: "button-secondary", text: "Encerrar", on: { click: () => act(`/api/v1/seguranca/sessoes/${s.id}/encerrar`, "Sessão encerrada.") } })))));

      $(root, "[data-sec-events]").replaceChildren(...data.events.map((e) => el("li", {},
        el("time", { datetime: e.at, text: fmt(e.at) }), " ", el("strong", { text: e.label }), e.ip ? ` · IP ${e.ip}` : "")));
      root.setAttribute("aria-busy", "false");
    }

    async function load() {
      try { render(await call("/api/v1/seguranca/minha-conta")); } catch (e) { toast(e.message, true); }
    }

    async function act(url, done, body) {
      try { const r = await call(url, "POST", body ?? {}); if (done) toast(done); await load(); return r; }
      catch (e) { toast(e.message, true); return null; }
    }

    async function startEnrollment() {
      try {
        const setup = await call("/api/v1/seguranca/2fa/iniciar", "POST", {});
        $(root, "[data-sec-qr]").src = setup.qr;
        $(root, "[data-sec-secret]").textContent = setup.secret;
        $(root, "[data-sec-enroll-note]").textContent = setup.replacing
          ? "Trocando de celular: o autenticador atual continua valendo até você confirmar o novo. O QR Code expira em poucos minutos."
          : "O QR Code expira em poucos minutos e só é mostrado agora.";
        show("[data-sec-enroll]", true); show("[data-sec-codes]", false);
        $(root, "#sec-enroll-code").focus();
      } catch (e) { toast(e.message, true); }
    }

    function clearEnrollment() {
      $(root, "[data-sec-qr]").removeAttribute("src");
      $(root, "[data-sec-secret]").textContent = "";
      show("[data-sec-enroll]", false);
    }

    root.addEventListener("click", async (event) => {
      const action = event.target.closest("[data-sec-action]")?.dataset.secAction;
      if (!action) return;
      if (action === "enable" || action === "replace") return startEnrollment();
      if (action === "cancel") { clearEnrollment(); return act("/api/v1/seguranca/2fa/cancelar"); }
      if (action === "codes") {
        if (!confirm("Gerar novos códigos invalida todos os códigos anteriores. Continuar?")) return;
        const r = await act("/api/v1/seguranca/2fa/codigos");
        if (r) renderCodes(r.recovery_codes);
        return;
      }
      if (action === "codes-done") { $(root, "[data-sec-codes-list]").replaceChildren(); show("[data-sec-codes]", false); return; }
      if (action === "disable") {
        if (!confirm("Desativar o 2FA deixa a conta protegida só pela senha e encerra as outras sessões. Continuar?")) return;
        return act("/api/v1/seguranca/2fa/desativar", "2FA desativado.");
      }
      if (action === "end-others") return act("/api/v1/seguranca/sessoes/encerrar-outras", "Outras sessões encerradas.");
    });

    $(root, "[data-sec-enroll-form]").addEventListener("submit", async (event) => {
      event.preventDefault();
      const error = $(root, "[data-sec-enroll-error]");
      error.hidden = true;
      try {
        const r = await call("/api/v1/seguranca/2fa/confirmar", "POST", { code: event.target.code.value });
        event.target.reset();
        clearEnrollment();
        renderCodes(r.recovery_codes);
        toast(r.sessions_closed ? `2FA ativado. ${r.sessions_closed} outra(s) sessão(ões) encerrada(s).` : "2FA ativado.");
        const keep = $(root, "[data-sec-codes]");
        const data = await call("/api/v1/seguranca/minha-conta"); render(data); keep.hidden = false;
      } catch (e) { error.textContent = e.message; error.hidden = false; }
    });
    load();
  }

  // --- Administração ---------------------------------------------------------------------------------
  function admin(root) {
    const dialog = $(root, "[data-adm-reset]");
    let resetTarget = null;

    async function act(url, method, body, done) {
      try { await call(url, method, body); if (done) toast(done); await load(); }
      catch (e) { toast(e.message, true); }
    }

    function render(d) {
      const s = d.settings;
      $(root, "[data-adm-summary]").replaceChildren(
        ...[["2FA disponível", s.mfa_enabled ? (s.pilot ? "Piloto" : "Sim") : "Não (só quem já ativou)"],
          ["Chave de cifra", s.keys_configured ? "Configurada" : "Ausente"],
          ["Autenticação reforçada nas lojas", { off: "Desligada", audit: "Auditoria", enforce: "Obrigatória" }[s.store_strong_auth]],
          ["Inatividade da sessão", s.session_idle_minutes ? `${s.session_idle_minutes} min` : "Sem limite"],
          ["Duração máxima da sessão", s.session_ttl_hours % 24 ? `${s.session_ttl_hours} h` : `${s.session_ttl_hours / 24} dias (${s.session_ttl_hours} h, absoluta)`],
          ["Pessoas com 2FA", `${d.people.filter((p) => p.mfa).length} de ${d.people.filter((p) => p.active).length}`]]
          .map(([k, v]) => el("div", { class: "sec-metric" }, el("small", { text: k }), el("strong", { text: v }))));

      const alert = $(root, "[data-adm-alert]");
      alert.textContent = d.admins_without_mfa.length
        ? `Contas com permissões críticas sem 2FA: ${d.admins_without_mfa.map((p) => p.name).join(", ")}.` : "";
      alert.hidden = !d.admins_without_mfa.length;

      $(root, "[data-adm-policy]").replaceChildren(...Object.entries(d.policy).map(([role, p]) => {
        const check = el("input", { type: "checkbox", "aria-label": `Exigir 2FA para ${ROLE[role]}`, checked: p.require_mfa });
        const date = el("input", { type: "datetime-local", "aria-label": `Início para ${ROLE[role]}`, value: p.enforce_from ? p.enforce_from.slice(0, 16) : "" });
        const save = el("button", { type: "button", class: "button-secondary", text: "Salvar", on: { click: () => {
          const when = date.value ? new Date(date.value).toISOString() : null;
          if (check.checked && !when && !confirm(`Exigir 2FA de ${ROLE[role]} imediatamente? Quem não tiver 2FA terá de cadastrá-lo no próximo login.`)) return;
          act("/api/v1/seguranca/admin/politica", "PUT", { role, require_mfa: check.checked, enforce_from: when }, "Política salva.");
        } } });
        return el("tr", {}, el("td", { text: ROLE[role] }), el("td", {}, check), el("td", {}, date), el("td", {}, save));
      }));

      $(root, "[data-adm-people]").replaceChildren(...d.people.filter((p) => p.active).map((p) => {
        const actions = el("td", { class: "sec-row-actions" });
        if (p.id !== d.me) {
          actions.append(el("button", { type: "button", class: "button-secondary", text: "Encerrar sessões", on: { click: () => {
            if (confirm(`Encerrar todas as sessões de ${p.name}?`)) act(`/api/v1/seguranca/admin/usuarios/${p.id}/encerrar-sessoes`, "POST", {}, "Sessões encerradas.");
          } } }));
          if (p.mfa) actions.append(el("button", { type: "button", class: "button-danger", text: "Redefinir 2FA", on: { click: () => {
            resetTarget = p; $(root, "[data-adm-reset-name]").textContent = p.name;
            $(root, "[data-adm-reset-error]").hidden = true; dialog.showModal();
          } } }));
        }
        const req = p.required ? "Obrigatório" : p.grace_until ? `A partir de ${fmt(p.grace_until)}` : "Opcional";
        return el("tr", {}, el("td", {}, el("strong", { text: p.name }), el("br"), el("small", { text: p.email })),
          el("td", { text: ROLE[p.role] || p.role }),
          el("td", {}, el("span", { class: "sec-badge", "data-state": p.mfa ? "ok" : p.critical ? "warn" : "off", text: p.mfa ? `Ativo desde ${fmt(p.mfa_since)}` : "Inativo" })),
          el("td", { text: req }), el("td", { text: p.mfa ? String(p.recovery_left) : "—" }), actions);
      }));

      $(root, "[data-adm-sessions]").replaceChildren(...d.sessions.map((s) => el("tr", {},
        el("td", { text: s.user }), el("td", { text: fmt(s.created_at) }), el("td", { text: fmt(s.last_seen_at) }),
        el("td", { text: fmt(s.expires_at) }), el("td", { text: origin(s) }), el("td", { text: s.mfa ? "Sim" : "Não" }),
        el("td", {}, el("button", { type: "button", class: "button-secondary", text: "Encerrar", on: { click: () => act(`/api/v1/seguranca/admin/sessoes/${s.id}/encerrar`, "POST", {}, "Sessão encerrada.") } })))));

      const STAGE = { password: "Senha", totp: "Código 2FA", recovery: "Recuperação" };
      $(root, "[data-adm-attempts]").replaceChildren(...d.attempts.map((a) => el("tr", {},
        el("td", { text: fmt(a.at) }), el("td", { text: a.email }), el("td", { text: STAGE[a.stage] || a.stage }),
        el("td", { text: a.outcome === "blocked" ? "Bloqueada" : "Recusada" }), el("td", { text: a.ip || "—" }))));

      $(root, "[data-adm-events]").replaceChildren(...d.events.map((e) => el("tr", {},
        el("td", { text: fmt(e.at) }), el("td", { text: e.label }), el("td", { text: e.actor || "—" }),
        el("td", { text: e.subject || "—" }), el("td", { text: describe(e.details) }))));
      root.setAttribute("aria-busy", "false");
    }

    async function load() {
      try { render(await call("/api/v1/seguranca/admin/visao")); } catch (e) { toast(e.message, true); }
    }

    $(root, "[data-adm-reset-cancel]").addEventListener("click", () => dialog.close());
    $(root, "[data-adm-reset-form]").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.target, error = $(root, "[data-adm-reset-error]");
      try {
        await call(`/api/v1/seguranca/admin/usuarios/${resetTarget.id}/redefinir-2fa`, "POST",
          { reason: form.reason.value, verification: form.verification.value, ticket: form.ticket.value });
        dialog.close(); form.reset(); toast(`2FA de ${resetTarget.name} redefinido. A pessoa foi desconectada.`); load();
      } catch (e) { error.textContent = e.message; error.hidden = false; }
    });
    load();
  }

  document.querySelectorAll("[data-sec-profile]").forEach(profile);
  document.querySelectorAll("[data-sec-admin]").forEach(admin);
})();
