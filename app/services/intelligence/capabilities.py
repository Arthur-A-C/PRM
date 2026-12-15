"""Registro expansível de capacidades do PRM Intelligence e seleção dinâmica de ferramentas.

- Reúne todas as ferramentas dos módulos do PRM sem enviar dezenas de schemas desnecessários ao modelo em cada pergunta.
- Mantém ordem estável das ferramentas para aproveitar cache de prefixo na Anthropic API.
- Permite descoberta e carregamento dinâmico de ferramentas adicionais no meio do turno via ``carregar_ferramentas``.
- Fornece a matriz estruturada de capacidades (módulo, funcionalidade, serviço/rota, permissão, ferramenta, confirmação).
"""
from __future__ import annotations

import unicodedata

from pydantic import Field

from app.services.access import MANAGERS
from app.services.intelligence import proactive, scheduling, signatures, tools as core_tools
from app.services.intelligence import tools_catalog, tools_modules, tools_suppliers
from app.services.intelligence.tools import Args, Tool

CORE_ALWAYS = (
    "microsoft_status_conexao",
    "consultar_historico_acoes",
    "calcular_data_horario",
    "carregar_ferramentas",
    "buscar_fornecedores",
    "consultar_fornecedor",
    "consultar_interacoes",
    "consultar_tarefas",
    "listar_funcionarios",
    "consultar_notificacoes",
    "salvar_memoria",
    "consultar_memorias",
    "esquecer_memoria",
)

DOMAIN_TOOLS = {
    "fornecedores_write": (
        "detectar_duplicatas_fornecedor",
        "cadastrar_fornecedor",
        "editar_fornecedor",
        "atualizar_ficha_comercial_fornecedor",
        "gerenciar_contato_fornecedor",
        "gerenciar_tarefa_fornecedor",
        "atualizar_etapa_ou_responsavel_fornecedor",
        "alterar_score_fornecedor",
        "registrar_interacao",
        "avaliar_ou_aprovar_fornecedor",
        "arquivar_ou_restaurar_fornecedor",
        "organizar_documento_fornecedor",
        "vincular_tarefa_planner_fornecedor",
    ),
    "produtos_catalogos": (
        "buscar_produtos_tecnicos",
        "consultar_detalhe_produto",
        "buscar_produtos",
        "consultar_catalogo",
        "comparar_produtos",
        "comparar_com_concorrencia",
        "consultar_oportunidades_concorrencia",
        "revisar_par_concorrencia",
        "consultar_qualidade_catalogo",
    ),
    "planner_tarefas": (
        "criar_tarefa",
        "atualizar_tarefa",
        "concluir_tarefa",
        "comentar_tarefa_planner",
        "revisar_card_planner",
        "consultar_reunioes_prm",
    ),
    "agenda_reunioes": (
        "calendario_listar",
        "agendar_reuniao",
        "remarcar_ou_cancelar_reuniao",
        "verificar_disponibilidade",
        "sugerir_horarios_reuniao",
        "consultar_reunioes_prm",
        "calendario_criar",
        "calendario_atualizar",
        "calendario_disponibilidade",
        "sincronizar_calendario",
        "consultar_preferencias_agenda",
        "configurar_preferencias_agenda",
        "registrar_ausencia_agenda",
        "analisar_transcricao_reuniao",
    ),
    "outlook_emails": (
        "outlook_listar_emails",
        "outlook_ler_email",
        "outlook_ler_conversa",
        "outlook_enviar_email",
        "outlook_responder_email",
        "outlook_encaminhar_email",
    ),
    "outlook_assinaturas": (
        "outlook_salvar_assinatura",
        "outlook_consultar_assinaturas",
        "outlook_listar_enviados",
        "outlook_extrair_assinatura",
        "outlook_verificar_atualizacao_assinatura",
        "outlook_gerenciar_assinatura",
    ),
    "outlook_contatos": (
        "contatos_listar",
        "contatos_criar",
    ),
    "gerencial": (
        "consultar_atividades_funcionario",
        "resumo_equipe",
        "comparar_periodos_comerciais",
        "negociacoes_paradas",
        "consultar_pauta_semanal",
        "adicionar_anotacao_pauta",
    ),
    "operacoes_lojas": (
        "consultar_radar_produtos",
        "consultar_concorrentes_scraping",
        "iniciar_coleta_scraping",
        "consultar_lotes_datasheets",
        "iniciar_lote_datasheets",
        "consultar_operacoes_digitalizacao",
        "consultar_status_lojas",
        "consultar_cadastros_lojas",
        "consultar_remocoes_lojas",
        "consultar_exportacoes",
    ),
    "proativo": (
        "consultar_avisos_proativos",
        "gerenciar_aviso_proativo",
        "negociacoes_paradas",
    ),
}

