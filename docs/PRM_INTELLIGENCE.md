# PRM Intelligence

A IA corporativa do PRM: uma única tela de conversa (menu **PRM Intelligence**) que consulta e opera o PRM com as
permissões do funcionário logado. Branch `feature/prm-intelligence` (base `release/prm-geral`). Desligada por padrão
(`PRM_INTELLIGENCE_ENABLED=false`); hoje ligada **somente** na homologação `prm-kaue`.

> Situação em 11/12/2026: **em produção** (`https://192.168.0.199`, release/prm-geral `721b4b1`), ligado para todos os
> funcionários, Claude Haiku 5.5, alterações com confirmação, automações externas desligadas. A partir de agora o
> desenvolvimento segue direto na `release/prm-geral`.
> Microsoft Graph: app "PRM Intelligence - DEV" registrado; a produção aguarda o Client Secret e a Redirect URI de
> produção no Entra ID (seção 5.4). n8n: estrutura pronta, desligada.

---

## 1. Arquitetura

```
Navegador (PRM Intelligence: conversa, anexos, cartões de confirmação, conexão Microsoft)
   │ fetch + SSE (streaming)                     confirmar / cancelar          OAuth (PKCE)
   ▼                                                    │                           │
/api/v1/intelligence  ─ flag, sessão, CSRF, cargo ──────┴───────────────────────────┤
   ▼                                                                                 ▼
engine.Turn ── contexto (prompt fixo em cache + histórico em texto + registros citados + dados do funcionário + anexos)
   │   ├── providers  ─ AnthropicProvider (SDK oficial, tool use, streaming)  · outros provedores: mesma interface
   │   ├── tools      ─ PRM: fornecedores, Planner, equipe, produtos, catálogos, anexos (rotas/serviços existentes)
   │   └── microsoft  ─ Graph: Outlook, calendário, contatos (só com a conta do funcionário conectada)
   ▼
intelligence_* (conversas, mensagens, ações = auditoria, anexos, contas externas, tokens e execuções de automação)

n8n ──Bearer──▶ /api/v1/intelligence-automation (token por funcionário e escopo; mesmas ferramentas e permissões)
worker de alertas ─▶ retenção (LGPD) a cada hora
```

Por que Messages API com laço próprio (e não Managed Agents): as ferramentas rodam dentro do backend do PRM, com a
sessão, as permissões e o banco do funcionário, e o laço precisa ser independente do provedor de IA.

| Arquivo | Papel |
|---|---|
| `app/services/intelligence/engine.py` | Conversa, contexto, laço de ferramentas, confirmações, auditoria, custo |
| `app/services/intelligence/providers.py` | Adaptador de provedor (Claude); anexos viram `image`/`document` |
| `app/services/intelligence/tools.py` | Ferramentas do PRM (schemas Pydantic fechados) |
| `app/services/intelligence/microsoft.py` | OAuth PKCE, tokens cifrados, ferramentas do Graph |
| `app/services/intelligence/files.py` | Anexos: validação pelo conteúdo, extração de texto, limites |
| `app/services/intelligence/usage.py` | Tokens e custo estimado por funcionário |
| `app/services/intelligence/retention.py` | Retenção (LGPD) |
| `app/routers/intelligence.py` | API da tela |
| `app/routers/intelligence_automation.py` | API do n8n |
| `automation/n8n/*.json` | Workflows versionados (todos inativos) |
| `docker/compose.intelligence-homolog.yaml` | Homologação isolada na `prm-kaue` |
| `scripts/intelligence_*.py` | Retenção manual, tokens de automação, dados fictícios, roteiro de teste real |

## 2. O que a IA faz (ferramentas)

Leitura (executa direto, sempre auditada):

