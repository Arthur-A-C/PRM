# Implantação do PRM em servidor exposto à internet

Este guia sobe o PRM completo a partir do repositório, com um único `compose.yaml`:

- gateway HTTPS (Caddy)
- API
- banco PostgreSQL
- 4 workers: cadastro, remoção, datasheets e alertas
- worker do Radar

Nenhuma imagem pré-existente é necessária: tudo é construído a partir do código.

```
internet ──443/80──▶ gateway (Caddy) ──▶ api ──▶ db (rede interna, sem porta publicada)
                                          workers ┘
                                          worker-radar ──▶ sites públicos (rede própria; papel prm_radar no banco)
```

## 1. Pré-requisitos do servidor

- **Linux** com Docker Engine 24+ e Docker Compose v2.24+. O serviço Docker deve iniciar com o sistema:
  `systemctl enable docker`.
- **DNS:** um nome (por exemplo `prm.suaempresa.com.br`) com registro A/AAAA apontando para o IP público do servidor.
- **Firewall:** só as portas **80 e 443** liberadas até o servidor. SSH apenas por chave, de preferência restrito por
  IP ou VPN. O banco e a API não publicam porta.
- **Memória:** 8 GB ou mais. A análise completa do Comparador chega a cerca de 4,5 GB.
- **Relógio:** sincronizado (NTP). Certificados e expiração de sessão dependem dele.

## 2. Código e configuração

```sh
git clone <repositório> /opt/prm && cd /opt/prm && git checkout <tag-ou-commit-da-release>
cp .env.servidor.example .env && chmod 600 .env
openssl rand -hex 32   # gere um valor para PRM_DB_PASSWORD e outro para PRM_RADAR_DB_PASSWORD
```

Preencha no `.env`:

- `PRM_PUBLIC_HOST`
- as duas senhas de banco
- `PRM_STORE_ORGANIZATION_ID`
- as credenciais **novas** das lojas (veja "Rotação de credenciais")

Nunca versione o `.env`.

## 3. Banco de dados

```sh
docker compose build --pull
docker compose up -d --wait db
```

**Instalação nova:**

```sh
docker compose run --rm migrate
```

**Migração dos dados da produção atual:** na máquina atual, fora do horário de uso; os comandos só leem.

```sh
docker exec prm-docker-db-1 pg_dump -U prm -Fc prm_docker > prm_docker.dump
for v in products meetings store-publish datasheet-batches integrations imports exports analysis backups tools photos; do
  docker run --rm -v prm-docker_$v:/v:ro -v "$PWD":/b alpine tar czf /b/vol-$v.tgz -C /v .
done
```

Copie os arquivos por canal seguro (scp ou sftp). No servidor, restaure:

```sh
docker compose exec -T db pg_restore -U prm -d prm_docker --no-owner --no-privileges --exit-on-error < prm_docker.dump
docker compose run --rm migrate          # aplica a 20261117_0026 (registro de tentativas de login)
for v in products meetings store-publish datasheet-batches integrations imports exports analysis backups tools photos; do
  docker volume create prm-docker_$v >/dev/null
  docker run --rm -v prm-docker_$v:/v -v "$PWD":/b alpine sh -c "tar xzf /b/vol-$v.tgz -C /v && chown -R 1000:1000 /v"
done
```

Use `--no-privileges` porque os papéis do PostgreSQL (como `prm_radar`) não vão no dump. Sem ele, a restauração para
num `GRANT`. Depois, apague o dump e os `.tgz` dos dois lados: eles contêm todos os dados.

## 4. Papel de menor privilégio do Radar

Rode sempre depois das migrations e de cada restauração:

```sh
docker compose exec -T -e PRM_RADAR_DB_PASSWORD="$(grep ^PRM_RADAR_DB_PASSWORD .env | cut -d= -f2)" \
  db psql -q -U prm -d prm_docker -v ON_ERROR_STOP=1 < docker/radar-db-role.sql
```

## 5. Subir e conferir

```sh
docker compose up -d --wait && docker compose ps
docker compose exec api python scripts/create_manager.py   # só numa instalação nova
```

O Caddy emite o certificado na primeira requisição e o renova sozinho, desde que DNS e porta 80 estejam corretos.

**Conferências obrigatórias:**