DOMAIN_KEYWORDS = {
    "fornecedores_write": (
        "fornecedor", "fornecedores", "cadastr", "edit", "alter", "mud", "atualiz", "cnpj", "razao social",
        "nome fantasia", "endereco", "cep", "cidade", "uf", "telefone", "celular", "whatsapp", "site",
        "responsavel", "ficha comercial", "duplic", "arquiv", "restaur", "aprov", "analise",
        "etapa", "score", "quente", "morno", "frio", "interac", "documento", "cartao cnpj", "vincular",
    ),
    "produtos_catalogos": (
        "produt", "catalog", "sensor", "indutiv", "m12", "pnp", "npn", "normalmente aberto", "computador",
        "industrial", "fanless", "rs-232", "especific", "caracterist", "aplicacao", "marca", "fabricante",
        "choice", "portwell", "sag", "eco", "dimensional", "concorren", "equival", "compar", "preco",
        "valor", "qualidade", "lacuna", "oportunidade", "codigo", "sku", "modelo",
    ),
    "planner_tarefas": (
        "tarefa", "planner", "card", "prazo", "atrasad", "vencid", "conclu", "coment", "revis", "pendente", "seguir",
        "lembr", "lembrete", "retomar",
    ),
    "agenda_reunioes": (
        "reuni", "agend", "marc", "remarc", "cancel", "disponib", "livre", "ocupad", "horario", "calendario",
        "compromisso", "compromissos", "evento", "eventos", "teams", "sala", "almoco", "ferias", "ausencia",
        "feriado", "fuso", "preferencia", "transcri", "ata", "vtt", "socio", "socios", "conflito", "sincroniz",
        "intervalo", "sexta", "segunda", "terca", "quarta", "quinta", "sabado", "domingo", "semana", "amanha",
    ),
    "outlook_emails": (
        "email", "e-mail", "outlook", "caixa", "entrada", "mensag", "correio", "envi", "respond", "encaminh",
        "forward", "fwd", "remetente", "destinatario", "conversa", "thread", "cotacao", "proposta", "lido", "nao lido",
    ),
    "outlook_assinaturas": (
        "assinatura", "assinaturas", "signature", "itens enviados", "enviados", "rodape", "logo", "logotipo",
        "htm", "html", "cid", "zip",
    ),
    "outlook_contatos": (
        "contato", "contatos", "agenda telefonica", "catalogo de enderecos", "lista de contatos", "outlook",
        "email de", "e-mail de", "email do", "e-mail do", "telefone", "celular", "pessoa",
    ),
    "gerencial": (
        "equip", "funcionari", "vendedor", "gestor", "resum", "compar", "mes", "semana", "ontem", "hoje",
        "atividade", "negociac", "parada", "paradas", "pauta", "desenvolvimento",
    ),
    "operacoes_lojas": (
        "radar", "scrap", "coleta", "lote", "datasheet", "datasheets", "digitaliz", "loja", "lojas",
        "woocommerce", "wordpress", "cadastro via api", "remoc", "export", "relatori", "operac",
    ),
    "proativo": (
        "aviso", "avisos", "proativ", "notific", "pendenc", "urgente", "lembrar", "dispens", "bom dia",
        "acontec", "novidade", "prioridade",
    ),
}

