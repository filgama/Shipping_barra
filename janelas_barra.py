#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
JANELAS DA BARRA — Porto de Lisboa
==================================
Cruza três fontes e gera um painel mobile-first (index.html):

  1. APL (portodelisboa.pt) ........ chegadas (ETA) e partidas (ETD) via a
                                     API JSON pública do portal (Liferay
                                     /api/jsonws/invoke) — sem browser
  2. Open-Meteo Marine + Forecast .. swell, mar total, período, direção,
                                     nível do mar (maré modelada) e vento —
                                     grátis, sem chave
  3. regras.toml ................... motor de regras com limiares editáveis,
                                     cada um com fonte identificada

Estados por hora: verde / âmbar / vermelho + motivos. Navios da lista APL
são posicionados na timeline pela ETA/ETD e recebem avaliação de UKC se o
calado for detetável.

USO:
    python janelas_barra.py                # recolha completa -> index.html
    python janelas_barra.py --sem-apl      # só meteo-mar (teste rápido)
    python janelas_barra.py --horas 96     # horizonte da previsão (defeito 72)
    python janelas_barra.py --sem-ais      # saltar snapshot AIS (aisstream.io)

AIS em direto (aisstream.io, uma única ligação global multi-porto — ver
recolher_ais_global): alimenta a secção "Live movements" (entrada/saída/em
porto, classificados por rumo) em TODOS os portos, e a secção "Live AIS
snapshot" (lista plana) em Lisboa. Requer a variável de ambiente
AISSTREAM_KEY (chave grátis em aisstream.io); sem ela as secções degradam
com uma nota discreta, sem crash.

