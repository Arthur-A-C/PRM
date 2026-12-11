# PRM Intelligence

A IA corporativa do PRM. Ela opera o próprio sistema, sempre com as permissões do funcionário logado. Tudo acontece numa única tela de conversa: o menu **PRM Intelligence**.

Situação em 11/12/2026:

- **Fase 1 (núcleo): implementada na branch `feature/prm-intelligence`.** Fica desligada por padrão (`PRM_INTELLIGENCE_ENABLED=false`).
- Fases 2 a 5: planejadas neste documento. Nenhuma conexão externa foi simulada.

---

## 1. Arquitetura atual identificada

| Camada | O que existe hoje |
|---|---|
| Backend | Python 3.14, FastAPI, SQLAlchemy 2, Alembic (migrações aditivas `migrations/versions/AAAAMMDD_NNNN_*.py`), Pydantic Settings (prefixo `PRM_`) |
| Banco | PostgreSQL 18; nos testes, SQLite em memória |
| Frontend | Templates Jinja (`app/templates/shell.html` + parciais `_*.html`), JavaScript puro por página (`app/static/js`), design system com tokens `--cc-*` e temas claro/escuro (`prm-system.css`, `prm-premium.css`) |
| Execução | Docker Compose (`compose.yaml`) com `api`, workers (`alerts`, `datasheets`, `radar`, `registration`, `removal`), `db` e gateway Caddy (HTTPS) |
| Autenticação | Sessão por cookie e CSRF (`X-CSRF-Token`) em toda escrita; 2FA TOTP opcional (`docs/SEGURANCA_2FA.md`); `get_current_auth`, `require_module_access` |
| Cargos | Só três: `desenvolvedor`, `gestor`, `vendedor` (`app/services/access.py`). Gestor e desenvolvedor veem a organização inteira; vendedor vê apenas o que é dele. **Não existem setores, equipes nem vínculo chefe → subordinado.** |
| Fornecedores | `suppliers`, `supplier_contacts`, `supplier_interactions` (histórico/auditoria com `actor_id` e `event`), `supplier_tasks`, `supplier_documents`; regras em `app/routers/suppliers.py` e `app/services/suppliers.py`. Score: quente/morno/frio/congelando. Etapas: `STAGES`. Ficha comercial em `data.commercial` (`supplier_profile.py`) |
| Planner | `activities` (tarefas, cards, reuniões), `activity_audits`, `activity_alerts`; criação em `planner_hub.create_item`, permissão em `meeting_activities.activity_query`, agenda unificada em `planner_hub.feed` |
| Produtos e catálogos | Base refinada (`refined_catalog_*`), Comparador de catálogos (`cmp_*`), Radar (`radar_*`), Web Scraping (`commercial_flow`) |
| IA existente | SDK oficial `anthropic==1.8.0` em datasheets, reuniões, pauta semanal e "Preencher com IA" de fornecedores, cada uma com chave e modelo próprios |
| Notificações | Central de notificações (`notifications.py`) e alertas do Planner (worker `alerts`) |
| Criptografia | AES-GCM com chaves em Docker secret (`mfa_crypto.py`), reutilizável para tokens OAuth |

## 2. Arquitetura proposta

```
Navegador (menu PRM Intelligence, uma única tela)
   │  fetch + SSE (streaming)                           confirmar / cancelar ação
   ▼                                                            │
/api/v1/intelligence  (app/routers/intelligence.py, flag, CSRF, cargo)
   ▼
engine.Turn ── contexto (prompt fixo em cache + histórico em texto + dados do funcionário)
   │   ├── providers.make_provider() ─ AnthropicProvider (Claude, tool use, streaming)
   │   │                               └ outros provedores: mesma interface (OpenAI, Gemini, local)
   │   └── tools.registry() ─ ferramentas tipadas → rotas/serviços já existentes do PRM
   ▼
intelligence_conversations · intelligence_messages · intelligence_actions (auditoria)
```

**Por que Messages API com laço próprio, e não Managed Agents:** as ferramentas precisam rodar dentro do backend do PRM, com a sessão, as permissões e o banco do funcionário. Além disso, o laço precisa ser independente do provedor. A Anthropic hospedaria apenas o modelo; o laço, as ferramentas e os dados ficam no servidor da empresa.

Componentes implementados:

- **Serviço de conversas** (`engine.py`): conversas individuais, título automático e arquivamento.
- **Adaptador de provedores** (`providers.py`): interface `Provider` / `ProviderSession`.
  - Implementação Claude com prompt fixo em cache, `thinking: adaptive`, `effort` configurável, fallback automático do servidor em caso de recusa, streaming e tratamento de erros por tipo.
- **Orquestrador e executor de ferramentas** (`engine.Turn`): rodadas modelo → ferramentas, com limites de rodadas, de chamadas, de mensagens por dia e de tamanho.
- **Contexto e memória**:
  - O histórico vai como texto (últimas N mensagens, limitado por caracteres); os blocos internos das ferramentas não são reenviados.
  - Os dados do funcionário (nome, cargo, organização, data de hoje, quantidade de fornecedores sob responsabilidade) vêm da sessão.
- **Permissões**: cada ferramenta chama a mesma rota ou serviço usado pela tela, portanto vale a mesma regra. Exemplos: vendedor só vê os fornecedores dele; só gestor atribui tarefa a outra pessoa.
- **Auditoria**:
  - Toda chamada de ferramenta, de leitura ou de escrita, vira uma linha em `intelligence_actions` com quem pediu, ferramenta, parâmetros, hash, situação, resultado ou erro e horários.
  - As alterações também entram no histórico já existente (`supplier_interactions`, `activity_audits`) com o funcionário como autor, e os valores anterior e posterior aparecem, por exemplo, em `score_changed`.

## 3. Funcionalidades existentes reutilizadas

| Ferramenta | Reutiliza |
|---|---|
| `buscar_fornecedores` | `routers.suppliers.listing` (filtros, escopo por cargo, inclusive o filtro por Fonte/evento) |
| `consultar_fornecedor`, `consultar_interacoes` | `routers.suppliers.detail` (contatos, tarefas, documentos, histórico, itens do Planner) |
| `alterar_score_fornecedor` | `routers.suppliers.quick_update` (validação de score, auditoria `score_changed`, follow-ups) |
| `registrar_interacao` | `routers.suppliers.interaction` (`InteractionInput`, `last_interaction`, follow-ups) |
| `criar_tarefa` | `routers.meetings.create_item` / `planner_hub.create_item` (tarefa publicada, alerta ao responsável, vínculo com fornecedor) |
| `consultar_tarefas` | `planner_hub.feed` (tarefas, cards, reuniões e follow-ups, com a visibilidade do Planner) |
| `listar_funcionarios` | `routers.meetings.users` (vendedor só vê a si mesmo) |
| `consultar_atividades_funcionario` | Consultas fixas, filtradas pela organização, em `supplier_interactions`, `activity_audits` e `activities.completed_at` |

O PRM não foi duplicado: nenhuma regra de negócio foi reescrita nas ferramentas.

## 4. Estrutura das ferramentas

Cada ferramenta (`app/services/intelligence/tools.py`) declara:

- **nome e descrição para o modelo**;
- **schema**: um modelo Pydantic fechado (`extra="forbid"`) que gera o JSON Schema enviado ao modelo e também valida a entrada;
- **`risk`**: `read` ou `write`;
- **`preview`** (só escrita): monta o texto do cartão de confirmação e já verifica o acesso;
- **`run`**: executa e devolve um resultado estruturado, com `link` para o registro original no PRM.

Outras regras:

- **Erros:** os erros esperados (`ToolError`, `HTTPException` das rotas, validação) voltam ao modelo como `{"status": "erro", "erro": ...}`. Um erro inesperado faz rollback e é registrado no log sem dados sensíveis.
- **Identidade:** vem sempre da sessão. Nenhuma ferramenta aceita "quem sou eu" como parâmetro.
- **Acesso ao banco:** não há SQL livre nem consulta fora da organização do funcionário.

**Confirmação de operações** (`PRM_INTELLIGENCE_CONFIRM_WRITES=true`, padrão):

1. Uma ferramenta de escrita não executa; ela cria a ação `aguardando_confirmacao`. A ação guarda os parâmetros exatos e o hash deles, e expira em 15 minutos.
2. O chat mostra um cartão com **Confirmar** e **Cancelar**.
3. Só quem pediu pode decidir. O PRM executa os parâmetros gravados, uma única vez: a ação passa para `executando` antes de rodar, então um segundo clique recebe 409. Se os parâmetros tiverem sido alterados, a confirmação é recusada.
4. O resultado entra na conversa como "Registro automático do PRM".

