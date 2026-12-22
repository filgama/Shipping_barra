# Crítica da aplicação e plano de melhorias (2026-12-22)

Análise do código, dos 52 painéis gerados com dados reais (22/12, 00:23 UTC) e
da acessibilidade (contraste, alvos de toque, texto) em telemóvel, claro e
escuro. Gravidade: **A** engana quem lê, **B** dificulta o uso, **C** polimento.

## O que estava errado

### Informação errada ou enganadora (A)
| # | Problema | Exemplo |
|---|---|---|
| 1 | Seta da corrente ao contrário: o Open-Meteo dá a direção para onde a corrente segue; o código tratava-a como proveniência | "0.3 kn SE↖" |
| 2 | Motivos em números crus, sem unidades | "Horizontal visibility: 1860 ≤ 3704" |
| 3 | O fim da previsão parecia o fim da janela GO, e a hora indicada era a última hora GO, não a do fecho | "Tue 01:00–Wed 23:00" |
| 4 | As frases da janela eram escritas na geração e não acompanhavam a hora; horas depois anunciavam uma janela já passada | "Next … Tue 01:00" às 09:00 |
| 5 | Marés inventadas em mares quase sem maré | 21 PM/BM em Gdansk, com 13 cm de amplitude |
| 6 | "HW/LW = slack water": a estofa da corrente não coincide com a PM/BM do nível | legenda e cartões |
| 7 | O detalhe mostrava só o swell, mas várias regras usam o mar total | swell 2.22 m, restrição 2.54 m |
| 8 | Navio NO-GO com "conditions within thresholds" como primeiro motivo | CALI, Lisboa |
| 9 | Navios fora do horizonte dentro de "in the forecast window" | 13 de 29 em Lisboa |

### Uso (B)
| # | Problema | Medida |
|---|---|---|
| 10 | Páginas enormes no telemóvel | Helsínquia 24 269 px, Lisboa 9 826 px |
| 11 | A página inicial não dizia porquê nem até quando | "GO now" |
| 12 | 24 cabeçalhos de país para 52 portos; problemas misturados com portos em GO | 5 532 px |
| 13 | Perto da meia-noite, 1/4 das faixas ficava vazio | eixo por dia de calendário |
| 14 | Recarga automática a cada 15 min apagava filtro, hora escolhida e secções abertas | `meta refresh` |
| 15 | Gráficos sem escala nem limites: linhas sem leitura | vento e ondas |
| 16 | Sem forma de guardar os portos que interessam | — |
| 17 | Em Lisboa, os mesmos navios AIS em duas secções | snapshot + movements |

### Linguagem e acessibilidade (B/C)
| # | Problema | Medida |
|---|---|---|
| 18 | Tipos de navio em português num site em inglês | "Porta-Contentores" |
| 19 | Mensagens para programadores | "no AISSTREAM_KEY configured" |
| 20 | Marcadores de navios âmbar sobre branco | contraste 1,82 (mínimo 3) |
| 21 | 72 paragens de Tab na timeline | — |
| 22 | Alvos de toque e textos pequenos | 26 px; 10–11 px |

### O que funciona e se mantém
Estado em cor cheia com texto e símbolo; curvas alinhadas às horas; aviso "NOT
an operational tool"; aviso OUTDATED; placeholders a magenta.

## Plano

**Fase 1 — dizer a verdade (1–9).** Motivos "valor (limite)" com unidades, os
mais graves primeiro. Janela "GO until …, then …", dizendo quando é a previsão
que acaba; frase calculada para cada hora e escolhida no browser. PM/BM só com
oscilação mínima (`[estofa] amplitude_min_m`, PLACEHOLDER). Mar total no detalhe.

**Fase 2 — página inicial (11–14, 16).** Uma linha por porto: estado e causa,
até quando, país como texto. Problemas primeiro, com opção por nome. Faixa das
próximas 48 h a partir de agora, igual para todos. Portos fixados no topo.

**Fase 3 — página de porto (10, 14, 15, 17).** Navios numa linha, por dia, só o
primeiro dia aberto; atrasados e além da previsão à parte. Gráficos com limites
e máximo diário. Regras recolhidas, com a contagem de placeholders à vista. Uma
só secção AIS. Recarga só quando ninguém está a usar a página.

**Fase 4 — linguagem e acessibilidade (18–22).** Tipos em inglês, mensagens
para quem lê, marcadores com contraste, setas do teclado na timeline, alvos de
44 px e texto de 12 px ou mais.

## Resultado

As quatro fases estão feitas. Altura no telemóvel (390 px): Helsínquia
24 269 → 3 820 px, Lisboa 9 826 → 2 974, Hamburgo 2 798 → 1 866, página inicial
5 532 → 4 969. Sem texto abaixo de 12 px nem contraste de texto abaixo de 4,5 nas
páginas medidas (inicial, Lisboa, Helsínquia, Hamburgo), claro e escuro. Os
marcadores de navios ficam com 30 px de largura, a largura de uma hora.

**Fora do plano, por depender de terceiros.** Limiares e profundidades reais por
porto (piloto/autoridade), marés oficiais, escalas nos restantes portos.