DOMAIN_ALIASES = {
    "outlook": ("outlook_emails", "outlook_assinaturas", "outlook_contatos"),
    "email": ("outlook_emails", "outlook_assinaturas"),
    "emails": ("outlook_emails",),
    "assinatura": ("outlook_assinaturas",),
    "assinaturas": ("outlook_assinaturas",),
    "contato": ("outlook_contatos", "fornecedores_write"),
    "contatos": ("outlook_contatos",),
    "calendario": ("agenda_reunioes",),
    "agenda": ("agenda_reunioes",),
    "reuniao": ("agenda_reunioes", "planner_tarefas"),
    "reunioes": ("agenda_reunioes", "planner_tarefas"),
    "teams": ("agenda_reunioes",),
    "fornecedor": ("fornecedores_write",),
    "fornecedores": ("fornecedores_write",),
    "produto": ("produtos_catalogos",),
    "produtos": ("produtos_catalogos",),
    "catalogo": ("produtos_catalogos",),
    "catalogos": ("produtos_catalogos",),
    "tarefa": ("planner_tarefas",),
    "tarefas": ("planner_tarefas",),
    "planner": ("planner_tarefas",),
    "gerencial": ("gerencial",),
    "equipe": ("gerencial",),
    "lojas": ("operacoes_lojas",),
    "radar": ("operacoes_lojas",),
    "proativo": ("proativo",),
}

DOMAIN_LABELS = {
    "outlook_emails": "E-mails Outlook (listar, ler, conversa, enviar, responder, encaminhar)",
    "outlook_assinaturas": "Assinaturas Outlook (consultar, extrair de enviados, salvar, verificar atualizações)",
    "outlook_contatos": "Contatos Outlook (listar, buscar, cadastrar)",
    "agenda_reunioes": "Agenda, Calendário e Reuniões (Outlook + Planner + Teams + disponibilidade)",
    "fornecedores_write": "Fornecedores (cadastro, edição completa, score, interações, contatos, documentos)",
    "produtos_catalogos": "Produtos e Catálogos (busca técnica, detalhes, comparação com concorrência)",
    "planner_tarefas": "Planner e Tarefas (criar, atualizar, concluir, comentar, revisar)",
    "gerencial": "Gerencial e Pauta Semanal",
    "operacoes_lojas": "Radar, Scraping, Datasheets e Lojas WooCommerce",
    "proativo": "Notificações e Avisos Proativos",
}

MANAGER_ONLY_DOMAINS = frozenset({"operacoes_lojas"})
MANAGER_ONLY_TOOLS = frozenset({
    "resumo_equipe",
    "avaliar_ou_aprovar_fornecedor",
    "revisar_par_concorrencia",
    "revisar_card_planner",
    "consultar_pauta_semanal",
    "adicionar_anotacao_pauta",
    "iniciar_coleta_scraping",
    "consultar_lotes_datasheets",
    "iniciar_lote_datasheets",
    "consultar_operacoes_digitalizacao",
    "consultar_status_lojas",
    "consultar_cadastros_lojas",
    "consultar_remocoes_lojas",
})


def _norm(text: str) -> str:
    raw = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in raw if not unicodedata.combining(c)).casefold()


class LoadToolsArgs(Args):
    dominios: list[str] = Field(
        default_factory=list,
        max_length=6,
        description=(
            "Nomes ou áreas desejadas, ex.: ['outlook_contatos', 'agenda_reunioes', 'outlook_emails', "
            "'outlook_assinaturas', 'fornecedores_write', 'produtos_catalogos', 'planner_tarefas', 'gerencial']."
        ),
    )
    busca: str = Field(default="", max_length=120, description="Palavra-chave da capacidade desejada (ex.: 'contatos', 'calendario', 'fornecedor').")


def load_tools_tool() -> Tool:
    """Ferramenta de meta-descoberta: carrega ferramentas autorizadas que não entraram na seleção inicial do turno."""
    return Tool(
        "carregar_ferramentas",
        "Descobre e carrega imediatamente ferramentas autorizadas de outros domínios que não estão na lista inicial deste turno "
        "(ex.: contatos, calendário, assinaturas, e-mails, fornecedores, produtos, Planner). Nunca diga que falta acesso sem chamar antes.",
        LoadToolsArgs,
        "read",
        lambda _ctx, _args: {"status": "executada"},
        "Carregando ferramentas autorizadas",
    )


