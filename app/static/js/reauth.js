/* Reautenticação para ações sensíveis.
 * Quando o servidor responde 401 com o cabeçalho X-PRM-Reauth: required, abre um diálogo pedindo a senha (e o
 * código do autenticador, se a conta tiver 2FA), chama /api/v1/seguranca/reautenticar e repete a requisição
 * original uma única vez. Senha e código não são guardados em lugar nenhum (só seguem nesta requisição).
 */
(function () {
  "use strict";
  if (window.PRMReauth) return;
  const nativeFetch = window.fetch.bind(window);
  const csrf = () => document.querySelector('input[name="csrf_token"]')?.value || "";
  let pending = null;

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (v === false || v == null) return;
      if (k === "text") node.textContent = v; else node.setAttribute(k, v === true ? "" : v);
    });
    children.forEach((c) => node.append(c));
    return node;
  }

  function dialog(message, needsCode) {
    const error = el("p", { class: "sec-error", role: "alert", hidden: true });
    const password = el("input", { id: "prm-reauth-password", type: "password", autocomplete: "current-password", required: true, maxlength: "1024" });
    const code = el("input", { id: "prm-reauth-code", inputmode: "numeric", autocomplete: "one-time-code", maxlength: "32", placeholder: "123456", required: needsCode });
    const submit = el("button", { type: "submit", text: "Confirmar" });
    const cancel = el("button", { type: "button", class: "button-secondary", text: "Cancelar" });
    const form = el("form", { class: "stack", method: "dialog" },
      el("h2", { text: "Confirme sua identidade" }),
      el("p", { class: "muted", text: message || "Esta ação exige confirmação recente." }),
      el("label", { for: "prm-reauth-password", text: "Senha" }), password,
      ...(needsCode ? [el("label", { for: "prm-reauth-code", text: "Código do autenticador (ou código de recuperação)" }), code] : []),
      error, el("div", { class: "sec-actions" }, submit, cancel));
    const box = el("dialog", { class: "sec-dialog prm-reauth", "aria-labelledby": "prm-reauth-title" }, form);
    form.querySelector("h2").id = "prm-reauth-title";
    document.body.append(box);
    return new Promise((resolve) => {
      const close = (ok) => { box.close(); box.remove(); resolve(ok); };
      cancel.addEventListener("click", () => close(false));
      box.addEventListener("cancel", (e) => { e.preventDefault(); close(false); });
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        submit.disabled = true; error.hidden = true;
        try {
          const response = await nativeFetch("/api/v1/seguranca/reautenticar", {
            method: "POST", credentials: "same-origin",
            headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
            body: JSON.stringify({ password: password.value, code: needsCode ? code.value : "" }),
          });
          password.value = ""; code.value = "";
          if (response.ok) return close(true);
          const data = await response.json().catch(() => ({}));
          error.textContent = typeof data.detail === "string" ? data.detail : "Não foi possível confirmar.";
          error.hidden = false;
        } catch (_) {
          error.textContent = "Falha de conexão."; error.hidden = false;
        } finally { submit.disabled = false; }
      });
      box.showModal();
      password.focus();
    });
  }

  async function confirmIdentity(message, needsCode) {
    if (!pending) pending = dialog(message, needsCode).finally(() => { pending = null; });
    return pending;
  }

  // Sessão vencida (7 dias) ou encerrada: qualquer 401 da API que não seja pedido de reautenticação é conferido
  // em /api/v1/auth/me; se a sessão não existe mais, volta para o login com aviso (uma vez só).
  let leaving = false;
  async function sessionEnded(input) {
    const url = new URL(typeof input === "string" ? input : input.url, location.href);
    if (leaving || url.origin !== location.origin || !url.pathname.startsWith("/api/") || url.pathname.startsWith("/api/v1/auth/")) return false;
    const me = await nativeFetch("/api/v1/auth/me", { credentials: "same-origin" }).catch(() => null);
    if (!me || me.status !== 401) return false;
    leaving = true;
    location.assign("/login?sessao=expirada");
    return true;
  }

  window.PRMReauth = { confirm: confirmIdentity };
  window.fetch = async function (input, init) {
    const response = await nativeFetch(input, init);
    if (response.status !== 401) return response;
    if (response.headers.get("X-PRM-Reauth") !== "required") {
      await sessionEnded(input);
      return response;
    }
    const data = await response.clone().json().catch(() => ({}));
    const detail = data && typeof data.detail === "object" ? data.detail : {};
    const ok = await confirmIdentity(detail.message, !!detail.mfa);
    if (!ok) return response;
    return nativeFetch(input, init);  // uma única repetição
  };
})();
