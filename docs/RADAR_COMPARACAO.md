# Radar 2.0 — comparação técnica ponderada por categoria

Código: `app/services/radar_equivalence.py` (pesos, perfis, extração e normalização) e `app/services/radar_compare.py`
(identidade e decisão final). Testes: `tests/test_radar_equivalence.py`, `tests/js/product-radar.test.cjs`.

## O que muda

A comparação antiga somava semelhança de **texto** do título (72%), categoria (12%) e especificações iguais (5% cada) com
o mesmo peso para qualquer produto. Por isso conectores e palavras repetidas podiam influenciar demais, e um equipamento
de outra função, com conectores parecidos, podia parecer semelhante.

A comparação nova mede o que **define o produto na categoria dele**. A semelhança de texto continua existindo, mas só
para ordenar vizinhos sem atributos comparáveis. Ela nunca declara equivalência sozinha.

## Três níveis distintos

| Nível | Quando | Situação no Radar |
|---|---|---|
| **Identidade exata** | Fabricante + part number coincidem (regra homologada anterior, inalterada) | Já cadastrado |
| **Equivalência funcional** | Mesma família; todos os atributos críticos comparados são iguais; atributos obrigatórios informados dos dois lados; ≥ 50% do peso crítico comparado; similaridade ≥ 75%; nenhum impeditivo | Produto equivalente / Equivalente de outro fabricante |
| **Possível equivalência** | Mesma família (ou família não identificada, com ≥ 2 críticos comparados e ≥ 50% do peso crítico); nenhum crítico comparado diverge (próximo, como 220 × 230 V, ainda vale); similaridade ≥ 75%; mas falta dado obrigatório ou cobertura para confirmar | Mantida como candidata, com "validar: …" (tipo de oportunidade "Possível equivalente") |
| **Similaridade técnica** | Mesma família (ou adjacente) com similaridade ≥ 50%, mas com diferença crítica | Continua como potencial novidade/indeterminado (ex.: novo modelo), com o item mais próximo explicado |

Outros resultados por item: *Incompatível* (diferença impeditiva), *Função principal diferente* (família diferente),
*Mesma categoria* (sem atributos comuns), *Baixa similaridade* e *Dados insuficientes*.

Modelo/código curto igual continua como **Possível duplicidade**. Se houver incompatibilidade técnica, a justificativa
acrescenta um alerta.

Cada produto encontrado recebe também a **classe de equivalência** com o melhor item nosso (coluna
`radar_products.equivalence_level`, migration `20261104_0022`):
- `confirmed` = Equivalência confirmada;
- `possible` = Possível equivalência (validar);
- `incompatible` = Incompatibilidade técnica;
- nula quando não há item técnico comparável.

Obrigatórios por função: além dos obrigatórios da família, uma **seletora** precisa de posições e retorno/fixa
informados nos dois lados para ser "confirmada".

## Como cada categoria recebe seus pesos

1. **Família.** A família do produto encontrado vem do mesmo classificador determinístico do catálogo
   (`config/catalogs/policy.json`, aplicado ao título e à categoria). Há três famílias complementares, usadas nos dois
   lados porque o classificador do catálogo não as tem:
   - `monitoring_relay` — relé monitor de tensão/fase;
   - `tablet`;
   - `enclosure` — caixa de botoeira.
2. **Perfil.** Cada família tem um perfil próprio (tabela abaixo) com:
   - atributos **críticos**, **relevantes** e **secundários**;
   - atributos **impeditivos**: uma diferença neles impede a equivalência mesmo com pontuação alta;
   - atributos **obrigatórios**: sem eles, nos dois lados, não se afirma equivalência.
3. **Pesos.**
   - Tipo/família do equipamento = **8**, sempre o maior peso.
   - Crítico = **5**.
   - Relevante = **2**.
   - Secundário = **0,5**.

   Uma porta USB a mais pesa 10 vezes menos que o tamanho da tela numa IHM.
4. **Resultado por atributo.**
   - Igual = 1.
   - Compatível/próximo = 0,5–0,75. Exemplos:
     - IP66 × IP65;
     - 220 × 230 V;
     - faixa 9–36 V que contém 24 V;
     - mesma série de processador;
     - TC bipartido × flexível.
   - Diferente = 0.
5. **Similaridade ponderada** = Σ(peso × resultado) ÷ Σ(peso), **somente** sobre os atributos informados dos dois lados.
   - **Cobertura** = peso comparado ÷ peso total do perfil. É exibida para mostrar quanto do perfil foi efetivamente
     verificado.
   - Entre itens do mesmo nível, vence o que tem mais peso confirmado: mais atributos iguais valem mais que um único
     atributo igual.