```sh
curl -sI https://$PRM_PUBLIC_HOST/login | grep -iE 'strict-transport|content-security|x-frame'   # cabeçalhos presentes
curl -s -o /dev/null -w '%{http_code}\n' https://$PRM_PUBLIC_HOST/openapi.json                  # 404
curl -s -o /dev/null -w '%{http_code}\n' http://$PRM_PUBLIC_HOST/login                          # 308
```

**IP real dos clientes.** Faça um login de um computador externo e rode:

```sh
docker compose exec db psql -U prm -d prm_docker -c "select ip, outcome, attempted_at from login_attempts order by attempted_at desc limit 5"
```

O IP precisa ser o do computador externo. Se todos os acessos aparecerem como `172.16.250.1` (o gateway da rede do
Docker), o limite por IP passaria a valer para a empresa inteira. Nesse caso, use `"userland-proxy": false` em
`/etc/docker/daemon.json` (o padrão no Linux já preserva o IP) e reinicie o Docker.

Teste externo de TLS: <https://www.ssllabs.com/ssltest/>. Nota esperada: A.

## 6. Comportamentos de segurança que a equipe precisa conhecer

- **Travas das lojas.** Com `PRM_PUBLISH_ENABLED=false` e `PRM_REMOVAL_PRODUCTION_ALLOWED=false`, nada é gravado no
  WooCommerce/WordPress. Prévias e Dry Run continuam funcionando, e o item fica bloqueado sem estado incerto.
  - Antes desta versão as travas eram ignoradas. Para publicar ou remover de verdade, defina `true` no `.env` e rode
    `docker compose up -d`.
- **Quatro olhos na remoção.** Quem aprova o Dry Run não pode executá-lo; outro gestor confirma a execução. Restaurar
  continua possível por uma pessoa só.
  - Para desligar a regra: `PRM_STORE_FOUR_EYES=false`.
  - O cadastro (publicação) ainda permite que a mesma pessoa aprove e confirme. Veja "Riscos aceitos".
- **Senhas.** Contas novas exigem 12 ou mais caracteres. Contas antigas com senha mais curta, ao entrar, são levadas
  para `/conta/senha`. Qualquer usuário pode trocar a senha por esse link na tela de login; toda troca encerra as
  sessões abertas da conta.
- **Limite de login.** As regras, numa janela de 15 minutos:
  - 5 erros por conta a partir do mesmo IP;
  - 20 erros por IP;
  - 50 erros por conta somando todos os IPs.

  Os contadores ficam no banco, valem entre reinícios e são gravados em `login_attempts`.
- **Administração pelo servidor:**

  ```sh
  docker compose exec api python scripts/reset_user_password.py usuario@empresa.com.br
  docker compose exec api python scripts/set_user_active.py usuario@empresa.com.br --desativar
  ```

  Ambos revogam as sessões.
- **Criação de contas.** Gestor cria gestor e vendedor; só desenvolvedor cria desenvolvedor.

- **Envio sem login.** Requisição sem sessão válida aceita no máximo 1 MiB de corpo (`PRM_ANONYMOUS_BODY_LIMIT_KIB`),
  conferido antes de qualquer leitura: ninguém de fora derruba a API mandando um JSON gigante para o login.
- **2FA contra tentativa lenta.** Além de 10 erros por 15 min, 30 códigos errados desde o último login completo travam
  o 2FA da conta por 24 h a partir do último erro (`PRM_MFA_LOCKOUT_FAILURES`, `PRM_MFA_LOCKOUT_HOURS`). Para destravar
  antes, um gestor redefine o 2FA da pessoa.
- **Novo login no mesmo navegador** encerra a sessão anterior daquele navegador. Páginas e APIs saem com
  `Cache-Control: no-store`.

### Antes de abrir para a internet (revisão de segurança de 03/12/2026)

Obrigatório:

1. Todo gestor e desenvolvedor ativa o 2FA **pela rede interna**. Depois, a política passa a exigir 2FA desses cargos e
   `PRM_STORE_STRONG_AUTH=enforce`. Sem isso, quem descobrir uma senha entra, e se o 2FA for exigido antes da
   inscrição, quem tiver a senha cadastra o próprio autenticador.
2. Reavaliar com o gestor as decisões tomadas para a rede interna: quatro olhos desligado e sessões de 7 dias sem
   expiração por inatividade (na internet, sugerido `PRM_SESSION_IDLE_MINUTES=480`).