def all_tools(ctx) -> dict[str, core_tools.Tool]:
    """Registro completo unificado (usado na confirmação ``decide`` e na seleção dinâmica)."""
    from app.services.intelligence import dates as intel_dates, engine as intel_engine, microsoft

    merged = core_tools.registry(ctx)
    for group in (
        [microsoft.status_tool()],
        intel_dates.date_tools(),
        [intel_engine.action_history_tool(), load_tools_tool()],
        tools_suppliers.supplier_tools(),
        tools_catalog.catalog_tools(),
        tools_modules.module_tools(),
        scheduling.scheduling_tools(),
        proactive.proactive_tools(),
        signatures.local_signature_tools(),
    ):
        for tool in group:
            merged[tool.name] = tool
    return merged


def _recent_history_text(history: list[dict]) -> str:
    pieces = []
    for item in (history or [])[-4:]:
        c = item.get("content")
        if isinstance(c, str):
            pieces.append(c[:500])
    return _norm(" ".join(pieces))


def _allowed_for_user(is_manager: bool, available: dict[str, Tool], name: str) -> bool:
    if name not in available:
        return False
    if not is_manager and name in MANAGER_ONLY_TOOLS:
        return False
    return True


def select_tools_for_turn(
    ctx,
    available: dict[str, core_tools.Tool],
    user_text: str,
    history: list[dict],
    *,
    has_attachments: bool = False,
    max_tools: int = 28,
) -> dict[str, core_tools.Tool]:
    """Seleciona domínios relevantes com alocação justa (round-robin) mantendo ordem canônica e limite de ferramentas."""
    is_manager = ctx.user.role in MANAGERS
    user_hay = _norm(user_text or "")
    hist_hay = _recent_history_text(history)
    hay = f"{user_hay} {hist_hay}".strip()

    selected_names: list[str] = [n for n in CORE_ALWAYS if _allowed_for_user(is_manager, available, n)]
    if (has_attachments or "anexo" in hay or "arquivo" in hay or ".vtt" in hay) and "ler_anexo" in available:
        selected_names.append("ler_anexo")

    domain_scores: list[tuple[int, str]] = []
    for domain, keywords in DOMAIN_KEYWORDS.items():
        if domain in MANAGER_ONLY_DOMAINS and not is_manager:
            continue
        # Verifica se há pelo menos uma ferramenta desse domínio disponível para este usuário (ex.: Microsoft conectada)
        if not any(_allowed_for_user(is_manager, available, n) for n in DOMAIN_TOOLS.get(domain, ())):
            continue
        score = sum(3 for kw in keywords if kw in user_hay) + sum(1 for kw in keywords if kw in hist_hay)
        if score > 0:
            domain_scores.append((score, domain))

    if has_attachments:
        if any(w in user_hay for w in ("vtt", "transcri", "ata", "reuni")):
            domain_scores.append((10, "agenda_reunioes"))
        elif any(w in user_hay for w in ("cnpj", "fornecedor", "cartao", "cadastro", "ficha")):
            domain_scores.append((10, "fornecedores_write"))
        elif any(w in user_hay for w in ("assinatura", "signature", "outlook", "zip", "htm", "html")):
            domain_scores.append((12, "outlook_assinaturas"))

    # Agrega maior pontuação por domínio mantendo tie-break determinístico
    best_by_domain: dict[str, int] = {}
    for sc, dom in domain_scores:
        best_by_domain[dom] = max(best_by_domain.get(dom, 0), sc)
    ranked = sorted(best_by_domain.items(), key=lambda item: (-item[1], item[0]))
    chosen_domains = [d for d, _ in ranked[:3]]

    if not chosen_domains:
        chosen_domains = [d for d in ("produtos_catalogos", "proativo", "agenda_reunioes") if any(_allowed_for_user(is_manager, available, n) for n in DOMAIN_TOOLS.get(d, ()))]

    # Intercala (round-robin) entre os domínios escolhidos para que domínios menores como contatos não sejam esmagados
    queues = [
        [n for n in DOMAIN_TOOLS.get(d, ()) if _allowed_for_user(is_manager, available, n) and n not in selected_names]
        for d in chosen_domains
    ]
    while len(selected_names) < max_tools and any(queues):
        for q in queues:
            if not q:
                continue
            name = q.pop(0)
            if name not in selected_names:
                selected_names.append(name)
                if len(selected_names) >= max_tools:
                    break

    wanted = set(selected_names[:max_tools])
    ordered = {}
    for name, tool in available.items():
        if name in wanted and len(ordered) < max_tools:
            ordered[name] = tool
    return ordered


