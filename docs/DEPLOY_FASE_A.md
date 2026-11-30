# Deploy da Fase A — HTTPS interno e Central de Segurança desligada

Leva a produção (`prm-docker`, hoje com nginx em `http://192.168.0.199:8001`) para o código do `release/prm-geral`
com HTTPS em `https://192.168.0.199` (CA interna do Caddy), endurecimento de login, isolamento entre organizações e a
Central de Segurança **instalada mas desligada**.

Os scripts citados ficam em `Documents\PRM-deploy-backups\fase-a-seguranca-20261127\` ("kit"). Nenhum passo remove
volumes. Cada passo marcado com ▶ exige autorização.

| Variável | Fase A | Observação |
|---|---|---|
| `PRM_MFA_ENABLED` | `false` | Ninguém ativa 2FA; quem já tem 2FA (ninguém hoje) continuaria pedindo código. |
| `PRM_STORE_STRONG_AUTH` | `audit` | Registra, nunca bloqueia envios. |
| `PRM_PUBLISH_ENABLED` | `false` | Mesmo valor efetivo de hoje, agora escrito no `.env`. |
| `PRM_REMOVAL_PRODUCTION_ALLOWED` | `false` | Idem. |
| `PRM_LOGIN_MAX_FAILURES_PER_IP` | `100` | Docker Desktop: todos chegam com o mesmo IP (172.18.0.1); o limite por conta (5 em 15 min) continua. |

## O que muda e o que não muda

| Item | Fase A |
|---|---|
| api, worker-registration, worker-removal, worker-datasheets, worker-alerts, worker-radar | recriados (código novo; todos rodam a mesma imagem) |
| gateway | trocado: nginx → Caddy (443 HTTPS; 80 e 8001 só redirecionam) |
| db (Postgres) | **não é recriado**: mesmo contêiner, mesma rede interna, mesma senha |
| rede `prm-docker_ingress` | recriada com a mesma sub-rede (172.18.0.0/16), para o Caddy ter IP fixo (172.18.0.250) |
| volumes (dados, fotos, filas, Postgres) | intocados; criados `caddy-data` e `caddy-config` |
| banco | migração aditiva 0025 → 0027 (tabelas novas + colunas opcionais em `sessions` e `login_attempts`) |

Por que não recriar menos: os seis serviços de aplicação rodam o mesmo código; manter parte deles na versão antiga
misturaria versões sobre o mesmo banco e deixaria as credenciais das lojas em workers que não precisam delas. O
banco fica de fora, porque nada nele precisa mudar agora. A rede só é recriada quando nenhum contêiner está ligado a
ela (ensaiado: com um contêiner antigo ligado, o compose para o serviço novo e falha). Por isso o passo "parar" vem
antes da migração.

## 0. Decisões (antes da janela)
1. **HTTPS:** Opção A (escolhida): `https://192.168.0.199`, CA interna do Caddy, raiz instalada em cada PC.
2. **Quem pode acessar** (`firewall_fase_a.ps1`): a rede local inteira (`192.168.0.0/24`) ou só os PCs da equipe
   (hoje a regra "PRM - Equipe autorizada" lista 192.168.0.5, .6 e .25, mas **não está em vigor**: a rede do servidor
   está no perfil Público e a regra vale só para Domínio/Privado).
3. **IP do servidor:** 192.168.0.199 está fixo na placa Wi-Fi (manual). Reservar/excluir esse IP do DHCP do roteador
   (192.168.0.1), para nenhum outro aparelho recebê-lo.
4. **Senha do banco:** continua a atual na Fase A; a troca é um passo separado, depois.

## 1. Preparação (sem afetar a produção)
1. ▶ Commit aprovado → código: `git archive <commit> | tar -x -C <kit>\codigo`.
2. ▶ Imagem: `docker build -t prm:geral-fase-a-AAAAMMDD <kit>\codigo` (sem tarefas pesadas ao mesmo tempo).
3. `.env`: `python montar_env.py AAAAMMDD` → `.env.fase-a` com os valores **efetivos** dos contêineres atuais (lojas,
   organização, IA de fornecedores, Brave, senhas do banco) + os da tabela acima. Não imprime valores.
4. Chave do 2FA (precisa existir mesmo desligada): `python <kit>\codigo\docker\mfa_keys.py gerar <kit>\codigo\secrets\prm_mfa_keys`;
   guardar o arquivo no cofre; anotar a impressão digital (`... impressao ...`).
