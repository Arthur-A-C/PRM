# Cadastro via API: lotes grandes

Este documento cobre lotes de centenas ou milhares de produtos: fila, falhas temporárias, campos protegidos, retomada e o painel do lote. O fluxo em si (Dry Run, aprovação, confirmação, envio só de imagens e `_wcda_arquivos`) está em `CADASTRO_ESCOPO.md`.

## Fila e workers

- O worker `registration` (`scripts/store_registration_worker.py`) abre um processo filho por item. Ele roda até `PRM_REGISTRATION_CONCURRENCY` itens ao mesmo tempo (padrão 1, máximo 4).
- A fila nunca executa o mesmo SKU duas vezes ao mesmo tempo, mesmo que ele esteja em dois lotes.
- A fila ignora lotes pausados e itens com nova tentativa agendada (`retry_at`).
- Cada item tem uma posse (`lease`) de `PRM_REGISTRATION_LEASE_SECONDS`, renovada pelo processo enquanto ele trabalha. Se o worker morrer ou reiniciar, a posse expira em poucos minutos:
  - Prévia interrompida: volta à fila. Só lê a loja, então pode ser repetida.
  - Envio interrompido sem nenhuma gravação em dúvida no journal: volta à fila com o mesmo Dry Run aprovado.
  - Envio interrompido com gravação em dúvida: fica **Incerto**. Use **Continuar lote pendente**.

## Leituras: tempo limite, 429 e 5xx

Toda leitura (GET) do cadastro usa `PRM_REGISTRATION_CONNECT_TIMEOUT` e `PRM_REGISTRATION_READ_TIMEOUT`.

Em caso de timeout, falha de rede, HTTP 429 ou 5xx, a leitura é repetida até `PRM_REGISTRATION_RETRIES` vezes:
- A espera é exponencial: `BACKOFF_SECONDS`, depois o dobro, até `BACKOFF_MAX_SECONDS`.
- O cabeçalho `Retry-After` da loja é respeitado.
- Erros 401, 403, 404 e TLS não são repetidos.

`PRM_REGISTRATION_REQUEST_INTERVAL_MS` impõe um intervalo mínimo entre requisições de cada processo à mesma loja.

Se o item ainda falhar depois das retentativas, ele volta sozinho à fila até `PRM_REGISTRATION_AUTO_RETRIES` vezes, com espera crescente. Isso só acontece quando nenhuma gravação está em dúvida. Depois disso o item fica em **Erros temporários** e aguarda **Retentar falhas temporárias**.

## Escritas nunca repetidas às cegas

- **Upload de mídia.** Antes de enviar, a biblioteca é consultada pela identidade do conteúdo (`prm-<sha16>`). Se o arquivo já está lá, ele é reutilizado. Um upload sem resposta só é reenviado depois de uma busca na biblioteca que não encontre o arquivo, e somente quando o tempo de upload original (`PRM_PUBLISH_UPLOAD_TIMEOUT_SECONDS` + 2 min) já passou.
- **PUT do produto.** Com resposta perdida, o PRM relê o produto:
  - Se já está no estado esperado, o item é concluído sem repetir o PUT.
  - Se ainda tem exatamente as imagens e documentos de antes do PUT, o PUT não foi aplicado e é reenviado.
  - Qualquer outro estado fica incerto, para reconciliação manual.
- Um produto concluído (**Enviados e verificados**) nunca volta à fila.

## Campos protegidos

A prévia guarda um retrato privado do produto em `_snapshots/<lote>/<token>.json`. Antes de enviar, o PRM compara esse retrato com o produto atual, campo a campo:

- **Alteração real** (estoque, preço, nome, status, categorias, metadados…): o envio é bloqueado e nada é enviado. O item vai para **Bloqueados por alteração real**, e a mensagem diz quais campos mudaram, sem mostrar os valores.
- **Só formato** (`"10"` e `"10.00"`, `""` e `null` em preço, `\r\n` e `\n`, entidades HTML, ordem de termos, metadado recriado com outro ID e o mesmo valor): o envio segue e a diferença é registrada na auditoria (`protected_format_only`).

A proteção nunca é desligada. **Revalidar produtos com erro** gera uma nova prévia, somente leitura, apenas dos itens afetados. A nova prévia mostra o que mudou desde a anterior e precisa de nova aprovação.

## Painel do lote

O painel mostra:
- Contadores clicáveis, que funcionam como filtro: aguardando consulta, em processamento, aguardando aprovação, prévia aprovada, na fila de envio, enviados, erros temporários, bloqueados por alteração real, incertos, outros erros.
- Progresso percentual.
- Filtro por mensagem de erro e por SKU, com a lista paginada de 100 em 100.

**Arquivos recebidos no PRM** são diferentes de **arquivos vinculados na loja**. Só o segundo número indica publicação no WooCommerce.

Ações:

| Ação | O que faz | Escreve na loja? |
| --- | --- | --- |
| Revalidar produtos com erro | Nova prévia dos itens com erro ou bloqueio. Com o filtro *Bloqueados por alteração real*, revalida só esses. | Não |
| Retentar falhas temporárias | Falha na prévia: nova consulta. Falha no envio sem gravação em dúvida: mesmo Dry Run aprovado volta à fila. | Sim, após nova verificação |
| Continuar lote pendente | Despausa o lote e reconcilia itens incertos consultando a loja. | Sim, após nova verificação |
| Pausar lote | Os itens em andamento terminam e nenhum novo item começa. | Não |

Os arquivos do lote ficam em `data/store_publish/<lote>/` (volume persistente). Nenhuma das ações exige novo upload do ZIP ou da pasta.

## Trava `PRM_PUBLISH_ENABLED`

Com `PRM_PUBLISH_ENABLED=false`, prévia, aprovação, revalidação e retentativa de prévias continuam funcionando, porque só leem a loja. O que muda:

- O painel mostra um aviso fixo de que a gravação está desligada no servidor, e o botão **Enviar aprovados** fica desabilitado.
- **Enviar**, **Retentar** (itens que falharam no envio) e **Continuar lote** recusam com mensagem clara e não colocam nada na fila. Nenhum item fica "na fila" só para falhar depois.
- Se a trava for desligada com itens já na fila, o worker não grava nada. O item vai para **Erros temporários**, sem retentativa automática. Depois que a trava for religada, use **Retentar falhas temporárias**.

## Variáveis

| Variável | Padrão | Uso |
| --- | --- | --- |
| `PRM_REGISTRATION_CONNECT_TIMEOUT` | 10 | segundos para conectar |
| `PRM_REGISTRATION_READ_TIMEOUT` | 45 | segundos para ler cada resposta |
| `PRM_REGISTRATION_RETRIES` | 3 | retentativas por leitura |
| `PRM_REGISTRATION_BACKOFF_SECONDS` | 2 | espera inicial |
| `PRM_REGISTRATION_BACKOFF_MAX_SECONDS` | 60 | espera máxima |
| `PRM_REGISTRATION_REQUEST_INTERVAL_MS` | 250 | intervalo mínimo entre requisições |
| `PRM_REGISTRATION_CONCURRENCY` | 1 | itens em paralelo (1–4) |
| `PRM_REGISTRATION_ITEM_PAUSE_SECONDS` | 1 | pausa entre itens |
| `PRM_REGISTRATION_AUTO_RETRIES` | 3 | reenfileiramentos automáticos por item |
| `PRM_REGISTRATION_LEASE_SECONDS` | 300 | posse de um item sem sinal de vida |
