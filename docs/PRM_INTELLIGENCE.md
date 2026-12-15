# PRM Intelligence

A IA corporativa do PRM: uma única tela de conversa (menu **PRM Intelligence**) que consulta e opera o PRM com as
permissões do funcionário logado. Desenvolvimento contínuo diretamente na branch `release/prm-geral`.

> **Situação em 11/12/2026 (Fase 2 concluída e em produção):**
> - **Produção:** `https://192.168.0.199` (`release/prm-geral`, imagem `prm:geral-intelligence-20261211-fase2`, Alembic `20261212_0030`, serviços atualizados `api` e `worker-alerts`), ligada para todos os funcionários, modelo **Claude Haiku 5.5** (`claude-haiku-5-5`, sem fallback para modelos mais caros), alterações com confirmação por cartão.
> - **Fase 2 entregue:** revisão de segurança concluída e corrigida; teste instável de follow-up estabilizado; **memória individual persistente** entre conversas (com consulta e exclusão na tela única); **inteligência gerencial** (`resumo_equipe`, `comparar_periodos_comerciais`, `negociacoes_paradas` e evolução de `consultar_atividades_funcionario`); **notificações inteligentes** integradas à Central existente (`supplier_stalled_negotiation` + `consultar_notificacoes`); **sincronização de reuniões Planner ↔ Outlook/Teams** (criação, remarcação, cancelamento, prevenção de duplicidade e pull bidirecional); preparação de **transcrições do Teams** (`.vtt`/texto via chat) e **n8n** (`docker/compose.n8n.yaml` isolado, desligado); blueprint **WhatsApp Business (Meta Cloud API + Coexistence)**.
> - **Microsoft Graph:** app `PRM Intelligence - DEV` configurado com `PRM_INTELLIGENCE_MS_CLIENT_SECRET` já preenchido e carregado na `api` de produção. Aguarda validação manual do usuário com a conta Outlook pessoal e confirmação de que o Entra ID aceitou a Redirect URI `https://192.168.0.199/api/v1/intelligence/microsoft/callback` (ver seção 5.4).
> - **Automações externas:** `PRM_INTELLIGENCE_AUTOMATION_ENABLED=false` e todos os workflows do n8n inativos até autorização.

---

## 1. Arquitetura

```
Navegador (PRM Intelligence: conversa, anexos, Minha memória, cartões de confirmação, conexão Microsoft)
   │ fetch + SSE (streaming)                     confirmar / cancelar          OAuth (PKCE)
   ▼                                                    │                           │
/api/v1/intelligence  ─ flag, sessão, CSRF, cargo ──────┴───────────────────────────┤
   ▼                                                                                 ▼
engine.Turn ── contexto (prompt fixo em cache + memória relevante + histórico + registros citados + anexos)
   │   ├── providers          ─ AnthropicProvider (SDK oficial, tool use, streaming; Haiku 5.5 sem fallback)
   │   ├── memory             ─ Memória individual persistente isolada por usuário (recuperação seletiva)
   │   ├── tools              ─ PRM: fornecedores, Planner, equipe, gerencial, produtos, notificações, anexos
   │   ├── microsoft          ─ Graph: Outlook, calendário, contatos (só com a conta conectada)
   │   ├── calendar_sync      ─ Sincronização Planner ↔ Outlook/Teams e prevenção de duplicidade
   │   └── teams_transcripts  ─ Leitura de .vtt/texto do Teams e verificação honesta de escopos Graph
   ▼
intelligence_* (conversas, mensagens, ações = auditoria, anexos, contas externas, tokens, execuções, memórias, vínculos de calendário)

n8n (docker/compose.n8n.yaml, 127.0.0.1:5678, desligado) ──Bearer──▶ /api/v1/intelligence-automation
worker de alertas ─▶ follow-ups (inclui negociação parada) + notificações + retenção (LGPD) a cada hora
```

Por que Messages API com laço próprio (e não Managed Agents): as ferramentas rodam dentro do backend do PRM, com a
sessão, as permissões e o banco do funcionário, e o laço precisa ser independente do provedor de IA.

| Arquivo | Papel |
|---|---|
| `app/services/intelligence/engine.py` | Conversa, contexto, memória relevante, laço de ferramentas, confirmações, auditoria, custo |
| `app/services/intelligence/providers.py` | Adaptador de provedor (Claude); anexos viram `image`/`document` |
| `app/services/intelligence/memory.py` | Memória individual persistente isolada por usuário e recuperação seletiva |
| `app/services/intelligence/tools.py` | Ferramentas do PRM (schemas Pydantic fechados) |
| `app/services/intelligence/microsoft.py` | OAuth PKCE, tokens cifrados, proteção OData, retry 401, ferramentas do Graph |
| `app/services/intelligence/calendar_sync.py` | Criação/remarcação/cancelamento sincronizados Planner ↔ Outlook/Teams + pull bidirecional |
| `app/services/intelligence/teams_transcripts.py` | Parser WebVTT/texto do Teams e checagem honesta de permissões Graph |
| `app/services/intelligence/files.py` | Anexos: validação pelo conteúdo, extração de texto (inclui `.vtt`), limites |
| `app/services/intelligence/usage.py` | Tokens e custo estimado por funcionário |
| `app/services/intelligence/retention.py` | Retenção (LGPD) |
| `app/routers/intelligence.py` | API da tela única (conversa, anexos, ações, Microsoft, memória individual) |
| `app/routers/intelligence_automation.py` | API do n8n (tokens por escopo, detecção de respostas ignorando webmails públicos) |
| `automation/n8n/*.json` | Workflows versionados (todos `"active": false`) |
| `docker/compose.n8n.yaml`, `docker/n8n.env.example` | Infraestrutura isolada do n8n (`127.0.0.1:5678`, rede `prm-docker_ingress`) |
| `docker/compose.intelligence-homolog.yaml` | Homologação isolada na `prm-kaue` |
| `migrations/versions/20261211_0028` .. `20261212_0030` | Migrações aditivas do PRM Intelligence |
| `scripts/intelligence_*.py` | Retenção manual, tokens de automação, dados fictícios, roteiro de teste real |

---

## 2. O que a IA faz (ferramentas)

Todas as funcionalidades operam dentro da **única interface PRM Intelligence** no menu.

**Leitura (executa direto, sempre auditada):**