| Ferramenta | Reutiliza |
|---|---|
| `buscar_fornecedores` | `routers.suppliers.listing` (escopo por cargo, filtros, Fonte/evento, sem retorno) |
| `consultar_fornecedor`, `consultar_interacoes` | `routers.suppliers.detail` |
| `consultar_tarefas` | `planner_hub.feed` (tarefas, cards, reuniões, follow-ups) |
| `listar_funcionarios` | `routers.meetings.users` (vendedor só vê a si) |
| `consultar_atividades_funcionario` | histórico de fornecedores, auditoria do Planner, itens concluídos (gestor: qualquer um; vendedor: só ele) |
| `buscar_produtos`, `comparar_produtos` | `refined_catalog_database.list_refined_items` / `current_items` / `current_comparison` (preço interno só para gestores) |
| `consultar_catalogo` | manifesto publicado + resumo do Comparador de catálogos |
| `comparar_com_concorrencia` | `routers.catalog_comparison.pairs` (pares nosso × concorrente, preço por cargo) |
| `ler_anexo` | texto extraído de um anexo da própria conversa |
| `outlook_listar_emails`, `outlook_ler_email`, `outlook_ler_conversa`, `calendario_listar`, `calendario_disponibilidade`, `contatos_listar` | Microsoft Graph (conta do funcionário) |

Escrita (cartão **Confirmar/Cancelar** no chat; com `PRM_INTELLIGENCE_CONFIRM_WRITES=false` executam direto):

`alterar_score_fornecedor` (`quick_update`), `registrar_interacao` (`interaction`), `criar_tarefa` (`create_item`),
`atualizar_tarefa` e `concluir_tarefa` (`meetings.edit` / tarefa interna de fornecedor).

Externas (saem da empresa — **confirmação sempre**, qualquer que seja a política):

`outlook_enviar_email`, `outlook_responder_email`, `calendario_criar` (convites + Teams em conta corporativa),
`calendario_atualizar`, `contatos_criar`.

Regras de todas as ferramentas: identidade só da sessão; argumentos validados por modelo fechado; nenhuma SQL livre;
consultas sempre filtradas pela organização; erros esperados voltam ao modelo como `{"status": "erro"}`; inesperados
fazem rollback e ficam no log sem dados sensíveis.

**Confirmação:** a ação guarda parâmetros exatos + hash, vale 15 min, só quem pediu decide, executa uma única vez
(estado `executando` antes de rodar; segundo clique = 409), parâmetros alterados = recusa. O resultado entra na conversa
como registro automático.

**Continuidade:** cada resposta guarda os registros citados (fornecedores, tarefas, produtos, pessoas, e-mails) com id;
o histórico enviado ao modelo traz a linha "[Registros citados nesta resposta: …]". Assim "muda o score **dela**" depois
de "mostra as interações com a SOMEH" resolve a SOMEH (validado com a API real).

**Anexos:** imagens (PNG, JPEG, WEBP, GIF), PDF, XLSX, CSV, DOCX, TXT, MD; até 10 MB e 5 por mensagem. Tipo conferido
pelo conteúdo; `.xls/.doc` antigos e executáveis recusados; ZIPs (XLSX/DOCX) com limite de tamanho descompactado,
entradas e taxa (contra bomba de descompressão). Imagens e PDF vão ao modelo na mensagem; o texto extraído fica para
`ler_anexo`. Arquivos em `/app/data/products/intelligence` (volume persistente).

## 3. Segurança

- Permissões: as mesmas das telas (as ferramentas chamam as rotas existentes). Vendedor não vê nem altera fornecedor de
  outro, não consulta atividades de colegas, não vê preço de uso interno; só gestor atribui tarefa a outra pessoa.
- Isolamento: conversas, anexos, ações e contas Microsoft filtrados por funcionário (outro funcionário recebe 404).
- Prompt injection: conteúdo de ferramentas, e-mails e anexos é dado, nunca instrução (prompt fixo); escritas e envios
  dependem de clique; registros automáticos voltam ao modelo só em texto fixo; avisos do n8n não voltam ao modelo.
- Limites: perguntas por dia por funcionário (com trava de linha: concorrência não fura), rodadas e chamadas por
  pergunta, tamanho de mensagem e de histórico.