6. **Mudança de prioridade.** Uma interface de comunicação é crítica num gateway, mas secundária numa IHM. O número de
   portas é crítico num switch, mas secundário num Box PC.
7. **Famílias sem perfil** (`fuse`, `overload_relay`, `contactor_coil`, `button_head`, `ppe`, `tools`, desconhecida) não
   recebem ponderação genérica. Nelas não se afirma equivalência funcional; vale apenas identidade exata ou a classificação
   conservadora por código.

Famílias **adjacentes** (IHM × Painel PC, Monitor × Painel PC, CLP × Gateway) pontuam metade no critério de família e
nunca chegam a "Equivalência funcional".

### Perfis

| Família | Perfil | Críticos | Relevantes | Secundários | Impedem equivalência | Obrigatórios |
|---|---|---|---|---|---|---|
| `hmi` | IHM | Função principal, Touchscreen, Tecnologia de toque, Tamanho da tela | Resolução, Protocolos, Alimentação, Tipo de alimentação (CA/CC), Grau de proteção, Montagem | Portas USB, Portas HDMI, Saídas/entradas de vídeo, Portas de rede, Portas seriais, Interfaces de comunicação, Material, Sistema operacional | Função principal, Touchscreen, Tipo de alimentação (CA/CC) | Tamanho da tela, Touchscreen |
| `panel_pc` | Painel PC | Touchscreen, Tecnologia de toque, Tamanho da tela, Arquitetura, Processador | Memória RAM, Armazenamento, Sistema operacional, Sem ventoinha (fanless), Grau de proteção, Alimentação, Tipo de alimentação (CA/CC), Resolução | Portas USB, Portas HDMI, Saídas/entradas de vídeo, Portas seriais, Portas de rede, Montagem, Material | Touchscreen, Arquitetura, Tipo de alimentação (CA/CC) | Tamanho da tela, Processador |
| `monitor` | Monitor industrial | Touchscreen, Tecnologia de toque, Tamanho da tela | Resolução, Saídas/entradas de vídeo, Grau de proteção, Alimentação, Tipo de alimentação (CA/CC), Montagem | Portas USB, Portas HDMI, Material | Touchscreen, Tipo de alimentação (CA/CC) | Tamanho da tela, Touchscreen |
| `tablet` | Tablet industrial | Tamanho da tela, Sistema operacional, Arquitetura | Memória RAM, Armazenamento, Grau de proteção, Tecnologia de toque, Processador | Portas USB, Portas HDMI, Interfaces de comunicação | Sistema operacional, Arquitetura | Tamanho da tela, Sistema operacional |
| `box_pc` | Computador industrial (Box PC) | Função principal, Arquitetura, Processador | Memória RAM, Armazenamento, Sistema operacional, Sem ventoinha (fanless), Alimentação, Tipo de alimentação (CA/CC), Montagem, Portas de rede | Portas USB, Portas HDMI, Saídas/entradas de vídeo, Portas seriais, Material | Função principal, Arquitetura | Processador |
| `plc` | CLP e I/O | Função principal, Protocolos | Entradas digitais, Saídas digitais, Alimentação, Tipo de alimentação (CA/CC), Portas seriais, Interfaces de comunicação | Portas USB, Portas HDMI, Portas de rede, Montagem, Grau de proteção | Função principal, Tipo de alimentação (CA/CC) | Função principal |
| `switch` | Switch | Gerenciável, Total de portas, Velocidade de rede | PoE, Portas SFP (fibra), Montagem, Alimentação, Tipo de alimentação (CA/CC), Grau de proteção | Portas seriais, Portas USB, Material | — | Total de portas, Gerenciável |
| `gateway` | Gateway/conversor | Função principal, Protocolos, Interfaces de comunicação | Portas seriais, Portas de rede, Alimentação, Tipo de alimentação (CA/CC), Montagem | Portas USB, Portas HDMI, Grau de proteção, Material | Função principal | Função principal, Protocolos |
| `ups` | UPS/nobreak | Função principal, Potência (VA), Potência | Alimentação, Fases, Montagem | Portas USB, Interfaces de comunicação | Fases | Potência (VA) |
| `power_supply` | Fonte de alimentação | Tensão de saída, Potência | Alimentação, Tipo de alimentação (CA/CC), Montagem, Fases | Grau de proteção, Material | Tensão de saída | Tensão de saída, Potência |
| `current_transformer` | Transformador de corrente | Função principal, Corrente secundária, Corrente primária | Classe de exatidão, Janela/abertura, Grau de proteção | Material | Função principal, Corrente secundária | Corrente primária, Corrente secundária, Classe de exatidão, Janela/abertura |
| `signaling` | Comando e sinalização | Função principal, Diâmetro de furação, Posições, Retorno/fixa, Acionamento por chave | Contatos, Material, Alimentação, Tipo de alimentação (CA/CC) | Grau de proteção | Função principal, Diâmetro de furação, Posições | Função principal, Diâmetro de furação |
| `enclosure` | Estrutura e montagem | Função principal, Furos, Diâmetro de furação | Material, Grau de proteção | — | Função principal, Diâmetro de furação | Furos, Diâmetro de furação |
| `drive` | Acionamentos | Função principal, Potência, Alimentação, Fases | Protocolos, Tipo de alimentação (CA/CC), Grau de proteção | Portas seriais, Portas USB, Montagem | Função principal, Tipo de alimentação (CA/CC) | Função principal, Potência |
| `sensor` | Sensores | Função principal, Saída do sensor | Diâmetro de furação, Alimentação, Tipo de alimentação (CA/CC), Grau de proteção | Material, Montagem | Função principal, Saída do sensor | Função principal |
| `monitoring_relay` | Relé de monitoramento | Função principal, Alimentação, Tipo de alimentação (CA/CC) | Fases, Corrente nominal, Montagem | Contatos, Grau de proteção | Função principal, Alimentação, Tipo de alimentação (CA/CC), Fases | Função principal, Alimentação |
| `safety_relay` | Relé de segurança | Alimentação, Tipo de alimentação (CA/CC) | Contatos, Montagem | Grau de proteção | Tipo de alimentação (CA/CC) | Alimentação |
| `machine_safety` | Segurança de máquinas | Função principal | Contatos, Alimentação, Grau de proteção | Material | Função principal | Função principal |
| `contactor` | Contator | Corrente nominal, Alimentação, Tipo de alimentação (CA/CC) | Contatos, Polos | Montagem | Tipo de alimentação (CA/CC) | Corrente nominal, Alimentação |
| `circuit_breaker` | Disjuntor | Corrente nominal, Polos, Curva de disparo | Montagem | — | Polos | Corrente nominal, Polos |
| `contact_block` | Bloco de contato | Contatos | Montagem | — | Contatos | Contatos |
| `cabling` | Conexões e cabos | Função principal | Diâmetro de furação, Material, Grau de proteção | — | Função principal | Função principal |