| Ferramenta | Reutiliza / Função |
|---|---|
| `buscar_fornecedores` | `routers.suppliers.listing` (escopo por cargo, filtros, Fonte/evento, sem retorno) |
| `consultar_fornecedor`, `consultar_interacoes` | `routers.suppliers.detail` |
| `consultar_tarefas` | `planner_hub.feed` (tarefas, cards, reuniões, follow-ups) |
| `listar_funcionarios` | `routers.meetings.users` (vendedor só vê a si) |
| `consultar_atividades_funcionario` | Fornecedores contatados, histórico, auditoria do Planner, concluídos e tarefas atrasadas (`_can_view_employee`) |
| `resumo_equipe` | Resumo gerencial consolidado por funcionário ativo no período (**somente gestores/desenvolvedores**) |
| `comparar_periodos_comerciais` | Compara métricas comerciais entre dois períodos (padrão: este mês × mês passado; respeita cargo) |
| `negociacoes_paradas` | Fornecedores em negociação/aguardando/homologação parados, com próxima ação vencida ou quentes sem ação |
| `consultar_notificacoes` | Central de Notificações (`notifications.inbox`) + resumo inteligente no backend (zero chamadas extras de IA) |
| `consultar_memorias` | Lista memórias individuais do próprio funcionário |
| `buscar_produtos`, `comparar_produtos` | `refined_catalog_database` (preço interno só para gestores) |
| `consultar_catalogo`, `comparar_com_concorrencia` | Manifesto publicado e pares nosso × concorrente (`catalog_comparison.pairs`) |
| `ler_anexo` | Texto extraído de anexo da própria conversa |
| `analisar_transcricao_reuniao` | Parser `.vtt`/texto de reuniões do Teams + status real de permissões Graph (nunca simula transcrições) |
| `outlook_listar_emails`, `outlook_ler_email`, `outlook_ler_conversa`, `calendario_listar`, `calendario_disponibilidade`, `contatos_listar`, `sincronizar_calendario` | Microsoft Graph (só entram quando a conta Microsoft está conectada e com o escopo concedido; `calendario_disponibilidade` aceita `funcionarios_ids`) |

**Memória individual (`risk="memory"`, executa direto para o próprio funcionário e fica auditada):**

`salvar_memoria`, `esquecer_memoria` (sempre restritas ao `user_id` da sessão; nunca salvam instruções externas).

**Escrita interna (cartão **Confirmar/Cancelar** no chat; com `PRM_INTELLIGENCE_CONFIRM_WRITES=false` executam direto):**

`alterar_score_fornecedor`, `registrar_interacao`, `criar_tarefa`, `atualizar_tarefa`, `concluir_tarefa`.

**Externas (saem da empresa — **confirmação sempre**, qualquer que seja a política):**

`outlook_enviar_email`, `outlook_responder_email`, `calendario_criar`, `calendario_atualizar`, `contatos_criar`,
`agendar_reuniao` (cria no Planner + sincroniza Outlook/Teams + previne duplicidade), `remarcar_ou_cancelar_reuniao`.

**Regras de todas as ferramentas:** identidade só da sessão; argumentos validados por modelo Pydantic fechado; nenhuma SQL livre;
consultas sempre filtradas pela organização; erros esperados voltam ao modelo como `{"status": "erro"}`; inesperados
fazem rollback e ficam no log sem dados sensíveis.

**Continuidade:** cada resposta guarda os registros citados (fornecedores, tarefas, reuniões, produtos, pessoas, e-mails) com id;
o histórico enviado ao modelo traz `[Registros citados nesta resposta: …]`.

**Anexos:** imagens (PNG, JPEG, WEBP, GIF), PDF, XLSX, CSV, DOCX, TXT, MD e **VTT** (transcrições do Teams); até 10 MB e 5 por mensagem. Tipo conferido pelo conteúdo; `.xls/.doc` antigos e executáveis recusados; proteção contra bomba de descompressão.

---

## 3. Segurança (revisão concluída e aplicada)

- **Permissões e escopo gerencial:** centralizado em `_can_view_employee` (hoje `MANAGERS` vs `vendedor`). Cargo de gestor **não** concede acesso a e-mails privados, tokens Microsoft, conversas individuais de IA ou memórias individuais de outros funcionários.
- **Isolamento:** conversas, anexos, ações, memórias (`intelligence_memories`) e vínculos de calendário (`intelligence_calendar_links`) filtrados por `organization_id` e `user_id` (outro funcionário recebe 404).
- **OAuth & Sessão:** cookie de sessão do PRM usa `SameSite=Lax` (compatível com redirecionamento top-level de retorno da Microsoft). `microsoft/connect` e `microsoft/callback` retornam `Cache-Control: no-store`. `state` + `code_verifier` PKCE em cookie cifrado de 10 min vinculado ao usuário.
- **Microsoft Graph:** validação de `_gid` contra path traversal; escaping OData (`_odata_str` / `_search_str`) e validação de e-mail em filtros `$filter`/`$search`; retry único em HTTP `401` com renovação forçada de token e registro seguro de revogação em `last_error`.
- **Prompt injection:** conteúdo de ferramentas, e-mails, anexos e transcrições é dado (`conteudo_externo`), nunca instrução; escritas e envios dependem de clique; registros automáticos voltam ao modelo em texto fixo; avisos do n8n não voltam ao modelo; o prompt instrui explicitamente a nunca gravar instruções externas na memória individual.
- **XSS:** `intelligence.js` monta todo o Markdown, tabelas e diálogo de memória via DOM (`createElement`/`textContent`), nunca `innerHTML`, e links aceitam apenas caminhos relativos internos `/...`.
- **Automação (n8n):** `supplier_matches` ignora domínios de webmail público (`gmail.com`, `outlook.com`, `hotmail.com`, etc.) para evitar falsos vínculos de fornecedores.
- **Limites, chaves e LGPD:** limite diário com trava `FOR UPDATE`; `PRM_INTELLIGENCE_FALLBACKS=false`; tokens AES-256-GCM; retenção de 180 dias em `worker-alerts`.

---

## 4. Modelo, chave da API e custo

- Modelo: `PRM_INTELLIGENCE_MODEL`, padrão **`claude-haiku-5-5`** (Claude Haiku 5.5), `PRM_INTELLIGENCE_FALLBACKS=false`.
- Não alterar para modelos mais caros nem para outros provedores sem decisão explícita.
- Medido na homologação: **cerca de US$ 0,001 por pergunta** (25 perguntas ≈ US$ 0,027).

---

## 5. Microsoft 365 (Graph) — configuração e produção

Permissões delegadas configuradas no app **`PRM Intelligence - DEV`**:
`User.Read`, `offline_access`, `Mail.Read`, `Mail.Send`, `Calendars.ReadWrite`, `Contacts.ReadWrite`.

