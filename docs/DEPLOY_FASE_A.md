# Deploy da Fase A — infraestrutura segura (roteiro)

Leva a produção (`prm-docker`, hoje em `Documents\PRM` com 35 arquivos compose sobrepostos e nginx em
`http://192.168.0.199:8001`) para o código do `release/prm-geral` com HTTPS, endurecimento de login, isolamento entre
organizações e a Central de Segurança **instalada mas desligada**:

| Variável | Valor na Fase A | Observação |
|---|---|---|
| `PRM_MFA_ENABLED` | `false` | Ninguém ativa 2FA ainda. |
| `PRM_STORE_STRONG_AUTH` | `audit` | Registra, nunca bloqueia envios. |
| `PRM_PUBLISH_ENABLED` | **mesmo valor efetivo de hoje** (`false`) | Escrever explicitamente no `.env`. |
| `PRM_REMOVAL_PRODUCTION_ALLOWED` | mesmo valor de hoje (`false`) | Idem. |

Nada aqui foi executado. Cada passo exige autorização.

## 0. Decisões antes da janela
1. **Endereço e certificado** (ver seção 6). Recomendado para já: `https://192.168.0.199` com a CA interna do Caddy
   (`PRM_TLS_MODE=internal`) e a raiz instalada nos computadores dos funcionários. Alternativa com certificado público:
   nome no domínio da empresa + desafio DNS-01 (exige build do Caddy com o módulo do provedor de DNS).
2. **Senha do banco:** a produção usa `local-test-only` (definida no compose antigo). Para manter o rollback trivial, a
   Fase A usa a mesma senha em `PRM_DB_PASSWORD`; a troca (`ALTER ROLE prm PASSWORD ...`) vira um passo separado,
   depois da estabilização, com rollback próprio. O banco não publica porta e fica em rede interna.
3. **Janela:** ~15 min de indisponibilidade (todos os contêineres são recriados; o dry run confirma).

## 1. Preparação (sem afetar a produção)
1. Exportar o código do commit aprovado, nunca a pasta de trabalho:
   `git archive <commit> | tar -x -C C:\PRM-deploy\fase-a` e `docker build -t prm:geral-fase-a-AAAAMMDD .`
2. `.env` do servidor a partir de `.env.servidor.example`, copiando de `Documents\PRM\.env` as credenciais das lojas,
   chaves de IA e `PRM_STORE_ORGANIZATION_ID`. Acrescentar:
   ```
   PRM_IMAGE_TAG=geral-fase-a-AAAAMMDD
   PRM_PUBLIC_HOST=192.168.0.199
   PRM_TLS_MODE=internal
   PRM_HTTP_BIND=192.168.0.199          # só a interface da rede local
   PRM_INGRESS_SUBNET=172.18.0.0/16     # sub-rede da rede prm-docker_ingress existente
   PRM_GATEWAY_IP=172.18.0.250          # livre nessa sub-rede; o Caddy usa este IP
   PRM_DB_PASSWORD=<senha atual>        # ver decisão 2
   PRM_RADAR_DB_PASSWORD=<senha atual do papel prm_radar>
   PRM_PUBLISH_ENABLED=false
   PRM_REMOVAL_PRODUCTION_ALLOWED=false
   PRM_MFA_ENABLED=false
   PRM_STORE_STRONG_AUTH=audit
   ```
3. Chave do 2FA (precisa existir mesmo desligada): `python docker/mfa_keys.py gerar secrets\prm_mfa_keys`; guardar o
   conteúdo no cofre e anotar a impressão digital (`python docker/mfa_keys.py impressao secrets\prm_mfa_keys`).
4. Validar sem mudar nada:
   - `docker compose -p prm-docker -f compose.yaml --env-file .env config --quiet`
   - `docker compose -p prm-docker -f compose.yaml --env-file .env up -d --dry-run --no-build`
     (esperado: recriação de todos os contêineres, da rede `prm-docker_ingress` e criação de `caddy-data`/`caddy-config`;
     nenhum volume de dados removido).
5. Guardar a lista exata dos compose atuais para o rollback (rótulo `com.docker.compose.project.config_files` do
   contêiner `prm-docker-api-1`) e marcar as imagens atuais com `prm:rollback-*-AAAAMMDD`.

## 2. Janela: filas paradas e backup
1. Confirmar filas ociosas (nenhum `queued`/`running`):
   - Cadastro via API: `SELECT state, count(*) FROM jobs GROUP BY state` em `/app/data/store_publish/jobs.sqlite3`
     (somente leitura, `mode=ro`);
   - Remoção, geração em lote e Radar: telas de acompanhamento sem itens em execução.
   Lotes em `awaiting_*`, `review` ou `blocked` não andam sozinhos e não são afetados.