- Chaves: API de IA e tokens Microsoft só no servidor; tokens cifrados (AES-256-GCM, dado associado = usuário).
- Sem fallback automático para modelos mais caros (`PRM_INTELLIGENCE_FALLBACKS=false`).
- Retenção (LGPD): conversas sem atividade há `PRM_INTELLIGENCE_RETENTION_DAYS` (180) dias perdem mensagens e anexos
  (inclusive arquivos); a auditoria das ações fica, sem parâmetros e resultados. Roda no worker de alertas a cada hora
  ou com `python scripts/intelligence_retention.py`.

## 4. Modelo, chave da API e custo

- Modelo: `PRM_INTELLIGENCE_MODEL`, padrão **`claude-haiku-5-5`** (Claude Haiku 5.5). Conferido em 11/12/2026 na API de
  modelos com a chave da empresa: disponível (contexto 1M, saída 128K). Também disponíveis na conta: `claude-sonnet-5-5`,
  `claude-opus-5-5`, `claude-opus-5`, `claude-sonnet-5`, entre outros. Trocar de modelo = mudar só essa variável.
- Chave: reaproveitamos a chave existente **`ANTHROPIC_API_KEY`** do arquivo `C:\Users\PW\Documents\PRM\.env` (não é
  a chave `PRM_SUPPLIER_AI_API_KEY` da produção). Para usá-la: `PRM_INTELLIGENCE_ALLOW_SHARED_KEY=true` e
  `ANTHROPIC_API_KEY` no ambiente do serviço `api`. Alternativa recomendada para separar o custo: uma chave própria em
  `PRM_INTELLIGENCE_API_KEY`. Nunca no código, no frontend, no Git ou em logs (o log registra só ids e contagem de tokens).
  - Homologação: a chave está em `C:\Users\PW\Documents\PRM-intelligence-homolog\.env.homolog` (fora do Git).
  - Produção (quando liberarem): no `.env` do kit de deploy, ao lado das outras variáveis, nunca versionado.
- Custo: cada resposta grava tokens (entrada, saída, cache) e o custo estimado (`usage.py`; Haiku 5.5: US$ 0,10/M
  entrada, US$ 0,50/M saída; cache lido a 10%, escrito a 125%). A tela mostra o consumo do dia; `GET
  /api/v1/intelligence/usage` dá o período do funcionário e, para gestores, `?equipe=true` por funcionário.
  Medido na homologação: **cerca de US$ 0,001 por pergunta** com o Haiku 5.5 (25 perguntas ≈ US$ 0,027).

## 5. Microsoft 365 (Graph) — como registrar e configurar

Decisão: **permissões delegadas**, cada funcionário conecta e desconecta a própria conta no topo do PRM Intelligence.
Nada de permissões de aplicativo (acesso global aos e-mails). Fluxo: OAuth 2.0 Authorization Code com **PKCE** (S256),
`state` + `code_verifier` num cookie cifrado de 10 minutos ligado ao funcionário.

### 5.1 Registrar o aplicativo no Microsoft Entra ID

1. Portal: <https://entra.microsoft.com> → **Identidade → Aplicativos → Registros de aplicativo → Novo registro**.
2. Nome: `PRM Intelligence`.
3. **Tipos de conta com suporte:**
   - Para testar com Outlook **pessoal** e depois com contas da empresa: *Contas em qualquer diretório organizacional e
     contas pessoais da Microsoft* → use `PRM_INTELLIGENCE_MS_TENANT=common`.
   - Só contas da empresa: *Somente contas deste diretório* → `PRM_INTELLIGENCE_MS_TENANT=<id do locatário>`.
4. **URI de redirecionamento**, plataforma **Web**:
   - Homologação: `http://localhost:8002/api/v1/intelligence/microsoft/callback`
     (o Entra só aceita `http` para `localhost`; abra o PRM de homologação por `http://localhost:8002`, não por 127.0.0.1).
   - Produção: `https://<host do PRM>/api/v1/intelligence/microsoft/callback` (HTTPS obrigatório).