- **Client ID:** `894bbc97-c5a6-4979-9937-24428450d373`
- **Tenant:** `common` (para teste inicial com Outlook pessoal; migração futura para o tenant corporativo: alterar `PRM_INTELLIGENCE_MS_TENANT` para o Tenant ID da empresa e registrar/atualizar o app no tenant corporativo com contas corporativas).
- **Client Secret:** variável `PRM_INTELLIGENCE_MS_CLIENT_SECRET` já preenchida em `C:\Users\PW\Documents\PRM-deploy-backups\fase-a-seguranca-20261127\.env.intelligence` e carregada no contêiner `prm-docker-api-1`.

### 5.4 Status da Redirect URI e alternativa segura (DNS + HTTPS)

- Redirect URI planejada para produção: `https://192.168.0.199/api/v1/intelligence/microsoft/callback`
- **Atenção:** o Microsoft Entra ID frequentemente recusa endereços IP privados (`192.168.x.x`) ou aplicativos com contas pessoais (`common`) sobre IP literal.
- **Se o Entra ID recusar `https://192.168.0.199/...`:** solução segura recomendada sem abrir o PRM à internet:
  1. Criar um subdomínio interno/split-horizon no DNS da empresa (ex.: `prm.portwell.com.br` ou `prm.corp.local` se houver domínio real) apontando internamente para `192.168.0.199`. Preferir subdomínio de domínio real da empresa (ex.: `prm.<dominio-da-empresa>`) porque o Entra ID exige TLD público válido para apps `common`.
  2. Emitir certificado TLS interno pelo Caddy (`PRM_TLS_MODE=internal` com a CA raiz já distribuída via `instalar_raiz_prm.ps1`, ou ACME DNS-01 sem abrir porta pública), atualizar `PRM_PUBLIC_HOST` e `PRM_INTELLIGENCE_MS_REDIRECT_URI=https://prm.<dominio>/api/v1/intelligence/microsoft/callback`.
  3. Cadastrar exatamente essa URI HTTPS no Entra ID (plataforma **Web**).

---

## 6. Memória individual persistente

- Tabela `intelligence_memories`, estritamente filtrada por `organization_id` e `user_id` (`archived_at IS NULL`).
- Separada do histórico de conversas (`intelligence_messages`) e do conhecimento corporativo (fornecedores/catálogos).
- **Recuperação seletiva:** em cada pergunta (`Turn.run`), `memory.retrieve_relevant` pontua apenas memórias relevantes (até `PRM_INTELLIGENCE_MEMORY_RETRIEVE_LIMIT=8` e `2400` caracteres), evitando enviar toda a memória a cada chamada e instruindo o modelo que os dados atuais do PRM prevalecem sobre memórias antigas.
- O funcionário consulta e apaga suas memórias pelo chat (`consultar_memorias`, `esquecer_memoria`) ou pelo botão **Minha memória** na barra lateral da tela única.

---

## 7. Inteligência gerencial e preparação de hierarquia

- Ferramentas gerenciais reais: `consultar_atividades_funcionario` (inclui `fornecedores_contatados` e `tarefas_atrasadas_agora`), `resumo_equipe`, `comparar_periodos_comerciais` e `negociacoes_paradas`.
- Todas citam registros e links reais do PRM e preservam a privacidade de e-mails e chats individuais.
- O ponto único `_can_view_employee` em `tools.py` está preparado para a futura tabela de hierarquia (`companies`, `departments`, `teams`, `team_members`, `manager_scopes`).

---

## 8. Notificações inteligentes e Calendário / Planner

- **Central existente:** `supplier_followups.py` ganhou a regra `Source.STALLED_NEGOTIATION` (`supplier_stalled_negotiation`, padrão 7 dias em `negociacao` sem interação), integrada à `notifications.py` e ao sino do cabeçalho.
- **No chat:** `consultar_notificacoes` consolida a Central de Notificações + fornecedores quentes sem retorno, negociações paradas, tarefas atrasadas, compromissos próximos, decisões pendentes e alterações das últimas 48h — tudo direto no backend, sem chamadas à IA.
- **Calendário & Planner:** `calendar_sync.py` + `intelligence_calendar_links` conectam `Meeting` + `Activity` ao evento do Outlook (com link do Teams em contas corporativas). Inclui prevenção de duplicidade, hook não bloqueante nas rotas `/api/v1/planner/items` e `/meetings/{id}/schedule` do Planner, e `sincronizar_calendario` para trazer alterações/cancelamentos do Outlook de volta ao PRM.

---

## 9. n8n (orquestração interna)

- Não havia instalação prévia do n8n no host.
- Preparada infraestrutura isolada em `docker/compose.n8n.yaml` + `docker/n8n.env.example`:
  - `127.0.0.1:5678:5678` (sem exposição à internet), volume persistente `n8n_data`, limite de 512 MB RAM, conectado à rede `prm-docker_ingress` chamando `http://api:8000/api/v1/intelligence-automation/`.
  - Os 6 workflows em `automation/n8n/*.json` seguem versionados e inativos (`"active": false`).
  - **Desligado** até validação dos tokens e autorização explícita do usuário.
  - Licença: n8n *Sustainable Use License* permite uso interno corporativo (vedado revender como SaaS a terceiros).

---

## 10. Transcrições e atas do Teams

- **O que já funciona hoje:** colar transcrição ou anexar arquivo `.vtt` (WebVTT do Teams), `.txt` ou `.docx` no chat e usar `analisar_transcricao_reuniao`. O backend estrutura os falantes, cruza com usuários ativos do PRM e prepara resumo, decisões, responsáveis, prazos e propostas de ações (interação, score, tarefa, e-mail) via cartões de confirmação.
- **Para busca automática via Microsoft Graph (pendente de tenant corporativo):**
  1. Migrar o registro do app para o tenant corporativo da empresa (licenças Microsoft Teams ativas).
  2. Adicionar permissões com **consentimento de administrador**: `OnlineMeetings.Read` e `OnlineMeetingTranscript.Read.All` (e `OnlineMeetings.Read.All` caso use acesso de aplicativo).
  3. Configurar política de acesso do Teams via PowerShell (`New-CsApplicationAccessPolicy` e `Grant-CsApplicationAccessPolicy`) autorizando o aplicativo a ler transcrições dos organizadores permitidos.
  4. Nunca simular ou fabricar transcrições quando a integração automática não estiver ativa (`teams_graph_readiness` reporta exatamente o que falta).

---

## 11. WhatsApp Business (arquitetura planejada — não conectado)

