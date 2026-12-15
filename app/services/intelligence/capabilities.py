"""Registro expansível de capacidades do PRM Intelligence e seleção dinâmica de ferramentas.

- Reúne todas as ferramentas dos módulos do PRM sem enviar dezenas de schemas desnecessários ao modelo em cada pergunta.
- Mantém ordem estável das ferramentas para aproveitar cache de prefixo na Anthropic API.
- Fornece a matriz estruturada de capacidades (módulo, funcionalidade, serviço/rota, permissão, ferramenta, confirmação).
"""
from __future__ import annotations

import re
import unicodedata

from app.services.access import MANAGERS
from app.services.intelligence import proactive, scheduling, signatures, tools as core_tools
from app.services.intelligence import tools_catalog, tools_modules, tools_suppliers

CORE_ALWAYS = (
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
        "verificar_disponibilidade",
        "sugerir_horarios_reuniao",
        "agendar_reuniao",
        "remarcar_ou_cancelar_reuniao",
        "consultar_reunioes_prm",
        "calendario_listar",
        "calendario_disponibilidade",
        "calendario_criar",
        "calendario_atualizar",
        "sincronizar_calendario",
        "consultar_preferencias_agenda",
        "configurar_preferencias_agenda",
        "registrar_ausencia_agenda",
        "analisar_transcricao_reuniao",
    ),
    "outlook_contatos": (
        "outlook_listar_emails",
        "outlook_ler_email",
        "outlook_ler_conversa",
        "outlook_enviar_email",
        "outlook_responder_email",
        "outlook_encaminhar_email",
        "outlook_listar_enviados",
        "outlook_extrair_assinatura",
        "outlook_verificar_atualizacao_assinatura",
        "outlook_consultar_assinaturas",
        "outlook_salvar_assinatura",
        "outlook_gerenciar_assinatura",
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
        "responsavel", "contato", "ficha comercial", "duplic", "arquiv", "restaur", "aprov", "analise",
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
    ),
    "agenda_reunioes": (
        "reuni", "agend", "marc", "remarc", "cancel", "disponib", "livre", "ocupad", "horario", "calendario",
        "teams", "sala", "almoco", "ferias", "ausencia", "feriado", "fuso", "preferencia", "transcri",
        "ata", "vtt", "socio", "socios", "conflito", "sincroniz", "intervalo", "sexta", "lembrete",
    ),
    "outlook_contatos": (
        "email", "e-mail", "outlook", "caixa", "mensag", "envi", "respond", "encaminh", "forward", "fwd",
        "remetente", "contato", "contatos", "conversa", "thread", "cotacao", "proposta",
        "assinatura", "assinaturas", "signature", "itens enviados", "enviados", "rodape", "logo", "logotipo", "htm", "html",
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


def all_tools(ctx) -> dict[str, core_tools.Tool]:
    """Registro completo unificado (usado na confirmação ``decide`` e na seleção dinâmica)."""
    merged = core_tools.registry(ctx)
    for group in (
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


def _recent_context_text(user_text: str, history: list[dict]) -> str:
    pieces = [user_text or ""]
    for item in (history or [])[-2:]:
        c = item.get("content")
        if isinstance(c, str):
            pieces.append(c[:600])
    return _norm(" ".join(pieces))


def select_tools_for_turn(
    ctx,
    available: dict[str, core_tools.Tool],
    user_text: str,
    history: list[dict],
    *,
    has_attachments: bool = False,
    max_tools: int = 24,
) -> dict[str, core_tools.Tool]:
    """Seleciona apenas os domínios relevantes para a pergunta mantendo ordem estável e limite de ferramentas."""
    is_manager = ctx.user.role in MANAGERS
    hay = _recent_context_text(user_text, history)

    selected_names: list[str] = [n for n in CORE_ALWAYS if n in available]
    if has_attachments or "anexo" in hay or "arquivo" in hay or ".vtt" in hay:
        if "ler_anexo" in available:
            selected_names.append("ler_anexo")

    domain_scores: list[tuple[int, str]] = []
    for domain, keywords in DOMAIN_KEYWORDS.items():
        if domain in MANAGER_ONLY_DOMAINS and not is_manager:
            continue
        score = sum(1 for kw in keywords if kw in hay)
        if score > 0:
            domain_scores.append((score, domain))

    if has_attachments:
        if any(w in hay for w in ("vtt", "transcri", "ata", "reuni")):
            domain_scores.append((5, "agenda_reunioes"))
        elif any(w in hay for w in ("cnpj", "fornecedor", "cartao", "cadastro", "ficha")):
            domain_scores.append((5, "fornecedores_write"))
        elif any(w in hay for w in ("assinatura", "signature", "outlook", "zip", "htm", "html")):
            domain_scores.append((8, "outlook_contatos"))

    domain_scores.sort(key=lambda item: (-item[0], item[1]))
    chosen_domains = [d for _, d in domain_scores[:3]]

    if not chosen_domains:
        # Mensagem genérica/abertura: inclui busca técnica, avisos proativos e agendamento sem inflar contexto
        chosen_domains = ["produtos_catalogos", "proativo", "agenda_reunioes"]

    for domain in chosen_domains:
        for name in DOMAIN_TOOLS.get(domain, ()):
            if name not in available:
                continue
            if not is_manager and name in MANAGER_ONLY_TOOLS:
                continue
            if name not in selected_names:
                selected_names.append(name)

    # Preserva ordem canônica de ``available`` (melhora cache de prefixo) até ``max_tools``
    wanted = set(selected_names[:max_tools])
    if len(wanted) < max_tools:
        # Garante ferramentas essenciais caso o corte tenha ocorrido
        for name in selected_names:
            if len(wanted) >= max_tools:
                break
            wanted.add(name)

    ordered = {}
    for name, tool in available.items():
        if name in wanted and len(ordered) < max_tools:
            ordered[name] = tool
    return ordered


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