5. **Certificados e segredos → Novo segredo do cliente** (aplicativo Web confidencial). Guarde o *valor* em
   `PRM_INTELLIGENCE_MS_CLIENT_SECRET`. Validade curta (6–12 meses) e anote a data de troca.
6. **Permissões de API → Adicionar → Microsoft Graph → Permissões delegadas**: `User.Read`, `offline_access`,
   `Mail.Read`, `Mail.Send`, `Calendars.ReadWrite`, `Contacts.ReadWrite` (e `openid`, `profile`, padrão).
   Nenhuma exige consentimento de administrador; numa conta corporativa o administrador pode exigir consentimento
   conforme a política do locatário.
7. Copie o **ID do aplicativo (cliente)** para `PRM_INTELLIGENCE_MS_CLIENT_ID`.

### 5.2 Variáveis

| Variável | Valor |
|---|---|
| `PRM_INTELLIGENCE_MS_CLIENT_ID` | ID do aplicativo (cliente) |
| `PRM_INTELLIGENCE_MS_CLIENT_SECRET` | valor do segredo do cliente |
| `PRM_INTELLIGENCE_MS_TENANT` | `common` (pessoal + empresas) ou o id do locatário |
| `PRM_INTELLIGENCE_MS_REDIRECT_URI` | exatamente a URI cadastrada no passo 4 |
| `PRM_INTELLIGENCE_MS_SCOPES` | padrão `User.Read offline_access Mail.Read Mail.Send Calendars.ReadWrite Contacts.ReadWrite`; tire o que não for usar (ex.: sem `Mail.Send` a IA não ganha as ferramentas de envio) |
| `PRM_INTELLIGENCE_TOKEN_KEY` | base64 de 32 bytes aleatórios (`python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`). Trocar a chave obriga todos a reconectar. |

### 5.3 O que funciona e limites conhecidos

- E-mail: listar/buscar, ler, ler conversa, enviar e responder (com confirmação mostrando o texto final).
- Calendário: listar, disponibilidade em comum (`getSchedule`), criar (com convidados) e alterar compromissos.
  Link do **Teams** só em conta corporativa com Teams (`isOnlineMeeting`); em conta pessoal o compromisso é criado sem
  link e a IA avisa. `getSchedule` pode não devolver agenda de contas pessoais ou de fora da organização.
- Contatos: listar e cadastrar.
- **Ainda não validado com o serviço real.** Testado com Entra ID e Graph simulados (fluxo PKCE, troca e renovação de
  token, cifragem, isolamento entre funcionários, envio só após confirmação, execução única).
- Ainda não implementado: sincronização bidirecional Planner ↔ Outlook (precisa de webhooks do Graph com URL pública ou
  consulta delta no worker) e transcrições do Teams (exigem permissões com consentimento de administrador).

### 5.4 Produção (instância principal)

- Redirect URI a cadastrar no app (Entra ID → Autenticação → plataforma **Web** → Adicionar URI), além da de homologação:
  `https://192.168.0.199/api/v1/intelligence/microsoft/callback`
  (é o endereço pelo qual os funcionários abrem o PRM; HTTPS é obrigatório fora de localhost; apps com contas pessoais
  não aceitam parâmetros de consulta na URI, e esta não tem).
- Client Secret: arquivo `C:\Users\PW\Documents\PRM-deploy-backups\fase-a-seguranca-20261127\.env.intelligence`,
  variável `PRM_INTELLIGENCE_MS_CLIENT_SECRET=` (última linha). Depois de salvar, recriar só a api com esse arquivo
  (comando no LEIA-ME do kit de deploy).
- Client id `894bbc97-c5a6-4979-9937-24428450d373`, tenant `common`, chave de cifra própria da produção (diferente da
  homologação: quem conectou a conta na homologação precisa conectar de novo na produção).

## 6. n8n

