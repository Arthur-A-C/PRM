# Central de Segurança e 2FA (TOTP)

Este documento descreve a autenticação em duas etapas, a Central de Segurança e a autorização reforçada para operações nas lojas WooCommerce. Ele também traz os procedimentos de recuperação de acesso e o plano de implantação.

## 1. Visão geral

| Peça | Onde | O que faz |
|---|---|---|
| 2FA TOTP (RFC 6238) | `app/services/mfa.py` | Cadastro em duas etapas, verificação com janela de ±30 s e bloqueio de reutilização do código. Gera códigos de recuperação. |
| Cifra dos segredos | `app/services/mfa_crypto.py` | Usa AES-256-GCM. A chave fica fora do banco, e o ID do usuário entra como dado associado (AAD). Permite rotação de chaves. |
| Login em etapas | `app/services/login_flow.py` | Após a senha correta, abre um desafio (`auth_challenges`) que não é uma sessão. A sessão só é criada depois do código. |
| Política, sessões, eventos, autorizações | `app/services/security_center.py` | Política de 2FA por cargo, reautenticação, revogação, trilha de auditoria e autorização persistente para as lojas. |
| Telas | `/meu-perfil/seguranca`, `/administracao/seguranca`, `/login/verificacao`, `/login/configurar-2fa` | Perfil, administração e etapas de login. |
| API | `/api/v1/seguranca/*`, `/api/v1/auth/login/2fa` | Os mesmos fluxos, via API. |
| Migração | `migrations/versions/20261126_0027_security_center.py` | Somente aditiva. |

O 2FA é compatível com Google Authenticator, Microsoft Authenticator, 1Password, Authy e outros aplicativos TOTP: 6 dígitos, 30 s, SHA-1, que é o padrão desses aplicativos.

## 2. Fluxos

### Ativação (Meu perfil → Segurança)
1. **Reautenticação:** a pessoa confirma a senha. Se a última confirmação tiver mais de `PRM_REAUTH_MINUTES` (10 min por padrão), o diálogo de senha abre sozinho.
2. **Cadastro pendente:** o PRM gera um segredo de 160 bits, guarda cifrado como `pending` e mostra o QR Code e a chave manual uma única vez. O cadastro pendente expira em `PRM_MFA_ENROLLMENT_MINUTES`.
3. **Confirmação:** a pessoa digita um código válido. Só então o 2FA passa a `active`, e o PRM gera 10 códigos de recuperação, guardados com Argon2id e mostrados uma vez.
4. **Efeitos da ativação:** as outras sessões e as autorizações de loja da conta são encerradas. A pessoa vê um aviso de segurança.

Um cadastro que não foi confirmado não protege nem bloqueia a conta.

### Login
- **Senha correta, conta com 2FA:** o PRM cria um desafio `totp` com cookie `prm_mfa` (HttpOnly, SameSite=Strict, 5 min) e não cria sessão. O desafio não abre página, API nem operação nenhuma. O código TOTP ou um código de recuperação cria a sessão completa, sempre com token novo.
- **Senha correta, cargo exige 2FA e a conta ainda não tem:** o PRM cria um desafio `enroll` e leva a pessoa a `/login/configurar-2fa`. A sessão só existe depois do cadastro.
- **Senha correta, sem exigência:** o login segue como antes.

### Limites contra força bruta
- **Por desafio:** 5 códigos errados encerram o desafio.
- **Por conta:** `PRM_MFA_MAX_FAILURES` (10) códigos errados de qualquer IP dentro de `PRM_LOGIN_WINDOW_MINUTES` bloqueiam temporariamente a conta.
- **Limites do login:** continuam valendo os já existentes (conta+IP, IP e conta). Senha correta seguida de código pendente não zera o contador; só o login completo zera.

### Trocar de celular
Em Meu perfil, use **Trocar de celular**, que gera um novo QR Code. O autenticador antigo continua valendo até o novo ser confirmado.

### Ações sensíveis (reautenticação)
Ativar, trocar ou desativar o 2FA, gerar novos códigos, criar contas, administrar a segurança e operações de loja (no modo `enforce`) exigem senha recente. Se o 2FA estiver ativo, também exigem o código.

No navegador, o arquivo `reauth.js` abre o diálogo e repete a ação sozinho.

