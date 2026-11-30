# PRM — piloto na rede local e pendências para a infraestrutura definitiva

## Situação atual (piloto local, desde 30/11/2026)
- Endereço: `https://192.168.0.199` (Caddy com CA interna; a porta 8001 e a 80 só redirecionam para o HTTPS).
- Servidor: Windows 11 + Docker Desktop (VM com cerca de 4 GB de RAM), na rede Wi-Fi, IP fixo configurado manualmente.
- Acesso: Firewall do Windows libera 80/443/8001 só para 192.168.0.0/24 (grupo de regras "PRM Fase A").
  Nenhuma porta é publicada para a internet.
- Uso: testes e desenvolvimento internos; não é a implantação definitiva.

## Riscos conhecidos do piloto (aceitos e monitorados)
1. **Conflito de IP.** 192.168.0.199 não está comprovadamente fora do pool de DHCP do roteador, e os aparelhos da
   rede recebem endereços acima de .100. Se outro aparelho receber o .199, o PRM fica inacessível de forma
   intermitente. Monitorar: Visualizador de Eventos → Sistema → origem `Tcpip`, IDs 4198/4199 (conflito de IP).
   Correção definitiva: reserva/exclusão no DHCP (quando houver acesso autorizado ao roteador) ou servidor próprio.
2. **IP real dos clientes.** No Docker Desktop, todo acesso chega com o IP 172.18.0.1. Consequências: logs sem o IP
   do funcionário e limite de tentativas "por IP" valendo para todos juntos (configurado em 100 por 15 min; o limite
   por conta, 5 por 15 min, continua efetivo). Não é possível falsificar o IP por cabeçalho: o Caddy descarta
   `X-Forwarded-For`/`Forwarded` enviados pelo cliente e a API só confia no IP do Caddy (testado).
   Alternativas: servidor Linux (Docker nativo preserva o IP de origem) ou Caddy rodando direto no Windows, com a
   API publicada só em 127.0.0.1.
3. **Certificado interno.** Só os PCs com a raiz instalada confiam no HTTPS. Se o volume `caddy-data` for perdido,
   uma nova raiz precisa ser reinstalada em todos os PCs (guardar `root.crt`/`root.key` no cofre).
4. **Senha do banco** ainda é a do ambiente de testes (`local-test-only`); trocar antes de qualquer uso definitivo.
5. **Servidor em Wi-Fi e em perfil de rede "Público"**: preferir cabo e perfil "Privado" no servidor definitivo.

## Para a migração definitiva
- **Hospedagem:** servidor Linux dedicado (VM ou físico), Docker Engine nativo, ≥ 8 GB de RAM, disco com backup.
- **Domínio e HTTPS público:** nome no domínio da empresa (ex.: `prm.<empresa>.com.br`); certificado Let's Encrypt
  pelo próprio Caddy (`PRM_TLS_MODE=acme`). Se o servidor não for exposto à internet, usar validação DNS-01
  (Caddy com o módulo do provedor de DNS).
- **Rede:** IP fixo por reserva no DHCP ou endereço estático fora do pool; firewall do servidor e do perímetro só
  com 443 (e 80 para redirecionar/validar); VPN para acesso externo em vez de porta aberta.
- **Banco:** senha forte (`PRM_DB_PASSWORD` com 32+ caracteres), backup diário automatizado com teste de
  restauração, cópia fora do servidor.
- **Chaves:** `secrets/prm_mfa_keys` e a CA (ou o certificado público) no cofre; procedimento de rotação em
  `docs/SEGURANCA_2FA.md`.
- **Migração dos dados:** `pg_dump`/`pg_restore` + volumes (`backup.py volumes`), seguindo o mesmo roteiro
  `docs/DEPLOY_FASE_A.md` (estado → backup → migração → api → gateway → workers → comparação).