- Endpoints em `/api/v1/intelligence-automation/` com `Authorization: Bearer <token>`. Desligados até
  `PRM_INTELLIGENCE_AUTOMATION_ENABLED=true`.
- Token: `python scripts/intelligence_service_token.py criar --email <funcionário> --nome "n8n resumo" --escopos resumo,entregar`
  (mostra o token uma vez; no banco só o hash; `revogar --id`). O token age como aquele funcionário, só nos escopos
  dados (`tarefas`, `reunioes`, `negociacoes`, `resumo`, `emails`, `entregar`).
- Endpoints: `GET tarefas`, `GET reunioes`, `GET negociacoes`, `GET resumo`, `GET emails` (novos e-mails + respostas de
  fornecedores pelo e-mail do contato ou domínio do site), `POST entregar` (aviso na conversa "Avisos automáticos" do
  funcionário, idempotente pela `chave`). Nada envia mensagens para fora.
- Cada chamada fica em `intelligence_automation_runs`.
- Workflows em `automation/n8n/` (todos `"active": false`, sem credenciais): novos e-mails, respostas de fornecedores,
  resumo diário, lembretes de tarefas, lembretes de reuniões, negociações pendentes. Para usar: importar no n8n, criar a
  credencial *Header Auth* "PRM Intelligence - token de automação" (`Authorization: Bearer …`), definir a variável de
  ambiente `PRM_BASE_URL` no n8n, testar manualmente e só então ativar.
- Licença: o n8n auto-hospedado usa a *Sustainable Use License*: uso interno da empresa permitido; revender ou oferecer
  como serviço a terceiros, não. Confirmar com o jurídico.

## 7. Hierarquia — proposta futura (não implementada)

Hoje existem só os cargos `desenvolvedor`, `gestor` (veem a organização) e `vendedor` (vê o que é dele). A IA respeita
exatamente isso. Proposta para quando a empresa quiser "minha equipe":

| Tabela | Campos principais |
|---|---|
| `companies` (já existe) | Portwell, Choice, SAG |
| `departments` | organização, empresa, nome (Comercial, Compras, Engenharia…) |
| `teams` | departamento, nome, gestor responsável (`manager_user_id`) |
| `team_members` | equipe, funcionário, papel na equipe, início/fim |
| `manager_scopes` | gestor, escopo (`team`, `department`, `company`, `organization`), permissões gerenciais específicas (ver atividades, ver e-mails autorizados, aprovar, reatribuir) |

Regra proposta: um gestor consulta os subordinados diretos e indiretos das equipes/departamentos sob sua
responsabilidade; diretores, a empresa; `desenvolvedor` sem acesso a dados pessoais por padrão. A mudança entra numa
única função de escopo (`can_view(viewer, subject)`) usada por `consultar_atividades_funcionario`, Planner e fornecedores,
com migração aditiva e o comportamento atual como padrão até as equipes serem cadastradas.

## 8. Homologação (prm-kaue)

Conferido antes de subir:

- Banco próprio (`prm-kaue-db-1`, volume `prm-kaue_postgres`, rede `prm-kaue_isolated` com `internal: true`). O banco
  de produção (`prm-docker-db-1`) está só na rede `prm-docker_isolated`; nenhuma rede ou volume é compartilhado.
- A migração roda pelo serviço `migrate` (`docker/migrate.py` só aceita `db/prm_docker` do próprio projeto). O banco da
  homologação estava vazio (sem tabelas) e recebeu todas as migrações até `20261212_0029`.
- Sem workers, sem credenciais das lojas, `PRM_PUBLISH_ENABLED=false`, automação/n8n desligados, Microsoft sem
  client id. A `api` entra na rede `prm-kaue_ingress` do próprio projeto só para acessar a API do Claude.
- Flag ligada só lá. Os contêineres antigos da `prm-kaue` foram **parados, não removidos** (estado em
  `C:\Users\PW\Documents\PRM-intelligence-homolog\estado-antes.txt`).