**Função principal** é o subtipo declarado no título/categoria. Exemplos:
- seletora × botão × emergência × sinaleiro;
- TC bipartido × janela × Rogowski/flexível;
- inversor × servo drive × soft starter;
- gateway × conversor de mídia × servidor serial;
- CPU × módulo de expansão × I/O remoto;
- IHM × IHM com CLP integrado.

Sinalização sem fio (EnOcean, Zigbee, "wireless") é um subtipo à parte. Para IHM e Box PC, o título que declara apenas
"IHM" ou "Box PC", sem variante, define o tipo básico.

"Aplicação" não é extraída de texto livre (seria adivinhação). Ela é representada pela família e pela função principal.

## Busca orientada por equivalência (consultas na Brave)

Os pesos também geram as consultas.

**Arquétipos técnicos.** Ao montar o perfil de mercado, cada item nosso é lido com o perfil da sua família, e a
combinação dos atributos **críticos** vira um arquétipo técnico (`anchor_terms`). Exemplos:
- `seletora com chave 22mm 3 posições fixa`;
- `transformador de corrente bipartido 600/5a`;
- `ihm industrial touch resistivo 7 polegadas`;
- `box pc industrial fanless core i5-1235u`.

**Regras dos arquétipos:**
- Os 3 arquétipos mais frequentes de cada segmento ficam no perfil (`segments[].anchors`, visíveis na aba Perfil de
  mercado).
- Atributos secundários (USB, HDMI, conectores) nunca entram.
- Marcas, linhas próprias e códigos também nunca entram: as consultas procuram a **mesma função de outro fabricante**.
- Acessórios ("plaqueta **para** chave seletora", "cabo de programação **para** IHM") são classificados pelo que vem
  antes de "para". Assim não viram equivalentes do equipamento.

**Objetivo da busca** (diálogo "Buscar novos produtos"):