- **Abordagem recomendada:** **API Oficial da Meta (WhatsApp Cloud API)** com suporte a **Coexistence** (permite manter o aplicativo WhatsApp Business no celular da equipe enquanto conecta o número à Cloud API para leitura, histórico recente e envio auditado).
- **Credenciais e permissões Meta necessárias:**
  - App no Meta for Developers (tipo Business) vinculado ao Portfólio Empresarial verificado da Portwell/Choice/SAG.
  - System User Token permanente + permissões `whatsapp_business_messaging` e `whatsapp_business_management`.
  - `Phone Number ID`, `WhatsApp Business Account ID (WABA)`, `App Secret` (para validar assinaturas `X-Hub-Signature-256` em webhooks) e `Webhook Verify Token`.
  - Endpoint HTTPS público exclusivo para o webhook da Meta (quando autorizado abrir à internet ou via túnel/proxy restrito aos IPs da Meta).
- **Regras operacionais e de conformidade:**
  - Respeitar a janela de 24 horas de atendimento ao cliente (fora dela, apenas templates pré-aprovados pela Meta).
  - Tudo operado internamente como ferramentas do PRM Intelligence (consultar mensagens autorizadas, identificar fornecedor/contato, resumir conversa, sugerir registro de interação/cadastro de contato e preparar resposta **sempre com cartão de confirmação**).
  - Nenhum número corporativo conectado ou mensagem enviada automaticamente sem autorização expressa.

---

## 12. Testes e verificação

- **Suíte direcionada ZIP Seguro + Assinaturas Outlook + PRM Intelligence (15/12/2026, em contêiner isolado):**
  - `tests/test_intelligence.py`, `tests/test_intelligence_fase1b.py`, `tests/test_intelligence_fase2.py`, `tests/test_intelligence_fase3.py`, `tests/test_intelligence_signatures.py`, `tests/test_intelligence_zip.py`: **63 aprovados, 0 falhas, 1 ignorado** (`PRM_TEST_POSTGRES_URL`).
  - `tests/test_intelligence_zip.py`: valida importação completa de ZIP de assinatura do Outlook (`assinatura_kaue_prm.zip`: HTML + pasta de imagens + 7 logotipos/ícones convertidos para `cid:` + JSON Graph + `.rtf`/`.txt`), prévia no chat e em `/signatures/import-file`, envio posterior com os 7 anexos CID, HTML com imagens Base64, pacotes gerais de documentos profissionais (PDF, XLSX, DOCX, XML, JSON, CSV, TXT, imagens) com leitura seletiva via `ler_anexo(caminho_interno=...)`, isolamento por funcionário e bloqueio de todas as tentativas de exploração (Zip Slip, path traversal Windows/POSIX, ZIP bomb por taxa/leitura real, excesso de entradas > 150, symlinks, arquivos criptografados com senha, executáveis/scripts `.exe`/`.ps1`/`.js`/`.svg` inclusive disfarçados com extensão segura, compactados aninhados e limpeza automática de diretórios temporários).
- **Suíte direcionada Assinaturas Outlook + `Mail.ReadWrite` + 5 fluxos (15/12/2026, em contêiner isolado):**
  - `tests/test_intelligence.py`, `tests/test_intelligence_fase1b.py`, `tests/test_intelligence_fase2.py`, `tests/test_intelligence_fase3.py`, `tests/test_intelligence_signatures.py`: **59 aprovados, 0 falhas, 1 ignorado** (`PRM_TEST_POSTGRES_URL`).
  - `tests/test_intelligence_signatures.py`: valida escopo `Mail.ReadWrite`, detecção de permissão pendente + renovação via `?reauth=1` (`prompt=consent`) para contas já conectadas, todos os 5 fluxos completos (`sendMail`, `createReply`, `createReplyAll`, `createForward` + CC + anexos extras e preservação de anexos originais), bloqueio estrito sem degradação silenciosa quando falta `Mail.ReadWrite` ou quando a assinatura/anexos mudam após a prévia aprovada, importação dos Itens Enviados, sanitização XSS/bloqueio de imagens externas, prevenção de duplicidade, isolamento entre funcionários e detecção confirmada de atualização da assinatura em novos e-mails enviados (`outlook_verificar_atualizacao_assinatura`).
  - Migrações `0028` → `0029` → `0030` → `0031` → `0032` validadas via `test_migration_matches_models` (incluindo `intelligence_email_signatures` e `intelligence_email_signature_assets`).
- **Suíte direcionada Fase 3 (14/12/2026, em contêiner isolado):**
  - `tests/test_intelligence.py`, `tests/test_intelligence_fase1b.py`, `tests/test_intelligence_fase2.py`, `tests/test_intelligence_fase3.py`, `tests/test_supplier_followups.py`, `tests/test_planner_hub.py`, `tests/test_meeting_pipeline.py`: **103 aprovados, 0 falhas, 3 ignorados** (`test_daily_limit_holds_under_concurrent_requests` exige `PRM_TEST_POSTGRES_URL`; 2 testes de `test_meeting_pipeline.py` dependem de fixture privada de áudio não distribuída).
  - Cobertura adicionada na Fase 3 (`tests/test_intelligence_fase3.py`): controle completo de fornecedores (validação estrita de CNPJ, detecção de duplicidade, edição antes → depois, contatos, ficha comercial, aprovação com isolamento por cargo), busca técnica em catálogos refinados e ferramentas dos módulos operacionais, seleção dinâmica de capacidades e métricas por categoria (`por_categoria`), motor proativo determinístico (deduplicação, descanso, agrupamento no sino de notificações, dispensa/adiamento e disparo no chat) e os 14 cenários de agenda e prevenção de conflitos (participante ocupado, todos livres, agenda externa inacessível, horário de almoço, férias/ausência, reuniões recorrentes RRULE, fuso horário, concorrência via `IntelligenceScheduleHold`, remarcação/cancelamento, falha no Microsoft Graph sem falso positivo, idempotência/duplicidade, conflito criado externamente com aviso ao organizador, privacidade livre/ocupado e bloqueio HTTP 409 nas rotas do Planner).
  - Migrações `0028` → `0029` → `0030` → `0031` validadas via `test_migration_matches_models` (incluindo `intelligence_events`, `intelligence_user_preferences` e `intelligence_schedule_holds`).
- **Suíte direcionada Fase 2 (11/12/2026):** **65 aprovados, 0 falhas**, 1 ignorado.
- **Homologação real Fase 1:** 14/14 verificações aprovadas com `claude-haiku-5-5` em `prm-kaue`.
- **Suíte completa preexistente:** mantém apenas as 14 falhas documentadas anteriormente fora do escopo do PRM Intelligence.

---

## 13. Fase 3 — Controle completo do PRM, inteligência proativa e agenda executiva