5. Conferências (não alteram nada):
   - `python rollback.py conferir` → os 8 serviços "Running" (rollback reconstrói exatamente o que roda hoje);
   - `python deploy_fase_a.py conferir` → `config --quiet` ok; dry run: migração, recriação dos 7 serviços de
     aplicação e da rede `ingress`; **db não aparece**; nenhum volume removido.
6. Backup dos volumes de arquivos (não mudam no deploy; pesado, fazer antes da janela): `python backup.py volumes`.

## 2. Janela
1. `python estado.py estado-antes.json` → precisa dizer "filas ociosas". Lotes em `awaiting_*`, `review`, `blocked`
   não andam sozinhos e não são afetados.
2. ▶ `python deploy_fase_a.py parar` (para workers, gateway e api antigos; os contêineres ficam para o rollback; o
   banco continua no ar). A partir daqui o PRM está fora do ar.
3. ▶ `python backup.py tudo` → `backup-AAAAMMDD-HHMM\`: `prm_docker.dump` (+ `pg_restore --list`), `papeis.sql`,
   filas SQLite (`integrity_check`), `.env`/compose/inspect, imagens anteriores (`prm:rollback-*` + `.tar`),
   `MANIFESTO.sha256`. Ensaio de 30/11/2026: ver "Tempos medidos".
4. ▶ `python deploy_fase_a.py migrar` → `20261126_0027`.
5. ▶ `python deploy_fase_a.py api` → espera "API saudável".
6. ▶ `python deploy_fase_a.py gateway`.
7. ▶ Firewall (administrador): `firewall_fase_a.ps1 -Autorizados <decisão 0.2>`.
8. ▶ `certificado\exportar_raiz.ps1` → `prm-raiz.crt` + impressão digital SHA-256 (ver seção 4).
9. Verificação rápida (seção 3) com um gestor. Se falhar: rollback (seção 5).
10. ▶ `python deploy_fase_a.py workers` (um por vez, 20 s entre eles).
11. `python estado.py estado-depois.json` e `python estado.py --comparar estado-antes.json estado-depois.json`.

## 3. Verificação após a implantação
- `https://192.168.0.199/login` sem alerta num PC com a raiz instalada; cadeado mostra emissor
  "Caddy Local Authority"; `http://192.168.0.199:8001/qualquer` → 308 para `https://192.168.0.199/qualquer`.
- Login dos três gestores; troca obrigatória para quem tiver senha com menos de 12 caracteres (vai para
  `/conta/senha?motivo=politica`, sem abrir sessão antes da troca).
- Navegação: Dashboard, Planner, Radar, Digitalização, Cadastro via API (histórico e lotes), Integrações
  WooCommerce ("Testar conexão" é somente leitura), Fornecedores, Catálogos.
- Central de Segurança abre; mostra 2FA desligado e lojas em `audit`.
- `estado.py --comparar`: filas com o mesmo número de itens por estado; contas e organizações iguais.
- Travas: `PRM_PUBLISH_ENABLED=false`, `PRM_REMOVAL_PRODUCTION_ALLOWED=false`, `PRM_MFA_ENABLED=false`,
  `PRM_STORE_STRONG_AUTH=audit` em api e workers de loja (`estado.py` mostra).
- `/docs` e `/openapi.json` → 404; a API não responde direto (só o gateway publica portas).
- Logs: `docker logs prm-docker-api-1` sem `Traceback`; nenhum segredo (`otpauth`, senhas) nos logs.
- Firewall: de um PC fora da lista autorizada, `https://192.168.0.199` não conecta.
- Reiniciar o gateway (`docker restart prm-docker-gateway-1`) e conferir que a impressão digital da raiz não muda.

## 4. Certificado nos PCs (Opção A)
- A raiz é pública (só o `root.crt`); a chave privada `root.key` nunca sai do volume `caddy-data`.
- Distribuição: `prm-raiz.crt` + `certificado\instalar_raiz_prm.ps1` por pasta compartilhada ou pendrive. A
  impressão digital SHA-256 vai por **outro canal** (impressa ou conferida pessoalmente com quem exportou).
- Em cada PC (administrador): `powershell -ExecutionPolicy Bypass -File instalar_raiz_prm.ps1 -Arquivo prm-raiz.crt -Sha256 <impressão>`.
  O script recusa se a impressão digital não conferir, se não for a raiz do Caddy ou se não for uma CA.
  Sem administrador: `-SoUsuario`. Só conferir: `-SoConferir`. Sem script: `certutil -dump prm-raiz.crt`
  (linha "Hash Cert(sha256)") e `certutil -addstore -f Root prm-raiz.crt`.