Ver CLAUDE.md para arquitetura e convenções. AVISO: ferramenta informativa;
não substitui JUP, VTS, Capitania nem o juízo do piloto.
"""

import argparse
import base64
import gzip
import hashlib
import html
import json
import math
import os
import re
import socket
import ssl
import struct
import sys
import time
import tomllib
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

RAIZ = Path(__file__).parent
SAIDA = RAIZ / "index.html"

MARGEM_BBOX_GRAUS = 0.25  # ~15 NM; caixa AIS por defeito à volta da coordenada de aproximação (aproximada, como as próprias coordenadas — NÃO é limiar de decisão)

# Códigos NavigationalStatus do standard AIS (semântica fixa do protocolo,
# não limiares de decisão): interpretação autoritativa do estado do navio.
AIS_STATUS_PARADO = {1, 5}      # 1=at anchor, 5=moored -> em porto/fundeado
AIS_STATUS_A_NAVEGAR = {0, 8}   # 0=under way using engine, 8=under way sailing

# API JSON do portal APL (Liferay). Serviços descobertos no JS público das
# páginas "Previsão de chegadas/partidas"; datas em YYYY-MM-DD.
API_APL = "https://www.portodelisboa.pt/api/jsonws/invoke"
SERVICOS_APL = {
    "chegadas": ("Previsão de Chegadas (ETA)",
                 "/apl.processosweb/get-chegadas", True),
    "partidas": ("Previsão de Partidas (ETD)",
                 "/apl.processosweb/get-partidas", True),
    "em_porto": ("Navios em Porto",
                 "/apl.processoswebemporto/get-navios-em-porto", False),
}

ESTADOS = {"verde": 0, "ambar": 1, "vermelho": 2}
# Quarto estado: faltam dados para afirmar GO. Nunca é "verde por omissão".
SEM_DADOS = 3
ESTADO_NOME = {0: "verde", 1: "ambar", 2: "vermelho", SEM_DADOS: "none"}
# Gravidade para combinar avaliações: sem dados é pior do que verde, mas um
# âmbar/vermelho já demonstrado pelos dados disponíveis prevalece.
_GRAVIDADE = {0: 0, SEM_DADOS: 1, 1: 2, 2: 3}
# Semântica GO/NO-GO (doc de análise, secção 8) para os textos de detalhe;
# as cores/estados internos 0/1/2 e os nomes verde/ambar/vermelho mantêm-se.
ESTADO_ROTULO = {0: "GO", 1: "conditional GO", 2: "NO-GO",
                 SEM_DADOS: "insufficient data"}
# Rótulos UI (inglês) para os tipos internos de estofa PM/BM — os
# identificadores internos ficam em PT (convenção), só a UI é traduzida.
ESTOFA_ROTULO = {"PM": "HW", "BM": "LW"}
SENTIDO_ROTULO = {"entrada": "arrival", "saída": "departure"}

# Unidade de apresentação por parâmetro horário (regras.toml guarda os
# valores em SI/nós; a conversão para NM da visibilidade é só apresentação).
UNIDADE_PARAMETRO = {"swell_altura": "m", "swell_periodo": "s",
                     "onda_altura": "m", "vento_kn": "kn",
                     "rajada_kn": "kn", "visibilidade_m": "NM",
                     "corrente_kn": "kn"}
METROS_POR_NM = 1852.0

# Valores "não disponível" do standard AIS (semântica fixa, não limiares).
AIS_SOG_INDISPONIVEL = 102.3
AIS_COG_INDISPONIVEL = 360.0


def _pior(a: int, b: int) -> int:
    """O mais grave de dois estados (ver _GRAVIDADE)."""
    return max(a, b, key=_GRAVIDADE.__getitem__)


def hora_porto(offset_s: int | None, instante: datetime | None = None) -> datetime:
    """Hora local do porto (naive, como os tempos da previsão) no `instante`
    dado, ou agora. `offset_s` é o utc_offset_seconds do Open-Meteo; sem ele
    devolve UTC. Um `instante` naive é interpretado como hora da máquina."""
    instante = instante or datetime.now(timezone.utc)
    utc = instante.astimezone(timezone.utc).replace(tzinfo=None)
    return utc + timedelta(seconds=offset_s or 0)


def _fmt_limiar(regra: dict, valor: float) -> str:
    """Formata um limiar de regras.toml para a tabela "Rules in force":
    operador (≤/≥) + número + unidade de apresentação, p.ex. "≥ 2.5 m".
    A visibilidade converte-se de metros para NM só aqui — regras.toml
    continua em metros (fonte de verdade)."""
    operador = "≤" if regra.get("sentido") == "abaixo" else "≥"
    parametro = regra.get("parametro")
    if parametro == "visibilidade_m":
        valor = valor / METROS_POR_NM
    unidade = UNIDADE_PARAMETRO.get(parametro, "")
    if unidade:
        return f"{operador} {valor:g} {unidade}"
    return f"{operador} {valor:g}"


# ---------------------------------------------------------------------------
# Regras
# ---------------------------------------------------------------------------
def carregar_regras() -> dict:
    with open(RAIZ / "regras.toml", "rb") as f:
        return tomllib.load(f)


def regras_do_porto(regras: dict, porto: dict) -> dict:
    """Regras em vigor num porto: aplica as overrides `[porto.regras.<id>]`
    do catálogo (campos que substituem ou acrescentam aos da `[[regra]]` com
    esse id) e retira o que é específico de outros portos (`portos = [...]`
    em `[[regra_navio]]` e `[notas_regulamentares]`). Não altera `regras`."""
    overrides = porto.get("regras", {})
    desconhecidas = set(overrides) - {r.get("id") for r in regras.get("regra", [])}
    if desconhecidas:
        raise ValueError(f"{porto['slug']}: override de regra inexistente: "
                         f"{', '.join(sorted(desconhecidas))}")

    def aplica(bloco: dict) -> bool:
        return "portos" not in bloco or porto["slug"] in bloco["portos"]

    out = dict(regras)
    out["regra"] = [{**r, **overrides.get(r.get("id"), {})}
                    for r in regras.get("regra", [])]
    out["regra_navio"] = [r for r in regras.get("regra_navio", []) if aplica(r)]
    if not aplica(regras.get("notas_regulamentares", {})):
        out["notas_regulamentares"] = {}
    return out


def carregar_portos() -> list[dict]:
    """Lê portos.toml e valida o catálogo. Campos obrigatórios por porto:
    slug, nome, pais, bandeira, latitude, longitude. Slugs únicos.
    Todo porto sem `ais_bbox` explícito no catálogo recebe uma caixa
    derivada de ±MARGEM_BBOX_GRAUS em torno da coordenada de aproximação
    (formato aisstream: [[[lat_min,lon_min],[lat_max,lon_max]]]) — geometria
    de recolha aproximada, não limiar de decisão. `ais_bbox_derivada`
    assinala essa origem (False quando o catálogo já trazia a caixa, como
    Lisboa)."""
    with open(RAIZ / "portos.toml", "rb") as f:
        dados = tomllib.load(f)
    portos = dados.get("porto", [])
    if not portos:
        raise ValueError("portos.toml sem entradas [[porto]]")
    obrigatorios = ("slug", "nome", "pais", "bandeira",
                    "latitude", "longitude")
    vistos = set()
    for p in portos:
        for campo in obrigatorios:
            if campo not in p:
                raise ValueError(f"porto sem campo '{campo}': {p}")
        if p["slug"] in vistos:
            raise ValueError(f"slug duplicado em portos.toml: {p['slug']}")
        vistos.add(p["slug"])
        if "ais_bbox" in p:
            p["ais_bbox_derivada"] = False
        else:
            lat, lon = p["latitude"], p["longitude"]
            p["ais_bbox"] = [[[lat - MARGEM_BBOX_GRAUS, lon - MARGEM_BBOX_GRAUS],
                             [lat + MARGEM_BBOX_GRAUS, lon + MARGEM_BBOX_GRAUS]]]
            p["ais_bbox_derivada"] = True
    return portos


# ---------------------------------------------------------------------------
# Meteo-mar (Open-Meteo — sem chave)
# ---------------------------------------------------------------------------
def _com_tentativas(fn, tentativas=3, pausa_base=1.5):
    """Chama fn() com retries e pausa crescente — o CI corre dezenas de
    pedidos seguidos de um IP partilhado e o Open-Meteo por vezes recusa
    ou atrasa (throttling/erro transitório); re-levanta a última exceção
    se todas as tentativas falharem."""
    for tentativa in range(1, tentativas + 1):
        try:
            return fn()
        except Exception:
            if tentativa == tentativas:
                raise
            time.sleep(pausa_base * tentativa)


def _get_json(url: str) -> dict:
    def _pedir():
        # gzip: o Digitraffic responde 406 a quem não o aceite
        req = urllib.request.Request(url, headers={
            "User-Agent": "janelas-barra", "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=30) as r:
            corpo = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                corpo = gzip.decompress(corpo)
            return json.loads(corpo.decode())
    return _com_tentativas(_pedir)


# Tamanho de lote HTTP para os pedidos Open-Meteo — CONSTANTE TÉCNICA (não é
# limiar de decisão náutica: não entra na regra de ouro do projeto). As duas
# APIs Open-Meteo aceitam várias coordenadas por pedido
# (`latitude=a,b&longitude=c,d` -> array JSON, um objeto por coordenada, pela
# mesma ordem), o que permite pedir meteo-mar para N portos de uma vez em vez
# de 2 pedidos por porto — muito menos pedidos, muito menos throttling do
# Open-Meteo num CI que corre ~50 portos seguidos. O lote fica limitado (em
# vez de um único pedido com todos os portos) para conter o raio de falha de
# um pedido que corra mal e o tamanho da resposta JSON.
LOTE_METEO_PORTOS = 12


def _linhas_meteomar(hm: dict, hv: dict, horas: int) -> list[dict]:
    """Função PURA: converte os blocos "hourly" de UMA resposta marine +
    UMA resposta forecast (já isoladas para um único porto) na lista de
    dicts por hora usada pelo resto do pipeline: tempo, onda_altura,
    swell_*, nivel_mar, vento_kn, rajada_kn, vento_dir, corrente_kn,
    corrente_dir, visibilidade_m, e_dia (inclui a conversão de corrente de
    km/h para nós). Trunca a `horas` horas. Extraída de recolher_meteomar
    para ser testável offline com fixtures sintéticas, sem rede."""
    linhas = []
    for i, t in enumerate(hm["time"][:horas]):
        def g(bloco, chave):
            try:
                return bloco[chave][i]
            except (KeyError, IndexError):
                return None
        corrente_kmh = g(hm, "ocean_current_velocity")
        linhas.append({
            "tempo": t,
            "onda_altura": g(hm, "wave_height"),
            "onda_dir": g(hm, "wave_direction"),
            "onda_periodo": g(hm, "wave_period"),
            "swell_altura": g(hm, "swell_wave_height"),
            "swell_dir": g(hm, "swell_wave_direction"),
            "swell_periodo": g(hm, "swell_wave_period"),
            "nivel_mar": g(hm, "sea_level_height_msl"),
            "corrente_kn": (round(corrente_kmh * 0.539957, 1)
                            if corrente_kmh is not None else None),
            "corrente_dir": g(hm, "ocean_current_direction"),
            "vento_kn": g(hv, "wind_speed_10m"),
            "rajada_kn": g(hv, "wind_gusts_10m"),
            "vento_dir": g(hv, "wind_direction_10m"),
            "visibilidade_m": g(hv, "visibility"),
            "e_dia": g(hv, "is_day"),
        })
    return linhas


def _lotes(seq: list, n: int) -> list[list]:
    """Reparte `seq` em sublistas de tamanho `n`, preservando a ordem; o
    último lote pode ficar incompleto. Função pura, usada por
    recolher_meteomar_lote para agrupar os portos em lotes de pedido HTTP."""
    return [seq[i:i + n] for i in range(0, len(seq), n)]


def recolher_meteomar_lote(portos: list[dict], horas: int) -> tuple[dict, dict]:
    """Pede meteo-mar para VÁRIOS portos de uma vez, em lotes de
    LOTE_METEO_PORTOS (ver constante): as duas APIs Open-Meteo aceitam
    coordenadas em lista separada por vírgulas e devolvem um array JSON —
    um objeto por coordenada, na mesma ordem (com uma só coordenada
    devolvem um objeto simples, não um array; normalizamos os dois casos
    aqui). Devolve (previsoes, offsets): `offsets` é {slug: utc_offset_seconds}
    (hora local do porto, ver hora_porto) e `previsoes` é
    {slug: list[dict] | Exception}: se um lote falhar depois
    dos retries de _get_json, TODOS os portos desse lote recebem a mesma
    Exception como valor — a degradação fica contida ao lote, os restantes
    lotes continuam. Cortesia time.sleep(0.3) ENTRE LOTES (já não há um
    pedido por porto, por isso já não faz sentido a pausa ser por porto)."""
    dias = max(2, min(7, (horas // 24) + 1))
    out: dict = {}
    offsets: dict = {}
    lotes = _lotes(portos, LOTE_METEO_PORTOS)
    for indice_lote, lote in enumerate(lotes):
        lats = ",".join(str(p["latitude"]) for p in lote)
        lons = ",".join(str(p["longitude"]) for p in lote)
        try:
            marine = _get_json(
                "https://marine-api.open-meteo.com/v1/marine"
                f"?latitude={lats}&longitude={lons}"
                "&hourly=wave_height,wave_direction,wave_period,"
                "swell_wave_height,swell_wave_direction,swell_wave_period,"
                "sea_level_height_msl,ocean_current_velocity,ocean_current_direction"
                f"&timezone=auto&forecast_days={dias}"
            )
            vento = _get_json(
                "https://api.open-meteo.com/v1/forecast"
                f"?latitude={lats}&longitude={lons}"
                "&hourly=wind_speed_10m,wind_gusts_10m,wind_direction_10m,"
                "visibility,is_day"
                "&wind_speed_unit=kn"
                f"&timezone=auto&forecast_days={dias}"
            )
            # uma só coordenada -> a API devolve um objeto simples, não uma
            # lista de objetos; embrulha para tratar os dois casos em igual.
            respostas_marine = marine if isinstance(marine, list) else [marine]
            respostas_vento = vento if isinstance(vento, list) else [vento]
            for porto, rm, rv in zip(lote, respostas_marine, respostas_vento):
                out[porto["slug"]] = _linhas_meteomar(rm["hourly"], rv["hourly"], horas)
                offsets[porto["slug"]] = rv.get("utc_offset_seconds")
        except Exception as exc:
            # falha contida a este lote — os restantes lotes continuam
            for porto in lote:
                out[porto["slug"]] = exc
        if indice_lote < len(lotes) - 1:
            time.sleep(0.3)  # cortesia com o Open-Meteo, entre LOTES
    return out, offsets


def recolher_meteomar(porto: dict, horas: int) -> list[dict]:
    """Lista de dicts por hora (ver _linhas_meteomar). Wrapper fino sobre
    recolher_meteomar_lote com um único porto — mantido por compatibilidade
    (chamadores e testes que só querem um porto); o caminho principal
    (main) usa recolher_meteomar_lote diretamente para poupar pedidos
    HTTP."""
    resultado = recolher_meteomar_lote([porto], horas)[0][porto["slug"]]
    if isinstance(resultado, Exception):
        raise resultado
    return resultado


# ---------------------------------------------------------------------------
# Motor de regras
# ---------------------------------------------------------------------------
def avaliar_hora(hora: dict, regras: dict) -> tuple[int, list[str]]:
    """Devolve (estado, motivos) para uma hora de previsão: 0/1/2, ou
    SEM_DADOS se nenhuma regra disparar mas alguma não puder ser avaliada por
    falta de dados — ausência de dados nunca conta como GO."""
    estado, motivos, em_falta = 0, [], []
    dir_por_parametro = {"swell_altura": "swell_dir", "onda_altura": "onda_dir",
                         "vento_kn": "vento_dir", "rajada_kn": "vento_dir"}
    for r in regras.get("regra", []):
        val = hora.get(r["parametro"])
        if val is None:
            em_falta.append(f"no data: {r['descricao']}")
            continue
        # setor direcional opcional (suporta sectores que cruzam o Norte,
        # ex.: dir_min=300, dir_max=60)
        if "dir_min" in r:
            dchave = dir_por_parametro.get(r["parametro"])
            d = hora.get(dchave) if dchave else None
            if d is None:
                # sem direção só há dúvida se o valor atingir o limiar
                atinge = (val <= r["ambar"] if r.get("sentido") == "abaixo"
                          else val >= r["ambar"])
                if atinge:
                    em_falta.append(f"no direction data: {r['descricao']}")
                continue
            if r["dir_min"] <= r["dir_max"]:
                dentro = r["dir_min"] <= d <= r["dir_max"]
            else:
                dentro = d >= r["dir_min"] or d <= r["dir_max"]
            if not dentro:
                continue
        # sentido "abaixo": o valor é mau quando está ABAIXO do limiar
        # (ex.: visibilidade). Por defeito ("acima"), mau é quando ≥ limiar.
        if r.get("sentido") == "abaixo":
            if val <= r["vermelho"]:
                estado = max(estado, 2)
                motivos.append(f"{r['descricao']}: {val:g} ≤ {r['vermelho']:g}")
            elif val <= r["ambar"]:
                estado = max(estado, 1)
                motivos.append(f"{r['descricao']}: {val:g} ≤ {r['ambar']:g}")
        else:
            if val >= r["vermelho"]:
                estado = max(estado, 2)
                motivos.append(f"{r['descricao']}: {val:g} ≥ {r['vermelho']:g}")
            elif val >= r["ambar"]:
                estado = max(estado, 1)
                motivos.append(f"{r['descricao']}: {val:g} ≥ {r['ambar']:g}")
    if em_falta:
        estado = _pior(estado, SEM_DADOS)
    return estado, motivos + em_falta


def avaliar_ukc(calado: float, nivel_mar, regras: dict, onda_altura=None,
                profundidade_zh=None):
    """UKC estático simplificado. nivel_mar da Open-Meteo é relativo ao MSL;
    usamos profundidade ZH + nível como aproximação de altura de água.
    `profundidade_zh` vem do catálogo portos.toml (campo opcional por
    porto) — já não é lido de regras["canal"], que deixou de existir.
    Se `onda_altura` (Hs) for fornecida, subtrai à folga uma margem de
    ondulação (fração empírica configurável em regras.toml, aproximação tipo
    PIANC de resposta vertical do navio à ondulação). Devolve (estado, texto)
    ou None se faltar calado/nível. Se faltar `profundidade_zh` (porto sem o
    dado no catálogo), devolve o mesmo formato (estado, texto) mas com uma
    avaliação "sem dados" — o chamador só passa profundidade_zh quando o
    porto a tem; o argumento existe aqui para o comportamento ser explícito
    e testável."""
    if calado is None or nivel_mar is None:
        return None
    if profundidade_zh is None:
        return 1, "UKC not assessed: no reference depth configured for this port"
    prof = profundidade_zh
    altura_agua = prof + nivel_mar
    folga = altura_agua - calado
    if calado <= 0:
        return None
    u = regras["ukc"]
    folga_efetiva = folga
    margem_txt = ""
    if onda_altura is not None:
        frac = u.get("margem_ondulacao_frac")
        if frac:
            margem = frac * onda_altura
            folga_efetiva = folga - margem
            margem_txt = f" (−{margem:.1f} m swell allowance)"
    pct = folga_efetiva / calado
    txt = (f"water ≈{altura_agua:.1f} m, clearance {folga_efetiva:.1f} m"
           f"{margem_txt} ({pct:.0%} of draught)")
    if pct < u["folga_minima_pct"]:
        return 2, "insufficient UKC: " + txt
    if pct < u["folga_ambar_pct"]:
        return 1, "marginal UKC: " + txt
    return 0, "UKC ok: " + txt


def avaliar_navio_tipo(navio: dict, hora: dict, regras: dict) -> list[tuple[int, str]]:
    """Regras específicas por tipo de navio (ex.: RO-RO vs vento), definidas
    em regras.toml como `[[regra_navio]]`. Para vento, considera também a
    rajada quando disponível e usa o pior dos dois. Devolve lista de
    (estado, motivo)."""
    tipo = (navio.get("tipo") or "").lower()
    resultados = []
    for r in regras.get("regra_navio", []):
        tipos = [t.lower() for t in r.get("tipos", [])]
        if not any(t in tipo for t in tipos):
            continue
        val = hora.get(r["parametro"])
        raj = hora.get("rajada_kn") if r["parametro"] == "vento_kn" else None
        candidatos = [v for v in (val, raj) if v is not None]
        if not candidatos:
            continue
        pior = max(candidatos)
        vermelho, ambar = r.get("vermelho"), r.get("ambar")
        if vermelho is not None and pior >= vermelho:
            resultados.append((2, f"{r['descricao']}: {pior:g} ≥ {vermelho:g}"))
        elif ambar is not None and pior >= ambar:
            resultados.append((1, f"{r['descricao']}: {pior:g} ≥ {ambar:g}"))
    return resultados


def detetar_estofas(previsao: list[dict], regras: dict) -> list[dict]:
    """Deteta preia-mares/baixa-mares (máximos/mínimos locais) na curva de
    nivel_mar — mesma lógica de deteção usada em gerar_svg_mare. Devolve
    lista de {"indice", "tipo": "PM"/"BM", "tempo"}. `regras` é aceite para
    consistência de assinatura (janela_min de [estofa] é usada pelos
    chamadores, não aqui). NOTA: a estofa da CORRENTE não coincide
    necessariamente com a PM/BM do nível modelado (ver [estofa] em
    regras.toml) — desfasamento local não calibrado."""
    valores = [h.get("nivel_mar") for h in previsao]
    pares = [(i, v) for i, v in enumerate(valores) if v is not None]
    estofas = []
    for k in range(1, len(pares) - 1):
        i, v = pares[k]
        antes, depois = pares[k - 1][1], pares[k + 1][1]
        pm = v >= antes and v > depois
        bm = v <= antes and v < depois
        if pm or bm:
            estofas.append({"indice": i, "tipo": "PM" if pm else "BM",
                            "tempo": previsao[i]["tempo"]})
    return estofas


def avaliar_navio(n: dict, previsao: list[dict], avaliacoes: list[tuple],
                   regras: dict, estofas: list[dict], profundidade_zh=None):
    """Avalia um navio cruzando a hora da ETA/ETD com a previsão/regras
    (UKC + regras por tipo) e a proximidade a uma estofa. Partilhada pelos
    cartões e pelos marcadores da timeline — para não duplicar a lógica.
    `profundidade_zh` vem do catálogo portos.toml (só a APL/navios de
    Lisboa a fornecem por agora); sem ela, avaliar_ukc devolve "sem dados"
    em vez de crashar. Devolve (estado, motivos, nota_estofa,
    idx_na_previsao); estado é None se não houver hora reconhecida ou esta
    cair fora do horizonte."""
    if n["momento"] is None:
        return None, ["no recognisable date in the APL data"], None, None
    alvo = n["momento"].strftime("%Y-%m-%dT%H:00")
    idx = next((i for i, h in enumerate(previsao) if h["tempo"] == alvo), None)
    if idx is None:
        return None, ["outside the forecast horizon"], None, None
    estado_n, motivos_n = avaliacoes[idx]
    motivos_n = list(motivos_n) or ["conditions within thresholds"]
    ukc = avaliar_ukc(n["calado"], previsao[idx]["nivel_mar"], regras,
                      previsao[idx].get("onda_altura"), profundidade_zh)
    # sem UKC avaliado, o melhor que se pode dizer é "conditional GO"
    if profundidade_zh is None:
        estado_n = _pior(estado_n, 1)
        motivos_n.append("UKC not assessed: no reference depth configured "
                         "for this port")
    elif ukc:
        estado_n = _pior(estado_n, ukc[0])
        motivos_n.append(ukc[1])
    elif n["calado"] is None:
        estado_n = _pior(estado_n, 1)
        motivos_n.append("draught not detected — UKC not assessed")
    elif previsao[idx]["nivel_mar"] is None:
        estado_n = _pior(estado_n, SEM_DADOS)
        motivos_n.append("no sea level data — UKC not assessed")
    for est_nav, motivo_nav in avaliar_navio_tipo(n, previsao[idx], regras):
        estado_n = _pior(estado_n, est_nav)
        motivos_n.append(motivo_nav)
    nota_estofa = None
    if estofas:
        janela_estofa = regras.get("estofa", {}).get("janela_min")
        # ao minuto: a ETA raramente cai na hora certa da previsão
        def _dist_min(es):
            quando = datetime.strptime(es["tempo"], "%Y-%m-%dT%H:%M")
            return abs((quando - n["momento"]).total_seconds()) / 60
        prox = min(estofas, key=_dist_min)
        delta_min = _dist_min(prox)
        hh_estofa = prox["tempo"][11:13]
        rot_estofa = ESTOFA_ROTULO.get(prox["tipo"], prox["tipo"])
        if janela_estofa and delta_min <= janela_estofa:
            nota_estofa = (f"ETA within {delta_min:g} min of slack water "
                           f"({rot_estofa} {hh_estofa}h)")
        else:
            nota_estofa = (f"ETA outside the slack-water window "
                           f"({rot_estofa} {hh_estofa}h)")
    return estado_n, motivos_n, nota_estofa, idx


# Duração mínima de uma sequência de horas GO para ser destacada no resumo
# textual do topo da timeline — é um parâmetro de APRESENTAÇÃO (evita
# anunciar "janelas" de 1h que não servem de nada na prática), não um
# limiar de decisão náutica; não vive em regras.toml por isso mesmo.
JANELA_MIN_HORAS = 3

DIAS_SEMANA_ABREV = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _fmt_dia_hora(tempo_iso: str) -> str:
    dt = datetime.strptime(tempo_iso, "%Y-%m-%dT%H:%M")
    return f"{DIAS_SEMANA_ABREV[dt.weekday()]} {dt.strftime('%H')}:00"


def resumo_janelas(previsao: list[dict], avaliacoes: list[tuple],
                    agora: datetime | None = None) -> list[str]:
    """Frases de resumo calculadas a partir de 'agora': a próxima sequência
    contínua de horas verdes (GO) com duração >= JANELA_MIN_HORAS, e a
    próxima hora vermelha (NO-GO). Devolve 0-2 frases."""
    agora = agora or datetime.now()
    agora_iso = agora.strftime("%Y-%m-%dT%H:00")
    inicio = next((i for i, h in enumerate(previsao) if h["tempo"] >= agora_iso), 0)
    n = len(previsao)
    frases = []
    i = inicio
    while i < n:
        if avaliacoes[i][0] != 0:
            i += 1
            continue
        j = i
        while j < n and avaliacoes[j][0] == 0:
            j += 1
        if j - i >= JANELA_MIN_HORAS:
            ini, fim = previsao[i]["tempo"], previsao[j - 1]["tempo"]
            # o dia do fim só se omite quando é o mesmo do início
            fim_txt = (f"{fim[11:13]}:00" if fim[:10] == ini[:10]
                       else _fmt_dia_hora(fim))
            frases.append(f"Next continuous GO window: {_fmt_dia_hora(ini)}"
                          f"–{fim_txt} ({j - i} h)")
            break
        i = j
    prox_no_go = next((h for h, a in zip(previsao[inicio:], avaliacoes[inicio:])
                       if a[0] == 2), None)
    if prox_no_go:
        frases.append(f"Next NO-GO: {_fmt_dia_hora(prox_no_go['tempo'])}")
    return frases


def resumo_landing(previsao: list[dict], avaliacoes: list[tuple],
                   agora: datetime) -> tuple[int, str | None]:
    """(estado da hora corrente, próxima janela verde) para o cartão da
    landing. `agora` é a hora LOCAL do porto (ver hora_porto). A janela é
    "now", um texto "Sat 14:00", ou None se não houver."""
    agora_iso = agora.strftime("%Y-%m-%dT%H:00")
    idx = next((i for i, h in enumerate(previsao) if h["tempo"] >= agora_iso), 0)
    estado = avaliacoes[idx][0]
    if estado == 0:
        return estado, "now"
    prox = next((h for h, a in zip(previsao[idx:], avaliacoes[idx:])
                 if a[0] == 0), None)
    return estado, _fmt_dia_hora(prox["tempo"]) if prox else None


SETORES = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def cardeal_seta(graus) -> tuple[str, str]:
    """Direção meteorológica (proveniência) → (ponto cardeal, seta do rumo).
    Convenção náutica: 'swell de NW' — o nome diz de onde vem; a seta
    aponta para onde o fluxo segue (proveniência + 180°)."""
    if graus is None:
        return "", ""
    g = float(graus) % 360
    nome = SETORES[int((g + 11.25) // 22.5) % 16]
    rumo = (g + 180) % 360
    seta = "↑↗→↘↓↙←↖"[int(((rumo + 22.5) % 360) // 45)]
    return nome, seta


# ---------------------------------------------------------------------------
# AIS em direto (aisstream.io) — snapshot por WebSocket, stdlib apenas
# ---------------------------------------------------------------------------
# Sem chave AISSTREAM_KEY (env/secret), esta secção inteira é ignorada e o
# painel degrada com uma nota discreta — nunca crasha. Cliente WSS mínimo:
# handshake HTTP Upgrade + framing RFC 6455 implementados à mão (só stdlib:
# socket/ssl/base64/hashlib/struct), porque aisstream.io só fala WebSocket.

AIS_URL = "wss://stream.aisstream.io/v0/stream"
# Constantes TÉCNICAS de rede (retries/timeout/backoff da ligação WSS) — não
# são limiares de decisão náutica, ficam fora de regras.toml no mesmo
# espírito de LOTE_METEO_PORTOS: parâmetros de robustez de transporte, não
# critérios GO/NO-GO.
AIS_TENTATIVAS = 3          # nº máximo de tentativas de recolha por corrida
AIS_TIMEOUT_LIGACAO_S = 20  # margem para estabelecer TCP+handshake (era 10)
AIS_BACKOFF_S = 3.0         # pausa base entre tentativas, cresce com a tentativa
# A caixa geográfica de subscrição já não é uma constante fixa da Barra Sul:
# vem de porto["ais_bbox"] (catálogo portos.toml — explícito para Lisboa,
# derivado por carregar_portos/MARGEM_BBOX_GRAUS para os restantes).
# recolher_ais_global concatena as caixas de todos os portos numa única
# subscrição. Filtro TÉCNICO de subscrição (não é um limiar de decisão
# náutica), no mesmo espírito de JANELA_PORTO_DIAS acima.
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_parse_frame(buf: bytes):
    """Extrai um frame WebSocket (RFC 6455) do início de `buf`. Devolve
    (opcode, payload, resto) com o payload já desmascarado, ou None se o
    buffer ainda não tiver um frame completo (o chamador deve ler mais bytes
    e tentar de novo). Suporta comprimentos de 7/16/64 bits; o bit FIN não
    entra no tuplo — quem trata fragmentação lê-o do byte 0 do buffer antes
    de invocar esta função."""
    if len(buf) < 2:
        return None
    b0, b1 = buf[0], buf[1]
    opcode = b0 & 0x0F
    mascarado = bool(b1 & 0x80)
    comp = b1 & 0x7F
    i = 2
    if comp == 126:
        if len(buf) < i + 2:
            return None
        comp = struct.unpack(">H", buf[i:i + 2])[0]
        i += 2
    elif comp == 127:
        if len(buf) < i + 8:
            return None
        comp = struct.unpack(">Q", buf[i:i + 8])[0]
        i += 8
    chave_mask = b""
    if mascarado:
        if len(buf) < i + 4:
            return None
        chave_mask = buf[i:i + 4]
        i += 4
    if len(buf) < i + comp:
        return None
    payload = buf[i:i + comp]
    if mascarado:
        payload = bytes(c ^ chave_mask[k % 4] for k, c in enumerate(payload))
    return opcode, payload, buf[i + comp:]


def _ws_frame(opcode: int, payload: bytes = b"") -> bytes:
    """Frame client→server, sempre mascarado (obrigatório por RFC 6455)."""
    b0 = 0x80 | opcode  # FIN=1 (não fragmentamos o que enviamos)
    comp = len(payload)
    if comp <= 125:
        cab = bytes([b0, 0x80 | comp])
    elif comp <= 0xFFFF:
        cab = bytes([b0, 0x80 | 126]) + struct.pack(">H", comp)
    else:
        cab = bytes([b0, 0x80 | 127]) + struct.pack(">Q", comp)
    chave_mask = os.urandom(4)
    mascarado = bytes(c ^ chave_mask[k % 4] for k, c in enumerate(payload))
    return cab + chave_mask + mascarado


def _ws_handshake(sock, host: str, caminho: str) -> bytes:
    """Handshake HTTP Upgrade → WebSocket. Devolve os bytes lidos a mais
    (já a seguir ao \\r\\n\\r\\n) para não se perderem no framing."""
    chave = base64.b64encode(os.urandom(16)).decode()
    pedido = (f"GET {caminho} HTTP/1.1\r\nHost: {host}\r\n"
             "Upgrade: websocket\r\nConnection: Upgrade\r\n"
             f"Sec-WebSocket-Key: {chave}\r\nSec-WebSocket-Version: 13\r\n\r\n")
    sock.sendall(pedido.encode())
    resposta = b""
    while b"\r\n\r\n" not in resposta:
        bloco = sock.recv(4096)
        if not bloco:
            raise ConnectionError("ligação fechada durante o handshake WS")
        resposta += bloco
    cabecalho, _, resto = resposta.partition(b"\r\n\r\n")
    linha_estado = cabecalho.split(b"\r\n", 1)[0]
    if b"101" not in linha_estado:
        raise ConnectionError(f"handshake WS recusado: {linha_estado!r}")
    esperado = base64.b64encode(
        hashlib.sha1((chave + _WS_GUID).encode()).digest())
    if esperado not in cabecalho:
        raise ConnectionError("Sec-WebSocket-Accept não corresponde")
    return resto


def _ws_recv_json(url: str, subscricao: dict, segundos: float) -> list[bytes]:
    """Liga por WSS, envia `subscricao` como frame de texto e escuta durante
    `segundos`, devolvendo os payloads (bytes) de cada mensagem de texto
    recebida (frames de continuação são concatenados). Responde a pings com
    pong; ignora o resto; termina em close ou fim do tempo."""
    partes = urllib.parse.urlsplit(url)
    host, porta = partes.hostname, partes.port or 443
    caminho = partes.path or "/"
    mensagens: list[bytes] = []
    ctx = ssl.create_default_context()
    with socket.create_connection((host, porta),
                                  timeout=AIS_TIMEOUT_LIGACAO_S) as bruto:
        with ctx.wrap_socket(bruto, server_hostname=host) as sock:
            buf = _ws_handshake(sock, host, caminho)
            sock.sendall(_ws_frame(0x1, json.dumps(subscricao).encode()))
            sock.settimeout(2.0)
            frag = bytearray()
            fim = time.monotonic() + segundos
            while time.monotonic() < fim:
                resultado = _ws_parse_frame(buf)
                while resultado is not None:
                    fin = bool(buf[0] & 0x80)
                    opcode, payload, buf = resultado
                    if opcode in (0x0, 0x1):
                        frag += payload
                        if fin:
                            mensagens.append(bytes(frag))
                            frag = bytearray()
                    elif opcode == 0x9:  # ping -> pong
                        try:
                            sock.sendall(_ws_frame(0xA, payload))
                        except OSError:
                            pass
                    elif opcode == 0x8:  # close
                        return mensagens
                    # 0x2 binário, 0xA pong: ignorados
                    resultado = _ws_parse_frame(buf)
                try:
                    bloco = sock.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not bloco:
                    break
                buf += bloco
    return mensagens


def _haversine_mn(lat1, lon1, lat2, lon2) -> float:
    """Distância aproximada entre duas coordenadas, em milhas náuticas
    (1 MN = 1852 m). Fórmula geométrica standard, não é limiar de decisão."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a)) / 1852.0