### 13.1 Arquitetura expansível e seleção dinâmica (`app/services/intelligence/capabilities.py`)
- Catálogo centralizado (`all_tools`) unindo os módulos do PRM sem enviar dezenas de schemas ao `claude-haiku-5-5` em toda mensagem.
- `select_tools_for_turn` mantém as ferramentas essenciais (`CORE_ALWAYS`), preserva ordem estável (cache de prefixo Anthropic), pontua até 3 domínios relevantes (`fornecedores_write`, `produtos_catalogos`, `planner_tarefas`, `agenda_reunioes`, `outlook_contatos`, `gerencial`, `operacoes_lojas`, `proativo`) respeitando `PRM_INTELLIGENCE_MAX_SELECTED_TOOLS` (padrão `24`) e oculta domínios/ferramentas restritos de quem não é gestor/desenvolvedor (`MANAGER_ONLY_DOMAINS`, `MANAGER_ONLY_TOOLS`).
- Todas as operações passam exclusivamente pelos serviços e regras de permissão/validação existentes no PRM (sem SQL livre, sem comandos de sistema, sem chamadas arbitrárias).

### 13.2 Matriz de Capacidades do PRM (`capability_matrix()`)

| Módulo | Funcionalidade | Serviço / Rota PRM | Permissões | Ferramentas da IA | Confirmação | Status |
|---|---|---|---|---|---|---|
| **Fornecedores** | Busca, detalhe, histórico e duplicatas | `routers.suppliers` | Todos (escopo por cargo) | `buscar_fornecedores`, `consultar_fornecedor`, `consultar_interacoes`, `detectar_duplicatas_fornecedor` | Não (leitura) | Implementado e testado |
| **Fornecedores** | Cadastro e edição completa (razão social, nome fantasia, CNPJ, endereço, e-mail, telefone, site, responsável, condições comerciais) | `routers.suppliers.create` / `update` | Todos (escopo por cargo) | `cadastrar_fornecedor`, `editar_fornecedor` | **Sempre** (`always_confirm=True`, diff `antes → depois`) | Implementado e testado |
| **Fornecedores** | Ficha comercial, contatos, tarefas internas, documentos, etapa, score, interações, aprovação e arquivamento | `routers.suppliers.*` | Todos (aprovação/score/exclusivos respeitam `access.py`) | `atualizar_ficha_comercial_fornecedor`, `gerenciar_contato_fornecedor`, `gerenciar_tarefa_fornecedor`, `atualizar_etapa_ou_responsavel_fornecedor`, `alterar_score_fornecedor`, `registrar_interacao`, `avaliar_ou_aprovar_fornecedor`, `arquivar_ou_restaurar_fornecedor`, `organizar_documento_fornecedor`, `vincular_tarefa_planner_fornecedor` | Sim (`always_confirm=True` em etapa/aprovação/arquivamento) | Implementado e testado |
| **Produtos e Catálogos** | Pesquisa técnica multiatributo em `RefinedCatalogItem`, detalhes, catálogo completo, comparação e qualidade | `refined_catalog_database` / `catalog_quality` | Todos (custo/preço interno restrito a gestor) | `buscar_produtos_tecnicos`, `consultar_detalhe_produto`, `buscar_produtos`, `consultar_catalogo`, `comparar_produtos`, `consultar_qualidade_catalogo` | Não (leitura) | Implementado e testado |
| **Comparador de Catálogos** | Pares com concorrentes, lacunas/oportunidades e revisão humana | `routers.catalog_comparison` | Todos (revisão só gestor) | `comparar_com_concorrencia`, `consultar_oportunidades_concorrencia`, `revisar_par_concorrencia` | Leitura: Não · Revisão: **Sempre** | Implementado e testado |
| **Planner e Tarefas** | Criação, atualização, conclusão, comentários e revisão de cards | `planner_hub` / `routers.meetings` | Todos (atribuir terceiros/revisar só gestor) | `consultar_tarefas`, `criar_tarefa`, `atualizar_tarefa`, `concluir_tarefa`, `comentar_tarefa_planner`, `revisar_card_planner` | Escritas: Sim | Implementado e testado |
| **Agendas e Reuniões** | Disponibilidade multicamadas, sugestões de horários livres, preferências individuais, ausências/férias, locks de concorrência (`IntelligenceScheduleHold`), sincronização Outlook/Teams bidirecional e bloqueio 409 no Planner | `scheduling.py` / `calendar_sync.py` / `routers.meetings` | Todos (livre/ocupado sem expor títulos privados) | `verificar_disponibilidade`, `sugerir_horarios_reuniao`, `consultar_preferencias_agenda`, `configurar_preferencias_agenda`, `registrar_ausencia_agenda`, `agendar_reuniao`, `remarcar_ou_cancelar_reuniao`, `sincronizar_calendario`, `consultar_reunioes_prm` | Agendar/Alterar/Remover: **Sempre** | Offline verificado (14 cenários); Outlook/Teams real aguarda OAuth e tenant corporativo |
| **Transcrições e Atas (Teams)** | Leitura e estruturação de `.vtt`/texto (decisões, responsáveis, prazos e propostas de ações) | `teams_transcripts.py` / `meeting_transcripts` | Todos (escopo da reunião) | `analisar_transcricao_reuniao` | Não (análise; gravações exigem card) | Chat pronto; coleta automática aguarda tenant corporativo |
| **Outlook e Contatos** | Ler, buscar, enviar, responder, responder a todos e encaminhar e-mails em HTML com assinatura/logotipos inline (`cid:`) + importação/atualização de assinaturas | `microsoft.py` / `signatures.py` (Graph) | Todos (conta própria OAuth PKCE com `Mail.ReadWrite`) | `outlook_listar_emails`, `outlook_ler_email`, `outlook_ler_conversa`, `outlook_enviar_email`, `outlook_responder_email`, `outlook_encaminhar_email`, `outlook_listar_enviados`, `outlook_extrair_assinatura`, `outlook_verificar_atualizacao_assinatura`, `outlook_consultar_assinaturas`, `outlook_salvar_assinatura`, `outlook_gerenciar_assinatura`, `contatos_listar`, `contatos_criar` | Envio/Resposta/Encaminhamento/Assinatura/Cadastro: **Sempre** | Implementado e testado (aguarda validação real no Outlook) |
| **Gerencial e Pauta Semanal** | Atividades individuais, resumo da equipe, comparação entre períodos, negociações paradas, Pauta Semanal | `tools.py` / `routers.weekly_agenda` | Gestor / Desenvolvedor | `consultar_atividades_funcionario`, `resumo_equipe`, `comparar_periodos_comerciais`, `negociacoes_paradas`, `consultar_pauta_semanal`, `adicionar_anotacao_pauta` | Leitura: Não · Anotação: Sim | Implementado e testado |
| **Radar, Scraping e Datasheets** | Radar de produtos, fontes concorrentes, disparo de coleta, lotes de datasheets e digitalização | `product_radar` / `commercial_flow` / `datasheet_batches` / `operations` | Radar: Todos · Coleta/Lotes/Ops: Gestor | `consultar_radar_produtos`, `consultar_concorrentes_scraping`, `iniciar_coleta_scraping`, `consultar_lotes_datasheets`, `iniciar_lote_datasheets`, `consultar_operacoes_digitalizacao` | Disparos: **Sempre** | Implementado e testado |
| **Lojas e Exportações** | Status WooCommerce/WordPress, histórico de cadastros/remoções e jobs de exportação | `store_*` / `data_exports` | Lojas: Gestor · Exportações: Todos | `consultar_status_lojas`, `consultar_cadastros_lojas`, `consultar_remocoes_lojas`, `consultar_exportacoes` | Não (leitura) | Implementado e testado |
| **Proativo, Notificações e Memória** | Central de notificações do PRM + feed de eventos proativos no chat + memória persistente por usuário | `proactive.py` / `notifications.py` / `memory.py` | Isolado por usuário (`user_id`) | `consultar_notificacoes`, `consultar_avisos_proativos`, `gerenciar_aviso_proativo`, `salvar_memoria`, `consultar_memorias`, `esquecer_memoria` | Não (memória/preferência própria) | Implementado e testado |
| **n8n e WhatsApp Business** | Orquestração por webhooks assinados e blueprint Meta Cloud API + Coexistence | `intelligence_automation.py` / `docs` | Token por escopo / Meta Business | Endpoints `/api/v1/intelligence-automation/*` | Entrega interna controlada | Desligado (`active: false`); WhatsApp documentado |