### Troca de senha
Com 2FA ativo, `/conta/senha` exige também o código. A troca encerra todas as sessões e autorizações de loja da conta.

## 3. Operações nas lojas (WooCommerce)

O modo é definido por `PRM_STORE_STRONG_AUTH`:
- `off`: comportamento anterior.
- `audit` (padrão): as operações seguem normalmente. Quando falta uma autenticação forte recente, o fato fica registrado como evento `store_authorization_missing`.
- `enforce`:
  - Confirmar envio, retentar, continuar ou restaurar no Cadastro via API, publicar na Publicação em Lote e executar ou restaurar uma remoção exigem senha recente (+2FA quando ativo).
  - Se o cargo exige 2FA, a pessoa precisa tê-lo ativo.
  - O PRM grava uma autorização persistente (`store_write_authorizations`) limitada ao lote, à finalidade e a `PRM_STORE_AUTHORIZATION_HOURS` (padrão 12 h).
  - O ID dessa autorização vai na confirmação da fila. O worker confere a autorização no banco imediatamente antes de gravar. Ele não guarda código TOTP e não depende de sessão aberta.

Uma autorização deixa de valer quando:
- expira;
- a pessoa troca a senha;
- o 2FA é alterado, desativado ou redefinido;
- o cargo passa a exigir 2FA e a autorização foi emitida sem ele.

Nesses casos, o item não é gravado e fica com erro explicando que é preciso confirmar de novo.

Ficam como estavam:
- a proteção contra alterações comerciais;
- o Dry Run, a aprovação e a confirmação;
- a regra de quatro olhos;
- `PRM_PUBLISH_ENABLED`, que nada disto altera.

As credenciais das lojas continuam só no `.env` do servidor. Não existe tela que as altere.

## 4. Administração → Segurança
Disponível para gestor e desenvolvedor, com permissão conferida no backend. A tela mostra:
- **Pessoas:** cargo, 2FA, data de ativação, códigos restantes e exigência. Contas críticas sem 2FA aparecem em destaque.
- **Política por cargo:** com data opcional de início. Com data futura, as pessoas são avisadas sem bloqueio. Sem data, a regra vale na hora, e as sessões sem 2FA desse cargo são encerradas.
- **Proteções da política contra bloqueio acidental:**
  - não é possível exigir 2FA do próprio cargo sem ter o próprio 2FA ativo;
  - não é possível exigir 2FA sem a chave de cifra configurada;
  - só um desenvolvedor altera a política de desenvolvedores.
- **Sessões ativas:** permite encerrar uma sessão ou todas as de uma pessoa.
- **Tentativas:** recusadas e bloqueadas nos últimos 7 dias, separadas por etapa (senha, código, recuperação).
- **Eventos de segurança:** inclui criação de contas e mudanças de política.

O painel nunca mostra senha, segredo TOTP, código, token ou QR Code. Também não existe botão que ignore o 2FA.

## 5. Procedimentos de recuperação de acesso

1. **Perdeu o celular e tem os códigos:** entre com a senha e um código de recuperação. Depois vá em Meu perfil → Trocar de celular e gere novos códigos.
2. **Perdeu o celular e não tem os códigos:**
   1. Peça a um administrador, que não pode ser a própria pessoa. Para conta de desenvolvedor, o pedido vai a outro desenvolvedor.
   2. O administrador confirma a identidade por um canal que não dependa do celular perdido: presencialmente, por videochamada com documento, por ligação para o telefone cadastrado no RH ou com o gestor direto.
   3. Em Administração → Segurança → Redefinir 2FA, o administrador informa o método, o motivo e o chamado, e confirma com a própria senha e o próprio 2FA.
   4. O PRM remove o autenticador, encerra as sessões e as autorizações de loja da pessoa e registra o evento com aviso para ela.
   5. No próximo login, se o cargo exige 2FA, a pessoa cadastra um novo autenticador antes de qualquer acesso.
3. **Último administrador sem acesso (emergência):** não há botão para isso. Siga o procedimento abaixo, com duas pessoas e registro escrito:
   1. No servidor, acesse o banco com credencial de operação.
   2. Rode `DELETE FROM user_mfa WHERE user_id = '<id>';` e `DELETE FROM mfa_recovery_codes WHERE user_id = '<id>';`.
   3. Rode `UPDATE sessions SET revoked_at = now(), revoked_reason = 'emergencia' WHERE user_id = '<id>' AND revoked_at IS NULL;`.
   4. Registre o motivo em `security_events`, com o evento `mfa_reset_by_admin` e os detalhes do chamado.
   5. A pessoa recadastra o autenticador no próximo login.