Com `false`, as escritas internas simples (as três atuais) executam direto. O cartão continua aparecendo, já como "executada".

**Proteção contra prompt injection:**

- O prompt fixo declara que o conteúdo vindo das ferramentas (fichas, históricos, textos de fornecedores) é dado, não instrução.
- Os registros do sistema chegam marcados como tal.
- As escritas dependem do clique do funcionário.
- Os links na resposta só são renderizados para caminhos internos (`/…`). O texto da IA é montado como DOM, nunca com `innerHTML`.

**Dados enviados ao provedor externo:**

- Vão: nome e cargo do funcionário, e os registros que as ferramentas retornarem.
- Por padrão, e-mail, telefone e WhatsApp dos contatos de fornecedores não vão (`PRM_INTELLIGENCE_SHARE_CONTACT_DETAILS=false`).
- Nunca vão: senhas, 2FA, tokens e chaves.

## 5. Alterações no banco

A migração `20261211_0028_prm_intelligence` é **somente aditiva**: cria três tabelas novas e não altera nada que já existe. O downgrade remove só essas tabelas.

| Tabela | Conteúdo |
|---|---|
| `intelligence_conversations` | organização, funcionário, título, arquivada em |
| `intelligence_messages` | conversa, funcionário, sequência, papel (`user`, `assistant`, `event`), texto e `data`. O campo `data` guarda as ações, o uso de tokens, o modelo e os erros. |
| `intelligence_actions` | trilha de auditoria: ferramenta, risco, situação, parâmetros, hash, resumo, resultado, erro, expiração e decisão |

Próximas fases (ainda não criadas):

- `intelligence_memories`: memória persistente separada por pessoal, trabalho e corporativa.
- `external_accounts`: tokens OAuth cifrados com AES-GCM, como em `mfa_crypto`.
- `calendar_links`: id externo do evento ↔ item do Planner.
- `automations`: rotinas recorrentes.
- `message_channels`: WhatsApp.

## 6. Integrações planejadas

### Microsoft 365 (Fase 2), via Microsoft Graph e Entra ID

- Registrar um aplicativo no Entra ID do tenant, com redirect `https://<host do PRM>/api/v1/intelligence/microsoft/callback`.
- Usar OAuth 2.0 *authorization code* com PKCE e **permissões delegadas** mínimas, para que cada funcionário vincule a própria conta:
  - `openid profile offline_access User.Read`;
  - `Mail.Read` (depois `Mail.Send`);
  - `Calendars.ReadWrite`;
  - `OnlineMeetings.ReadWrite`;
  - `Contacts.Read`;
  - `Files.Read` (OneDrive);
  - SharePoint: `Sites.Read.All`, que exige consentimento de administrador;
  - Teams: `OnlineMeetingTranscript.Read.All`, que exige consentimento de administrador e política de transcrição ativa.
- Os tokens ficam cifrados no backend; o *refresh* é feito no servidor. O PRM nunca pede a senha do funcionário.
- Na agenda, o evento é criado no calendário de quem pediu, com `isOnlineMeeting` para gerar o link do Teams e os participantes convidados. O vínculo usa o id externo do evento (`iCalUId`), o que evita duplicidade.
- Para sincronizar nos dois sentidos, usar *change notifications* do Graph (webhook) ou *delta query* periódica no worker.
- **O que falta para começar:**
  - registro do app no Entra ID, feito pelo administrador do Microsoft 365;
  - consentimento das permissões;
  - política de transcrição do Teams;
  - definição da URL pública de callback. Hoje o PRM não está exposto à internet: o callback precisa de um host alcançável pelo navegador do funcionário, e na rede interna isso basta.

### Reuniões inteligentes (Fase 3)

Com uma transcrição autorizada, gerar:

- resumo e ata;
- decisões, responsáveis, prazos, valores e condições;
- sugestões (interação, score, tarefas, e-mail de acompanhamento), todas como cartões de confirmação.

O Planner já tem um pipeline de transcrição e análise (`meeting_pipeline`), que deve ser reaproveitado.

### WhatsApp Business (Fase 4)