2. Parar só os workers, de forma ordenada (`stop_grace_period` 45 s; nenhum lote é cancelado):
   `docker compose -p prm-docker -f <compose atuais> stop worker-registration worker-removal worker-datasheets worker-alerts worker-radar`
3. Backup:
   - `docker exec prm-docker-db-1 pg_dump -U prm -d prm_docker -Fc -f /tmp/prm-AAAAMMDD.dump`, copiar para fora
     (`docker cp`) e para o volume `backups`;
   - integridade: `pg_restore --list` sem erro + SHA-256 registrado;
   - filas SQLite (`store_publish`, `datasheet_batches`, `integrations`) com `sqlite3 .backup` e `PRAGMA integrity_check`;
   - cópia do arquivo de chaves do 2FA junto do registro do backup (o banco sozinho não decifra TOTP; ver
     `docs/SEGURANCA_2FA.md`).

## 3. Deploy
1. Migração (aditiva, 0025 → 0027): `docker compose -p prm-docker -f compose.yaml --env-file .env run --rm migrate`.
2. `docker compose -p prm-docker -f compose.yaml --env-file .env up -d` (só o compose novo).
3. A porta 8001 passa a ser do Caddy e **só redireciona** (308) para `https://192.168.0.199`; nenhuma página, API ou cookie
   é servido em HTTP. Os favoritos antigos continuam funcionando. Fechar a 8001 depois: remover `PRM_LEGACY_HTTP_PORT`
   do compose ou bloqueá-la no firewall.
4. Instalar a raiz da CA interna nos computadores (uma vez):
   `docker cp prm-docker-gateway-1:/data/caddy/pki/authorities/local/root.crt .` e, em cada PC,
   `certutil -addstore -f Root root.crt` (ou GPO). Conferir a impressão digital antes de distribuir.

## 4. Verificação (antes de liberar os usuários)
- `https://192.168.0.199/login` sem alerta de certificado nos PCs com a raiz instalada; `http://192.168.0.199:8001` → 308.
- Login dos três gestores, navegação, Cadastro via API (histórico e lotes), Planner, Radar, Digitalização,
  Integrações WooCommerce ("Testar conexão" é somente leitura).
- `docker exec prm-docker-api-1 env | grep -E "PRM_(PUBLISH_ENABLED|REMOVAL_PRODUCTION_ALLOWED|MFA_ENABLED|STORE_STRONG_AUTH)="`
  → `false`, `false`, `false`, `audit` (o mesmo nos workers de loja).
- Central de Segurança abre; `/docs` e `/openapi.json` → 404.
- Workers: filas com o mesmo número de itens por estado de antes do deploy.

## 5. Rollback (retorno às imagens anteriores)
1. `docker compose -p prm-docker -f <compose atuais, na ordem guardada> up -d` — volta nginx/8001 e as imagens antigas.
   A rede `prm-docker_ingress` é recriada de novo; os volumes de dados não mudam.
2. O banco fica em 0027: a versão anterior funciona com ele (homologado). Só restaure o dump se a migração em si
   falhar: `pg_restore --clean --if-exists -d prm_docker` a partir do backup do passo 2.
3. Sessões: os cookies e a tabela `sessions` são os mesmos nos dois lados; sessões continuam válidas. Para invalidar
   as criadas depois do deploy: `UPDATE sessions SET revoked_at=now() WHERE created_at > '<início do deploy>'`.
4. O volume `caddy-data` (CA interna e certificados) é preservado para a próxima tentativa.

## 6. HTTPS para o endereço usado pelos funcionários
- Hoje: `http://192.168.0.199:8001` (todos os acessos nos logs do gateway vêm desse endereço), rede local, máquina em
  WORKGROUP (sem AD), sem DNS interno.
- Let's Encrypt (HTTP-01/TLS-ALPN) é impossível para um IP privado e exigiria expor o servidor à internet: descartado.
- **Opção A (pronta e homologada):** `PRM_PUBLIC_HOST=192.168.0.199`, `PRM_TLS_MODE=internal`. O Caddy emite certificado
  para o IP com a CA interna; é confiável depois de instalar a raiz em cada PC.
- **Opção B (certificado público, sem instalar nada nos PCs):** nome como `prm.<domínio da empresa>` apontando para
  192.168.0.199 no DNS público ou interno + ACME DNS-01 (token da API do provedor de DNS; Caddy com o módulo do
  provedor). Não expõe o servidor; precisa da decisão de TI sobre domínio e provedor.
- Docker Desktop no Windows troca o IP de origem pelo da rede Docker: o limite de tentativas por IP passa a valer para
  todos juntos. Os limites por conta continuam efetivos; avalie aumentar `PRM_LOGIN_MAX_FAILURES_PER_IP`.