4. **Perda da chave `PRM_MFA_ENCRYPTION_KEYS`:**
   - os TOTP deixam de ser conferidos (falha fechada), mas os códigos de recuperação continuam valendo;
   - restaure a chave a partir do cofre;
   - sem cópia, aplique o procedimento 3 a todos e gere uma chave nova.

### Backup das chaves
- A chave **não** está no banco nem na imagem. O `pg_dump` sozinho não basta: restaurar o banco sem a chave deixa
  todos os TOTP inutilizáveis (homologado: o login para no segundo fator, sem abrir sessão).
- Guarde cada chave (`id:valor`) num cofre de senhas com dois responsáveis, separada dos backups do banco, e registre
  o `id` ao lado de cada backup (`SELECT key_id, count(*) FROM user_mfa GROUP BY key_id`).
- Rotação: adicione a nova chave **na frente** (`k2:...,k1:...`). Cadastros novos usam k2; os antigos seguem decifrados
  por k1. Só remova k1 quando a consulta acima não mostrar mais `k1` (após recadastros) **e** nenhum backup que ainda
  possa ser restaurado depender dela.
- No compose, a chave é o Docker secret `prm_mfa_keys` (arquivo `secrets/prm_mfa_keys`, fora do Git e da imagem,
  montado em `/run/secrets/prm_mfa_keys`); não use `PRM_MFA_ENCRYPTION_KEYS`, que aparece em `docker inspect`.
  Em servidor Linux, o arquivo precisa ser legível pelo usuário `prm` do contêiner (ex.: `chmod 0440` + grupo).
- Comandos (`docker/mfa_keys.py`, nunca imprimem o valor, só ID e impressão digital):
  - `gerar secrets/prm_mfa_keys` — primeira chave (k1);
  - `rotacionar secrets/prm_mfa_keys` — nova chave na frente; recriar só a api (`docker compose up -d api`);
  - `impressao secrets/prm_mfa_keys` — conferir com o cofre;
  - `docker compose exec api python docker/mfa_keys.py conferir /run/secrets/prm_mfa_keys` — confirma que toda chave
    usada no banco está no arquivo (rodar depois de restaurar backup ou antes de remover uma chave);
  - `remover secrets/prm_mfa_keys k1` — só depois de `conferir` não listar `k1`.
- Homologado: rotação k2,k1 (segredos antigos continuam valendo), arquivo só com k2 (login para no 2º fator, sem
  abrir sessão) e `pg_dump`/`pg_restore` + mesma chave (2FA funcionando no banco restaurado).

## 6. Variáveis de ambiente novas

| Variável | Padrão | Serviço | Uso |
|---|---|---|---|
| `PRM_MFA_ENABLED` | `false` | api | Libera a ativação voluntária. Desligar não remove o 2FA de quem já ativou. |
| `PRM_MFA_PILOT_EMAILS` | vazio | api | Grupo piloto (fase 2). |
| `PRM_MFA_ENCRYPTION_KEYS` | vazio | api | `id:base64url(32 bytes)[,id:...]`. A primeira cifra; as outras só decifram. |
| `PRM_MFA_ENCRYPTION_KEYS_FILE` | vazio | api | Alternativa via Docker secret. |
| `PRM_MFA_ISSUER` | `PRM` | api | Nome exibido no aplicativo. |
| `PRM_MFA_ENROLLMENT_MINUTES` | 10 | api | Validade do QR Code pendente. |
| `PRM_MFA_CHALLENGE_MINUTES` | 5 | api | Validade da etapa de código no login. |
| `PRM_MFA_CHALLENGE_MAX_ATTEMPTS` | 5 | api | Tentativas por desafio. |
| `PRM_MFA_MAX_FAILURES` | 10 | api | Códigos errados por conta na janela. |
| `PRM_MFA_VALID_WINDOW` | 1 | api | Tolerância de relógio (±30 s). |
| `PRM_MFA_RECOVERY_CODES` | 10 | api | Quantidade de códigos de recuperação. |
| `PRM_REAUTH_MINUTES` | 10 | api | Validade da reautenticação. |
| `PRM_SESSION_TTL_HOURS` | 168 | api | Validade **absoluta** da sessão completa (7 dias; máximo 168). |
| `PRM_SESSION_IDLE_MINUTES` | 0 | api | Inatividade da sessão (0 desliga; antes de 01/12/2026 era 240). |
| `PRM_STORE_STRONG_AUTH` | `audit` | api e workers de loja | `off`, `audit` ou `enforce`. |
| `PRM_STORE_AUTHORIZATION_HOURS` | 12 | api | Validade da autorização usada pelo worker. |