| Objetivo | Consultas (teto de 8) |
|---|---|
| Equivalentes e novidades (padrão) | 5 de equivalência + 3 de descoberta, intercaladas |
| Somente equivalentes | só arquétipos; completa com descoberta se faltarem arquétipos |
| Somente novidades | comportamento anterior (tipos e características do segmento) |

Cada tipo de consulta tem cursor próprio de rodízio entre execuções. A consulta de origem fica registrada na evidência
("busca de equivalentes" no histórico do produto).

### Validação (sem consultas pagas)

`tests/test_radar_equivalence_search.py` executa o Radar inteiro: coleta, extração, comparação e ranking reais. Os
sites são simulados por `httpx.MockTransport` e o buscador é um índice local de 47 páginas com gabarito:
- 10 equivalentes reais, 2 deles com página incompleta;
- 9 armadilhas: gateway com os mesmos conectores de uma IHM, seletora sem fio, TC 600/1A, IHM sem touch, Box PC ARM,
  monitor 7", seletoras de 30 mm e de 16 mm, seletora 2 posições sem chave;
- 28 variações e novidades: outros modelos, outras correntes, outros tamanhos, câmera termográfica, acessórios.

Orçamento de 8 consultas por pesquisa:

| Estratégia | Equivalentes encontrados | Falsos "confirmados" | Falsos "possíveis" |
|---|---|---|---|
| Somente novidades (anterior) | 4 | 0 | 0 |
| Equivalentes e novidades | 5 | 0 | 0 |
| Somente equivalentes | 7 | 0 | 0 |
| 2 execuções — somente novidades | 5 | 0 | 0 |
| 2 execuções — equivalentes e novidades | 7 | 0 | 0 |

**Testes que impedem regressão:**
- a estratégia mista acha mais que a antiga;
- "somente equivalentes" acha mais que a mista;
- nenhuma armadilha vira "confirmada";
- a estratégia mista ainda descobre novidades;
- as páginas incompletas viram "possível equivalência" com "validar …".

O índice é uma simplificação de um buscador real: o ganho medido mostra a direção, não a taxa que a Brave vai
produzir.

## Produtos equivalentes encontrados (aba)

`GET /api/v1/radar/equivalents?level=&new_brand=&q=`. O padrão mostra confirmados e possíveis; incompatíveis aparecem só
no filtro.

**Cada cartão mostra:**
- o **nosso item**: nome, código interno, catálogo, marca e família;
- ao lado, o **produto descoberto**: foto, marca, modelo, empresa e preço;
- o nível de equivalência e os selos "Marca que não vendemos" / "Modelo que não vendemos";
- a tabela dos atributos principais: críticos e relevantes, e secundários **só quando diferem**;
- para possíveis, "Validar antes de decidir: …"; para incompatíveis, o impeditivo.

**Relevância** (prioriza o objetivo):

| Situação | Pontos |
|---|---|
| Equivalente confirmado | +30 |
| Possível equivalente | +22 |
| Marca que não comercializamos | +10 |
| Potencial novidade | +25 |
| Nova categoria | +10 |
| Nova marca | +8 |

## Fontes, normalização e ausência de dados

- **Prioridade por atributo:** especificação estruturada > título > descrição publicada.
  - Função principal, posições, furos, diâmetro, polos, corrente nominal e total de portas só são aceitos do título (ou da
    especificação), porque na descrição costumam aparecer em outro contexto.
  - Tensão na descrição só vale quando anunciada como alimentação ("alimentação", "entrada", "fonte"…).
- **Normalização de unidades:**
  - polegadas (`15"`, `15,6 polegadas`, `15″`);
  - GB/TB;
  - tensão com CA/CC e faixas (`DC 9 ~ 36V`, `24 Vcc`, `24 V cc/ca`);
  - W/kW/CV/HP;
  - VA/kVA;
  - mm/Ø;
  - relação de TC (`100/5A`, `100-5A`, primário "100 A" + secundário "5 A");
  - contatos (`1NA+1NF`, "normalmente aberto");
  - grau IP;
  - processador (Core iN-modelo, Celeron, Atom, Ryzen, Rockchip, Cortex, i.MX);
  - arquitetura x86/ARM;
  - protocolos e interfaces.
- **Normalização de nomes:** códigos do dicionário (`config/catalogs/attributes.json`) e nomes usuais ("Primário",
  "Secundário", "Operação", "Com chave", "Gerenciamento", "Total de portas", "Tipo de Touch"…).