- Chrome e Edge usam o repositório do Windows. No Firefox, conferir em `about:config` que
  `security.enterprise_roots.enabled` está `true` (se não estiver, ligar). Celulares exigem instalação própria.
- Validade: raiz 10 anos; intermediária e certificado do site são renovados sozinhos pelo Caddy (o do site vale 12 h).
- Persistência: a CA fica no volume `caddy-data`; recriar ou reiniciar o gateway não muda a raiz (ensaiado). Se o
  volume for perdido, nasce outra raiz e todos os PCs precisam da nova: por isso `root.crt`/`root.key` entram no backup
  do cofre (junto da chave do 2FA) depois do primeiro start.
- Acesso por IP chega sem SNI; o Caddyfile tem `default_sni {$PRM_PUBLIC_HOST}`. Sem isso o handshake falha no Docker
  Desktop (reproduzido em 30/11/2026).

## 5. Rollback
### 5.1 Só os contêineres (banco continua em 0027) — padrão
`python rollback.py dry` e, com autorização, `python rollback.py apply`. Recria api, gateway (nginx/8001) e workers
com a configuração exata de antes (lista de compose e `.env` de **cada** serviço; ensaiado: 8 de 8 idênticos). A rede
`ingress` mantém a sub-rede (`compose.rollback-rede.yaml`). O banco não é tocado.
- Ensaiado: a versão anterior sobe com o banco em 0027, aceita login, navega e aceita as sessões abertas na versão
  nova; os workers anteriores rodam sem erro.
- Nada se perde: contas, sessões (mesmo cookie `prm_docker_session` e mesma tabela), arquivos, imagens, documentos,
  filas e configurações comerciais continuam onde estão.
- Remanescente: as tabelas da Central de Segurança ficam no banco, sem uso pela versão anterior. Se o 2FA não foi
  ativado (Fase A), não há nada nelas além de eventos de auditoria.

### 5.2 Desfazer a migração (sem perder dados de negócio)
Só se for preciso voltar o schema para 0025 (por exemplo, para reaplicar a migração):
`docker compose ... run --rm --no-deps migrate python -m alembic downgrade 20261110_0025` com a imagem nova, depois
5.1. Remove apenas as tabelas/colunas da Fase A (tentativas de login, 2FA, eventos de segurança). Ensaiado.

### 5.3 Restaurar o backup do banco — só em último caso
Necessário apenas se a migração falhar no meio e deixar o banco inconsistente, ou se o banco for corrompido.
**Perde tudo o que foi gravado depois do backup** (passo 2.3): oportunidades/pesquisas do Radar, follow-ups do
Planner, cadastros de fornecedores, digitalizações, logins/sessões, alterações de usuários. As filas SQLite e os
arquivos em volume não voltam junto: restaurar também `jobs.sqlite3` só se o worker tiver gravado algo depois.
Procedimento (com api e workers parados; o banco com problema é renomeado, não apagado):
1. `python backup.py banco --sem-checar-filas` (guarda também o estado com problema);
2. `docker exec prm-docker-db-1 psql -U prm -d postgres -c "ALTER DATABASE prm_docker RENAME TO prm_docker_falha_AAAAMMDD"`;
3. `docker exec prm-docker-db-1 createdb -U prm prm_docker`;
4. `docker exec -i prm-docker-db-1 pg_restore -U prm -d prm_docker --exit-on-error < backup-...\prm_docker.dump`;
5. conferir `select version_num from alembic_version` (= 0025) e seguir 5.1.
Precisa de espaço livre equivalente ao banco (≈ 6 GB hoje) dentro do Docker Desktop.

## Tempos medidos
Ensaio de 30/11/2026 na produção, somente leitura, com o PRM ocioso:
- `pg_dump` do banco (5,8 GB em disco): **3 min 48 s**, arquivo de 594 MiB, `pg_restore --list` ok;
- restauração completa desse dump num Postgres descartável sem rede: **≈ 10 min**, schema 0025 e contagens iguais às
  da produção (usuários, fornecedores, atividades, 528.397 pares do comparador);
- filas SQLite + configuração: 18 s; imagens anteriores marcadas e salvas: 1 min 43 s (0,8 GiB).
A duração total da janela depende principalmente do backup do banco e das verificações; não há tempo garantido.