def discover_tools(
    ctx,
    available: dict[str, Tool],
    *,
    dominios: list[str] | None = None,
    busca: str = "",
    already_loaded: set[str] | None = None,
    limit: int = 24,
) -> dict:
    """Resolve ferramentas autorizadas adicionais por domínio, alias ou palavra-chave."""
    is_manager = ctx.user.role in MANAGERS
    loaded = set(already_loaded or ())
    wanted_domains: list[str] = []
    unknown: list[str] = []

    for raw in dominios or []:
        key = _norm(raw).replace(" ", "_").replace("-", "_")
        if key in DOMAIN_TOOLS:
            if key not in MANAGER_ONLY_DOMAINS or is_manager:
                wanted_domains.append(key)
        elif key in DOMAIN_ALIASES:
            for mapped in DOMAIN_ALIASES[key]:
                if mapped not in MANAGER_ONLY_DOMAINS or is_manager:
                    wanted_domains.append(mapped)
        else:
            # Tenta casar substring com nome de ferramenta ou domínio
            matched_sub = [d for d in DOMAIN_TOOLS if key in d and (d not in MANAGER_ONLY_DOMAINS or is_manager)]
            if matched_sub:
                wanted_domains.extend(matched_sub)
            elif key in available and _allowed_for_user(is_manager, available, key):
                wanted_domains.append(f"__tool:{key}")
            else:
                unknown.append(raw)

    term = _norm(busca)
    candidate_names: list[str] = []

    def add_cand(name: str):
        if _allowed_for_user(is_manager, available, name) and name not in candidate_names:
            candidate_names.append(name)

    for d in wanted_domains:
        if d.startswith("__tool:"):
            add_cand(d.split(":", 1)[1])
        else:
            for name in DOMAIN_TOOLS.get(d, ()):
                add_cand(name)

    if term:
        for domain, kws in DOMAIN_KEYWORDS.items():
            if domain in MANAGER_ONLY_DOMAINS and not is_manager:
                continue
            if term in domain or any(term in _norm(k) or _norm(k) in term for k in kws):
                for name in DOMAIN_TOOLS.get(domain, ()):
                    add_cand(name)
        for name, tool in available.items():
            if not _allowed_for_user(is_manager, available, name):
                continue
            if term in _norm(name) or term in _norm(tool.description):
                add_cand(name)

    if not wanted_domains and not term:
        # Retorna catálogo resumido de todos os domínios autorizados
        for domain, names in DOMAIN_TOOLS.items():
            if domain in MANAGER_ONLY_DOMAINS and not is_manager:
                continue
            for name in names:
                add_cand(name)

    newly_selected: list[Tool] = []
    already_present: list[str] = []
    for name in candidate_names:
        if name in loaded:
            already_present.append(name)
        elif len(newly_selected) < limit:
            newly_selected.append(available[name])

    return {
        "novas": newly_selected,
        "ja_carregadas": already_present,
        "nao_reconhecidos": unknown,
    }