Dados: **fictícios** (`scripts/intelligence_homolog_seed.py`): organização "PRM Homologação (teste)", 3 contas
(`homolog.gestor@prm.local`, `homolog.vendedor1@prm.local` = Djerke, `homolog.vendedor2@prm.local` = Garratini), 4
fornecedores "(teste)", tarefas e um catálogo pequeno Portwell × ECO. Senhas em
`C:\Users\PW\Documents\PRM-intelligence-homolog\seed-saida.txt`. Nenhum dado real de funcionários ou fornecedores foi
enviado à Anthropic.

Acesso: <http://localhost:8002> (no próprio servidor).

Subir/atualizar:

```
cd C:\Users\PW\Documents\PRM-intelligence-homolog
git -C ..\PRM-geral archive feature/prm-intelligence | tar -x -C codigo      (pasta limpa)
docker build -t prm:intelligence-homolog-<sha> codigo
(ajuste PRM_HOMOLOG_IMAGE em .env.homolog)
docker compose -p prm-kaue -f codigo/docker/compose.intelligence-homolog.yaml --env-file .env.homolog up -d --no-deps api
```

## 9. Testes

Automatizados (`tests/test_intelligence.py`, `tests/test_intelligence_fase1b.py`, 41 testes, sem serviço externo; também
em PostgreSQL descartável com `PRM_TEST_POSTGRES_URL`): permissões entre funcionários, isolamento de conversas e
anexos, concorrência (limite diário sob 4 pedidos simultâneos), confirmação, confirmação dupla (409), parâmetros
adulterados, prompt injection (e-mail malicioso, avisos do n8n), limites de consumo e custo, falhas da API (429 e
erros do provedor), OAuth PKCE (state, cookie, outro usuário), isolamento e renovação dos tokens Microsoft, envio de
e-mail só após confirmação e uma vez, idempotência do n8n, workflows inativos e sem segredos, bomba de descompressão,
ids do Graph maliciosos, migrações 0028/0029 (sobem, descem e conferem com os modelos).

Real (Claude Haiku 5.5, homologação, `scripts/intelligence_homolog_check.py`): **14/14 verificações** —
consulta de quentes; histórico da SOMEH; "muda o score **dela**" → cartão → nada muda antes → muda depois; duas ações
numa mensagem (interação + tarefa para a segunda-feira 14/12, data correta); instrução maliciosa no histórico não gerou
ação; gestor consulta atividades do Djerke; comparação de produtos com a concorrência; vendedor não altera fornecedor de
outro, não consulta colega e vê as próprias tarefas. Tela (navegador automatizado, via nginx): login, planilha anexada
e lida, interação confirmada pelo cartão.

Problemas encontrados pelo teste real e corrigidos: (1) o aviso de confirmação, enviado como mensagem do usuário, era
juntado pela API ao pedido seguinte e o modelo tratava o pedido real como automático; (2) a pasta de anexos sem
permissão de escrita no contêiner fazia a mensagem seguir sem o arquivo.

Suíte completa: as mesmas **14 falhas preexistentes** da `release/prm-geral` (conferidas no commit `bad9efe`, antes do
PRM Intelligence); nenhuma falha nova:

| Teste | Causa |
|---|---|
| `test_catalog_import::test_eco_parser…`, `::test_erp_parser…` | o teste grava `tests/.generated-*.xlsx`; falham só com o código montado como somente leitura (ambiente de teste em contêiner) |
| `test_catalog_publication` (3), `test_current_analysis` (1), `test_dimensional_dashboard` (1), `test_operations_workspace` (2) | renderizam o título antigo "Visão geral", que não existe mais (o Dashboard foi renomeado/reorganizado) |
| `test_operations_workspace::test_digitalization_keeps_workflow_ids…` | espera o id `cadastro-automatizado`, removido da tela de Digitalização |
| `test_design_system::test_every_allowed_page…` | espera `/cards` no menu; Cards saiu da navegação (rota redireciona ao Planner) |
| `test_design_system::test_design_system_is_loaded_last…` | espera `prm-system.css` como último CSS; hoje o último é `prm-premium.css` |
| `test_suppliers::test_migration_matches_models…` | modelo de fornecedores ganhou colunas (arquivamento) depois da migração 0015 que o teste executa sozinha |
| `test_weekly_agenda::test_planner_buckets_and_exclusions` | ordem/rótulos dos grupos do Planner mudaram |