- Usar somente a **API oficial (WhatsApp Business Platform, Cloud API)**.
- O recurso *Coexistence* (o número continua no aplicativo do celular) depende de elegibilidade do número e da região. Isso precisa ser verificado no Meta Business Manager antes.
- Os webhooks entram no PRM, que identifica o funcionário pelo número cadastrado e usa o mesmo `engine`.
- **O que falta para começar:**
  - conta Meta Business verificada;
  - número e token de sistema;
  - templates aprovados para mensagens ativas.

### n8n (Fase 4)

- Recomendação: auto-hospedado na rede da empresa.
- O n8n chama endpoints de automação do PRM, autenticados com um token de serviço por workflow. As regras, permissões e auditoria continuam no PRM.
- Os workflows ficarão versionados em `automation/n8n/*.json`.
- **Licença:** o n8n usa a *Sustainable Use License*. O uso interno da empresa é permitido; revender ou oferecer o n8n como serviço a terceiros não é. Confirmar com o jurídico antes da instalação.

### Inteligência proativa (Fases 4 e 5)

- Rotinas recorrentes ("toda sexta, resumo das atividades do Djerke e do Garratini") ficam cadastradas em `automations` e rodam no worker `alerts` ou no n8n. Não dependem de uma conversa aberta.
- Os resumos usam as mesmas ferramentas de leitura, com a permissão de quem criou a rotina.

## 7. Dependências

- **Fase 1:** nenhuma dependência nova. Usa `anthropic==1.8.0`, FastAPI, SQLAlchemy e Pydantic, que já existem.
- **Fase 2:** `msal` (biblioteca oficial da Microsoft para OAuth) ou `httpx2` direto no Graph. Decidir na fase.
- **Fase 4:** nenhuma biblioteca obrigatória para WhatsApp (API HTTP). O n8n é um serviço separado.

## 8. Riscos

| Risco | Mitigação |
|---|---|
| A IA executar algo errado | Escrita só com confirmação (padrão). Parâmetros e acesso conferidos antes do cartão. Execução única e vinculada a quem pediu. |
| Prompt injection em dados de fornecedores e, no futuro, em e-mails | Dado ≠ instrução no prompt fixo. Escritas dependem de clique. Sem ferramentas de envio externo na Fase 1. |
| Vazamento de dados para o provedor externo | Contatos de fornecedores fora por padrão; sem credenciais; chave só no servidor; ferramentas devolvem apenas campos curados. |
| Custo | Limite diário por funcionário, limites de rodadas e de chamadas, cache do prompt fixo, histórico em texto e `effort` configurável. O uso de tokens fica gravado por resposta. |
| Hierarquia insuficiente (não há equipes nem setores) | Hoje: gestor vê a organização, vendedor vê só o próprio. Para "minha equipe", é preciso criar equipes ou setores no PRM. |
| Modelo indisponível na conta | O modelo vem de variável de ambiente. Se ele for recusado, a mensagem de erro é clara (404 do provedor). |
| Indisponibilidade do provedor | Erros tratados por tipo; a conversa e o histórico ficam salvos; as demais telas do PRM não dependem da IA. |

## 9. Etapas de implementação

1. **Fase 1, núcleo (feito):**
   - flag;
   - modelos e migração;
   - provedor Claude com streaming;
   - nove ferramentas;
   - confirmação;
   - auditoria;
   - API;
   - tela;
   - testes;
   - esta documentação.
2. **Fase 1.1:**
   - anexos (imagens e PDF enviados ao modelo; planilhas convertidas em texto);
   - ferramentas de leitura de produtos e catálogos (base refinada, Comparador, Radar);
   - `concluir_tarefa` e `atualizar_tarefa`;
   - relatório semanal;
   - expurgo pela política de retenção.
3. **Fase 2:** Microsoft 365 (OAuth, Outlook leitura e rascunho, calendário, Teams, sincronização).
4. **Fase 3:** transcrições, atas e sugestões.
5. **Fase 4:** WhatsApp oficial, n8n, automações recorrentes, monitoramento.
6. **Fase 5:**
   - memória avançada;
   - relatórios gerenciais;
   - voz;
   - outros provedores;
   - otimização de custos.

## 10. Checklist de desenvolvimento (Fase 1)