def capability_summary_for_context(ctx, available: dict[str, Tool]) -> str:
    """Resumo enxuto de todas as áreas autorizadas para este funcionário (mesmo as não carregadas no turno)."""
    is_manager = ctx.user.role in MANAGERS
    parts = []
    for domain, label in DOMAIN_LABELS.items():
        if domain in MANAGER_ONLY_DOMAINS and not is_manager:
            continue
        names = [n for n in DOMAIN_TOOLS.get(domain, ()) if _allowed_for_user(is_manager, available, n)]
        if names:
            parts.append(f"- {domain}: {label} [{len(names)}]")
    return (
        "Capacidades autorizadas para este funcionário (use carregar_ferramentas se alguma não estiver na lista inicial deste turno):\n"
        + "\n".join(parts)
    )


def capability_matrix() -> list[dict]:
    """Inventário estruturado de módulos e capacidades do PRM integradas ao PRM Intelligence."""
    return [
        {"modulo": "Fornecedores", "funcionalidade": "Busca, detalhe, histórico e duplicatas", "servico": "routers.suppliers", "permissao": "Todos (escopo por cargo)", "ferramentas": ["buscar_fornecedores", "consultar_fornecedor", "consultar_interacoes", "detectar_duplicatas_fornecedor"], "confirmacao": "Não (leitura)", "status": "Implementado"},
        {"modulo": "Fornecedores", "funcionalidade": "Cadastro e edição completa (razão social, CNPJ, endereço, etc.)", "servico": "routers.suppliers.create / update", "permissao": "Todos (escopo por cargo)", "ferramentas": ["cadastrar_fornecedor", "editar_fornecedor"], "confirmacao": "Sempre (com antes → depois)", "status": "Implementado"},
        {"modulo": "Fornecedores", "funcionalidade": "Ficha comercial, contatos, tarefas, documentos, etapa, aprovação, arquivamento", "servico": "routers.suppliers.*", "permissao": "Todos (aprovação só gestor)", "ferramentas": ["atualizar_ficha_comercial_fornecedor", "gerenciar_contato_fornecedor", "gerenciar_tarefa_fornecedor", "atualizar_etapa_ou_responsavel_fornecedor", "alterar_score_fornecedor", "registrar_interacao", "avaliar_ou_aprovar_fornecedor", "arquivar_ou_restaurar_fornecedor", "organizar_documento_fornecedor", "vincular_tarefa_planner_fornecedor"], "confirmacao": "Sim", "status": "Implementado"},
        {"modulo": "Produtos e Catálogos", "funcionalidade": "Busca técnica por atributos, detalhes, comparação e qualidade", "servico": "refined_catalog_database / catalog_quality", "permissao": "Todos (preço interno só gestor)", "ferramentas": ["buscar_produtos_tecnicos", "consultar_detalhe_produto", "buscar_produtos", "consultar_catalogo", "comparar_produtos", "consultar_qualidade_catalogo"], "confirmacao": "Não (leitura)", "status": "Implementado"},
        {"modulo": "Comparador de Catálogos", "funcionalidade": "Pares, lacunas, oportunidades e revisão humana", "servico": "routers.catalog_comparison", "permissao": "Todos (revisão só gestor)", "ferramentas": ["comparar_com_concorrencia", "consultar_oportunidades_concorrencia", "revisar_par_concorrencia"], "confirmacao": "Leitura: Não · Revisão: Sempre", "status": "Implementado"},
        {"modulo": "Planner e Tarefas", "funcionalidade": "Criar, consultar, atualizar, concluir, comentar e revisar cards", "servico": "planner_hub / routers.meetings", "permissao": "Todos (atribuir/revisar só gestor)", "ferramentas": ["consultar_tarefas", "criar_tarefa", "atualizar_tarefa", "concluir_tarefa", "comentar_tarefa_planner", "revisar_card_planner"], "confirmacao": "Escritas: Sim", "status": "Implementado"},
        {"modulo": "Agendas e Reuniões", "funcionalidade": "Disponibilidade, preferências, anti-conflito, holds, Outlook/Teams bidirecional", "servico": "scheduling.py / calendar_sync.py", "permissao": "Todos (conta própria)", "ferramentas": ["verificar_disponibilidade", "sugerir_horarios_reuniao", "consultar_preferencias_agenda", "configurar_preferencias_agenda", "registrar_ausencia_agenda", "agendar_reuniao", "remarcar_ou_cancelar_reuniao", "sincronizar_calendario", "consultar_reunioes_prm"], "confirmacao": "Agendar/Alterar: Sempre", "status": "Implementado (Outlook real aguarda validação)"},
        {"modulo": "Transcrições do Teams", "funcionalidade": "Análise de .vtt/texto para ata, decisões e tarefas", "servico": "teams_transcripts.py / meeting_transcripts", "permissao": "Todos (escopo da reunião)", "ferramentas": ["analisar_transcricao_reuniao"], "confirmacao": "Não (leitura)", "status": "Chat pronto; automático depende de tenant corporativo"},
        {"modulo": "Outlook e Contatos", "funcionalidade": "Ler, buscar, enviar, responder e encaminhar e-mails em HTML com assinatura/logotipos inline (cid) e gerenciar assinaturas/contatos", "servico": "microsoft.py / signatures.py (Graph)", "permissao": "Todos (conta própria OAuth PKCE)", "ferramentas": ["outlook_listar_emails", "outlook_ler_email", "outlook_ler_conversa", "outlook_enviar_email", "outlook_responder_email", "outlook_encaminhar_email", "outlook_listar_enviados", "outlook_extrair_assinatura", "outlook_verificar_atualizacao_assinatura", "outlook_consultar_assinaturas", "outlook_salvar_assinatura", "outlook_gerenciar_assinatura", "contatos_listar", "contatos_criar"], "confirmacao": "Envio/Resposta/Encaminhamento/Assinatura/Cadastro: Sempre", "status": "Implementado e testado"},
        {"modulo": "Gerencial e Pauta Semanal", "funcionalidade": "Atividades da equipe, comparação de períodos, negociações paradas, Pauta Semanal", "servico": "tools.py / routers.weekly_agenda", "permissao": "Gestor / Desenvolvedor", "ferramentas": ["consultar_atividades_funcionario", "resumo_equipe", "comparar_periodos_comerciais", "negociacoes_paradas", "consultar_pauta_semanal", "adicionar_anotacao_pauta"], "confirmacao": "Leitura: Não · Anotação: Sim", "status": "Implementado"},
        {"modulo": "Radar, Scraping e Datasheets", "funcionalidade": "Radar de produtos, fontes concorrentes, coleta, lotes de datasheets", "servico": "product_radar / commercial_flow / datasheet_batches", "permissao": "Radar: Todos · Coleta/Datasheets: Gestor", "ferramentas": ["consultar_radar_produtos", "consultar_concorrentes_scraping", "iniciar_coleta_scraping", "consultar_lotes_datasheets", "iniciar_lote_datasheets", "consultar_operacoes_digitalizacao"], "confirmacao": "Disparos: Sempre", "status": "Implementado"},
        {"modulo": "Lojas e Exportações", "funcionalidade": "Status das integrações WooCommerce, histórico de cadastros/remoções, exportações", "servico": "store_* / data_exports", "permissao": "Lojas: Gestor · Exportações: Todos", "ferramentas": ["consultar_status_lojas", "consultar_cadastros_lojas", "consultar_remocoes_lojas", "consultar_exportacoes"], "confirmacao": "Não (leitura)", "status": "Implementado"},
        {"modulo": "Proativo e Notificações", "funcionalidade": "Central de notificações + eventos proativos + memória individual", "servico": "proactive.py / notifications.py / memory.py", "permissao": "Individual isolado por usuário", "ferramentas": ["consultar_notificacoes", "consultar_avisos_proativos", "gerenciar_aviso_proativo", "salvar_memoria", "consultar_memorias", "esquecer_memoria"], "confirmacao": "Não (memória própria / leitura)", "status": "Implementado"},
        {"modulo": "n8n e WhatsApp Business", "funcionalidade": "Orquestração interna e blueprint Meta Cloud API + Coexistence", "servico": "intelligence_automation.py / docs", "permissao": "Token por escopo / Meta Business", "ferramentas": ["Endpoints /api/v1/intelligence-automation/*"], "confirmacao": "Entrega interna", "status": "n8n desligado; WhatsApp documentado"},
    ]