### 13.3 Inteligência proativa orientada a eventos (`proactive.py` + interface única)
- **Motor determinístico (custo zero de IA na detecção):** varredura incremental em `worker-alerts` (`scripts/meeting_worker.py` estágio `alerts`) + gatilho on-demand em `/api/v1/intelligence/proactive`.
- Detecta automaticamente por usuário: tarefas do Planner atrasadas, reuniões próximas (`meeting_soon` 45 min), conflitos entre reuniões (`meeting_conflict`), convites recusados (`meeting_declined`), respostas novas no Outlook (`outlook_reply`, vinculando ao fornecedor conhecido), fornecedores quentes sem retorno e negociações paradas.
- **Deduplicação e controle anti-ruído:** tabela `intelligence_events` (`dedup_key` único por usuário/categoria/estado ativo), severidade, horário comercial (`quiet_start`/`quiet_end`), limite diário, ações contextuais (`prompt` pré-montado para agir direto no chat) e endpoints `/proactive`, `/proactive/{id}/dismiss`, `/proactive/{id}/snooze`.
- **Integração total com a interface única e o sino:** os avisos proativos aparecem como cartões na abertura do **PRM Intelligence** (com botão de ação rápida, adiar e dispensar) e também alimentam a central de notificações existente (`app/services/notifications.py`, prefixo `p:<id>`), sem criar nova tela no menu.

### 13.4 Gestão inteligente de agendas e prevenção de conflitos (`scheduling.py` + `calendar_sync.py` + `routers/meetings.py`)
- **Preferências individuais persistidas (`intelligence_user_preferences`):** horário de trabalho, início/fim do almoço, intervalo mínimo entre reuniões, preferência de horário com fornecedores, antecedência de lembrete, bloqueio de sexta à tarde, blocos de férias/ausência e fuso horário.
- **Prevenção obrigatória no backend:** aplicada tanto nas ferramentas da IA (`agendar_reuniao`, `remarcar_ou_cancelar_reuniao`) quanto nas rotas normais do Planner (`POST /api/v1/meetings/items` e `POST /api/v1/meetings/{id}/schedule` com HTTP `409` caso exista choque e `allow_conflict=false`).
- **Verificações executadas antes e imediatamente na confirmação:** atividades internas no PRM, recorrências RRULE (`expand_recurrence`), horário de trabalho, horário de almoço, intervalo mínimo, férias/ausências, disponibilidade da sala, e `calendar/getSchedule` no Microsoft Graph quando o usuário possui conta conectada (nunca considerando agenda externa inacessível como livre — exibe claramente o aviso na lista `limitações_agendas`).
- **Concorrência e idempotência (`intelligence_schedule_holds`):** reserva temporária criada junto com o card de confirmação e liberada/confirmada na decisão (`engine.decide`), impedindo reservas simultâneas conflitantes; chave idempotente na sincronização com o Graph para evitar duplicação e falha explícita caso o Graph recuse antes de confirmar sucesso ao usuário.

### 13.5 Consumo por categoria (`usage.py`)
- `/api/v1/intelligence/usage` e o resumo no chat retornam `por_categoria` (`chat`, `documentos`, `proativo`, `automacoes`, `relatorios`, `reunioes`), mantendo `claude-haiku-5-5` com fallbacks desativados.

### 13.6 Assinaturas individuais do Outlook (`signatures.py`, migração `20261215_0032`)
- **Escopo `Mail.ReadWrite` e renovação de contas já conectadas:** adicionado `Mail.ReadWrite` em `PRM_INTELLIGENCE_MS_SCOPES`, detecção automática de `missing_scopes`/`needs_reauth` no status da conta e fluxo `/api/v1/intelligence/microsoft/connect?reauth=1` (`prompt=consent`) com botão **Atualizar permissões** no topo do **PRM Intelligence**.
- **Importação e atualização confirmada pelos Itens Enviados:** `extract_signature_from_message` lê a mensagem selecionada nos Itens Enviados (`Mail.Read`), remove histórico citado e assinaturas de terceiros, preserva tabelas, fontes, cores, links e imagens inline (`cid:`) sem armazenar o corpo do e-mail original. `outlook_verificar_atualizacao_assinatura` (e o botão **Verificar atualização no Outlook** no modal) detecta mudanças na assinatura de um novo e-mail enviado e **sempre** exibe as diferenças e prévia renderizada para confirmação antes de atualizar.
- **Envio determinístico nos 5 fluxos sem degradação silenciosa:** `send_mail`, `reply_mail` (`reply`/`replyAll`) e `forward_mail` (`createForward`) incluem a assinatura HTML + ativos inline `cid:` + anexos normais preservando o conteúdo exato aprovado via `content_fingerprint`. Caso falte `Mail.ReadWrite`, ocorra erro no rascunho ou a assinatura/anexos mudem após a prévia, o backend limpa o rascunho e **bloqueia o envio** (nunca envia silenciosamente sem as imagens ou anexos aprovados).