- [x] Branch `feature/prm-intelligence` a partir da `release/prm-geral`, que é a versão em produção e já contém toda a `main`
- [x] Flag `PRM_INTELLIGENCE_ENABLED` (desligada: menu, página e API respondem 404)
- [x] Migração aditiva + teste de paridade modelo ↔ migração
- [x] Provedor Claude: SDK oficial, streaming, tool use, cache, fallback de recusa, erros por tipo
- [x] Ferramentas com schema, validação, permissão (via rotas existentes), erro tratado, auditoria e retorno estruturado
- [x] Confirmação vinculada a operação, usuário, parâmetros e prazo; execução única
- [x] Conversas individuais (outro funcionário recebe 404)
- [x] Tela única: histórico, nova conversa, streaming, cartões, sugestões por cargo, links, responsiva e no tema do PRM
- [x] Testes automatizados (`tests/test_intelligence.py`, sem chamar a API externa)
- [ ] Teste real com a chave da empresa (depende de autorização e da chave)
- [ ] Anexos, produtos e catálogos, concluir tarefa (Fase 1.1)

## 11. Critérios de aceitação da Fase 1

1. Com a flag desligada, nada muda no PRM (menu, página e API ausentes).
2. Com a flag ligada e a chave configurada, um funcionário logado abre **PRM Intelligence**, conversa e vê a resposta chegando em tempo real.
3. "Quais fornecedores estão quentes?" retorna fornecedores reais, com links, dentro do escopo do cargo.
4. "Muda o score da X para quente" mostra um cartão. Nada muda até o clique em Confirmar; depois, o histórico do fornecedor mostra `Score alterado` com o funcionário como autor.
5. Uma mensagem com várias ações gera um cartão por ação, e cada uma é executada e informada separadamente.
6. "Cria uma tarefa para eu ligar para a X na segunda" cria a tarefa no Planner com a data correta e o vínculo com o fornecedor.
7. Gestor consulta as atividades de qualquer funcionário; vendedor só as próprias. Sem registros, a IA diz que não há registros.
8. Nenhuma conversa é visível para outro funcionário. Nenhuma ação é confirmada por outra pessoa.
9. Toda chamada de ferramenta fica registrada em `intelligence_actions`.

## 12. Configuração e implantação

Variáveis (padrões em `app/config.py`; exemplo em `.env.example`; repassadas à `api` em `compose.yaml`):

| Variável | Padrão | Uso |
|---|---|---|
| `PRM_INTELLIGENCE_ENABLED` | `false` | Liga o módulo |
| `PRM_INTELLIGENCE_API_KEY` | vazio | Chave própria da API Claude (recomendado, para separar o custo) |
| `PRM_INTELLIGENCE_ALLOW_SHARED_KEY` | `false` | `true` = usa `ANTHROPIC_API_KEY` |
| `PRM_INTELLIGENCE_MODEL` | `claude-opus-5-5` | Modelo disponível na conta |
| `PRM_INTELLIGENCE_EFFORT` | `medium` | `low` / `medium` / `high` (custo × profundidade) |
| `PRM_INTELLIGENCE_CONFIRM_WRITES` | `true` | Política de autonomia |
| `PRM_INTELLIGENCE_DAILY_REQUESTS_PER_USER` | `150` | Perguntas por funcionário por dia |
| `PRM_INTELLIGENCE_MAX_TOOL_ROUNDS` / `_MAX_TOOL_CALLS` | `8` / `20` | Limites por pergunta |
| `PRM_INTELLIGENCE_HISTORY_MESSAGES` / `_HISTORY_CHARS` | `16` / `24000` | Contexto enviado |
| `PRM_INTELLIGENCE_SHARE_CONTACT_DETAILS` | `false` | Enviar e-mail e telefone de contatos ao modelo |
| `PRM_INTELLIGENCE_FALLBACKS` | `true` | Fallback do servidor quando o modelo recusa |
| `PRM_INTELLIGENCE_RETENTION_DAYS` | `180` | Política de retenção (o expurgo automático fica para a Fase 1.1) |

Passos para ligar num ambiente:

1. Aplicar a migração `alembic upgrade head`. Ela é aditiva.
2. Definir a chave e o modelo.
3. Ligar a flag.
4. Recriar só o serviço `api`.

Para desligar, basta voltar a flag para `false`. As tabelas podem ficar no banco.
