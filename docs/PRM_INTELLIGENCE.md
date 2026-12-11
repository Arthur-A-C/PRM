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

- **Suíte direcionada (11/12/2026, em contêiner isolado):**
  - `tests/test_intelligence.py`, `tests/test_intelligence_fase1b.py`, `tests/test_intelligence_fase2.py`, `tests/test_supplier_followups.py`, `tests/test_planner_hub.py`: **65 aprovados, 0 falhas**, 1 ignorado (`test_daily_limit_holds_under_concurrent_requests` exige PostgreSQL via `PRM_TEST_POSTGRES_URL`).
  - `tests/test_supplier_followups.py::test_waiting_reply_creates_single_followup_and_reply_completes` estabilizado para não depender da duração da suíte completa.
  - Migrações `0028` → `0029` → `0030` validadas (upgrade, conferência coluna a coluna com `INTELLIGENCE_MODELS` e downgrade limpo).
- **Homologação real Fase 1:** 14/14 verificações aprovadas com `claude-haiku-5-5` em `prm-kaue`.
- **Suíte completa preexistente:** mantém apenas as 14 falhas documentadas anteriormente fora do escopo do PRM Intelligence (títulos antigos de dashboard, `/cards`, CSS de sistema, parser que grava em `/src` somente leitura, migração 0015 isolada).

---

## 13. Próximos passos

1. **Validação real do Microsoft Graph (usuário):** testar o botão **Conectar Microsoft** em `https://192.168.0.199` com a conta Outlook pessoal; caso o Entra ID recuse `https://192.168.0.199/...`, aplicar a solução de subdomínio DNS + TLS descrita na seção 5.4.
2. **Testar ferramentas Outlook e Calendário no ambiente real:** listar/ler/responder e-mails, disponibilidade, agendar reunião no Planner + Outlook e remarcar/cancelar.
3. **Subir e testar o n8n interno (após autorização):** preencher `.env.n8n`, subir `docker/compose.n8n.yaml`, gerar tokens com `scripts/intelligence_service_token.py`, importar os 6 workflows, ativar `PRM_INTELLIGENCE_AUTOMATION_ENABLED=true` e testar um workflow por vez mantendo comunicações externas desligadas.
4. **Migração Microsoft para tenant corporativo e Teams automático:** quando autorizado pela empresa, migrar o app para o tenant corporativo, habilitar links do Teams nas reuniões e conceder permissões/política de transcrições.
5. **WhatsApp Business:** após verificação empresarial na Meta e autorização do número, implementar webhook + ferramentas de leitura/rascunho com confirmação.
6. **Otimização contínua:** monitorar `/api/v1/intelligence/usage` e cache de prompt para manter custo médio próximo de US$ 0,001/pergunta.