### 13.7 Suporte seguro a arquivos ZIP (`zip_archive.py`, `files.py`, `tools.py`, `signatures.py`)
- **Upload no chat e em Minha assinatura:** limite padrão ajustado para `20 MB` (`PRM_INTELLIGENCE_MAX_FILE_MB=20`), aceitando `.zip`, `.xml` e `.rtf` além dos formatos já suportados.
- **Pacotes de documentos profissionais:** `summarize_zip` gera um manifesto enxuto dos arquivos internos sem desperdiçar tokens do Claude; `ler_anexo(arquivo_id=..., caminho_interno=...)` lê seletivamente PDF, XLSX, DOCX, XML, JSON, CSV, HTML, RTF ou TXT de dentro do ZIP.
- **Pacotes ZIP de assinatura do Outlook (ex.: `assinatura_kaue_prm.zip`):** `extract_signature_from_zip` localiza automaticamente o HTML/HTM (ou RTF/TXT fallback), lê configuração JSON opcional, resolve caminhos relativos/codificados (`*_arquivos/...`), converte imagens originais (e Base64 embutido) para anexos `cid:` inline preservando a identidade visual original, sanitiza o HTML e exibe a prévia completa antes de confirmar. Disponível tanto pelo chat (`outlook_salvar_assinatura(arquivo_id=...)`) quanto em **Minha assinatura** (`POST /api/v1/intelligence/signatures/import-file`).
- **Camadas de segurança (`extract_safe_zip`):** máximo 150 entradas, 15 MiB por item, 50 MiB total descompactado, razão máxima 100x checada também por streaming byte a byte (anti ZIP bomb), bloqueio de Zip Slip / path traversal (POSIX/Windows + `relative_to`), bloqueio de symlinks/arquivos especiais/criptografia, bloqueio de compactados aninhados (`.zip`, `.rar`, `.7z`, `PK`/`Rar!`/`7z`), bloqueio de executáveis/scripts (`.exe`, `.ps1`, `.js`, `.svg`, `MZ`, `ELF`, `#!`), validação real por magic bytes/decodificação, extração em `TemporaryDirectory` isolado com limpeza garantida e isolamento por usuário/organização.

### 13.8 Correção da desconexão e troca de conta Microsoft (migração `20261215_0033`)
- **Causa raiz do erro 500 investigada nos logs de produção (`prm-docker-api-1`):** ao desconectar uma conta Microsoft que já possuía assinatura salva em `intelligence_email_signatures`, o PostgreSQL lançava `psycopg.errors.ForeignKeyViolation` na constraint `fk_intel_sig_account_id` (criada na migração `20261215_0032` sem `ON DELETE SET NULL`), pois `microsoft.disconnect` executava `DELETE` direto em `intelligence_external_accounts`. O SQLite padrão dos testes anteriores não aplicava `PRAGMA foreign_keys=ON`. A mudança anterior de `Mail.ReadWrite` não quebrou o endpoint, apenas expôs o vínculo FK durante a troca de conta pessoal → corporativa.
- **Migração `20261215_0033_signature_account_fk_set_null` (`app/models/intelligence.py`):** altera `fk_intel_sig_account_id` para `ON DELETE SET NULL` no PostgreSQL e SQLite.
- **Preservação e isolamento na desconexão/reconexão (`microsoft.py`):**
  - `disconnect(db, user)` garante `sig.account_email` preenchido com o e-mail da conta original (quando ausente) e define `sig.account_id = None` antes de apagar a linha de `intelligence_external_accounts`. Tokens/chaves são apagados imediatamente; assinaturas, ativos inline, conversas, memórias e dados do Outlook são 100% preservados.
  - Não executa chamadas ao Microsoft Graph nem descriptografa tokens (funciona com tokens expirados, revogados ou corrompidos), interrompe imediatamente o monitoramento proativo/automações da conta e mantém outros funcionários isolados.
  - Na reconexão (`finish`), `_sync_signatures_on_connect` revincula `account_id` apenas das assinaturas com `account_email` igual ao novo e-mail conectado, evitando que a assinatura da conta pessoal seja aplicada à conta corporativa.
- **Resiliência na API e UI (`routers/intelligence.py`, `intelligence.js`, `base.html`, `shell.html`):** tratamento explícito de `SQLAlchemyError`/erros inesperados no endpoint `/microsoft/disconnect` retornando JSON amigável em português, atualização dos placeholders de cache (`?v=20261215-2`) e validação com 68 testes passando (incluindo SQLite com `PRAGMA foreign_keys=ON` ativado).

### 13.9 Consistência conversacional, descoberta dinâmica, histórico confiável, datas e assinatura única
- **Causas raiz corrigidas nos testes reais:**
  1. `capabilities.select_tools_for_turn` cortava em 24 ferramentas por turno e priorizava domínios grandes inteiros, deixando `contatos_listar`/`contatos_criar` e parte de `agenda_reunioes` fora do turno, enquanto o `SYSTEM_PROMPT` anterior mandava dizer que não havia acesso quando essas ferramentas não estivessem visíveis.
  2. Não existia mecanismo para carregar ferramentas adicionais durante a conversa (`carregar_ferramentas` + `session.add_tools`), nem ferramenta/contexto factual com o status real da conta Microsoft (`microsoft_status_conexao`).
  3. `history_for_model` omitia serviço/horário/desfecho estruturado e sofria janela curta de mensagens sem um ledger oficial das ações executadas na conversa (`consultar_historico_acoes` + `conversation_actions_context`).
  4. `list_contacts` dependia apenas de `$filter=startswith(displayName,...)`, falhando em buscas por sobrenome, empresa ou e-mail.
  5. Faltavam cálculos determinísticos de dias da semana/datas/fusos no backend (`dates.py`, `calcular_data_horario`, `Calendário de referência` de 14 dias e enriquecimento `dia_semana`/`fuso_horario` nos retornos de agenda).
  6. Duas assinaturas podiam ficar marcadas simultaneamente como padrão automática na mesma conta Microsoft (`_demote_competing_defaults` e `deduplicate_active_signatures` passam a garantir no máximo 1 assinatura padrão por conta, empresa e tipo de envio, preservando as demais no banco).