Recomendado:

3. A API e os workers usam o usuário `prm` do PostgreSQL, que é superusuário. Criar um papel dono sem superusuário
   (como já existe `prm_radar`) e deixar o superusuário só para o `migrate`. Exige janela de manutenção.
4. Caddy: `request_body` grande (1100 MB) e `read_body 30m` só nas rotas de envio, 2 MB/60 s no resto; `/tmp` da API
   em tmpfs com limite.
5. A leitura de site de fornecedor (IA) roda dentro da API, que guarda as credenciais das lojas. A proteção contra SSRF
   foi conferida e está correta; mover essa coleta para um worker sem segredos (como o do Radar) reduz o risco.
6. Fixar imagens por digest e rodar `pip-audit` no `requirements.txt` a cada release.

## 7. Logs e monitoramento

- **Logs de cada serviço:** `docker compose logs -f api` (o mesmo vale para os outros serviços). Cada serviço guarda
  5 arquivos de 10 MB.
- **Eventos de segurança:** as linhas `prm.auth` registram login negado ou bloqueado, e as `prm.audit` registram contas
  criadas, senhas trocadas ou redefinidas e usuários desativados.
  `docker compose logs api | grep -E 'prm\.(auth|audit)'`.
- **Monitor externo** (UptimeRobot, Zabbix, etc.) em `https://$PRM_PUBLIC_HOST/api/v1/health/ready`. Ele responde 200
  quando a API e o banco estão disponíveis.
- **Reinício automático:** todos os serviços usam `restart: unless-stopped`. Na homologação, a API morta voltou em 4 s
  e um worker morto foi reiniciado sozinho.
  - Atenção: `docker kill`/`docker stop` contam como parada manual, e o serviço não volta sozinho. Use
    `docker compose up -d`.

## 8. Backup

- **Diário, guardado fora do servidor:**
  - `pg_dump -Fc` do banco;
  - os volumes `products`, `meetings`, `store-publish`, `datasheet-batches`, `integrations` e `backups` (comandos da
    seção 3).
- **Retenção sugerida:** 7 diários, 4 semanais e 3 mensais. Os backups contêm dados comerciais: guarde-os
  criptografados.
- **Restauração:** siga a seção 3 e depois a seção 4. Na homologação, o ciclo completo (dump, destruir tudo, restaurar)
  devolveu exatamente as mesmas contagens.
- **Preserve os volumes `caddy-data` e `caddy-config`** (certificados). Se forem apagados, o Caddy emite certificados
  novos e o Let's Encrypt pode limitar emissões repetidas.

## 9. Atualização e rollback

**Atualizar:**

1. Faça o backup.
2. `git fetch && git checkout <nova-tag>`
3. `docker compose build --pull`
4. `docker compose run --rm migrate`
5. `docker compose up -d --wait`
6. Refaça as conferências da seção 5.

**Rollback de código sem migration nova:**

```sh
git checkout <tag-anterior> && docker compose build && docker compose up -d --wait
```

**Rollback com migration nova:** restaure o backup feito antes da atualização (seção 3) e depois suba o código da tag
anterior. As migrations desta release só criam tabelas (`login_attempts`), então o código anterior funciona com o
banco novo.

## 10. Atrás de outro proxy ou túnel (Cloudflare Tunnel, proxy da TI)

Neste modo o certificado fica no proxy externo:

1. No `docker/Caddyfile`, troque o endereço do site por `http://{$PRM_PUBLIC_HOST}`.
2. Não publique a porta 443.
3. Aponte o túnel ou proxy para a porta 80 do gateway.
4. Configure `trusted_proxies` no Caddyfile com o IP do proxy, para o limite de login ver o IP real do cliente.

## 11. Homologação local

Use `PRM_TLS_MODE=internal` e um nome fictício (por exemplo `prm.homolog.test`). Teste com
`curl --resolve prm.homolog.test:443:127.0.0.1 --cacert <raiz do Caddy>`. A raiz fica em
`/data/caddy/pki/authorities/local/root.crt` no contêiner `gateway`.

Para que nada externo seja tocado:

- lojas com URLs `.invalid`;
- nenhuma chave da Brave ou da Anthropic;
- rede `radar-egress` marcada como `internal: true` num arquivo de override.