Dependências novas: `pyotp==2.9.0`, `qrcode==8.2` e `cryptography==46.0.3`. O QR Code é gerado localmente em SVG; nenhum dado sai do servidor.

## 7. Migração `20261126_0027`
- **Tabelas novas:** `user_mfa`, `mfa_recovery_codes`, `auth_challenges`, `security_policies`, `security_events` e `store_write_authorizations`.
- **Colunas opcionais em `sessions`:** `last_seen_at`, `ip`, `user_agent`, `mfa_verified`, `reauth_at`, `reauth_mfa` e `revoked_reason`.
- **Coluna opcional em `login_attempts`:** `stage`.
- **Índice:** `ix_login_attempts_ip_time`, que faltava na 0026.
- **Compatibilidade:** a versão anterior do PRM funciona com o banco migrado. Sessões antigas, com as colunas novas em NULL, continuam válidas.
- **Pré-requisito:** a produção está hoje na revisão `20261110_0025`. A 0026 (`login_attempts`) entra junto.

## 8. Implantação gradual
1. **Fase A, infraestrutura segura:**
   - imagem nova (endurecimento de login, isolamento entre organizações, uploads em disco), Caddy/HTTPS, migração 0027;
   - `PRM_MFA_ENABLED=false`, `PRM_STORE_STRONG_AUTH=audit`, chave já gerada e guardada no cofre;
   - critério para seguir: uma semana sem regressão de login, envios de loja normais, eventos `store_authorization_missing`
     esperados apenas no modo `audit`.
2. **Fase B, piloto do Authenticator:**
   - `PRM_MFA_ENABLED=true` e `PRM_MFA_PILOT_EMAILS=<um gestor autorizado>`; política sem exigência;
   - antes de liberar, ensaio da recuperação com esse gestor: código de recuperação e redefinição feita por outro gestor.
3. **Fase C, gestores:**
   - inclua os demais gestores no piloto; cada um ativa e guarda os códigos;
   - política "Exigir 2FA" para gestor e desenvolvedor com data futura (ex.: +7 dias), só depois que pelo menos
     dois administradores tiverem 2FA ativo (um recupera o outro).
4. **Fase D, operações comerciais:**
   - `PRM_STORE_STRONG_AUTH=enforce` na api **e** nos workers de loja, depois de um envio ponta a ponta homologado
     (confirmação com reautenticação + execução pelo worker) e de nenhuma pendência na fila;
   - vendedores: só depois, com período de adaptação. Obrigatoriedade global nunca antes de a recuperação estar ensaiada.

Nenhuma conta tem exceção permanente. O que impede bloqueio acidental são as regras da política (seção 4) e o procedimento de recuperação (seção 5).

## 9. Homologação, deploy e rollback

### Homologação (isolada)
1. Imagem de teste com as dependências novas e a suíte `pytest`, incluindo `tests/test_security_center.py` e `tests/test_tenant_isolation.py`.
2. Cópia do banco de produção restaurada num Postgres de homologação para rodar `alembic upgrade head`, conferir a compatibilidade da versão anterior e fazer o downgrade de ensaio.
3. Stack isolada ponta a ponta (sem rede: todos os contêineres no namespace de um Postgres criado com `--network none`, nenhuma porta publicada):
   - a imagem publicada cria o schema 0025, contas fictícias e uma sessão; o código novo migra para 0027;
   - Caddy com o mesmo `docker/Caddyfile` em `PRM_TLS_MODE=internal`, certificado validado pela CA interna;
   - jornada completa via HTTPS (login, ativação, QR, código errado/expirado/reutilizado, recuperação, troca de celular,
     encerramento remoto, recuperação administrativa, duas organizações, reautenticação), reinício da API,
     rotação de chave, falha fechada sem a chave, `pg_dump`/`pg_restore`, downgrade/upgrade da 0027 e retorno ao backup
     anterior com a imagem publicada;
   - ainda falta, com autorização: envio real em `enforce` contra uma loja de homologação.