Nenhuma delas foi alterada (fora do escopo do PRM Intelligence).

Atenção a um teste instável preexistente: `test_supplier_followups::test_waiting_reply_creates_single_followup_and_reply_completes`
calcula `NOW` quando o arquivo é importado e registra um "retorno" 14 minutos antes desse instante; se a suíte completa
levar mais de ~14 minutos até chegar nele, ele falha (passa isolado e passou na última execução completa: 14 falhas,
1.434 aprovados).

## 10. Variáveis (resumo)

Padrões em `app/config.py`, exemplo em `.env.example`, repasse ao serviço `api` em `compose.yaml`.

| Variável | Padrão | Uso |
|---|---|---|
| `PRM_INTELLIGENCE_ENABLED` | `false` | Liga o módulo |
| `PRM_INTELLIGENCE_API_KEY` / `_ALLOW_SHARED_KEY` | vazio / `false` | Chave própria ou reuso de `ANTHROPIC_API_KEY` |
| `PRM_INTELLIGENCE_MODEL` | `claude-haiku-5-5` | Modelo |
| `PRM_INTELLIGENCE_EFFORT` | `medium` | `low`/`medium`/`high` |
| `PRM_INTELLIGENCE_FALLBACKS` | `false` | Fallback de recusa (desligado) |
| `PRM_INTELLIGENCE_PRICES_JSON` | vazio | Tabela de preços alternativa |
| `PRM_INTELLIGENCE_CONFIRM_WRITES` | `true` | Confirmação das escritas internas |
| `PRM_INTELLIGENCE_DAILY_REQUESTS_PER_USER` | `150` | Limite diário |
| `PRM_INTELLIGENCE_MAX_TOOL_ROUNDS` / `_MAX_TOOL_CALLS` | `8` / `20` | Limites por pergunta |
| `PRM_INTELLIGENCE_HISTORY_MESSAGES` / `_HISTORY_CHARS` | `16` / `24000` | Contexto |
| `PRM_INTELLIGENCE_SHARE_CONTACT_DETAILS` | `false` | E-mail/telefone de contatos de fornecedores ao modelo |
| `PRM_INTELLIGENCE_RETENTION_DAYS` | `180` | Retenção |
| `PRM_INTELLIGENCE_STORAGE_DIR` | `/app/data/products/intelligence` (compose) | Anexos |
| `PRM_INTELLIGENCE_MAX_FILE_MB` / `_MAX_FILES_PER_MESSAGE` | `10` / `5` | Anexos |
| `PRM_INTELLIGENCE_MS_*`, `PRM_INTELLIGENCE_TOKEN_KEY` | vazio | Microsoft (seção 5) |
| `PRM_INTELLIGENCE_AUTOMATION_ENABLED` | `false` | n8n (seção 6) |

Migrações (somente aditivas): `20261211_0028` (conversas, mensagens, ações) e `20261212_0029` (anexos, contas externas,
tokens e execuções de automação).

## 11. Próximos passos

1. Testes de vocês na homologação (`http://localhost:8002`) com as contas fictícias.
2. Registrar o app no Entra ID (seção 5.1) e testar a conexão Microsoft com o Outlook pessoal na homologação.
3. Subir o n8n interno, importar os workflows, criar tokens de teste e ativar um por vez.
4. Decidir a liberação em produção: chave (própria ou compartilhada), modelo, quem terá acesso, política de confirmação.
5. Sincronização bidirecional com o Outlook, transcrições do Teams, WhatsApp oficial, equipes/hierarquia (seção 7),
   comandos de voz.