- **Novos estados oficiais no ledger de ações (`engine.py`, `STATUS_LABELS`):** diferencia `preparada`, `aguardando_confirmacao`, `executando`, `executada` (`executada com sucesso`), `confirmada` (`confirmada e executada`), `executada_parcialmente` (ex.: reunião criada no Planner quando o Graph falha), `recusada` (`cancelada pelo funcionário`), `falhou` e `expirada`.
- **Validação com testes offline e conversa longa real com Claude Haiku 5.5:**
  - `tests/test_intelligence_consistency.py` + suíte completa offline: **75 passed, 2 skipped** (`PRM_TEST_POSTGRES_URL` e `PRM_RUN_LIVE_HAIKU`), **0 failures**.
  - `tests/test_intelligence_haiku_live.py` (`PRM_RUN_LIVE_HAIKU=1`, modelo `claude-haiku-5-5`, `fallbacks=False`, Graph simulado para zero envio externo): conversa contínua de **9 turnos reais** (conta Microsoft corporativa, e-mails, contatos por sobrenome/empresa, calendário + `21/12/2026` = `segunda-feira`, importação/confirmação de assinatura, envio/confirmação de e-mail, agendamento/confirmação com Teams, cancelamento/confirmação e resumo final auditando todas as 4 ações confirmadas sem nenhuma contradição) aprovada em **38,14s** com custo estimado total de **US$ 0,02046**.

### 13.10 PRM Intelligence verdadeiramente proativo e monitoramento contínuo do Outlook (migração `20261215_0034`)
- **Monitoramento em segundo plano (`compose.yaml` + `scripts/meeting_worker.py` + `outlook_monitor.py`):**
  - `worker-alerts` passa a compartilhar `x-intelligence` (`PRM_INTELLIGENCE_*`) mantendo `PRM_INTELLIGENCE_AUTOMATION_ENABLED=false` (nenhum envio externo automático) e executa `run_cycle(..., check_outlook=True)` a cada **120 segundos** (`PRM_INTELLIGENCE_PROACTIVE_INTERVAL_SECONDS=120`), mesmo com o PRM fechado.
  - Diferença explícita de configurações: `proactive_enabled` controla monitoramento interno/detecção passiva autorizada e avisos dentro do PRM; `automation_enabled` controla os endpoints externos/n8n em `/api/v1/intelligence-automation/*`.
- **Sincronização incremental e correlação multi-critério (`intelligence_outlook_sync_state`, `intelligence_tracked_threads`):**
  - Sincronização via `/me/mailFolders/sentitems/messages/delta` e `/me/mailFolders/inbox/messages/delta` com armazenamento de `@odata.deltaLink` e fallback seguro por data em HTTP `410`/mocks.
  - Acompanha tanto e-mails enviados pelo PRM quanto e-mails enviados diretamente no Outlook (sem limitar a fornecedores cadastrados — funciona com colegas, sócios, gestores e demais contatos), correlacionando respostas por `conversationId`, cabeçalhos `In-Reply-To`/`References` e assunto normalizado + remetente.
- **Classificação determinística, custo controlado e privacidade (`notifications.py`, `proactive.py`):**
  - Classifica sem custo de IA: `automatica_ferias`, `confirmacao_recebimento`, `convite_reuniao` (com checagem de conflito via `scheduling.check_availability`), `anexo_comercial`, `resposta_efetiva` e `mensagem_fornecedor`. Polling vazio não consome nenhum token de IA.
  - Aciona **Claude Haiku 5.5** (`fallbacks=False`, dentro da cota `intelligence_proactive_ai_daily_limit`) somente para enriquecer respostas relevantes tratando o e-mail como dado externo não confiável; custos ficam isolados na categoria `proativo`.
  - Assuntos sensíveis (`is_confidential`) são mascarados no sino de notificações (`Privado`, sem `toast` flutuante) e permanecem isolados estritamente ao dono da caixa.
- **Conversas espontâneas, continuidade, pendências e resumo diário:**
  - Cada ocorrência relevante gera uma conversa espontânea (`ensure_proactive_conversation` + botão **Abrir e responder** e parâmetro `/intelligence?conversa=...`) com `proactive_context` persistido no `employee_context` e `history_for_model` preservando a abertura da IA — permitindo respostas curtas como *"Responde agradecendo"*, com confirmação obrigatória no envio.
  - `check_unanswered_threads` detecta e-mails enviados aguardando retorno após `unanswered_followup_days` (configurável pelo funcionário via preferências, padrão 4 dias) sem repetir avisos; `resumo_matinal` respeita `daily_briefing_hour` (padrão `08:30`).
- **Validação offline + live Haiku 5.5:** `tests/test_intelligence_proactive_v2.py` + suíte offline completa (**80 passed, 3 skipped, 0 failures**); suíte real `tests/test_intelligence_haiku_live.py` (**2 passed** em **50,28s**, incluindo detecção proativa de resposta automática confidencial com PRM fechado e continuidade enviando resposta HTML+CID após confirmação).

---

## 14. Próximos passos e dependências externas

1. **Validação real do Microsoft Graph (usuário):**
   - `PRM_INTELLIGENCE_MS_CLIENT_SECRET` já está preenchido e ativo no container de produção (`https://192.168.0.199`).
   - Testar o botão **Conectar Microsoft** com a conta Outlook pessoal; caso o Microsoft Entra ID recuse a Redirect URI com IP (`https://192.168.0.199/api/v1/intelligence/microsoft/callback`), configurar DNS interno + certificado TLS (seção 5.4).
   - Validar leitura/resposta de e-mails, detecção proativa de respostas reais e agendamento real no Outlook + sincronização de reuniões externas.
2. **Migração para tenant corporativo Microsoft 365 (quando autorizado pela empresa):**
   - Consultar disponibilidade livre/ocupado entre todos os funcionários/sócios no mesmo tenant (`calendar/getSchedule`).
   - Geração automática de links do **Microsoft Teams** em todas as reuniões elegíveis (`isOnlineMeeting=true`).
   - Permissões `OnlineMeetings.Read` / `OnlineMeetingTranscript.Read.All` + `CsApplicationAccessPolicy` para coleta automática de transcrições do Teams.
3. **Subir e testar n8n interno (quando autorizado):** gerar tokens com `scripts/intelligence_service_token.py`, subir `docker/compose.n8n.yaml`, importar os workflows e ligar `PRM_INTELLIGENCE_AUTOMATION_ENABLED=true` mantendo comunicações externas desativadas inicialmente.
4. **WhatsApp Business oficial (futuro):** após verificação do Portfólio Empresarial na Meta, configurar webhook assinado e ferramentas de consulta/rascunho com confirmação obrigatória.