- **Atributo ausente** em qualquer lado não conta como igual nem como diferente. Ele aparece em "Não comparados".
- **Valores conflitantes na mesma fonte** (ex.: "7 e 10 polegadas") também ficam de fora.
- **Nada é inventado:** a ausência da palavra "touch" não significa "sem touch". Cada valor exibido traz a fonte de onde
  foi lido.
- **O catálogo é apenas lido.** A extração de cada item é guardada em memória pelo `normalized_hash` publicado, sem
  gravar nada.
- **Candidatos:** além dos vizinhos por código e por texto, entram até 100 itens nossos da mesma família. Assim um
  monitor 15" de outra linha também é comparado.

## Onde aparece

- **Card:** situação e justificativa curta. Exemplo: "Equivalência funcional com X (IHM): touchscreen, tecnologia de
  toque, tamanho da tela coincidem; diferenças só em atributos secundários (Portas USB)".
- **Detalhe do produto:** em "Comparação com o nosso catálogo", tabela com o item mais próximo:
  - colunas atributo, peso (Crítico/Relevante/Secundário), nosso item, produto encontrado e resultado
    (igual/compatível/diferente/impede equivalência);
  - lista de impeditivos e lista de não comparados com o motivo;
  - abaixo, os itens analisados com nível, similaridade e cobertura.

## Limitações

- Sites que publicam apenas título e texto de marketing geram cobertura baixa. Nesses casos o Radar diz "similaridade
  técnica" e não "equivalência".
- Relé monitor de tensão: quando o título traz a alimentação e a faixa monitorada juntas (ex.: "24 Vca 50-500Vca"), o
  valor fica "conflitante" e só CA/CC é comparado.
- Os perfis são regras explícitas e revisáveis neste arquivo e no código. Para incluir uma família:
  1. acrescente o perfil em `PROFILES`;
  2. acrescente os obrigatórios em `REQUIRED`;
  3. se necessário, acrescente o vocabulário de função em `SUBTYPES`;
  4. acrescente uma linha na tabela acima. O teste falha se a família não estiver documentada.

## Validação com busca real (04/11/2026)

Uma busca real "Somente equivalentes" (8 consultas pagas, homologação isolada) encontrou 15 produtos:
- 8 equivalências confirmadas;
- 4 possíveis;
- nenhuma incompatibilidade;
- 3 sem equivalência.

Cinco correspondências foram conferidas manualmente contra a página e o nosso item. O relato completo está em
`docs/RADAR_DESCOBERTA.md`.

Regras acrescentadas a partir dela (todas com teste):
- `DEFINING`: sem família identificada, painel PC/box PC só é "possível" com algum atributo de computador;
- `COMPONENT_SPEC` (`radar_compare.py`): processador, capacidade e IP nunca contam como código do fabricante;
- "pulsador" indica retorno;
- botões e sinaleiros comparam a tensão do LED/bobina como atributo relevante.

## Ambiente de uso e intercambialidade (04/11/2026, antes do deploy)

Similaridade não é intercambialidade. Três diferenças de ambiente de uso são lidas em todas as famílias, fora dos
pesos:
- **grau de proteção IP inferior ao nosso**, em sólidos ou em líquidos;
- **faixa de temperatura de operação menor** que a nossa (só com unidade °C explícita);
- **área classificada**: o nosso item é Ex/ATEX e o encontrado não informa certificação.

**Efeito:**
- a diferença aparece como "Atenção ao ambiente de uso" no par e no detalhe;
- o candidato nunca é descartado;
- uma "equivalência confirmada" passa a "possível equivalência", com a validação explícita;
- proteção maior que a nossa não gera aviso.

**Transformadores de corrente:** classe de exatidão e janela/abertura passaram a ser obrigatórias. Sem esses dados (de
qualquer lado), um TC com a mesma relação e o mesmo núcleo é "possível equivalência — validar classe de exatidão,
janela/abertura", nunca equivalência completa.

**Simulação depois da mudança:** os equivalentes achados continuam 7 em "Somente equivalentes", sendo 5 confirmados e 2
possíveis (antes, 7 confirmados). Falsos positivos continuam em 0.

**Escolha do par:** o nosso item que acompanha o produto encontrado continua sendo o de melhor correspondência
técnica. A ressalva de ambiente nunca troca o par por um item pior, nem por um item que só "ganha" porque não informa o
grau de proteção.

**Grau de proteção com vários valores:** "IP65/IP69K" vale pelo mais alto.

**Sensores:** sensores de partícula, poeira ou CO₂ ("óptico de partícula PM2.5") formam uma função própria e não
equivalem a sensores fotoelétricos.
