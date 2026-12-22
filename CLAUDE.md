# CLAUDE.md — Port Approach Windows (Europa)

Contexto de projeto para assistentes de IA (Claude Code ou similar) e para
humanos. Lê isto antes de tocar no código.

## O que é isto

Planeador informal de **janelas de aproximação/manobra em ~50 portos
europeus** (expansão 2026-07-19 do projeto original "Janelas da Barra",
que cobria só a barra do Porto de Lisboa — ver
`docs/2026-07-19-expansao-europa-design.md`). Site estático mobile-first
**em inglês**: uma landing page (`index.html`) com o estado de cada porto e
uma página de detalhe por porto (`ports/<slug>.html`). Fontes:

1. **`portos.toml`** — catálogo dos portos (slug, nome, país, coordenada de
   aproximação; opcionais: `apl`, `ais_bbox`, `profundidade_zh`)
2. **Open-Meteo** (Marine + Forecast) — swell, mar total, período, direção,
   nível do mar modelado e vento, na coordenada de aproximação de CADA
   porto (`timezone=auto` → horas na hora local do porto)
3. **`regras.toml`** — motor de regras com limiares editáveis que classifica
   cada hora como **verde / âmbar / vermelho** (ou "sem dados") e avalia UKC por navio
4. **APL** (portodelisboa.pt) — chegadas (ETA), navios em porto, partidas
   (ETD) — **só para Lisboa** (`apl = true` no catálogo). Helsínquia tem
   escalas via Digitraffic; os restantes portos não têm fonte (Roadmap #7)
5. **aisstream.io** (AIS em direto) — desde 2026-07-19
   (`docs/2026-07-19-movimentos-ais-todos-portos-design.md`), uma ÚNICA
   ligação global (`recolher_ais_global`) cobre TODOS os portos do
   catálogo (caixa explícita para Lisboa, derivada para os restantes — ver
   `carregar_portos`) e alimenta a secção "Live movements (AIS-derived)"
   — entrada/saída/em porto/indeterminado, classificados por rumo
   (`classificar_movimento`) — em todos os portos. É a leitura honesta de
   "entradas e saídas em todos os portos" que as fontes gratuitas do
   projeto permitem: um snapshot de movimentos em direto, não um horário
   agendado. Lisboa mantém, por cima, o ETA/ETD autoritativo da APL.
6. **Digitraffic** (Finlândia, sem chave) — escalas de Helsínquia e AIS de
   Helsínquia e Talin

Publicação: GitHub Actions corre o script de 30 em 30 min (na prática
~4 h: o GitHub atrasa/salta agendamentos) e após cada push a main, e publica em
GitHub Pages (`index.html` + `ports/`). O utilizador final abre um link no
telemóvel.

## O que isto NÃO é (não-objetivos)

- **Não é ferramenta operacional.** Em nenhum porto substitui a autoridade
  portuária, o VTS, a pilotagem, as tabelas de maré oficiais nem os
  regulamentos locais (em Lisboa: JUP, VTS-Lisboa, Capitania, IH). O banner
  de aviso no HTML é obrigatório em TODAS as páginas — nunca o remover nem
  suavizar; desde a expansão Europa diz também que os limiares são
  genéricos e não validados por porto.
- Não é um clone do MarineTraffic. O valor está no **cruzamento** de fontes e
  nas **regras codificadas**, não no tracking.
- AIS em direto (secção "Live movements (AIS-derived)") é um snapshot informativo de ~75 s via aisstream.io,
  não tracking contínuo — a direção (entrada/saída) é inferida de um rumo
  INSTANTÂNEO, não de trajetória; degrada em silêncio sem a chave
  `AISSTREAM_KEY` (ver "Fontes de dados" e Roadmap item 3).

## Estrutura

```
janelas-barra/
├── janelas_barra.py          # script único: recolha + regras + HTML
├── teste_offline.py          # teste sem rede: fixtures + assert (correr antes de commit)
├── regras.toml               # ÚNICO sítio onde vivem limiares numéricos de decisão
├── portos.toml               # catálogo de portos (coordenadas, apl/ais_bbox/profundidade)
├── index.html                # landing gerada; não editar à mão
├── ports/                    # páginas por porto geradas; em .gitignore (CI regenera)
├── requirements.txt
├── docs/                     # documentos de apoio (análise, specs/plans de features)
│   ├── analise_manobrabilidade_lisboa_v2.md
│   ├── 2026-07-19-expansao-europa-design.md
│   ├── 2026-07-19-expansao-europa-plan.md
│   ├── 2026-07-19-movimentos-ais-todos-portos-design.md
│   └── 2026-12-22-critica-e-plano-melhorias.md
├── .github/workflows/atualizar.yml
├── README.md                 # setup para humanos
└── CLAUDE.md                 # este ficheiro
```

Fluxo em `janelas_barra.py` (por ordem no ficheiro, funções auxiliares
privadas `_get_json`/`_momento`/`cardeal_seta` omitidas):
`carregar_regras`/`carregar_portos` (deriva `ais_bbox` por defeito para
quem não o tem no catálogo) → UMA VEZ para todos os portos:
`recolher_ais_global` (se houver `AISSTREAM_KEY`) e
`recolher_meteomar_lote` (meteo-mar em lotes de `LOTE_METEO_PORTOS`
portos — ver "Fontes de dados") → por porto: lê a previsão já recolhida
(`meteo_por_slug[slug]`) → `avaliar_hora`/`avaliar_ukc` → (se `apl`)
`recolher_apl` → `extrair_navios` → `filtrar_em_porto` →
`classificar_movimento` (por navio AIS, dentro de `gerar_html_porto`) →
`gerar_svg_mare` → `gerar_html_porto` → `ports/<slug>.html`; no fim,
`gerar_html_landing` → `index.html`. Tudo em `main`.

## A regra de ouro deste projeto

**Nenhum número de decisão entra no código.** Todos os limiares vivem em
`regras.toml`, cada um com um campo `fonte` de três tipos:

| fonte             | significado                                           |
|-------------------|-------------------------------------------------------|
| `APL/Capitania`   | regulamento/edital público — citar qual               |
| `PIANC/prática`   | prática internacional razoável como ponto de partida  |
| `PLACEHOLDER`     | defeito conservador inventado — **por validar com o piloto** |

Placeholders aparecem a magenta no painel de propósito: a dívida de validação
deve ser visível. Ao receber limiares reais do piloto, atualizar o valor E a
fonte. Nunca "promover" um placeholder a fonte validada sem confirmação humana
explícita. Nunca inventar profundidades, calados ou critérios de fecho da
barra em texto ou código — se falta um dado, marcar `PLACEHOLDER`.

## Fontes de dados: particularidades

- **APL**: os dados vêm da API JSON pública do portal (Liferay):
  `POST https://www.portodelisboa.pt/api/jsonws/invoke` com corpo
  `{"/apl.processosweb/get-chegadas": {"dataIni": "YYYY-MM-DD", "dataFim": ...}}`
  (idem `get-partidas`; existe ainda
  `/apl.processoswebemporto/get-navios-em-porto`, sem parâmetros — usado
  para a secção "Em porto" do painel).
  Responde a `urllib` simples — **não é preciso browser headless**; o
  Playwright foi removido em 2026-07-18 depois de descobrir a API (os
  serviços estão visíveis no JS público das páginas de chegadas/partidas).
  Campos úteis: `navio`, `eta`/`etd`, `ata`/`atd` (reais — se preenchidos, a
  escala já se concretizou), `caladoMaxEntrada`/`caladoMaxSaida`,
  `nv_tipoNavio`, `zona`, `imo`. A resposta pode incluir duplicados — o
  próprio portal deduplica por (navio, eta); `extrair_navios` faz o mesmo.
  A consulta é a um endpoint público; se o projeto crescer, o caminho certo é
  pedir acesso formal aos dados à APL.
- **Open-Meteo**: grátis, sem chave, CORS aberto. `sea_level_height_msl` é
  **maré modelada relativa ao MSL**, não a tabela oficial do IH — o cálculo
  de UKC soma `canal.profundidade_zh + nivel_mar`, o que mistura referenciais
  (ZH vs MSL). É uma aproximação assumida; está no rodapé do painel e é o
  item nº 1 do Roadmap. Desde 2026-07-19, a recolha é em LOTE
  (`recolher_meteomar_lote`): as duas APIs (marine + forecast) aceitam
  várias coordenadas por pedido (`latitude=a,b&longitude=c,d` → array JSON,
  um objeto por coordenada, mesma ordem), pelo que `main` pede meteo-mar
  para até `LOTE_METEO_PORTOS` (12, constante TÉCNICA — não é limiar de
  decisão) portos de uma vez, em vez de 2 pedidos HTTP por porto — no
  catálogo de ~52 portos, isto passou de ~104 pedidos sequenciais (+
  `time.sleep(0.3)` por porto, mais retries quando o Open-Meteo fazia
  throttling) para 5 lotes de 2 pedidos cada, com pausa só ENTRE lotes.
  `_linhas_meteomar` (função pura) converte os blocos "hourly" de uma
  resposta já isolada por porto nas linhas por hora; `recolher_meteomar`
  (um porto) continua a existir como wrapper fino sobre o lote, por
  compatibilidade. Um lote que falhe (depois dos retries de `_get_json`)
  marca só os portos desse lote com erro — os restantes lotes continuam.
  Isto resolveu o passo "Gerar painel" do CI a demorar 7+ minutos.
- **Fuso horário**: pedimos `timezone=auto` ao Open-Meteo, por porto — cada
  página mostra a hora LOCAL do porto (o rodapé di-lo); as ETAs da APL são
  hora de Lisboa, que coincide com a hora local dessa página. A landing usa
  UTC explícito no "Updated at". Sem conversões manuais.
- **aisstream.io** (AIS em direto): WebSocket
  (`wss://stream.aisstream.io/v0/stream`), grátis mediante registo — chave em
  `AISSTREAM_KEY` (env local / secret GitHub). Sem dependências externas: o
  cliente WSS (`_ws_handshake`/`_ws_frame`/`_ws_parse_frame`/`_ws_recv_json`)
  é implementado à mão com `socket`+`ssl`+`base64`+`hashlib`+`struct`. Desde
  2026-07-19 (`docs/2026-07-19-movimentos-ais-todos-portos-design.md`), a
  recolha é GLOBAL: `recolher_ais_global` faz UMA ligação com as caixas
  (`ais_bbox`) de TODOS os portos gerados nesta corrida — concatenadas no
  `BoundingBoxes` do aisstream —, escuta ~75 s, acumula `PositionReport` e
  `ShipStaticData` por MMSI (`_agregar_ais`) e reparte as mensagens por
  porto por teste ponto-em-caixa (`_bbox_contem`/`_msg_em_bbox`); 50 ligações
  sequenciais de 60 s não cabiam no ciclo de 30 min do CI, uma janela com
  todas as caixas cabe. `carregar_portos` deriva `ais_bbox` (±
  `MARGEM_BBOX_GRAUS`, ~15 NM, em torno da coordenada de aproximação) para
  quem não o tem explícito no catálogo — só Lisboa tem caixa afinada
  (estuário do Tejo + Barra Sul); `ais_bbox_derivada` assinala a origem.
  `classificar_movimento` (função pura) classifica cada navio como
  entrada/saída/em_porto/indeterminado a partir de SOG/COG e da marcação
  instantânea para o porto (`_bearing_graus`), com limiares em `[ais]` de
  `regras.toml` (todos PLACEHOLDER). O `PositionReport` também transmite
  `NavigationalStatus` — captado em `nv["nav_status"]` por `_agregar_ais` —
  cuja interpretação (`AIS_STATUS_PARADO = {1, 5}` at anchor/moored;
  `AIS_STATUS_A_NAVEGAR = {0, 8}` under way) é semântica fixa do standard
  AIS, não um limiar, e por isso vive como constante no código, não em
  `regras.toml`; quando presente, é o sinal AUTORITATIVO para "em
  porto/fundeado" e manda sobre o SOG. `recolher_ais` (single-porto) continua
  a existir, mas `main` já só chama `recolher_ais_global`. Nunca lança
  exceção — falhas (sem chave, rede, handshake) viram o MESMO `erro` no
  dict de cada porto e uma nota/aviso discreto no painel, nunca crash. Desde
  2026-07-19, a rejeição da subscrição (ex.: `AISSTREAM_KEY` inválida) já
  não é silenciosa: o servidor devolve-a como mensagem de texto
  `{"error": "..."}`, sem `MetaData`/MMSI — `_agregar_ais` ignorava-a por
  não ter navio nenhum para agregar, e o painel mostrava "0 navios" sem
  aviso. `_erro_aisstream` (função pura) deteta essa mensagem ANTES da
  agregação, em `recolher_ais`/`recolher_ais_global`, e devolve-a como
  `erro` (prefixado `"aisstream: "`); `main` imprime ainda um aviso
  (`[AIS] aviso: 0 navios em toda a Europa é improvável`) se a recolha
  global não reportar erro mas ainda assim agregar 0 navios — era o
  provável motivo do "0 navios" observado na corrida de 2026-07-19.

## Convenções

- **UI em inglês** (desde a expansão Europa, por decisão do utilizador):
  todas as strings visíveis nas páginas geradas, incluindo os campos
  `descricao` de `regras.toml` (são mostrados tal-e-qual). Terminologia
  náutica inglesa correta (draught, UKC, HW/LW, slack water, NM).
- **Código, comentários, identificadores, commits e docs em português
  europeu.** Os identificadores internos (`verde`/`ambar`/`vermelho`,
  `PM`/`BM`, `entrada`/`saída`, classes CSS) ficam em PT — a tradução
  acontece só na apresentação (`ESTADO_ROTULO`, `ESTOFA_ROTULO`,
  `SENTIDO_ROTULO`). Os campos `fonte` de `[[regra]]` em `regras.toml`
  (mostrados na tabela "Rules in force" de cada página de porto) estão em
  **inglês** — são conteúdo visível do site, tal como `descricao`. Os
  restantes `fonte` do ficheiro (`[ukc]`, `[estofa]`, `[dimensoes]`,
  `[[regra_navio]]`, `[notas_regulamentares]`) nunca são renderizados em
  HTML nenhum e continuam em português europeu (proveniência interna, como
  o resto do código/docs).
- Um só ficheiro Python enquanto for razoável — o limite de ~1000 linhas é
  indicativo, não rígido; ultrapassar é tolerável se o ficheiro continuar
  coerente (em 2026-07-19, ~1600 linhas após a expansão Europa; os blocos
  candidatos a módulo próprio, se crescer mais, são o cliente WSS do AIS
  (~250 linhas) e a geração de HTML (`gerar_html_porto`+`gerar_html_landing`)).
  Sem frameworks nem dependências externas; stdlib apenas (3.11+: `tomllib`).
- HTML gerado por f-string no próprio script; sem templates externos.
  Design (2026-12-21): CSS em `CSS_BASE`/`CSS_PORTO`/`CSS_LANDING`. Fundo
  branco, mar `#0B3350`, tinta `#0C2536`, magenta `#B0257C` só para "agora" e
  placeholders; estados (`COR`) verde `#1B7F53` / âmbar `#F2B632` / vermelho
  `#C7362B` / sem dados `#5C6E7C`. A cor cheia é reservada ao estado; sem
  caixas à volta das secções. `PASSO_HORA` alinha células e curvas.
  Landing: uma linha por porto, problemas primeiro, faixa das próximas
  `HORAS_TIRA` h a partir de agora. `texto_cartao`/`_tira_estados` têm uma
  cópia em JS na landing — manter a par. `frases_janela` NÃO tem cópia: é
  calculada para cada hora e guardada em `data-janela`.
- Motivos sempre com unidade e limite ("0.5 NM (limit 1 NM)"), os mais graves
  primeiro (`_avaliar_regras`). Cada `[[regra]]` tem um `curto` para a landing.
- Mensagens das páginas são para quem lê, não para quem mantém: erros
  técnicos, chaves e nomes de variáveis só no log.
- Falhas de rede degradam com aviso, nunca com crash silencioso: painel
  parcial é aceitável, painel enganador não é.

## Comandos

```bash
python janelas_barra.py                # todos os portos → ports/*.html + index.html
python janelas_barra.py --porto lisboa --porto rotterdam   # só estes (teste rápido)
python janelas_barra.py --sem-apl      # saltar API APL (Lisboa fica só meteo-mar)
python janelas_barra.py --sem-ais      # saltar snapshot AIS (aisstream.io)
python janelas_barra.py --horas 96     # horizonte alargado
python -m py_compile janelas_barra.py  # sanity check
python teste_offline.py                # teste offline (obrigatório antes de commit)
```

Teste offline (sem rede): `python teste_offline.py` — fixtures sintéticas
para `avaliar_hora` (incl. sectores que cruzam o Norte), `avaliar_ukc`,
`extrair_navios`, `filtrar_em_porto`, `gerar_svg_mare`, `gerar_html_porto`, o
parser de frames WebSocket (`_ws_parse_frame`), a agregação AIS por MMSI
(`_agregar_ais`), a distância haversine, o teste ponto-em-caixa
(`_bbox_contem`), a marcação inicial (`_bearing_graus`), a derivação de
`ais_bbox` por `carregar_portos`, a classificação de movimento
(`classificar_movimento`, incl. a secção HTML "Live movements"), a conversão
de blocos "hourly" do Open-Meteo em linhas por hora (`_linhas_meteomar`,
incl. conversão de corrente km/h→kn e truncagem a `horas`), a repartição em
lotes de pedido HTTP (`_lotes`) e a deteção de rejeição de subscrição
aisstream.io (`_erro_aisstream`). Obrigatório antes de qualquer commit que
toque no motor de regras, no parser ou no HTML; o CI corre-o antes de
publicar.

## Estado atual e dívidas conhecidas

- [x] ~~Scraping APL nunca foi corrido contra o site real~~ — resolvido em
      2026-07-18: o site não usa `<table>` (grelha React) e as páginas de
      chegadas/partidas exigem pesquisa por datas; substituído o scraping
      DOM pela API JSON pública (ver "Fontes de dados"), validada em local
      e em produção.
- [x] Funcionalidades entretanto acrescentadas ao painel: curva de maré em
      SVG alinhada à timeline com PM/BM anotadas, secção "Em porto" via
      serviço `get-navios-em-porto` da APL, timeline interativa, dark mode
      automático com `theme-color`, e o CI a correr `teste_offline.py`
      antes de publicar em GitHub Pages.
- [x] Fase 1 (2026-07-19): dados horários alargados a visibilidade, `is_day`
      e corrente (Open-Meteo); regras horárias para visibilidade/corrente/
      embarque do piloto; regra por tipo de navio (RO-RO vs vento); margem
      de ondulação no UKC; deteção de janelas de estofa (PM/BM); rótulos
      GO/GO condicional/NO-GO nos textos de detalhe. Todos os novos
      limiares são PLACEHOLDER (por validar com piloto).
- [x] Expansão Europa (2026-07-19): catálogo `portos.toml` (~50 portos),
      geração multi-porto (`ports/<slug>.html` + landing), UI em inglês.
      Lisboa mantinha em exclusivo APL + AIS. Ver
      `docs/2026-07-19-expansao-europa-design.md` e o plano irmão.
- [x] Movimentos AIS para todos os portos (2026-07-19): `recolher_ais_global`
      (uma ligação aisstream.io para todos os portos), `ais_bbox` derivado
      por defeito (`carregar_portos`/`MARGEM_BBOX_GRAUS`) para quem não o
      tem explícito, `classificar_movimento` (entrada/saída/em_porto/
      indeterminado por SOG/COG) e secção "Live movements (AIS-derived)" em
      TODOS os portos. Lisboa mantém APL (ETA/ETD + In port now) e a secção
      antiga "Live AIS snapshot" por cima. Limiares novos em `[ais]` de
      `regras.toml`, todos PLACEHOLDER. Ver
      `docs/2026-07-19-movimentos-ais-todos-portos-design.md`. Isto resolve
      a leitura do Roadmap #7 que era alcançável com as fontes gratuitas do
      projeto — ETA/ETD agendado continua só em Lisboa (não há API pública
      equivalente à da APL para outros portos), mas passam a existir
      movimentos em direto (snapshot, não agendados) em todos.
- [ ] UKC mistura referenciais ZH/MSL (ver acima) e ignora squat e resposta
      vertical à ondulação — é UKC estático simplificado (agora com margem
      de ondulação aproximada, também PLACEHOLDER).
- [ ] Todos os limiares de swell/vento/período/visibilidade/corrente são
      PLACEHOLDER — e desde a expansão são GLOBAIS: os mesmos números para
      Gdansk e para Algeciras, sem calibração por porto (o banner do site
      avisa). Personalização por porto é o caminho natural (overrides no
      catálogo).
- [ ] `profundidade_zh = 15.0` de Lisboa (portos.toml) é ilustrativo —
      confirmar com carta IH; os outros portos nem têm o campo (UKC não
      avaliado fora de Lisboa).
- [ ] Coordenadas de aproximação dos portos novos são aproximadas (~±0,1°),
      escolhidas para o ponto de grelha meteo — refinar com o tempo.
- [ ] Estofa derivada de PM/BM do nível modelado (Open-Meteo), não da
      estofa real da corrente — desfasamento local não calibrado.
- [x] ~~O estado "atual" dos cartões da landing usa a hora local da máquina
      do CI como aproximação da hora local de cada porto (desvio máximo
      ~2-3 h nos extremos da Europa)~~ — resolvido 2026-12-21: `hora_porto`
      aplica o `utc_offset_seconds` do Open-Meteo na landing, nas páginas de
      porto ("Now", "Updated at", hora dos movimentos AIS) e no JS
      (`data-offset-s`; antes usava o fuso do browser).
- [x] Páginas antigas a mostrar GO (2026-12-21): o GitHub desativa workflows
      agendados após 60 dias sem commits; aconteceu a 2026-09-18 e o site
      ficou 3 meses a dizer "GO now". `JS_ATUALIDADE` compara no browser a
      hora de geração com `[atualidade] idade_max_h` (`regras.toml`) e, se
      excedida, mostra um aviso e esconde os estados. NÃO impede a
      desativação: é preciso reativar o workflow à mão (Actions → Enable
      workflow) e haver commits regulares.
- [x] Dados em falta contavam como GO (2026-12-21): `avaliar_hora` devolve
      `SEM_DADOS` ("insufficient data", cinzento, `?`) se alguma regra não
      puder ser avaliada e nenhuma disparar; âmbar/vermelho prevalecem
      (`_pior`/`_GRAVIDADE` — nunca combinar estados com `max()`).
- [x] Cartões da landing recalculados no browser a partir de
      `data-estados`/`data-causas` (mesma lógica de `texto_cartao`).
- [x] Crítica e melhorias (2026-12-22, ver
      `docs/2026-12-22-critica-e-plano-melhorias.md`): seta da corrente estava
      invertida (o Open-Meteo dá "para onde", não "de onde"); PM/BM só com
      oscilação ≥ `[estofa] amplitude_min_m`; o fim da previsão já não é
      apresentado como o fim do GO; secção "Live AIS snapshot" fundida com
      "Live movements".
- [x] Overrides por porto (2026-12-21): `[porto.regras.<id>]` em
      `portos.toml`, aplicadas por `regras_do_porto`. Só Lisboa usa (setor
      W/SW do swell; nos outros a regra não tem setor). FALTAM os valores
      validados por porto — não inventar.
- [x] Digitraffic (Finlândia, sem chave, CC BY 4.0): escalas agendadas de
      Helsínquia e AIS de Helsínquia/Talin, convertidos para o formato da
      APL/`_agregar_ais`. Estocolmo tem cobertura quase nula — não ligado.
      Barcelona tem dados abertos de escalas (opendata.portdebarcelona.cat,
      horários), mas bloqueou pedidos automáticos ao tentar validar.
- [x] UKC por avaliar (sem calado ou sem profundidade no catálogo) limita o
      navio a "conditional GO"; nunca GO.
- [ ] O job `manter-ativo` do CI tenta evitar a desativação aos 60 dias; só
      se confirma passado esse tempo sem commits.
- [x] As `[notas_regulamentares]` e a regra RO-RO são específicas de Lisboa
      e só aparecem lá (`portos = [...]`); notas de outros portos: por fazer.
- [x] ~~Passo "Gerar painel" do CI a demorar 7+ minutos~~ — resolvido
      2026-07-19: causa era a recolha meteo-mar (`recolher_meteomar`) a
      fazer 2 pedidos HTTP sequenciais ao Open-Meteo POR PORTO (~104
      pedidos para ~52 portos) + `time.sleep(0.3)` por porto + retries com
      pausa quando o Open-Meteo fazia throttling a tantos pedidos seguidos.
      Agora é em LOTE (`recolher_meteomar_lote`/`LOTE_METEO_PORTOS=12`): 2
      pedidos por lote de até 12 portos (5 lotes para 52 portos), pausa de
      cortesia só entre lotes. Smoke test local (`--sem-ais --sem-apl`,
      todos os portos, com rede real) passou de vários minutos para ~8 s.
- [x] ~~Rejeição da subscrição aisstream.io (ex.: chave inválida) passava
      silenciosa~~ — resolvido 2026-07-19: `_erro_aisstream` deteta a
      mensagem `{"error": "..."}` que o servidor manda quando recusa a
      subscrição (antes ignorada por `_agregar_ais`, por não ter
      MetaData/MMSI) e devolve-a como `erro` do porto; `main` avisa também
      se a recolha global não reportar erro mas agregar 0 navios em toda a
      Europa. Era o provável motivo do "0 navios" da corrida de 2026-07-19.
- [x] ~~"Em porto/fundeado" decidido só por SOG (adivinhado)~~ — resolvido:
      `classificar_movimento` usa agora `NavigationalStatus` do
      `PositionReport` (`AIS_STATUS_PARADO = {1, 5}` — at anchor/moored)
      como sinal AUTORITATIVO quando o navio o transmite; SOG < `sog_parado_kn`
      continua como fallback só quando não há status fiável. Códigos
      NavigationalStatus são semântica fixa do standard AIS (como opcodes
      WebSocket), não limiares — vivem no código (`AIS_STATUS_PARADO`/
      `AIS_STATUS_A_NAVEGAR`, junto a `MARGEM_BBOX_GRAUS`).
- [ ] `classificar_movimento` continua a inferir a DIREÇÃO (entrada/saída) de
      um rumo INSTANTÂNEO (COG) — um navio a manobrar ou de passagem pode
      ficar mal classificado; é snapshot, não tracking, e isto não mudou com
      o NavigationalStatus (que só melhora o "em porto/fundeado"). Os
      limiares `[ais]` (`sog_parado_kn`, `sog_a_navegar_kn`,
      `cog_tolerancia_graus`, `raio_movimento_mn`) continuam PLACEHOLDER
      globais, por validar com piloto.
- [ ] O AIS (recolha global e a secção "Live movements") depende da variável
      `AISSTREAM_KEY`; sem ela, degrada para "not available" em todos os
      portos (testado offline com fixtures). O CI já está ligado ao secret
      `secrets.AISSTREAM_KEY` (ver workflow). A camada de TRANSPORTE já foi
      validada contra o endpoint real `wss://stream.aisstream.io/v0/stream`
      em 2026-07-19 (DNS + TCP + TLS + upgrade WebSocket 101, via o próprio
      `_ws_handshake`, sem enviar credenciais). O que falta validar é a
      RECEÇÃO de dados reais (mensagens, volume, latência, cobertura das
      caixas), que exige o segredo definido em produção — não é validável
      offline nem sem chave.
- [ ] `ais_bbox` derivado por `MARGEM_BBOX_GRAUS` (±0,25°, ~15 NM) pode
      apanhar portos vizinhos próximos ou falhar bacias afastadas da
      coordenada de aproximação — aproximação, mesma dívida das próprias
      coordenadas; a refinar com o tempo.
- [ ] Volume AIS de ~50 caixas numa única janela (~75 s) é best-effort: com
      tráfego alto, o snapshot fica parcial (aceitável — é o que a janela
      apanhou, não é enganador, mas não é exaustivo).
- [ ] Em 2026-07-20 o AIS ficou indisponível por uma AVARIA EXTERNA do
      aisstream.io: o servidor de streaming `stream.aisstream.io`
      (IP 136.243.173.177) deixou de responder a ligações TCP (timeout no
      SYN), enquanto o site `aisstream.io` e o Open-Meteo continuaram a
      responder de imediato — logo não é bug do projeto, nem do runner do
      GitHub, nem da chave (a falha é ao nível TCP, antes sequer de
      TLS/subscrição). Confirmado por queixas públicas de terceiros no
      mesmo dia: github.com/aisstream/issues issues #26 ("Server
      Certificate Expired") e #27 ("Opening handshake has timed out").
      Histórico: o mesmo já acontecera em maio e junho de 2026 (problemas
      de certificado recorrentes). Implicação: o AIS depende de um
      serviço grátis com fiabilidade intermitente. O código já lida com
      isto (3 tentativas + backoff, degradação graciosa com aviso ao
      utilizador). Não há correção a fazer do nosso lado quando o serviço
      deles está em baixo — a recuperação é automática assim que o
      aisstream voltar. Alternativas gratuitas equivalentes (cobertura
      europeia, sem hardware) foram avaliadas e não existem: AISHub exige
      recetor físico próprio; os "free tier" comerciais não aguentam 52
      portos × 48 execuções/dia.

## Roadmap (por ordem de valor)

1. Limiares/overrides por porto no catálogo (`[porto.regras]`) — hoje as
   regras são globais para toda a Europa, o que é a maior fraqueza do
   painel multi-porto.
2. Substituir nível do mar Open-Meteo por previsões de maré oficiais
   (IH para PT; equivalentes por país) ou calibrar offsets MSL↔datum.
   A curva SVG existe mas continua alimentada pelo modelo.
3. Sessão com piloto(s): validar/preencher `regras.toml` (e, por porto,
   as futuras overrides); registar cada decisão no campo `fonte`.
4. `profundidade_zh` para mais portos do catálogo (hoje só Lisboa tem UKC);
   `ais_bbox` já cobre todos os portos (derivado — ver dívidas), mas as
   caixas derivadas por margem fixa ainda são candidatas a afinação manual
   caso alguma apanhe bacias vizinhas.
5. Alertas (e-mail/Telegram) quando um navio da lista de Lisboa cai em
   janela vermelha.
6. Regras por classe de navio (LOA/calado/tipo) em vez de globais.
7. Fontes de escalas (ETA/ETD) AGENDADAS para outros portos: só Helsínquia
   (Digitraffic) além de Lisboa; para os restantes não se conhece — ver
   `docs/2026-07-19-movimentos-ais-todos-portos-design.md` para a decisão
   tomada em alternativa (movimentos em direto via AIS, item concluído
   abaixo). Se um porto arranjar uma fonte de ETA/ETD equivalente à da APL
   (portal próprio com API), integrar como caso especial, tal como Lisboa.

Concluído entretanto: ~~reintegrar snapshot AIS~~ (2026-07-19, aisstream.io,
secret `AISSTREAM_KEY`); ~~movimentos AIS (entrada/saída/em porto) para
todos os portos~~ (2026-07-19, `recolher_ais_global` +
`classificar_movimento` — ver "Estado atual e dívidas conhecidas").