### Deploy (somente com autorização)
1. **Backup do Postgres:** `pg_dump` e cópia do volume. Backup também de `data/store_publish/jobs.sqlite3`.
2. **Chave e variáveis:** gere a chave, guarde-a no cofre e coloque-a no `.env` do servidor. Mantenha `PRM_MFA_ENABLED=false` e `PRM_STORE_STRONG_AUTH=audit` no primeiro deploy.
3. **Janela sem envios:** espere não haver itens `running` ou `queued` nas filas de loja.
4. **Migração e serviços:** rode `alembic upgrade head` e recrie a api e os workers de loja com a imagem nova. `PRM_PUBLISH_ENABLED` não é alterado.
5. **Verificação:**
   - login normal;
   - `/administracao/seguranca` abre;
   - eventos aparecem;
   - o envio segue funcionando no modo `audit`.

### Rollback
1. **Serviços:** recrie api e workers com a imagem anterior. A migração é aditiva, então o banco não precisa voltar.
   - Com a versão anterior, quem tem 2FA entra só com senha. O dado continua guardado e volta a valer quando a versão nova retornar.
   - Antes do rollback, encerre as sessões criadas depois do deploy para que nenhuma sessão nova continue aberta: `UPDATE sessions SET revoked_at=now() WHERE created_at > '<deploy>' AND revoked_at IS NULL`.
2. **Remover o esquema (só se necessário):** `alembic downgrade 20261117_0026`. Isso apaga os cadastros de 2FA, então só é feito depois de exportar o que for necessário.


## 10. Sessões de 7 dias (desde 01/12/2026)

- **Validade absoluta de 168 h** a partir da autenticação completa (senha e, se houver, código do Authenticator):
  `sessions.expires_at = instante do login + 168 h`, em UTC, conferido no servidor a cada requisição. O uso não
  prolonga o prazo; só um novo login completo abre outro período de 7 dias. Ao vencer, a próxima requisição vai
  para `/login?sessao=expirada` (páginas) ou recebe 401 (API; o front-end leva ao login).
- **Cookies persistentes** (`Max-Age=604800`): a sessão sobrevive ao fechar o navegador e ao reiniciar o computador
  ou a API (fica no PostgreSQL). Continuam `Secure`, `HttpOnly` (sessão), `SameSite=Lax`, CSRF por token, token novo
  a cada login (sem fixação). O navegador guarda só identificadores aleatórios; o banco guarda só o hash deles.
- **Etapa intermediária curta**: o desafio do código (cookie `prm_mfa`) continua valendo 5 min.
- **Sem expiração por inatividade** (`PRM_SESSION_IDLE_MINUTES=0`), para o funcionário não precisar entrar de novo
  todo dia. Para voltar a exigir login após inatividade, defina os minutos (máximo 10080).
- **Revogação imediata** antes dos 7 dias: Sair; "Encerrar as outras sessões"; encerramento pela administração;
  conta desativada; troca de senha (encerra todas); ativação, troca ou desativação do 2FA (encerra as outras);
  redefinição do 2FA pela administração (encerra todas). Sessão revogada ou vencida nunca volta a valer.
- **7 dias não é autenticação recente**: ações sensíveis (códigos de recuperação, desativar 2FA, administração,
  autorizações de loja) continuam pedindo senha (e código) dos últimos `PRM_REAUTH_MINUTES` (10 min).
- **Risco em computador compartilhado**: quem usar o mesmo navegador nos 7 dias entra na conta. Nesses computadores,
  use sempre **Sair** (menu do usuário) ao terminar, ou uma janela anônima. Em caso de dúvida, "Encerrar as outras
  sessões" em Minha segurança, ou peça a um gestor para encerrar na Central de Segurança.
- **Onde ver o vencimento**: Minha segurança → Sessões abertas (coluna "Expira em") e Central de Segurança →
  Sessões ativas (todas as da organização). Nenhum token é exibido.