def _bbox_contem(bbox, lat, lon) -> bool:
    """True se (lat, lon) cai em alguma caixa de `bbox` (formato aisstream:
    lista de [[lat_min,lon_min],[lat_max,lon_max]]). Função pura, geometria
    de teste ponto-em-caixa — não é limiar de decisão."""
    for caixa in bbox:
        (lat_min, lon_min), (lat_max, lon_max) = caixa
        if lat_min <= lat <= lat_max and lon_min <= lon <= lon_max:
            return True
    return False


def _bearing_graus(lat1, lon1, lat2, lon2) -> float:
    """Marcação inicial (rumo ortodrómico) de (lat1,lon1) para (lat2,lon2),
    em graus [0,360). Fórmula standard (atan2); geometria, não é limiar de
    decisão."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(x, y)) % 360


def classificar_movimento(navio: dict, porto: dict, regras: dict) -> str:
    """Classifica o movimento aparente de um navio a partir de um snapshot
    AIS instantâneo — heurística de SOG/COG, NÃO tracking: continua a ser
    snapshot, e a DIREÇÃO (entrada/saída) continua inferida de um rumo
    instantâneo, não de trajetória — um navio a manobrar ou de passagem pode
    ficar mal classificado numa única leitura. O que melhora aqui é o
    "em porto/fundeado": quando o navio transmite `NavigationalStatus` (ver
    AIS_STATUS_PARADO/AIS_STATUS_A_NAVEGAR — semântica fixa do standard AIS,
    não limiares), esse estado DECLARADO é autoritativo e manda sobre o SOG;
    sem ele, cai-se no fallback antigo por SOG. Devolve "entrada" | "saida" |
    "em_porto" | "indeterminado". Lê os limiares em regras["ais"] (regra de
    ouro: nenhum número aqui — os `.get(..., defeito)` abaixo são só
    robustez defensiva caso falte a secção, os valores reais vêm sempre de
    regras.toml). Função pura, testável offline."""
    cfg = regras.get("ais", {})
    raio = cfg.get("raio_movimento_mn")
    dist = navio.get("distancia_mn")
    if raio is not None and dist is not None and dist > raio:
        return "indeterminado"
    nav_status = navio.get("nav_status")
    if nav_status is not None and nav_status in AIS_STATUS_PARADO:
        return "em_porto"   # estado declarado pelo navio, autoritativo
    sog = navio.get("sog")
    if sog is None:
        return "indeterminado"
    sog_parado = cfg.get("sog_parado_kn", 0.5)
    sog_navegar = cfg.get("sog_a_navegar_kn", 3.0)
    if sog < sog_parado:
        return "em_porto"   # fallback: sem status fiável, decide por SOG
    cog = navio.get("cog")
    lat, lon = navio.get("lat"), navio.get("lon")
    a_navegar = nav_status in AIS_STATUS_A_NAVEGAR or sog >= sog_navegar
    if (a_navegar and cog is not None
            and lat is not None and lon is not None):
        marcacao = _bearing_graus(lat, lon, porto["latitude"], porto["longitude"])
        diferenca = abs(cog - marcacao) % 360
        if diferenca > 180:
            diferenca = 360 - diferenca
        tolerancia = cfg.get("cog_tolerancia_graus", 90)
        if diferenca <= tolerancia:
            return "entrada"
        if diferenca >= 180 - tolerancia:
            return "saida"
    return "indeterminado"


def _limpar_indisponiveis(nv: dict) -> None:
    """Troca por None os valores AIS que significam "não disponível"
    (SOG 102.3, COG 360), que de outro modo passariam por leituras reais."""
    if nv.get("sog") is not None and nv["sog"] >= AIS_SOG_INDISPONIVEL:
        nv["sog"] = None
    if nv.get("cog") is not None and nv["cog"] >= AIS_COG_INDISPONIVEL:
        nv["cog"] = None


def _agregar_ais(mensagens: list[dict], porto: dict) -> list[dict]:
    """Agrega mensagens AIS (PositionReport + ShipStaticData, formato
    aisstream.io) por MMSI, fundindo posição, estado de navegação
    (NavigationalStatus) e ficha estática. Devolve uma lista de navios
    ordenada por distância a `porto` (entrada do catálogo portos.toml — usa
    latitude/longitude). Função pura — testável offline com fixtures JSON
    sintéticas."""
    navios: dict = {}
    for msg in mensagens:
        meta = msg.get("MetaData") or {}
        mmsi = meta.get("MMSI")
        if mmsi is None:
            continue
        nv = navios.setdefault(mmsi, {"mmsi": mmsi})
        if (meta.get("ShipName") or "").strip():
            nv["nome"] = meta["ShipName"].strip()
        if meta.get("latitude") is not None:
            nv["lat"] = meta["latitude"]
        if meta.get("longitude") is not None:
            nv["lon"] = meta["longitude"]
        tipo_msg = msg.get("MessageType")
        corpo = (msg.get("Message") or {}).get(tipo_msg) or {}
        if tipo_msg == "PositionReport":
            for campo, chave in (("Sog", "sog"), ("Cog", "cog"),
                                 ("Latitude", "lat"), ("Longitude", "lon")):
                if corpo.get(campo) is not None:
                    nv[chave] = corpo[campo]
            _limpar_indisponiveis(nv)
            # 0 é um NavigationalStatus válido ("under way using engine") —
            # testar `is not None`, não truthiness, para não o perder.
            if corpo.get("NavigationalStatus") is not None:
                nv["nav_status"] = corpo["NavigationalStatus"]
        elif tipo_msg == "ShipStaticData":
            if (corpo.get("Name") or "").strip():
                nv["nome"] = corpo["Name"].strip()
            if corpo.get("ImoNumber"):
                nv["imo"] = str(corpo["ImoNumber"])
            if (corpo.get("Destination") or "").strip():
                nv["destino"] = corpo["Destination"].strip()
            if corpo.get("MaximumStaticDraught"):
                nv["calado"] = corpo["MaximumStaticDraught"]
            dim = corpo.get("Dimension") or {}
            a, b, c, d = (dim.get("A"), dim.get("B"),
                         dim.get("C"), dim.get("D"))
            if a is not None and b is not None:
                nv["loa"] = a + b
            if c is not None and d is not None:
                nv["boca"] = c + d
    lat0, lon0 = porto["latitude"], porto["longitude"]
    out = []
    for nv in navios.values():
        nv.setdefault("nome", f"MMSI {nv['mmsi']}")
        if nv.get("lat") is not None and nv.get("lon") is not None:
            nv["distancia_mn"] = _haversine_mn(lat0, lon0, nv["lat"], nv["lon"])
        else:
            nv["distancia_mn"] = None
        out.append(nv)
    out.sort(key=lambda n: (n["distancia_mn"] is None, n["distancia_mn"] or 0))
    return out


def _erro_aisstream(mensagens: list[dict]) -> str | None:
    """Texto do erro reportado pelo próprio aisstream.io, se alguma
    mensagem o trouxer. Quando a subscrição é rejeitada (ex.: chave
    inválida), o servidor manda uma mensagem de texto tipo
    {"error": "..."} em vez de PositionReport/ShipStaticData — sem
    MetaData/MMSI, por isso _agregar_ais ignora-a silenciosamente e o
    painel mostrava "0 navios" sem aviso nenhum. Aceita a chave "error" com
    E maiúscula ou minúscula; devolve o valor convertido a str do primeiro
    dict que a tiver, ou None se nenhuma mensagem tiver essa chave. Função
    pura, testável offline."""
    for msg in mensagens:
        for chave in ("error", "Error"):
            if chave in msg:
                return str(msg[chave])
    return None


def recolher_ais(chave: str, porto: dict, segundos: int = 60) -> dict:
    """Snapshot AIS de ~`segundos` via aisstream.io, na caixa geográfica
    `porto["ais_bbox"]` (catálogo portos.toml — só quem a tem chama isto).
    Nunca lança exceção — qualquer falha (rede, handshake, chave inválida)
    vira `erro` no dict devolvido, para o painel degradar com um aviso em
    vez de crashar."""
    quando = datetime.now()
    try:
        subscricao = {"APIKey": chave, "BoundingBoxes": porto["ais_bbox"],
                      "FilterMessageTypes": ["PositionReport", "ShipStaticData"]}
        brutos = _ws_recv_json(AIS_URL, subscricao, float(segundos))
        mensagens = []
        for b in brutos:
            try:
                mensagens.append(json.loads(b.decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
        erro_subscricao = _erro_aisstream(mensagens)
        if erro_subscricao:
            # subscrição rejeitada (ex.: chave inválida) — não prosseguir
            # para a agregação, que ignoraria esta mensagem em silêncio.
            return {"navios": [], "erro": f"aisstream: {erro_subscricao}",
                   "quando": quando, "segundos": segundos}
        navios = _agregar_ais(mensagens, porto)
        return {"navios": navios, "erro": None, "quando": quando,
               "segundos": segundos}
    except Exception as exc:
        return {"navios": [], "erro": str(exc), "quando": quando,
               "segundos": segundos}


def _posicao_msg(msg: dict) -> tuple[float, float] | None:
    """Posição (lat, lon) de uma mensagem AIS bruta: primeiro de
    `MetaData.latitude`/`longitude` (minúsculas, como o aisstream.io as
    manda), com fallback ao corpo do `MessageType` (`Latitude`/`Longitude`,
    maiúsculas — ex.: PositionReport). Devolve None sem posição
    reconhecível. Função pura, usada por `_msg_em_bbox` e para o
    diagnóstico `com_posicao` de `recolher_ais_global`."""
    meta = msg.get("MetaData") or {}
    lat, lon = meta.get("latitude"), meta.get("longitude")
    if lat is None or lon is None:
        corpo = (msg.get("Message") or {}).get(msg.get("MessageType")) or {}
        lat = corpo.get("Latitude", lat)
        lon = corpo.get("Longitude", lon)
    if lat is None or lon is None:
        return None
    return lat, lon


def _msg_em_bbox(msg: dict, bbox) -> bool:
    """Posição de uma mensagem AIS bruta (ver `_posicao_msg`) dentro de
    alguma caixa de `bbox` — usado só para repartir um snapshot global por
    porto em recolher_ais_global. Sem posição reconhecível, a mensagem não
    é atribuída a nenhum porto."""
    p = _posicao_msg(msg)
    return p is not None and _bbox_contem(bbox, p[0], p[1])


def recolher_ais_global(chave: str, portos: list[dict],
                        segundos: int = 75) -> tuple[dict, dict]:
    """Uma ÚNICA ligação aisstream.io para TODOS os `portos` (cada um já com
    `ais_bbox` — ver carregar_portos), em vez de uma ligação por porto: 50
    janelas sequenciais de ~60 s não cabem no ciclo de 30 min do CI, mas uma
    janela com todas as caixas cabe (BoundingBoxes aceita uma lista).
    Escuta `segundos`, reparte as mensagens por porto (`_msg_em_bbox`) e
    agrega cada grupo com `_agregar_ais`. Retenta até `AIS_TENTATIVAS` vezes
    (constante TÉCNICA, não limiar de decisão) com pausa crescente
    (`AIS_BACKOFF_S`) entre tentativas — o aisstream.io é um serviço grátis
    instável e o erro "timed out" nasce tipicamente do ESTABELECIMENTO da
    ligação (`_ws_recv_json`/`socket.create_connection`), não da receção;
    reintentar a ligação resolve a maioria dos casos observados. Devolve um
    TUPLO (por_porto, diag): `por_porto` é {slug: {"navios": [...],
    "erro": None, "quando": dt, "segundos": n}}, como sempre; `diag` é um
    dict de diagnóstico técnico {"brutos": int, "com_posicao": int,
    "tentativas": int} — número de mensagens recebidas na tentativa que
    encerrou o loop, quantas delas traziam posição reconhecível
    (`_posicao_msg`) e quantas tentativas foram feitas — para distinguir,
    sem adivinhar, "não chegou mensagem nenhuma" (chave rejeitada / ligação
    sempre vazia) de "chegaram mensagens mas nenhuma caiu nas bounding
    boxes dos portos". Nunca lança exceção: falha persistente (rede,
    handshake, chave inválida) após todas as tentativas devolve o MESMO
    erro para todos os portos, para o painel degradar com aviso em vez de
    crashar (mesmo contrato de recolher_ais)."""
    quando = datetime.now()
    try:
        caixas = []
        for p in portos:
            caixas.extend(p.get("ais_bbox") or [])
        subscricao = {"APIKey": chave, "BoundingBoxes": caixas,
                      "FilterMessageTypes": ["PositionReport", "ShipStaticData"]}
        mensagens: list[dict] = []
        erro_final = None
        tentativa = 0
        for tentativa in range(1, AIS_TENTATIVAS + 1):
            try:
                brutos = _ws_recv_json(AIS_URL, subscricao, float(segundos))
                mensagens = []
                for b in brutos:
                    try:
                        mensagens.append(json.loads(b.decode("utf-8")))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                if mensagens:
                    # inclui a mensagem {"error": ...} de subscrição
                    # rejeitada (chave inválida) — não é vazia, não vale a
                    # pena gastar retries nela; _erro_aisstream trata-a a
                    # seguir ao loop.
                    erro_final = None
                    break
                erro_final = "no AIS messages received"
            except Exception as exc:
                erro_final = str(exc)
            if tentativa < AIS_TENTATIVAS:
                time.sleep(AIS_BACKOFF_S * tentativa)
        diag = {"brutos": len(mensagens),
                "com_posicao": sum(1 for m in mensagens if _posicao_msg(m)),
                "tentativas": tentativa}
        erro_subscricao = _erro_aisstream(mensagens)
        if erro_subscricao:
            # subscrição rejeitada (ex.: chave inválida) — mesmo erro para
            # todos os portos, em vez de prosseguir para a agregação (que
            # ignoraria esta mensagem em silêncio, por não ter MMSI). Ainda
            # assim devolve `diag` com o que chegou (útil para diagnóstico).
            return ({p["slug"]: {"navios": [], "erro": f"aisstream: {erro_subscricao}",
                                 "quando": quando, "segundos": segundos}
                    for p in portos}, diag)
        if not mensagens:
            # todas as tentativas falharam (rede/timeout) ou ligaram sem
            # trazer mensagem nenhuma — mesmo erro para todos os portos.
            return ({p["slug"]: {"navios": [], "erro": erro_final,
                                 "quando": quando, "segundos": segundos}
                    for p in portos}, diag)
        out = {}
        for p in portos:
            bbox_p = p.get("ais_bbox") or []
            mensagens_p = [m for m in mensagens if _msg_em_bbox(m, bbox_p)]
            navios = _agregar_ais(mensagens_p, p)
            out[p["slug"]] = {"navios": navios, "erro": None, "quando": quando,
                              "segundos": segundos}
        return out, diag
    except Exception as exc:
        por_porto = {p["slug"]: {"navios": [], "erro": str(exc),
                                 "quando": quando, "segundos": segundos}
                    for p in portos}
        return por_porto, {"brutos": 0, "com_posicao": 0, "tentativas": 0}


def cardeal_seta_rumo(graus) -> tuple[str, str]:
    """Como cardeal_seta, mas para rumos (COG — course over ground) que já
    apontam para onde o navio SEGUE, ao contrário de swell/vento/corrente
    (proveniência): sem a inversão de 180°."""
    if graus is None:
        return "", ""
    g = float(graus) % 360
    nome = SETORES[int((g + 11.25) // 22.5) % 16]
    seta = "↑↗→↘↓↙←↖"[int(((g + 22.5) % 360) // 45)]
    return nome, seta


# ---------------------------------------------------------------------------
# APL (API JSON) + extração de navios
# ---------------------------------------------------------------------------
def recolher_apl(horas: int) -> dict:
    """Consulta a API JSON pública da APL para o horizonte pedido.
    Devolve {chave: {"titulo": ..., "registos": [dict, ...]}}, mais uma
    chave "_erros" (lista de strings) se alguma consulta falhar — chave
    à parte para não confundir extrair_navios/filtrar_em_porto, que só
    olham para os serviços conhecidos."""
    hoje = datetime.now().date()
    fim = hoje + timedelta(days=(horas // 24) + 1)
    params = {"dataIni": hoje.isoformat(), "dataFim": fim.isoformat()}
    out = {}
    for chave, (titulo, servico, com_datas) in SERVICOS_APL.items():
        print(f"[APL] {titulo} … ", end="", flush=True)
        try:
            corpo = json.dumps({servico: params if com_datas else {}}).encode()
            req = urllib.request.Request(
                API_APL, data=corpo,
                headers={"User-Agent": "janelas-barra",
                         "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                registos = json.loads(r.read().decode())
            if isinstance(registos, list):
                out[chave] = {"titulo": titulo, "registos": registos}
                print(f"{len(registos)} registos")
            else:
                print(f"resposta inesperada: {str(registos)[:80]}")
                out.setdefault("_erros", []).append(f"{titulo}: resposta inesperada")
        except Exception as exc:
            print(f"erro: {exc}")
            out.setdefault("_erros", []).append(f"{titulo}: {exc}")
    return out


# ---------------------------------------------------------------------------
# Digitraffic (Fintraffic) — escalas e AIS do Golfo da Finlândia
# ---------------------------------------------------------------------------
# API pública sem chave, licença CC BY 4.0 (exige atribuição — ver rodapé).
# Catálogo: `digitraffic_locode` liga as escalas agendadas; `ais_digitraffic`
# usa este AIS em vez do aisstream.io (que fica como recurso).
API_DIGITRAFFIC = "https://meri.digitraffic.fi/api"
# Idade máxima de uma posição AIS para contar no snapshot — filtro técnico.
DIGITRAFFIC_AIS_IDADE_MAX_S = 1800
# vesselTypeCode -> rótulo UI (tabela code-descriptions da própria API).
DIGITRAFFIC_TIPOS = {
    10: "Passenger vessel", 20: "Passenger car ferry", 30: "Rail ferry",
    40: "Ro-Ro", 44: "Car carrier", 50: "Container ship",
    60: "Dry-bulk vessel", 70: "Dry cargo vessel", 80: "Tanker",
    81: "Oil tanker", 82: "Gas tanker", 83: "Chemical tanker", 91: "Tug",
    93: "Barge", 94: "Pusher", 95: "Pusher barge", 96: "Tanker barge"}


def _registos_digitraffic(escalas: list[dict], offset_s: int | None,
                          areas_excluidas=()) -> list[dict]:
    """Função PURA: port-calls do Digitraffic -> registos com os nomes de
    campo da APL, para reutilizar extrair_navios/filtrar_em_porto. Tempos
    passam de UTC para a hora local do porto; calado 0 significa não
    declarado. Um registo por área portuária da escala."""
    def local(iso):
        if not iso:
            return ""
        utc = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return hora_porto(offset_s, utc).strftime("%Y-%m-%d %H:%M")

    out = []
    for c in escalas:
        for a in c.get("portAreaDetails") or []:
            zona = a.get("portAreaName") or ""
            if zona in areas_excluidas:
                continue
            out.append({
                "navio": c.get("vesselName") or "?",
                "imo": str(c.get("imoLloyds") or ""),
                "nv_tipoNavio": DIGITRAFFIC_TIPOS.get(c.get("vesselTypeCode"), ""),
                "zona": zona,
                "eta": local(a.get("eta")), "ata": local(a.get("ata")),
                "etd": local(a.get("etd")), "atd": local(a.get("atd")),
                "caladoMaxEntrada": a.get("arrivalDraught") or None,
                "caladoMaxSaida": a.get("departureDraught") or None})
    return out


def recolher_escalas_digitraffic(porto: dict, horas: int,
                                 offset_s: int | None) -> dict:
    """Escalas agendadas de `porto["digitraffic_locode"]`, no mesmo formato
    de recolher_apl (incluindo "_erros")."""
    agora = datetime.now(timezone.utc)

    def iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    # desde há 12 h: apanha atrasados sem ressuscitar escalas esquecidas
    ini, fim = iso(agora - timedelta(hours=12)), iso(agora + timedelta(hours=horas))
    consultas = {
        "chegadas": ("Arrivals (ETA)", {"etaFrom": ini, "etaTo": fim}),
        "partidas": ("Departures (ETD)", {"etdFrom": ini, "etdTo": fim}),
        "em_porto": ("In port", {"ataFrom": iso(
            agora - timedelta(days=JANELA_PORTO_DIAS))})}
    out = {}
    for chave, (titulo, filtros) in consultas.items():
        try:
            query = urllib.parse.urlencode(
                {"locode": porto["digitraffic_locode"], **filtros})
            dados = _get_json(f"{API_DIGITRAFFIC}/port-call/v1/port-calls?{query}")
            out[chave] = {"titulo": titulo, "registos": _registos_digitraffic(
                dados["portCalls"], offset_s,
                porto.get("digitraffic_areas_excluidas", ()))}
        except Exception as exc:
            print(f"[DIGITRAFFIC] {titulo}: erro: {exc}")
            out.setdefault("_erros", []).append(f"{titulo}: {exc}")
    return out


def _navios_digitraffic(posicoes: list[dict], fichas: list[dict],
                        porto: dict, agora_s: float) -> list[dict]:
    """Função PURA: posições (GeoJSON) + fichas do AIS Digitraffic -> navios
    do porto, no formato de _agregar_ais. Ignora posições antigas."""
    por_mmsi = {f["mmsi"]: f for f in fichas}
    out = []
    for pos in posicoes:
        lon, lat = pos["geometry"]["coordinates"][:2]
        p = pos["properties"]
        idade = agora_s - p.get("timestampExternal", 0) / 1000
        if (idade > DIGITRAFFIC_AIS_IDADE_MAX_S
                or not _bbox_contem(porto["ais_bbox"], lat, lon)):
            continue
        ficha = por_mmsi.get(pos["mmsi"], {})
        nv = {"mmsi": pos["mmsi"], "lat": lat, "lon": lon,
              "sog": p.get("sog"), "cog": p.get("cog"),
              "nav_status": p.get("navStat"),
              "nome": (ficha.get("name") or "").strip() or f"MMSI {pos['mmsi']}",
              "distancia_mn": _haversine_mn(porto["latitude"],
                                            porto["longitude"], lat, lon)}
        _limpar_indisponiveis(nv)
        if ficha.get("imo"):
            nv["imo"] = str(ficha["imo"])
        if (ficha.get("destination") or "").strip():
            nv["destino"] = ficha["destination"].strip()
        if ficha.get("draught"):
            nv["calado"] = ficha["draught"] / 10  # décimos de metro
        a, b, c, d = (ficha.get(f"referencePoint{x}") or 0 for x in "ABCD")
        if a + b and c + d:
            nv["loa"], nv["boca"] = a + b, c + d
        out.append(nv)
    out.sort(key=lambda n: n["distancia_mn"])
    return out


def recolher_ais_digitraffic(portos: list[dict]) -> dict:
    """AIS Digitraffic para `portos` (2 pedidos no total): {slug: dict} no
    contrato de recolher_ais. Nunca lança exceção."""
    quando = datetime.now()
    try:
        posicoes = _get_json(f"{API_DIGITRAFFIC}/ais/v1/locations")["features"]
        fichas = _get_json(f"{API_DIGITRAFFIC}/ais/v1/vessels")
        return {p["slug"]: {"navios": _navios_digitraffic(
                    posicoes, fichas, p, time.time()),
                    "erro": None, "quando": quando, "segundos": None}
                for p in portos}
    except Exception as exc:
        return {p["slug"]: {"navios": [], "erro": str(exc), "quando": quando,
                            "segundos": None} for p in portos}


RE_DATA_APL = re.compile(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})")


def _momento(texto) -> datetime | None:
    """'2026-07-21 10:00:00.0' -> datetime, tolerante a variações."""
    m = RE_DATA_APL.search(str(texto or ""))
    if not m:
        return None
    try:
        return datetime(*map(int, m.groups()))
    except ValueError:
        return None


def _imo(reg: dict) -> str | None:
    """Número IMO do registo APL, validado (7 dígitos + dígito de controlo:
    soma dos 6 primeiros × pesos 7..2, mod 10). A APL às vezes devolve ids
    internos neste campo; o checksum filtra-os."""
    imo = str(reg.get("imo") or reg.get("nv_imo") or "").strip()
    if not (imo.isdigit() and len(imo) == 7):
        return None
    controlo = sum(int(d) * p for d, p in zip(imo[:6], range(7, 1, -1))) % 10
    return imo if controlo == int(imo[6]) else None


def link_marinetraffic(nome: str, imo: str | None) -> str:
    """URL MarineTraffic do navio: ficha por IMO se conhecido,
    senão pesquisa pelo nome."""
    if imo:
        return f"https://www.marinetraffic.com/pt/ais/details/ships/imo:{imo}"
    return ("https://www.marinetraffic.com/pt/ais/index/search/all?keyword="
            + urllib.parse.quote(nome))


def extrair_navios(apl: dict) -> list[dict]:
    """Converte os registos JSON da APL em navios com nome, momento (ETA/ETD),
    sentido, calado e tipo. Ignora escalas já concretizadas (ATA/ATD).
    Deduplica por (nome, momento), como faz o próprio portal."""
    navios, vistos = [], set()
    por_sentido = (("chegadas", "entrada", "eta", "ata", "caladoMaxEntrada"),
                   ("partidas", "saída", "etd", "atd", "caladoMaxSaida"))
    for chave, sentido, c_prev, c_real, c_calado in por_sentido:
        bloco = apl.get(chave)
        if not bloco:
            continue
        for reg in bloco["registos"]:
            if str(reg.get(c_real) or "").strip():
                continue  # já entrou/saiu — não é previsão
            nome = (reg.get("navio") or reg.get("nv_nome") or "?").strip()
            momento = _momento(reg.get(c_prev))
            marca = (nome, sentido, momento)
            if marca in vistos:
                continue
            vistos.add(marca)
            calado = reg.get(c_calado) or reg.get("nv_caladoMax")
            try:
                calado = float(calado) if calado else None
            except (TypeError, ValueError):
                calado = None
            navios.append({"nome": nome, "sentido": sentido,
                           "momento": momento, "calado": calado,
                           "tipo": (reg.get("nv_tipoNavio") or "").strip(),
                           "zona": (reg.get("zona") or "").strip(),
                           "imo": _imo(reg)})
    return navios


# Filtro técnico (não é limiar de decisão náutica): o serviço "em porto"
# devolve escalas históricas antigas; só mostramos ATAs recentes.
JANELA_PORTO_DIAS = 30


def filtrar_em_porto(registos, agora=None) -> list[dict]:
    """Navios atracados: ATA preenchida, ATD vazia, ATA recente.
    Deduplica por nome; ordena da chegada mais recente para a mais antiga."""
    agora = agora or datetime.now()
    out, vistos = [], set()
    for reg in registos:
        ata = _momento(reg.get("ata"))
        if ata is None or str(reg.get("atd") or "").strip():
            continue
        if (agora - ata).days > JANELA_PORTO_DIAS:
            continue
        nome = (reg.get("navio") or reg.get("nv_nome") or "?").strip()
        if nome in vistos:
            continue
        vistos.add(nome)
        out.append({"nome": nome, "ata": ata,
                    "etd": _momento(reg.get("etd")),
                    "tipo": (reg.get("nv_tipoNavio") or "").strip(),
                    "zona": (reg.get("zona") or "").strip(),
                    "imo": _imo(reg)})
    out.sort(key=lambda n: n["ata"], reverse=True)
    return out


# ---------------------------------------------------------------------------
# Painel HTML (mobile-first)
# ---------------------------------------------------------------------------
# Largura de uma hora na timeline (px). Células, marcadores e curvas usam
# todos este valor — é o que os mantém alinhados.
PASSO_HORA = 30


def gerar_svg_serie(previsao, campo, classe, altura=56, passo=PASSO_HORA,
                    marcar_extremos=False, linha_zero=False,
                    extra_campo=None) -> str:
    """Sparkline genérica alinhada à timeline (um `passo` px por hora, mesmo
    grid das células). `campo`: chave numérica em cada hora de `previsao`.
    `extra_campo`: 2ª série opcional desenhada tracejada na mesma escala
    (ex.: rajada sobreposta ao vento médio). `marcar_extremos`: anota
    máximos/mínimos locais com hora+valor (usado pela maré). `linha_zero`:
    desenha uma linha de referência no valor 0. Devolve "" se faltarem
    dados. Generaliza a antiga gerar_svg_mare (ver wrapper abaixo)."""
    valores = [h.get(campo) for h in previsao]
    pares = [(i, v) for i, v in enumerate(valores) if v is not None]
    if len(pares) < 3:
        return ""
    extra_pares = ([(i, h.get(extra_campo)) for i, h in enumerate(previsao)
                    if h.get(extra_campo) is not None] if extra_campo else [])
    todos = [v for _, v in pares] + [v for _, v in extra_pares]
    vmin, vmax = min(todos), max(todos)
    amp = (vmax - vmin) or 1.0
    m_topo, m_base = (22, 20) if marcar_extremos else (6, 6)
    util = altura - m_topo - m_base

    def xy(i, v):
        return i * passo + passo / 2, m_topo + (vmax - v) / amp * util

    def polilinha(lista, cls):
        pontos = " ".join(f"{x:.0f},{y:.1f}"
                          for x, y in (xy(i, v) for i, v in lista))
        return f"<polyline points='{pontos}' class='{cls}'/>"

    marcas = []
    if marcar_extremos:
        for k in range(1, len(pares) - 1):
            i, v = pares[k]
            antes, depois = pares[k - 1][1], pares[k + 1][1]
            pm = v >= antes and v > depois
            bm = v <= antes and v < depois
            if not (pm or bm):
                continue
            x, y = xy(i, v)
            dy = -7 if pm else 16
            marcas.append(f"<text x='{x:.0f}' y='{y + dy:.1f}' "
                          f"text-anchor='middle' class='{classe}-rot'>"
                          f"{previsao[i]['tempo'][11:13]}h {v:+.1f}</text>")
    largura = len(previsao) * passo
    linha0 = ""
    if linha_zero and vmin <= 0 <= vmax:
        y0 = m_topo + vmax / amp * util
        linha0 = (f"<line x1='0' y1='{y0:.1f}' x2='{largura}' "
                  f"y2='{y0:.1f}' class='{classe}-msl'/>")
    area = ""
    if classe == "mare":
        base = f"{xy(pares[-1][0], 0)[0]:.0f},{altura} {xy(pares[0][0], 0)[0]:.0f},{altura}"
        pts = " ".join(f"{x:.0f},{y:.1f}" for x, y in (xy(i, v) for i, v in pares))
        area = f"<polygon points='{pts} {base}' class='mare-area'/>"
    extra_svg = polilinha(extra_pares, f"{classe}-linha2") if extra_pares else ""
    return (f"<svg class='{classe}' width='{largura}' height='{altura}' "
            f"viewBox='0 0 {largura} {altura}' aria-hidden='true'>{area}{linha0}"
            f"{polilinha(pares, classe + '-linha')}{extra_svg}"
            f"{''.join(marcas)}</svg>")


def gerar_svg_mare(previsao, passo=PASSO_HORA, alto=84) -> str:
    """Curva do nível do mar (modelo, rel. MSL) alinhada à timeline, com
    PM/BM anotadas — wrapper de compatibilidade sobre gerar_svg_serie
    (output idêntico ao da implementação original)."""
    return gerar_svg_serie(previsao, "nivel_mar", "mare", altura=alto,
                           passo=passo, marcar_extremos=True, linha_zero=True)


COR = {0: "#1B7F53", 1: "#F2B632", 2: "#C7362B", SEM_DADOS: "#5C6E7C"}

# Favicon inline (sem ficheiros externos): círculo verde/âmbar simples.
_FAVICON_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
                "<circle cx='16' cy='16' r='14' fill='#1E7A5A'/>"
                "<path d='M16 2a14 14 0 0 1 0 28z' fill='#E2B93B'/>"
                "<circle cx='16' cy='16' r='14' fill='none' stroke='#1B2A38' "
                "stroke-width='2'/></svg>")
FAVICON_HREF = "data:image/svg+xml," + urllib.parse.quote(_FAVICON_SVG)

# JS vanilla do painel (string normal — inserida no f-string via {JS_PAINEL}):
# toque/Enter numa célula (agora <button>) abre o detalhe estruturado;
# marcador de "agora" pela hora do dispositivo (correto mesmo com página em
# cache) + auto-scroll. prefers-reduced-motion é tratado em CSS.
# Página antiga (CI parado): o HTML é estático e continuaria a dizer "GO"
# para sempre, por isso é o browser que compara a hora de geração com a atual.
# Tem de correr ANTES de JS_PAINEL, que lê os data-* das células.
JS_ATUALIDADE = """
<script>
(function () {
  var b = document.body;
  var gerado = Date.parse(b.dataset.gerado);
  var maxH = Number(b.dataset.idadeMaxH);
  function todos(sel, fn) {
    Array.prototype.slice.call(document.querySelectorAll(sel)).forEach(fn);
  }
  function verificar() {
    var idadeH = (Date.now() - gerado) / 3600000;
    if (idadeH <= maxH) { return; }
    var txt = idadeH >= 48 ? Math.floor(idadeH / 24) + ' days'
                           : Math.floor(idadeH) + ' hours';
    var aviso = document.getElementById('aviso-antigo');
    aviso.textContent = '⚠ OUTDATED — this page was last updated ' + txt +
      ' ago. GO/NO-GO statuses are hidden; do not use this data.';
    aviso.hidden = false;
    if (b.classList.contains('desatualizado')) { return; }
    b.classList.add('desatualizado');
    todos('.cartao-estado', function (x) { x.textContent = 'outdated data'; });
    todos('.cel', function (c) {
      c.dataset.rotulo = 'outdated data';
      c.dataset.motivos = '';
      c.setAttribute('aria-label', c.dataset.t.replace('T', ' ') +
                     ' — outdated data');
    });
    var det = document.getElementById('detalhe');
    if (det) { det.hidden = true; }
  }
  verificar();
  setInterval(verificar, 60000);
})();
</script>"""

CSS_ATUALIDADE = """
 .aviso-antigo { background:#C0392B; color:#fff; font-weight:700;
                 font-size:14px; padding:10px 16px; }
 .desatualizado .farol, .desatualizado .cel { background:#5C6E7C !important; }
 .desatualizado .glifo, .desatualizado .marcadores-navios,
 .desatualizado #resumo-agora, .desatualizado .contagens,
 .desatualizado .tira, .desatualizado .eixo,
 .desatualizado section[data-perecivel] { display:none; }
"""


def _attrs_atualidade(regras: dict) -> str:
    """Atributos do <body> lidos por JS_ATUALIDADE."""
    gerado = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # defeito só para robustez; o valor real vem de regras.toml
    idade = regras.get("atualidade", {}).get("idade_max_h", 12)
    return f"data-gerado='{gerado}' data-idade-max-h='{idade:g}'"


HTML_AVISO_ANTIGO = """<div id="aviso-antigo" class="aviso-antigo" role="alert" hidden></div>
<noscript><div class="aviso-antigo">JavaScript is off: check the update time
above — statuses on this page may be outdated.</div></noscript>"""

JS_PAINEL = """
<script>
(function () {
  var det = document.getElementById('detalhe');
  var cels = Array.prototype.slice.call(document.querySelectorAll('.cel'));
  function linha(rotulo, valor) {
    return valor ? '<div class="det-linha"><b>' + rotulo + '</b> ' +
           valor + '</div>' : '';
  }
  function mostrar(c) {
    cels.forEach(function (x) { x.classList.remove('sel'); });
    c.classList.add('sel');
    var t = c.dataset.t;
    var dia = new Date(t + ':00Z').toLocaleDateString('en-GB',
      { weekday: 'long', day: 'numeric', month: 'long', timeZone: 'UTC' });
    var partes = ['<div class="det-cab"><b>' + dia + ', ' + t.slice(11, 16) +
                  '</b><br>' + c.dataset.rotulo + '</div>'];
    if (c.dataset.motivos) {
      partes.push('<div class="det-mot">' + c.dataset.motivos + '</div>');
    }
    partes.push(linha('Sea', c.dataset.mar));
    partes.push(linha('Sea level', c.dataset.nivel));
    partes.push(linha('Wind', c.dataset.vento));
    partes.push(linha('Current', c.dataset.corrente));
    partes.push(linha('Visibility', c.dataset.vis));
    det.innerHTML = partes.join('');
    det.hidden = false;
  }
  cels.forEach(function (c) {
    c.addEventListener('click', function () { mostrar(c); });
  });
  // hora LOCAL DO PORTO (não a do browser): UTC + offset, lida em UTC
  var ag = new Date(Date.now() + Number(document.body.dataset.offsetS) * 1000);
  function p2(n) { return String(n).padStart(2, '0'); }
  var iso = ag.getUTCFullYear() + '-' + p2(ag.getUTCMonth() + 1) + '-' +
            p2(ag.getUTCDate()) + 'T' + p2(ag.getUTCHours()) + ':00';
  var atual = document.querySelector('.cel[data-t="' + iso + '"]');
  if (atual) {
    atual.classList.add('agora');
    atual.scrollIntoView({ inline: 'center', block: 'nearest' });
    mostrar(atual);
    // o texto "Now" foi escrito na geração, que pode ter horas
    var res = document.getElementById('resumo-agora');
    if (res && document.getElementById('resumo-estado')) {
      res.dataset.estado = atual.dataset.estado;
      document.getElementById('resumo-estado').textContent = atual.dataset.rotulo;
      document.getElementById('resumo-motivo').textContent =
        atual.dataset.motivos || 'Conditions within thresholds.';
    }
  }

  // marcadores de navios na timeline: toque leva ao cartão e destaca-o
  Array.prototype.slice.call(document.querySelectorAll('.nm-marca'))
    .forEach(function (b) {
      b.addEventListener('click', function () {
        var alvo = document.getElementById(b.dataset.alvo);
        if (!alvo) { return; }
        alvo.scrollIntoView({ behavior: 'smooth', block: 'center' });
        alvo.classList.add('destaque');
        setTimeout(function () { alvo.classList.remove('destaque'); }, 1600);
      });
    });

  // chips de filtro por estado dos navios
  var chipsF = Array.prototype.slice.call(document.querySelectorAll('.chip-filtro'));
  var cartoesN = Array.prototype.slice.call(document.querySelectorAll('.navio[data-estado]'));
  chipsF.forEach(function (b) {
    b.addEventListener('click', function () {
      chipsF.forEach(function (x) { x.setAttribute('aria-pressed', 'false'); });
      b.setAttribute('aria-pressed', 'true');
      var f = b.dataset.filtro;
      cartoesN.forEach(function (c) {
        c.classList.toggle('hide', f !== 'todos' && c.dataset.estado !== f);
      });
    });
  });
})();
</script>"""


# ---------------------------------------------------------------------------
# CSS (partilhado + um bloco por tipo de página). Só fontes do sistema: a
# página não carrega nada de fora.
# ---------------------------------------------------------------------------
CSS_BASE = """
 :root { --tinta:#0C2536; --suave:#4C6272; --fundo:#FFFFFF; --realce:#EAF2F6;
         --linha:#D3DFE6; --mar:#0B3350; --mag:#B0257C;
         --verde:#1B7F53; --ambar:#F2B632; --vermelho:#C7362B; }
 * { box-sizing:border-box; }
 body { margin:0; background:var(--fundo); color:var(--tinta); line-height:1.45;
        font-family:"Avenir Next","Segoe UI Variable","Segoe UI",system-ui,sans-serif;
        font-size:16px; font-variant-numeric:tabular-nums;
        -webkit-text-size-adjust:100%; }
 .dentro, main, footer { max-width:1040px; margin:0 auto; padding:0 16px; }
 header { background:var(--mar); color:#fff; padding:18px 0 16px; }
 h1 { margin:0; line-height:1.1; font-weight:700; letter-spacing:-.01em; }
 h2 { font-size:21px; line-height:1.2; margin:0 0 12px; font-weight:700; }
 .sub { font-size:14px; color:#BFD5E3; }
 .aviso { background:#071F31; color:#fff; font-size:14px; padding:10px 0; }
 a { color:inherit; }
 :focus-visible { outline:3px solid var(--mag); outline-offset:2px; }
 .farol { flex:0 0 14px; height:14px; border-radius:50%; }
 footer { font-size:13px; color:var(--suave); padding-top:20px;
          padding-bottom:32px; }
 .hide { display:none !important; }
 @media (prefers-color-scheme: dark) {
  :root { --tinta:#E8F0F5; --suave:#9DB4C3; --fundo:#071823; --realce:#0F2A3B;
          --linha:#1F3F53; --mar:#0B3350; --mag:#F07ABF; }
 }
 @media (prefers-reduced-motion: reduce) { * { scroll-behavior:auto !important; } }
"""

CSS_PORTO = """
 html { scroll-behavior:smooth; }
 h1 { font-size:clamp(32px, 9vw, 48px); margin:6px 0 4px; }
 header a { display:inline-block; padding:6px 0; }
 .resumo-agora { color:#fff; padding:20px 0 22px; background:#5C6E7C; }
 .resumo-agora[data-estado=verde] { background:var(--verde); }
 .resumo-agora[data-estado=ambar] { background:var(--ambar); color:#0C2536; }
 .resumo-agora[data-estado=vermelho] { background:var(--vermelho); }
 .resumo-agora p { margin:0; max-width:62ch; }
 .resumo-agora .estado-grande { font-size:clamp(40px, 12vw, 68px); font-weight:700;
                 line-height:1; letter-spacing:-.025em; margin:2px 0 10px; }
 .resumo-agora .janelas { margin-top:12px; font-weight:600; }
 .resumo-agora .janelas span { display:block; }
 section { padding:28px 0; border-bottom:1px solid var(--linha); }
 .scroll { overflow-x:auto; }
 .grafico { margin:0 -16px; padding:0 16px 8px; }
 .timeline, .marcadores-navios, .dias { display:flex; }
 .dias span { flex:none; font-size:14px; font-weight:600; border-left:1px solid var(--suave);
              padding:0 0 4px 6px; white-space:nowrap; overflow:hidden; }
 .cel { flex:0 0 var(--passo); height:64px; position:relative; border:0; padding:0;
        border-right:1px solid var(--fundo); border-radius:0; color:#fff; font:inherit;
        cursor:pointer; -webkit-tap-highlight-color:transparent; }
 .cel-a { color:#0C2536; }
 .cel .hh { position:absolute; inset:auto 0 0; height:22px; line-height:22px;
            text-align:center; font-size:12px; font-weight:600; }
 .cel-noite .hh { background:rgba(4,20,32,.62); color:#fff; }
 .cel .glifo { position:absolute; top:3px; left:0; right:0; text-align:center;
               font-size:12px; }
 .cel .marca-estofa { position:absolute; top:22px; left:0; right:0;
                      text-align:center; font-size:11px; font-weight:700; }
 .cel:focus-visible { z-index:2; }
 .cel.agora { box-shadow:inset 0 0 0 3px var(--mag); }
 .cel.sel::after { content:''; position:absolute; left:0; right:0; bottom:-6px;
                   height:4px; background:var(--tinta); }
 .nm-slot { flex:0 0 var(--passo); height:26px; font-size:14px; line-height:26px;
            text-align:center; }
 button.nm-marca { border:0; background:none; font-family:inherit; padding:0;
                   cursor:pointer; white-space:nowrap; }
 .nm-marca sup { font-size:10px; }
 .faixa { width:max-content; margin-top:12px; }
 .faixa-rotulo { position:sticky; left:0; display:inline-block; font-size:13px;
                 color:var(--suave); }
 .faixa svg { display:block; overflow:visible; }
 .mare-area { fill:#3B8DB8; opacity:.22; }
 .mare-linha, .vento-linha, .onda-linha { fill:none; stroke:#3B8DB8; stroke-width:2; }
 .vento-linha2 { fill:none; stroke:#3B8DB8; stroke-width:1.5; stroke-dasharray:4 3; }
 .mare-rot { font-size:12px; font-weight:600; fill:currentColor; }
 .mare-msl { stroke:var(--suave); stroke-dasharray:3 4; }
 #detalhe { margin-top:14px; padding:14px 16px 16px; background:var(--realce);
            display:grid; grid-template-columns:repeat(auto-fit, minmax(140px, 1fr));
            gap:12px 16px; }
 #detalhe[hidden] { display:none; }
 .det-cab, .det-mot { grid-column:1/-1; }
 .det-cab { font-size:18px; }
 .det-linha { font-size:15px; }
 .det-linha b { display:block; font-size:13px; font-weight:500; color:var(--suave); }
 .legenda { font-size:13px; color:var(--suave); margin-top:14px; }
 .legenda-item { display:inline-block; margin:4px 14px 0 0; }
 .dot { display:inline-block; width:11px; height:11px; margin-right:5px;
        border-radius:50%; vertical-align:-1px; }
 summary { cursor:pointer; padding:10px 0; font-weight:600; }
 .ressalva-mare, .sub-ais, .vazio, .legenda-nota { font-size:14px; color:var(--suave);
                 margin:4px 0 12px; max-width:70ch; }
 .chips-filtro { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:8px; }
 .chip-filtro { font:inherit; font-size:14px; min-height:44px; padding:0 14px;
                border:1px solid var(--linha); background:none; color:inherit;
                border-radius:22px; cursor:pointer; }
 .chip-filtro[aria-pressed=true] { background:var(--tinta); color:var(--fundo);
                                   border-color:var(--tinta); }
 .navio { display:flex; gap:12px; padding:14px 0; border-top:1px solid var(--linha); }
 .navio .farol { margin-top:6px; }
 .navio-corpo { min-width:0; flex:1; }
 .navio.destaque { outline:3px solid var(--mag); outline-offset:4px; }
 .nnome-linha { display:flex; justify-content:space-between; align-items:baseline;
                gap:12px; }
 .nnome { font-weight:700; font-size:17px; text-decoration-color:var(--suave);
          text-decoration-thickness:1px; text-underline-offset:3px; }
 .nestado { font-size:14px; font-weight:600; white-space:nowrap; }
 .nmeta { font-size:15px; }
 .chips { display:flex; flex-wrap:wrap; gap:0 14px; font-size:14px; color:var(--suave); }
 .nmot { font-size:14px; margin:6px 0 0; padding-left:18px; }
 .navio summary { font-size:14px; padding:6px 0 0; color:var(--suave); }
 .mov-subtitulo { font-size:16px; margin:18px 0 8px; }
 .nota-loa { font-size:14px; color:var(--mag); margin:4px 0 0; }
 .aviso-apl { background:var(--ambar); color:#0C2536; font-size:14px;
              padding:12px 16px; }
 table { border-collapse:collapse; width:100%; font-size:15px; }
 table.mares { width:auto; }
 th, td { text-align:left; vertical-align:top; padding:10px 16px 10px 0;
          border-bottom:1px solid var(--linha); }
 th { font-size:13px; font-weight:600; color:var(--suave); }
 td:nth-child(2), td:nth-child(3) { white-space:nowrap; }
 .badge-fonte { font-size:13px; font-weight:600; color:var(--suave); }
 .badge-fonte.badge-ph { color:var(--mag); }
 .fonte-nota { display:block; font-size:13px; color:var(--suave); }
 section > ul { margin:16px 0 0; padding-left:18px; font-size:14px; max-width:75ch; }
 @media (max-width:640px) {
  .regras thead { display:none; }
  .regras tr { display:grid; grid-template-columns:auto auto 1fr; gap:2px 18px;
               padding:12px 0; border-bottom:1px solid var(--linha); }
  .regras td { border:0; padding:0; }
  .regras td:first-child, .regras td:last-child { grid-column:1/-1; }
  .regras td:first-child { font-weight:600; }
  .regras td:nth-child(2)::before { content:'Amber '; color:var(--suave); }
  .regras td:nth-child(3)::before { content:'Red '; color:var(--suave); }
 }
"""

CSS_LANDING = """
 h1 { font-size:clamp(28px, 7.5vw, 44px); margin-bottom:6px; }
 .contagens { display:grid; grid-template-columns:repeat(4, 1fr); }
 .contagens button { font:inherit; font-size:14px; line-height:1.2; text-align:left;
        border:0; border-radius:0; padding:12px 6px 12px 12px; min-height:88px;
        cursor:pointer; color:#fff; background:var(--c); }
 .contagens button[data-e="1"] { color:#0C2536; }
 .contagens b { display:block; font-size:clamp(32px, 9vw, 54px); line-height:1;
                letter-spacing:-.02em; }
 .contagens button[aria-pressed=true] { box-shadow:inset 0 -7px 0 var(--tinta); }
 .contagens button:focus-visible { outline-offset:-4px; outline-color:#fff; }
 #filtro { width:100%; margin:16px 0 0; padding:0 14px; height:48px; font:inherit;
           border:1px solid var(--suave); border-radius:4px; background:var(--fundo);
           color:var(--tinta); }
 .eixo { position:sticky; top:0; z-index:2; background:var(--fundo); display:grid;
         grid-template-columns:repeat(var(--dias, 3), 1fr); font-size:13px; color:var(--suave);
         padding:12px 0 6px; border-bottom:1px solid var(--linha); }
 .eixo span { border-left:1px solid var(--suave); padding-left:6px; }
 section.pais { padding:22px 0 0; }
 h2 { font-size:15px; margin:0; color:var(--suave); font-weight:600; }
 .cartao { display:grid; grid-template-columns:14px minmax(0,1fr) auto; gap:8px 10px;
           align-items:center; padding:12px 0 14px; text-decoration:none;
           border-bottom:1px solid var(--linha); }
 a.cartao:hover .cartao-nome { text-decoration:underline; }
 .cartao-nome { font-weight:700; font-size:18px; }
 .cartao-estado { font-size:14px; text-align:right; }
 .cartao-sem-dados { color:var(--suave); }
 .cartao-estado { grid-column:3; grid-row:1; }
 .tira { grid-column:1/-1; grid-row:2; height:16px; position:relative; overflow:hidden; }
 .tira::before { content:''; position:absolute; inset:0 auto 0 0;
                 width:var(--agora, 0%); background:var(--fundo); opacity:.72; }
 .tira::after { content:''; position:absolute; top:0; bottom:0; width:3px;
                left:var(--agora, -9px); background:var(--tinta); }
 .nenhum { padding:24px 0; }
 @media (min-width:800px) {
  .cartao { grid-template-columns:14px 190px minmax(0,1fr) 210px; }
  .cartao-estado { grid-column:4; }
  .tira { grid-column:3; grid-row:1; height:22px; }
  .eixo { margin-left:224px; margin-right:220px; }
 }
"""


def gerar_html_porto(porto, previsao, avaliacoes, navios, apl, regras,
                     ais=None, utc_offset_s=None) -> str:
    """Página de um porto (ports/<slug>.html), em inglês. As secções APL
    (Arrivals/Departures/In port) só aparecem em portos com `apl = true`
    no catálogo. A secção "Live movements (AIS-derived)" (entrada/saída/em
    porto, classificados a partir do AIS) aparece em qualquer porto com
    `ais_bbox` — desde carregar_portos, isso é todos. A secção "Live AIS
    snapshot" (lista plana, sem classificação) é um artefacto anterior a
    esta funcionalidade e continua reservada a portos com `ais_bbox`
    EXPLÍCITO no catálogo (por agora, só Lisboa) — para os restantes, a
    caixa é derivada (`ais_bbox_derivada`) e a listagem plana redundaria
    com a secção de movimentos. `utc_offset_s` dá a hora local do porto
    (ver hora_porto); sem ele as horas de geração saem em UTC, rotuladas."""
    e = html.escape
    tem_apl = bool(porto.get("apl"))
    tem_dt = bool(porto.get("digitraffic_locode"))
    tem_escalas = tem_apl or tem_dt
    fonte_escalas = "APL" if tem_apl else "Digitraffic"
    tem_ais = bool(porto.get("ais_bbox"))
    tem_ais_legado = tem_ais and not porto.get("ais_bbox_derivada", False)
    agora_dt = hora_porto(utc_offset_s)
    agora = agora_dt.strftime("%d/%m/%Y %H:%M")
    rot_fuso = "local port time" if utc_offset_s is not None else "UTC"

    # --- AIS em direto (aisstream.io): índices para fusão com os cartões APL
    ais_por_nome, ais_por_imo = {}, {}
    if ais and ais.get("navios"):
        for nv_ais in ais["navios"]:
            ais_por_nome[nv_ais["nome"].strip().lower()] = nv_ais
            if nv_ais.get("imo"):
                ais_por_imo[nv_ais["imo"]] = nv_ais

    # --- estofas (PM/BM), calculadas uma vez e partilhadas com a timeline
    # e os cartões de navios ------------------------------------------------
    estofas_globais = detetar_estofas(previsao, regras)
    estofa_por_indice = {es["indice"]: es["tipo"] for es in estofas_globais}
    janela_estofa = regras.get("estofa", {}).get("janela_min")

    # --- resumo do estado atual, para o topo da secção timeline -----------
    agora_iso = agora_dt.strftime("%Y-%m-%dT%H:00")
    idx_agora = next((i for i, h in enumerate(previsao)
                      if h["tempo"] == agora_iso), None)
    resumo_estado = resumo_motivo = estado_css = ""
    if idx_agora is not None:
        est_a, mot_a = avaliacoes[idx_agora]
        rot_a = ESTADO_ROTULO[est_a]
        resumo_estado, estado_css = rot_a, ESTADO_NOME[est_a]
        resumo_motivo = "; ".join(mot_a) or "Conditions within thresholds."
    janelas_txt = resumo_janelas(previsao, avaliacoes, agora_dt)

    # --- timeline: um botão por hora ----------------------------------------
    celulas = []
    for i, (hora, (estado, motivos)) in enumerate(zip(previsao, avaliacoes)):
        t = hora["tempo"]  # "2026-07-18T14:00"
        dia, hh = t[8:10], t[11:13]
        mar_txt = ""
        if hora.get("swell_altura") is not None:
            nome, seta = cardeal_seta(hora.get("swell_dir"))
            per = (f" · {hora['swell_periodo']:g} s"
                   if hora.get("swell_periodo") is not None else "")
            mar_txt = f"swell {hora['swell_altura']:g} m {nome}{seta}{per}"
        nivel_txt = (f"{hora['nivel_mar']:+g} m"
                     if hora.get("nivel_mar") is not None else "")
        vento_txt = ""
        if hora.get("vento_kn") is not None:
            nome, seta = cardeal_seta(hora.get("vento_dir"))
            raj = (f" · gusts {hora['rajada_kn']:g} kn"
                   if hora.get("rajada_kn") is not None else "")
            vento_txt = f"{hora['vento_kn']:g} kn {nome}{seta}{raj}"
        corrente_txt = ""
        if hora.get("corrente_kn") is not None:
            nome, seta = cardeal_seta(hora.get("corrente_dir"))
            corrente_txt = f"{hora['corrente_kn']:g} kn {nome}{seta}"
        vis_txt = (f"{hora['visibilidade_m'] / 1000:.1f} km"
                   if hora.get("visibilidade_m") is not None else "")
        mot_txt = "; ".join(motivos)
        if estado == 1 and mot_txt:
            mot_txt = "Constraints: " + mot_txt
        rotulo = ESTADO_ROTULO[estado]
        extra_cls = " cel-a" if estado == 1 else ""
        noite_cls = " cel-noite" if hora.get("e_dia") == 0 else ""
        estofa_tipo = estofa_por_indice.get(i)
        estofa_cls = (f" cel-estofa cel-{estofa_tipo.lower()}"
                     if estofa_tipo else "")
        # indicador não-cromático de estado (daltonismo): ▲ vermelho, ~ âmbar
        glifo = ""
        if estado == 2:
            glifo = "<span class='glifo' aria-hidden='true'>▲</span>"
        elif estado == 1:
            glifo = "<span class='glifo' aria-hidden='true'>~</span>"
        elif estado == SEM_DADOS:
            glifo = "<span class='glifo' aria-hidden='true'>?</span>"
        rot_estofa = ESTOFA_ROTULO.get(estofa_tipo, estofa_tipo)
        marca_estofa = (f"<span class='marca-estofa' aria-hidden='true'>"
                        f"{rot_estofa}</span>" if estofa_tipo else "")
        aria = f"{dia}/{t[5:7]} {hh}h — {rotulo}"
        if mot_txt:
            aria += ". " + mot_txt
        if estofa_tipo:
            aria += f". {rot_estofa} (slack water)"
        if hora.get("e_dia") == 0:
            aria += ". Night"
        celulas.append(
            f"<button type='button' class='cel{extra_cls}{noite_cls}"
            f"{estofa_cls}' style='background:{COR[estado]}' data-t='{t}' "
            f"data-estado='{ESTADO_NOME[estado]}' data-rotulo='{e(rotulo)}' "
            f"data-motivos=\"{e(mot_txt)}\" data-mar=\"{e(mar_txt)}\" "
            f"data-nivel=\"{e(nivel_txt)}\" data-vento=\"{e(vento_txt)}\" "
            f"data-corrente=\"{e(corrente_txt)}\" data-vis=\"{e(vis_txt)}\" "
            f"aria-label=\"{e(aria)}\">"
            f"{glifo}{marca_estofa}"
            f"<span class='hh'>{hh}</span></button>")

    # --- navios: avaliação partilhada por cartões e marcadores da timeline -
    navios_avaliados = []
    for k, n in enumerate(
            sorted(navios, key=lambda x: (x["momento"] or datetime.max)), start=1):
        estado_n, motivos_n, nota_estofa, idx = avaliar_navio(
            n, previsao, avaliacoes, regras, estofas_globais,
            profundidade_zh=porto.get("profundidade_zh"))
        navios_avaliados.append({**n, "id": f"navio-{k}", "estado_n": estado_n,
                                 "motivos_n": motivos_n,
                                 "nota_estofa": nota_estofa, "idx": idx})

    cartoes = []
    contagens = {"verde": 0, "ambar": 0, "vermelho": 0, "none": 0}
    for nv in navios_avaliados:
        estado_chave = ESTADO_NOME.get(nv["estado_n"], "none")
        contagens[estado_chave] += 1
        cor = COR.get(nv["estado_n"], "#5C6E7C")
        rot_n = ESTADO_ROTULO.get(nv["estado_n"], "not assessed")
        quando = (nv["momento"].strftime("%d/%m %H:%M")
                  if nv["momento"] else "—")
        chips = []
        if nv.get("tipo"):
            chips.append(f"<span class='chip'>{e(nv['tipo'])}</span>")
        if nv["calado"]:
            chips.append(f"<span class='chip'>draught {nv['calado']:g} m</span>")
        if nv.get("zona"):
            chips.append(f"<span class='chip'>{e(nv['zona'])}</span>")
        chips_html = (f"<div class='chips'>{''.join(chips)}</div>"
                     if chips else "")
        itens_mot = list(nv["motivos_n"])
        if nv["nota_estofa"]:
            itens_mot.append(nv["nota_estofa"])
        nv_ais_match = (ais_por_imo.get(nv.get("imo")) or
                        ais_por_nome.get(nv["nome"].strip().lower()))
        if nv_ais_match:
            d, sog = nv_ais_match.get("distancia_mn"), nv_ais_match.get("sog")
            if d is not None and sog is not None:
                itens_mot.append(f"AIS: {d:.1f} NM off the entrance, "
                                 f"SOG {sog:.1f} kn")
        mot_html = (("<ul class='nmot'>" +
                    "".join(f"<li>{e(m)}</li>" for m in itens_mot) +
                    "</ul>") if itens_mot else "")
        # os GO não precisam de explicação à vista
        if mot_html and nv["estado_n"] == 0:
            mot_html = f"<details><summary>Checks</summary>{mot_html}</details>"
        cartoes.append(f"""
        <div class="navio" id="{nv['id']}" data-estado="{estado_chave}">
          <span class="farol" style="background:{cor}" aria-hidden="true"></span>
          <div class="navio-corpo">
            <div class="nnome-linha"><a class="nnome"
            href="{e(link_marinetraffic(nv['nome'], nv.get('imo')))}"
            target="_blank" rel="noopener">{e(nv['nome'])}</a>
            <span class="nestado">{e(rot_n)}</span></div>
            <div class="nmeta">{e(SENTIDO_ROTULO.get(nv['sentido'], nv['sentido']))} · {quando}</div>
            {chips_html}
            {mot_html}
          </div>
        </div>""")
    if not cartoes:
        cartoes = ["<p class='vazio'>No vessels in the port-call data for this "
                   "window.</p>"]

    # --- chips de filtro por estado (JS liga-os aos data-estado acima) -----
    chips_filtro_html = ""
    if navios_avaliados:
        defs = [("todos", "All", len(navios_avaliados)),
                ("verde", "GO", contagens["verde"]),
                ("ambar", "conditional GO", contagens["ambar"]),
                ("vermelho", "NO-GO", contagens["vermelho"]),
                ("none", "Not assessed", contagens["none"])]
        partes = []
        for chave, rot, n_c in defs:
            pressed = "true" if chave == "todos" else "false"
            partes.append(f"<button type='button' class='chip-filtro' "
                          f"data-filtro='{chave}' aria-pressed='{pressed}'>"
                          f"{e(rot)} ({n_c})</button>")
        chips_filtro_html = f"<div class='chips-filtro'>{''.join(partes)}</div>"

    # --- marcadores de navios na timeline (▼ chegada / ▲ partida) ----------
    por_indice = {}
    for nv in navios_avaliados:
        if nv["idx"] is not None:
            por_indice.setdefault(nv["idx"], []).append(nv)
    marcadores = []
    for i in range(len(previsao)):
        grupo = por_indice.get(i)
        if not grupo:
            marcadores.append("<span class='nm-slot' aria-hidden='true'></span>")
            continue
        primeiro = grupo[0]
        seta = "▼" if primeiro["sentido"] == "entrada" else "▲"
        cor_m = COR.get(primeiro["estado_n"], "#5C6E7C")
        extra = f"+{len(grupo) - 1}" if len(grupo) > 1 else ""
        nomes = ", ".join(g["nome"] for g in grupo)
        aria_m = f"{nomes} — {previsao[i]['tempo'][11:13]}h"
        marcadores.append(
            f"<button type='button' class='nm-slot nm-marca' "
            f"style='color:{cor_m}' data-alvo='{primeiro['id']}' "
            f"aria-label=\"{e(aria_m)}\">{seta}<sup>{extra}</sup></button>")

    # --- regras em vigor ----------------------------------------------------
    def _linha_regra(r: dict) -> str:
        nome = r["descricao"]
        if "dir_min" in r and "dir_max" in r:
            nome = f"{nome} ({r['dir_min']:g}°–{r['dir_max']:g}°)"
        tipo_fonte, _, nota_fonte = r["fonte"].partition(" — ")
        classe_badge = ("badge-fonte badge-ph" if
                        tipo_fonte.startswith("PLACEHOLDER") else "badge-fonte")
        badge = f"<span class='{classe_badge}'>{e(tipo_fonte)}</span>"
        nota = f"<span class='fonte-nota'>{e(nota_fonte)}</span>" if nota_fonte else ""
        return (f"<tr><td>{e(nome)}</td>"
                f"<td>{e(_fmt_limiar(r, r['ambar']))}</td>"
                f"<td>{e(_fmt_limiar(r, r['vermelho']))}</td>"
                f"<td>{badge}{nota}</td></tr>")

    linhas_regras = "".join(_linha_regra(r) for r in regras.get("regra", []))
    notas = "".join(f"<li>{e(x)}</li>" for x in
                    regras.get("notas_regulamentares", {}).get("itens", []))

    # --- curva de maré + sparklines de vento/mar, alinhadas à timeline -----
    svg_mare = gerar_svg_mare(previsao)
    svg_vento = gerar_svg_serie(previsao, "vento_kn", "vento", altura=48,
                                extra_campo="rajada_kn")
    svg_ondas = gerar_svg_serie(previsao, "onda_altura", "onda", altura=48)
    def _amplitude(*campos):
        vals = [h[c] for h in previsao for c in campos if h.get(c) is not None]
        return f"{min(vals):g} to {max(vals):g}" if vals else ""

    def _faixa(rotulo, svg):
        return (f"<div class='faixa'><span class='faixa-rotulo'>{e(rotulo)}"
                f"</span>{svg}</div>" if svg else "")

    faixa_mare = _faixa("Sea level, metres from mean sea level", svg_mare)
    faixa_vento = _faixa("Wind and gusts (dashed), "
                         f"{_amplitude('vento_kn', 'rajada_kn')} kn", svg_vento)
    faixa_ondas = _faixa(f"Wave height, {_amplitude('onda_altura')} m", svg_ondas)

    # --- tabela de próximas marés (PM/BM, nível modelado) -------------------
    linhas_mares = "".join(
        f"<tr><td>{e(es['tempo'][8:10])}/{e(es['tempo'][5:7])} "
        f"{e(es['tempo'][11:13])}h</td><td>{ESTOFA_ROTULO.get(es['tipo'], es['tipo'])} "
        f"{previsao[es['indice']]['nivel_mar']:+.1f} m</td></tr>"
        for es in estofas_globais)
    seccao_mares = ""
    if linhas_mares:
        seccao_mares = (
            "<details><summary>High and low water times</summary>"
            "<div class='scroll'><table class='mares'><thead><tr>"
            "<th>When</th><th>HW/LW</th></tr></thead>"
            f"<tbody>{linhas_mares}</tbody></table></div>"
            "<p class='ressalva-mare'>Modelled Open-Meteo sea level, relative "
            "to MSL — not an official tide table.</p></details>")

    # --- aviso de fonte APL em falha (painel parcial, nunca enganador) -----
    erros_apl = apl.get("_erros") or []
    aviso_apl = ""
    if erros_apl:
        hm = agora.split(" ")[-1]
        aviso_apl = (f"<div class='aviso-apl' role='note'>⚠ {fonte_escalas} data "
                    f"unavailable this run ({e(hm)}): partial panel "
                    f"({e('; '.join(erros_apl))}).</div>")

    # --- em porto agora ----------------------------------------------------
    em_porto = filtrar_em_porto(
        apl.get("em_porto", {}).get("registos", []))
    linhas_porto = []
    for n in em_porto:
        etd = n["etd"].strftime("%d/%m %H:%M") if n["etd"] else "—"
        chips = [f"<span class='chip'>{e(x)}</span>"
                for x in (n["tipo"], n["zona"]) if x]
        chips_html = f"<div class='chips'>{''.join(chips)}</div>" if chips else ""
        linhas_porto.append(
            f"<div class='navio'><span class='farol' "
            f"style='background:#5C6E7C' aria-hidden='true'></span>"
            f"<div class='navio-corpo'>"
            f"<div class='nnome-linha'><a class='nnome' "
            f"href=\"{e(link_marinetraffic(n['nome'], n.get('imo')))}\" "
            f"target='_blank' rel='noopener'>{e(n['nome'])}"
            f"</a></div>{chips_html}"
            f"<div class='nmeta'>Expected ETD: {etd}</div></div></div>")
    seccao_porto = ("".join(linhas_porto) or
                    "<p class='vazio'>No vessels in port in this capture.</p>")

    # --- no estuário agora (AIS, aisstream.io) — degrada sem chave/erro ----
    limiar_loa = regras.get("dimensoes", {}).get("loa_atracacao_estofa")
    if ais is None:
        seccao_ais = ("<p class='vazio'>AIS inactive (no AISSTREAM_KEY "
                     "configured).</p>")
    elif ais.get("erro"):
        # Mensagem calma e fixa para o utilizador público: o motivo técnico
        # (ex.: "timed out") NÃO é interpolado aqui — só vai para o log do
        # CI via os prints de main() (não tocar). Quem precisa do detalhe
        # técnico vê o log do GitHub Actions.
        seccao_ais = ("<div class='aviso-apl' role='note'>⚠ Live ship "
                      "movements are temporarily unavailable — the "
                      "external AIS data service isn't responding right "
                      "now. Weather, sea-state and tide information "
                      "does not depend on it.</div>")
    else:
        cartoes_ais = []
        for nv_ais in ais["navios"]:
            _, seta = cardeal_seta_rumo(nv_ais.get("cog"))
            d, sog = nv_ais.get("distancia_mn"), nv_ais.get("sog")
            dist_txt = (f"{d:.1f} NM off the entrance"
                        if d is not None else "position unknown")
            sog_txt = f"SOG {sog:.1f} kn {seta}" if sog is not None else ""
            chips = []
            if nv_ais.get("destino"):
                chips.append(f"<span class='chip'>bound for {e(nv_ais['destino'])}</span>")
            if nv_ais.get("loa") and nv_ais.get("boca"):
                chips.append(f"<span class='chip'>{nv_ais['loa']:.0f}×"
                             f"{nv_ais['boca']:.0f} m</span>")
            if nv_ais.get("calado"):
                chips.append(f"<span class='chip'>draught {nv_ais['calado']:g} m</span>")
            chips_html_ais = (f"<div class='chips'>{''.join(chips)}</div>"
                             if chips else "")
            nota_loa = ""
            if limiar_loa and nv_ais.get("loa") and nv_ais["loa"] > limiar_loa:
                nota_loa = (f"<p class='nota-loa'>LOA >{limiar_loa:g} m — "
                           "APL regulations require berthing at slack water "
                           "(unconfirmed).</p>")
            cartoes_ais.append(
                f"<div class='navio'><span class='farol' "
                f"style='background:#3B7EA1' aria-hidden='true'></span>"
                f"<div class='navio-corpo'><div class='nnome-linha'>"
                f"<a class='nnome' href=\"{e(link_marinetraffic(nv_ais['nome'], nv_ais.get('imo')))}\" "
                f"target='_blank' rel='noopener'>{e(nv_ais['nome'])}</a></div>"
                f"<div class='nmeta'>{e(dist_txt)}"
                f"{' · ' + e(sog_txt) if sog_txt else ''}</div>"
                f"{chips_html_ais}{nota_loa}</div></div>")
        hhmm_ais = hora_porto(utc_offset_s, ais["quando"]).strftime("%H:%M")
        cab_ais = (f"<p class='sub-ais'>AIS snapshot at {hhmm_ais}, "
                  f"~{ais.get('segundos', 60)} s listening window.</p>")
        seccao_ais = cab_ais + ("".join(cartoes_ais) or
                                "<p class='vazio'>No AIS vessels captured "
                                "in this listening window.</p>")

    # --- movimentos AIS (entrada/saída/em porto) — todos os portos com AIS -
    # Mesma fonte que a secção acima, classificada por classificar_movimento
    # (rumo instantâneo, snapshot, não tracking). Degrada com o mesmo padrão
    # (ais is None / ais["erro"]) da secção "Live AIS snapshot".
    def _cartao_movimento(nv_ais: dict) -> str:
        _, seta = cardeal_seta_rumo(nv_ais.get("cog"))
        d, sog = nv_ais.get("distancia_mn"), nv_ais.get("sog")
        dist_txt = (f"{d:.1f} NM off the port"
                    if d is not None else "position unknown")
        sog_txt = f"SOG {sog:.1f} kn {seta}" if sog is not None else ""
        chips = []
        if nv_ais.get("destino"):
            chips.append(f"<span class='chip'>bound for {e(nv_ais['destino'])}</span>")
        if nv_ais.get("loa") and nv_ais.get("boca"):
            chips.append(f"<span class='chip'>{nv_ais['loa']:.0f}×"
                         f"{nv_ais['boca']:.0f} m</span>")
        if nv_ais.get("calado"):
            chips.append(f"<span class='chip'>draught {nv_ais['calado']:g} m</span>")
        chips_html_mov = (f"<div class='chips'>{''.join(chips)}</div>"
                          if chips else "")
        return (f"<div class='navio'><span class='farol' "
                f"style='background:#3B7EA1' aria-hidden='true'></span>"
                f"<div class='navio-corpo'><div class='nnome-linha'>"
                f"<a class='nnome' href=\"{e(link_marinetraffic(nv_ais['nome'], nv_ais.get('imo')))}\" "
                f"target='_blank' rel='noopener'>{e(nv_ais['nome'])}</a></div>"
                f"<div class='nmeta'>{e(dist_txt)}"
                f"{' · ' + e(sog_txt) if sog_txt else ''}</div>"
                f"{chips_html_mov}</div></div>")

    def _bloco_movimento(titulo: str, lista: list[dict],
                         recolhido: bool = False) -> str:
        if not lista:
            return ""
        corpo = "".join(_cartao_movimento(n) for n in lista)
        if recolhido:
            return (f"<details><summary>{e(titulo)} ({len(lista)})</summary>"
                    f"{corpo}</details>")
        return f"<h3 class='mov-subtitulo'>{e(titulo)} ({len(lista)})</h3>{corpo}"

    if ais is None:
        seccao_movimentos = ("<p class='vazio'>AIS inactive (no AISSTREAM_KEY "
                             "configured).</p>")
    elif ais.get("erro"):
        # Mesma mensagem fixa da secção "Live AIS snapshot" acima — sem o
        # motivo técnico (só no log do CI via main(), não tocar).
        seccao_movimentos = ("<div class='aviso-apl' role='note'>⚠ Live ship "
                             "movements are temporarily unavailable — the "
                             "external AIS data service isn't responding "
                             "right now. Weather, sea-state and tide "
                             "information does not depend on it.</div>")
    else:
        grupos_mov = {"entrada": [], "saida": [], "em_porto": []}
        n_indeterminado = 0
        for nv_ais in ais["navios"]:
            direcao = classificar_movimento(nv_ais, porto, regras)
            if direcao in grupos_mov:
                grupos_mov[direcao].append(nv_ais)
            else:
                n_indeterminado += 1
        blocos_mov = (_bloco_movimento("Arriving", grupos_mov["entrada"]) +
                     _bloco_movimento("Departing", grupos_mov["saida"]) +
                     _bloco_movimento("In port / anchored", grupos_mov["em_porto"],
                                      recolhido=True))
        nota_indet = ""
        if n_indeterminado:
            plural = "s" if n_indeterminado != 1 else ""
            nota_indet = (f"<p class='vazio'>{n_indeterminado} other vessel"
                         f"{plural} moving nearby (direction unclear).</p>")
        hhmm_mov = hora_porto(utc_offset_s, ais["quando"]).strftime("%H:%M")
        janela_mov = (f"~{ais['segundos']} s window" if ais.get("segundos")
                      else "positions from the last "
                           f"{DIGITRAFFIC_AIS_IDADE_MAX_S // 60} min")
        cab_mov = (f"<p class='sub-ais'>AIS snapshot at {hhmm_mov}, "
                  f"{janela_mov}. In port/anchored "
                  "uses the vessel's declared status when available; "
                  "arriving/departing is still inferred from instantaneous "
                  "heading — snapshot, not tracking.</p>")
        corpo_mov = (blocos_mov + nota_indet) or (
            "<p class='vazio'>No AIS vessels captured in this listening "
            "window.</p>")
        seccao_movimentos = cab_mov + corpo_mov

    partes_resumo = []
    if resumo_estado:
        partes_resumo.append(
            f"<p>Now in {e(porto['nome'])}</p>"
            f"<p id='resumo-estado' class='estado-grande'>{e(resumo_estado)}</p>"
            f"<p id='resumo-motivo'>{e(resumo_motivo)}</p>")
    if janelas_txt:
        linhas = "".join(f"<span>{e(f)}</span>" for f in janelas_txt)
        partes_resumo.append(f"<p class='janelas'>{linhas}</p>")
    resumo_html = (f"<div id='resumo-agora' class='resumo-agora' "
                   f"data-estado='{estado_css}'><div class='dentro'>"
                   f"{''.join(partes_resumo)}</div></div>"
                   if partes_resumo else "")

    # --- cabeçalho dos dias, por cima da timeline ---------------------------
    grupos_dia: dict[str, int] = {}
    for h in previsao:
        grupos_dia[h["tempo"][:10]] = grupos_dia.get(h["tempo"][:10], 0) + 1
    dias_html = "".join(
        f"<span style='width:{n * PASSO_HORA}px'>"
        f"{DIAS_SEMANA_ABREV[datetime.fromisoformat(d).weekday()]} "
        f"{int(d[8:10])}</span>" for d, n in grupos_dia.items())

    # --- secções condicionais: APL só em portos com apl=true; AIS só com
    # ais_bbox no catálogo -------------------------------------------------
    credito_dt = (" Port calls / AIS: Fintraffic / digitraffic.fi, licence "
                  "CC BY 4.0." if tem_dt or porto.get("ais_digitraffic") else "")
    seccoes_apl = ""
    if tem_escalas:
        seccoes_apl = f"""
<section aria-labelledby="nav-titulo" data-perecivel>
 <h2 id="nav-titulo">Vessels ({fonte_escalas} ETA/ETD) in the forecast window</h2>
 {chips_filtro_html}
 {''.join(cartoes)}
</section>

<section aria-labelledby="porto-titulo" data-perecivel>
 <h2 id="porto-titulo">In port now ({len(em_porto)})</h2>
 {seccao_porto}
</section>
"""
    seccao_ais_html = ""
    if tem_ais_legado:
        seccao_ais_html = f"""
<section aria-labelledby="ais-titulo" data-perecivel>
 <h2 id="ais-titulo">Live AIS snapshot</h2>
 {seccao_ais}
</section>
"""
    seccao_mov_html = ""
    if tem_ais:
        seccao_mov_html = f"""
<section aria-labelledby="mov-titulo" data-perecivel>
 <h2 id="mov-titulo">Live movements (AIS-derived)</h2>
 {seccao_movimentos}
</section>
"""

    nome_pagina = f"{porto['bandeira']} {porto['nome']}"

    return f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="900">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#0B3350" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0B3350" media="(prefers-color-scheme: dark)">
<meta name="description" content="Informal port approach windows for {e(porto['nome'])}: Open-Meteo forecast crossed with editable rules — not an operational tool.">
<meta property="og:title" content="Port Approach Windows · {e(porto['nome'])}">
<meta property="og:description" content="Green/amber/red approach timeline for {e(porto['nome'])}, tide and wind — informative, not operational.">
<link rel="icon" href="{FAVICON_HREF}">
<title>Port Approach Windows · {e(porto['nome'])}</title>
<style>{CSS_BASE}{CSS_PORTO}{CSS_ATUALIDADE}</style></head>
<body {_attrs_atualidade(regras)} data-offset-s='{utc_offset_s or 0}'>
<header><div class="dentro">
 <div class="sub"><a href="../index.html">← All ports</a></div>
 <h1>{e(nome_pagina)}</h1>
 <div class="sub">Updated at {agora} ({rot_fuso}) · Open-Meteo Marine{' + ' + fonte_escalas if tem_escalas else ''}</div>
</div></header>
{HTML_AVISO_ANTIGO}
<div class="aviso" role="note"><div class="dentro">⚠ Informal planning aid — NOT an operational tool.
It does not replace port authorities, VTS, pilotage, official tide tables or
local regulations. All thresholds are generic placeholders, not validated for
any specific port.</div></div>
{aviso_apl if tem_escalas else ''}

{resumo_html}
<main aria-label="Port approach windows panel" style="--passo:{PASSO_HORA}px">
<section aria-labelledby="tl-titulo">
 <h2 id="tl-titulo">Next {len(celulas)} hours</h2>
 <div class="scroll grafico">
  <div class="dias" aria-hidden="true">{dias_html}</div>
  <div class="marcadores-navios"{'' if por_indice else " aria-hidden='true'"}>{''.join(marcadores)}</div>
  <div class="timeline">{''.join(celulas)}</div>
  {faixa_mare}
  {faixa_vento}
  {faixa_ondas}
 </div>
 <div id="detalhe" aria-live="polite" hidden></div>
 <div class="legenda">
  <div>Tap a cell or use the keyboard to see hourly details.</div>
  <div>
   <span class="legenda-item"><span class="dot" style="background:{COR[0]}"></span>GO</span>
   <span class="legenda-item"><span class="dot" style="background:{COR[1]}"></span>conditional GO (~)</span>
   <span class="legenda-item"><span class="dot" style="background:{COR[2]}"></span>NO-GO (▲)</span>
   <span class="legenda-item"><span class="dot" style="background:{COR[SEM_DADOS]}"></span>insufficient data (?)</span>
   <span class="legenda-item">dark hour = night</span>
   <span class="legenda-item">HW/LW = slack water (high/low water)</span>
   <span class="legenda-item">▼ arrival · ▲ departure (vessel marker)</span>
  </div>
 </div>
 {seccao_mares}
</section>
{seccoes_apl}{seccao_ais_html}{seccao_mov_html}
<section aria-labelledby="regras-titulo">
 <h2 id="regras-titulo">Rules in force</h2>
 <div class="scroll">
 <table class="regras"><thead><tr><th>Rule</th><th>Amber</th><th>Red</th>
 <th>Source</th></tr></thead>
 <tbody>{linhas_regras}</tbody></table>
 </div>
 {f'<ul>{notas}</ul>' if notas else ''}
</section>
</main>

<footer>All times are local port time. Sea level: Open-Meteo model (not an
official tide table).{' APL data © Administração do Porto de Lisboa.' if tem_apl else ''}{credito_dt}
Personal project, open source.</footer>
{JS_ATUALIDADE}
{JS_PAINEL}
</body></html>"""


# Nomes EN dos países do catálogo (para os cabeçalhos da landing page).
PAISES = {"PT": "Portugal", "ES": "Spain", "FR": "France", "BE": "Belgium",
          "NL": "Netherlands", "DE": "Germany", "DK": "Denmark",
          "NO": "Norway", "SE": "Sweden", "FI": "Finland", "EE": "Estonia",
          "LV": "Latvia", "LT": "Lithuania", "PL": "Poland",
          "GB": "United Kingdom", "IE": "Ireland", "IT": "Italy",
          "GR": "Greece", "MT": "Malta", "CY": "Cyprus", "SI": "Slovenia",
          "HR": "Croatia", "RO": "Romania", "BG": "Bulgaria"}


def _tira_estados(estados: list[int], antes: int = 0,
                  total: int | None = None) -> str:
    """Faixa horizontal com o estado de cada hora prevista (um gradiente CSS
    de cortes secos; horas iguais seguidas fundem-se num só troço). `antes` e
    `total` (horas) situam-na no eixo comum da landing: perto da meia-noite os
    portos começam em dias locais diferentes."""
    if not estados:
        return ""
    n, cortes, ini = len(estados), [], 0
    total = total or n
    if antes:
        cortes.append(f"transparent 0% {antes / total:.2%}")
    for i in range(1, n + 1):
        if i == n or estados[i] != estados[ini]:
            cortes.append(f"{COR[estados[ini]]} {(antes + ini) / total:.2%} "
                          f"{(antes + i) / total:.2%}")
            ini = i
    if antes + n < total:
        cortes.append(f"transparent {(antes + n) / total:.2%} 100%")
    return (f"<span class='tira' aria-hidden='true' style='background:"
            f"linear-gradient(90deg,{','.join(cortes)})'></span>")


def gerar_html_landing(resultados, regras) -> str:
    """Landing page (index.html): um cartão por porto, agrupado por país,
    com o estado da hora corrente e a próxima janela verde. `resultados` é
    a lista de dicts {"porto", "estado_atual", "proxima_verde", "erro"}
    produzida pelo loop do main — com erro preenchido, o cartão degrada
    para "no data this run" (cinzento), nunca esconde o porto."""
    e = html.escape
    agora_utc = datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M")

    por_pais: dict[str, list] = {}
    for r in resultados:
        por_pais.setdefault(r["porto"]["pais"], []).append(r)

    contagens = {i: 0 for i in range(4)}

    # eixo comum das tiras: do primeiro ao último dia local de qualquer porto
    com_dados = [(datetime.fromisoformat(r["inicio"]), len(r["estados"]))
                 for r in resultados if r.get("inicio") and r.get("estados")]
    dia0, total_h, eixo = None, 0, ""
    if com_dados:
        dia0 = min(i for i, _ in com_dados).replace(hour=0)
        fim = max(i + timedelta(hours=n) for i, n in com_dados)
        n_dias = -((dia0 - fim) // timedelta(days=1))
        total_h = n_dias * 24
        eixo = (f"<div class='eixo' style='--dias:{n_dias}' aria-hidden='true'>"
                + "".join(f"<span>{DIAS_SEMANA_ABREV[d.weekday()]} {d.day}</span>"
                          for d in (dia0 + timedelta(days=k)
                                    for k in range(n_dias))) + "</div>")
    seccoes = []
    for pais in sorted(por_pais, key=lambda p: PAISES.get(p, p)):
        nome_pais = PAISES.get(pais, pais)
        bandeira_pais = por_pais[pais][0]["porto"]["bandeira"]
        cartoes = []
        for r in por_pais[pais]:
            porto = r["porto"]
            cor = COR.get(r["estado_atual"], "#5C6E7C")
            if r["erro"] is not None:
                estado_txt = "No data in this update"
            elif r["estado_atual"] == SEM_DADOS:
                estado_txt = "Insufficient data"
                if r["proxima_verde"]:
                    estado_txt += f", GO from {r['proxima_verde']}"
            elif r["proxima_verde"] == "now":
                estado_txt = "GO now"
            elif r["proxima_verde"]:
                estado_txt = f"GO from {r['proxima_verde']}"
            else:
                estado_txt = "No GO in forecast"
            filtro = f"{porto['nome']} {nome_pais}".lower()
            est_num = r["estado_atual"] if r["erro"] is None else SEM_DADOS
            contagens[est_num] += 1
            antes = (int((datetime.fromisoformat(r["inicio"]) - dia0)
                         / timedelta(hours=1)) if r.get("inicio") and dia0 else 0)
            corpo = (
                f"<span class='farol' style='background:{cor}' "
                f"aria-hidden='true'></span>"
                f"<span class='cartao-nome'>{e(porto['nome'])}</span>"
                f"{_tira_estados(r.get('estados') or [], antes, total_h)}"
                f"<span class='cartao-estado'>{e(estado_txt)}</span>")
            if r["erro"] is not None:
                # sem página gerada nesta corrida — não linkar (evita 404)
                cartoes.append(
                    f"<div class='cartao cartao-sem-dados' data-estado='{est_num}' "
                    f"data-filtro=\"{e(filtro)}\">{corpo}</div>")
            else:
                # estados hora a hora: o browser recalcula o texto ao abrir
                estados = "".join(str(s) for s in r.get("estados") or [])
                dados = (f"data-estados='{estados}' data-inicio='{r['inicio']}' "
                         f"data-antes='{antes}' data-total='{total_h}' "
                         f"data-offset-s='{r.get('offset_s') or 0}' "
                         if estados else "")
                cartoes.append(
                    f"<a class='cartao' href='ports/{porto['slug']}.html' {dados}"
                    f"data-estado='{est_num}' "
                    f"data-filtro=\"{e(filtro)}\">{corpo}</a>")
        seccoes.append(
            f"<section class='pais' data-pais=\"{e(nome_pais.lower())}\">"
            f"<h2>{bandeira_pais} {e(nome_pais)}</h2>"
            f"{''.join(cartoes)}</section>")

    botoes = "".join(
        f"<button type='button' data-e='{i}' aria-pressed='false' "
        f"style='--c:{COR[i]}'><b>{contagens[i]}</b>{rot}</button>"
        for i, rot in ((0, "GO now"), (1, "Conditional"), (2, "NO-GO"),
                       (SEM_DADOS, "No data")))

    return f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="900">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#0B3350" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0B3350" media="(prefers-color-scheme: dark)">
<meta name="description" content="Informal port approach windows for major European ports: Open-Meteo forecast crossed with editable rules — not an operational tool.">
<meta property="og:title" content="Port Approach Windows — Europe">
<meta property="og:description" content="Green/amber/red approach windows for major European ports — informative, not operational.">
<link rel="icon" href="{FAVICON_HREF}">
<title>Port Approach Windows — Europe</title>
<style>{CSS_BASE}{CSS_LANDING}{CSS_ATUALIDADE}</style></head>
<body {_attrs_atualidade(regras)}>
<header><div class="dentro">
 <h1>Port Approach Windows — Europe</h1>
 <div class="sub">Updated at {agora_utc} UTC</div>
</div></header>
{HTML_AVISO_ANTIGO}
<div class="aviso" role="note"><div class="dentro">⚠ Informal planning aid — NOT an operational tool.
It does not replace port authorities, VTS, pilotage, official tide tables or
local regulations. All thresholds are generic placeholders, not validated for
any specific port.</div></div>
<div class="contagens" role="group" aria-label="Show ports by status">{botoes}</div>
<main>
<input id="filtro" type="search" placeholder="Find a port or country"
 aria-label="Find a port or country">
{eixo}
{''.join(seccoes)}
<p id="nenhum" class="nenhum" hidden>No ports match. Clear the search or tap the
selected status again.</p>
</main>
<footer>Strips show each port's hourly status in its own local time; the marker
is now. Each port links to its detailed 72-hour panel (local port time).
Sea level: Open-Meteo model (not an official tide table).
Personal project, open source.</footer>
{JS_ATUALIDADE}
<script>
(function () {{
  // o texto dos cartões foi escrito na geração; recalcula-o para a hora
  // atual de cada porto (mesma lógica de resumo_landing)
  var CORES = {json.dumps([COR[i] for i in range(4)])};
  var DIAS = {json.dumps(["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"])};
  function atualizar() {{
    if (document.body.classList.contains('desatualizado')) {{ return; }}
    Array.prototype.slice.call(document.querySelectorAll('[data-estados]'))
      .forEach(function (c) {{
        var s = c.dataset.estados;
        var ini = Date.parse(c.dataset.inicio + ':00Z');
        var i = Math.floor((Date.now() + Number(c.dataset.offsetS) * 1000 - ini)
                           / 3600000);
        var est = i >= 0 && i < s.length ? Number(s[i]) : 3;
        var prox = s.indexOf('0', Math.max(i, 0));
        var janela = '';
        if (prox !== -1) {{
          var d = new Date(ini + prox * 3600000);
          janela = 'GO from ' + DIAS[d.getUTCDay()] + ' ' +
                   String(d.getUTCHours()).padStart(2, '0') + ':00';
        }}
        var txt = est === 0 ? 'GO now'
          : est === 3 ? 'Insufficient data' + (janela && ', ' + janela)
          : janela || 'No GO in forecast';
        c.dataset.estado = est;
        c.querySelector('.tira').style.setProperty('--agora',
          Math.min(100, Math.max(0, (i + Number(c.dataset.antes)) /
                                    Number(c.dataset.total) * 100)) + '%');
        c.querySelector('.cartao-estado').textContent = txt;
        c.querySelector('.farol').style.background = CORES[est];
      }});
    botoes.forEach(function (b) {{
      b.querySelector('b').textContent = document.querySelectorAll(
        '.cartao[data-estado="' + b.dataset.e + '"]').length;
    }});
    filtrar();
  }}
  var botoes = Array.prototype.slice.call(
    document.querySelectorAll('.contagens button'));
  var escolhido = null;
  var campo = document.getElementById('filtro');
  var cartoes = Array.prototype.slice.call(document.querySelectorAll('.cartao'));
  var paises = Array.prototype.slice.call(document.querySelectorAll('section.pais'));
  function filtrar() {{
    var q = campo.value.trim().toLowerCase();
    cartoes.forEach(function (c) {{
      c.classList.toggle('hide',
        (q !== '' && c.dataset.filtro.indexOf(q) === -1) ||
        (escolhido !== null && c.dataset.estado !== escolhido));
    }});
    paises.forEach(function (s) {{
      var visiveis = s.querySelectorAll('.cartao:not(.hide)').length;
      s.style.display = visiveis ? '' : 'none';
    }});
    document.getElementById('nenhum').hidden =
      document.querySelectorAll('.cartao:not(.hide)').length > 0;
  }}
  campo.addEventListener('input', filtrar);
  botoes.forEach(function (b) {{
    b.addEventListener('click', function () {{
      escolhido = escolhido === b.dataset.e ? null : b.dataset.e;
      botoes.forEach(function (x) {{
        x.setAttribute('aria-pressed', String(x.dataset.e === escolhido));
      }});
      filtrar();
    }});
  }});
  atualizar();
  setInterval(atualizar, 60000);
}})();
</script>
</body></html>"""


# ---------------------------------------------------------------------------
def main() -> None:
    p = argparse.ArgumentParser(description="Port Approach Windows — Europe")
    p.add_argument("--sem-apl", action="store_true",
                   help="saltar escalas (APL e Digitraffic)")
    p.add_argument("--horas", type=int, default=72,
                   help="horizonte de previsão em horas (defeito 72)")
    p.add_argument("--sem-ais", action="store_true",
                   help="saltar a recolha AIS (aisstream.io)")
    p.add_argument("--porto", action="append", metavar="SLUG",
                   help="gerar só este(s) porto(s) do catálogo (repetível); "
                        "a landing cobre na mesma só os portos gerados")
    args = p.parse_args()

    regras = carregar_regras()
    portos = carregar_portos()
    if args.porto:
        conhecidos = {pt["slug"] for pt in portos}
        for slug in args.porto:
            if slug not in conhecidos:
                print(f"[ERRO] slug desconhecido em portos.toml: {slug}")
                sys.exit(1)
        portos = [pt for pt in portos if pt["slug"] in set(args.porto)]

    chave_ais = os.environ.get("AISSTREAM_KEY")
    if not chave_ais:
        print("[AIS] sem AISSTREAM_KEY — secções AIS inativas")

    # Recolha AIS GLOBAL: uma única ligação aisstream.io para todos os
    # `portos` desta corrida (cada um já com ais_bbox — ver carregar_portos),
    # em vez de uma ligação por porto (não caberia no ciclo do CI). Ver
    # docs/2026-07-19-movimentos-ais-todos-portos-design.md.
    ais_por_slug: dict = {}
    if chave_ais and not args.sem_ais:
        print(f"[AIS] a ligar a aisstream.io para {len(portos)} porto(s) "
              "(~75 s) …")
        ais_por_slug, ais_diag = recolher_ais_global(chave_ais, portos)
        erro_global = next((v["erro"] for v in ais_por_slug.values()
                            if v["erro"]), None)
        if erro_global:
            print(f"[AIS] erro na recolha global: {erro_global}")
        else:
            total_navios = sum(len(v["navios"]) for v in ais_por_slug.values())
            print(f"[AIS] {total_navios} navios (agregados) em "
                  f"{len(ais_por_slug)} porto(s)")
            if total_navios == 0:
                print("[AIS] aviso: 0 navios em toda a Europa é improvável "
                      "— verificar chave/subscrição")
        print(f"[AIS] diagnóstico: {ais_diag['brutos']} mensagens brutas "
              f"recebidas, {ais_diag['com_posicao']} com posição "
              f"({ais_diag['tentativas']} tentativa(s))")

    if not args.sem_ais:
        # estes portos têm AIS público sem chave; só substitui o aisstream
        # se correr bem
        portos_dt = [pt for pt in portos if pt.get("ais_digitraffic")]
        if portos_dt:
            for slug, dados in recolher_ais_digitraffic(portos_dt).items():
                if dados["erro"] is None or slug not in ais_por_slug:
                    ais_por_slug[slug] = dados

    (RAIZ / "ports").mkdir(exist_ok=True)

    # Meteo-mar em LOTE para todos os portos desta corrida, ANTES do loop —
    # ver LOTE_METEO_PORTOS/recolher_meteomar_lote: 2 pedidos por lote de
    # até LOTE_METEO_PORTOS portos, em vez de 2 pedidos por porto.
    n_lotes = (len(portos) + LOTE_METEO_PORTOS - 1) // LOTE_METEO_PORTOS
    print(f"[METEO] a pedir previsões em {n_lotes} lote(s) de até "
          f"{LOTE_METEO_PORTOS} porto(s) …")
    meteo_por_slug, offsets = recolher_meteomar_lote(portos, args.horas)

    resultados = []
    for porto in portos:
        slug = porto["slug"]
        try:
            previsao = meteo_por_slug[slug]
            if isinstance(previsao, Exception):
                raise previsao
            regras_p = regras_do_porto(regras, porto)
            avaliacoes = [avaliar_hora(h, regras_p) for h in previsao]

            apl, navios = {}, []
            if porto.get("apl") and not args.sem_apl:
                apl = recolher_apl(args.horas)
                navios = extrair_navios(apl)
                print(f"[{slug}] {len(navios)} navios da API APL")
            elif porto.get("digitraffic_locode") and not args.sem_apl:
                apl = recolher_escalas_digitraffic(porto, args.horas,
                                                   offsets.get(slug))
                navios = extrair_navios(apl)
                print(f"[{slug}] {len(navios)} navios do Digitraffic")

            ais = ais_por_slug.get(slug)
            if ais is not None:
                if ais["erro"]:
                    print(f"[{slug}] AIS erro: {ais['erro']}")
                else:
                    print(f"[{slug}] AIS: {len(ais['navios'])} navios")

            (RAIZ / "ports" / f"{slug}.html").write_text(
                gerar_html_porto(porto, previsao, avaliacoes, navios, apl,
                                 regras_p, ais=ais,
                                 utc_offset_s=offsets.get(slug)),
                encoding="utf-8")

            estado_atual, proxima_verde = resumo_landing(
                previsao, avaliacoes, hora_porto(offsets.get(slug)))
            resultados.append({"porto": porto, "estado_atual": estado_atual,
                               "proxima_verde": proxima_verde, "erro": None,
                               "estados": [a[0] for a in avaliacoes],
                               "inicio": previsao[0]["tempo"],
                               "offset_s": offsets.get(slug)})
            print(f"[{slug}] OK — estado atual "
                  f"{ESTADO_NOME[estado_atual]}")
        except Exception as exc:
            # degrada SÓ este porto: cartão "no data" na landing, corrida
            # continua para os restantes
            print(f"[{slug}] ERRO: {exc}")
            resultados.append({"porto": porto, "estado_atual": None,
                               "proxima_verde": None, "erro": str(exc)})

    if not any(r["erro"] is None for r in resultados):
        print("[ERRO] nenhum porto gerado com sucesso — landing não escrita")
        sys.exit(1)

    SAIDA.write_text(gerar_html_landing(resultados, regras),
                     encoding="utf-8")
    ok = sum(1 for r in resultados if r["erro"] is None)
    print(f"[OK] Landing: {SAIDA} ({ok}/{len(resultados)} portos)")


if __name__ == "__main__":
    main()
