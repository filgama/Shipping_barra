#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Teste offline — sem rede, sem dependências. Corre: python teste_offline.py
Obrigatório antes de commits que toquem no motor de regras, parser ou HTML."""

from datetime import datetime, timedelta, timezone

import janelas_barra as jb

REGRAS = {
    "ukc": {"folga_minima_pct": 0.15, "folga_ambar_pct": 0.30,
            "margem_ondulacao_frac": 0.3},
    "estofa": {"janela_min": 45},
    "regra": [
        {"parametro": "swell_altura", "descricao": "Swell", "ambar": 2.0,
         "vermelho": 3.0, "fonte": "PLACEHOLDER"},
        {"parametro": "vento_kn", "descricao": "Vento do quadrante N",
         "ambar": 16.0, "vermelho": 25.0, "dir_min": 300.0, "dir_max": 60.0,
         "fonte": "PLACEHOLDER"},
        {"parametro": "visibilidade_m", "descricao": "Visibilidade",
         "sentido": "abaixo", "ambar": 3704.0, "vermelho": 1852.0,
         "fonte": "PLACEHOLDER"},
    ],
    "regra_navio": [
        {"id": "roro_vento", "tipos": ["ro-ro", "roro", "ro/ro"],
         "parametro": "vento_kn", "vermelho": 20.0,
         "descricao": "RO-RO interdito com vento forte",
         "fonte": "PLACEHOLDER"},
    ],
}

# Entrada sintética do catálogo portos.toml (profundidade de referência e
# bbox AIS incluídas — como a de Lisboa), para os testes por-porto.
PORTO_TESTE = {"slug": "teste", "nome": "Testport", "pais": "PT",
               "bandeira": "🏳", "latitude": 38.62, "longitude": -9.38,
               "profundidade_zh": 15.0, "apl": True,
               "ais_bbox": [[[38.35, -9.75], [38.95, -8.85]]]}


def previsao_fixa() -> list[dict]:
    """12 horas sintéticas: 0–5 verdes, 6–11 âmbar (swell 2.5 ≥ 2.0);
    nível do mar sinusoidal com PM em 02h/10h (+1.0) e BM em 06h (−1.0)."""
    niveis = [0.0, 0.6, 1.0, 0.6, 0.0, -0.6, -1.0, -0.6, 0.0, 0.6, 1.0, 0.6]
    return [{
        "tempo": f"2026-07-18T{i:02d}:00",
        "onda_altura": 1.0, "onda_dir": 300.0, "onda_periodo": 8.0,
        "swell_altura": 0.8 if i < 6 else 2.5,
        "swell_dir": 315.0, "swell_periodo": 12.0,
        "nivel_mar": niveis[i],
        "vento_kn": 10.0, "rajada_kn": 14.0, "vento_dir": 350.0,
        "visibilidade_m": 10000.0,
    } for i in range(12)]


def teste_avaliar_hora_basico():
    prev = previsao_fixa()
    assert jb.avaliar_hora(prev[0], REGRAS)[0] == 0
    estado, motivos = jb.avaliar_hora(prev[6], REGRAS)
    assert estado == 1 and any("Swell" in m for m in motivos), motivos


def teste_avaliar_hora_sem_dados():
    base = previsao_fixa()[0]
    # nada disponível, ou só um parâmetro em falta: nunca GO
    estado, motivos = jb.avaliar_hora({"tempo": "x"}, REGRAS)
    assert estado == jb.SEM_DADOS and len(motivos) == 3, motivos
    estado, motivos = jb.avaliar_hora(dict(base, visibilidade_m=None), REGRAS)
    assert estado == jb.SEM_DADOS and motivos == ["no data: Visibilidade"]
    # âmbar/vermelho já demonstrado prevalece, mas a falta fica nos motivos
    for swell, esperado in ((2.5, 1), (3.5, 2)):
        estado, motivos = jb.avaliar_hora(
            dict(base, swell_altura=swell, visibilidade_m=None), REGRAS)
        assert estado == esperado and "no data: Visibilidade" in motivos
        assert "Swell" in motivos[0]
    # direção em falta só levanta dúvida se o valor atingir o limiar
    assert jb.avaliar_hora(dict(base, vento_dir=None), REGRAS)[0] == 0
    assert jb.avaliar_hora(dict(base, vento_dir=None, vento_kn=20.0),
                           REGRAS)[0] == jb.SEM_DADOS


def teste_navio_sem_nivel_mar():
    prev = previsao_fixa()
    prev[0]["nivel_mar"] = None
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    navio = {"nome": "T", "momento": datetime(2026, 7, 18, 0, 0),
             "calado": 8.0, "tipo": ""}
    estado, motivos, _, _ = jb.avaliar_navio(navio, prev, avals, REGRAS, [],
                                             profundidade_zh=15.0)
    assert estado == jb.SEM_DADOS and any("sea level" in m for m in motivos)


def teste_regras_do_porto():
    regras = {"regra": [{"id": "swell", "ambar": 2.5, "vermelho": 3.5}],
              "regra_navio": [{"id": "a", "portos": ["lisboa"]}, {"id": "b"}],
              "notas_regulamentares": {"portos": ["lisboa"], "itens": ["x"]}}
    lx = jb.regras_do_porto(regras, {"slug": "lisboa", "regras": {
        "swell": {"dir_min": 190, "ambar": 2.0}}})
    assert lx["regra"] == [{"id": "swell", "ambar": 2.0, "vermelho": 3.5,
                            "dir_min": 190}]
    assert len(lx["regra_navio"]) == 2 and lx["notas_regulamentares"]["itens"]
    outro = jb.regras_do_porto(regras, {"slug": "gdansk"})
    assert outro["regra"] == regras["regra"]          # original intacto
    assert [r["id"] for r in outro["regra_navio"]] == ["b"]
    assert outro["notas_regulamentares"] == {}
    try:
        jb.regras_do_porto(regras, {"slug": "x", "regras": {"typo": {}}})
        raise AssertionError("override desconhecido devia falhar")
    except ValueError:
        pass


def teste_catalogo_real_com_regras_reais():
    regras = jb.carregar_regras()
    norte = {"swell_altura": 3.0, "swell_dir": 0.0, "swell_periodo": 8.0,
             "onda_altura": 1.0, "vento_kn": 5.0, "rajada_kn": 8.0,
             "visibilidade_m": 20000.0, "corrente_kn": 0.2}
    estado = {p["slug"]: jb.avaliar_hora(norte, jb.regras_do_porto(regras, p))[0]
              for p in jb.carregar_portos()}
    # swell de norte: conta em Gdansk, fora do setor W/SW em Lisboa
    assert estado["gdansk"] == 1 and estado["lisboa"] == 0


def teste_ais_indisponivel():
    nv = {"sog": 102.3, "cog": 360.0}
    jb._limpar_indisponiveis(nv)
    assert nv == {"sog": None, "cog": None}
    nv = {"sog": 0.0, "cog": 359.9}
    jb._limpar_indisponiveis(nv)
    assert nv == {"sog": 0.0, "cog": 359.9}


def teste_estofa_ao_minuto():
    prev = previsao_fixa()  # PM às 02h
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    estofas = jb.detetar_estofas(prev, REGRAS)
    def nota(h, m):
        return jb.avaliar_navio(
            {"momento": datetime(2026, 7, 18, h, m), "calado": 5.0, "tipo": ""},
            prev, avals, REGRAS, estofas, profundidade_zh=15.0)[2]
    assert "30 min from modelled" in nota(1, 30)
    assert "40 min from modelled" in nota(2, 40)
    assert nota(2, 50) is None


def teste_ukc_por_avaliar_nunca_e_go():
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    def estado(calado, prof):
        return jb.avaliar_navio(
            {"momento": datetime(2026, 7, 18, 0, 0), "calado": calado,
             "tipo": ""}, prev, avals, REGRAS, [], profundidade_zh=prof)[0]
    assert estado(5.0, 15.0) == 0
    assert estado(None, 15.0) == estado(5.0, None) == estado(None, None) == 1


def teste_digitraffic_escalas():
    area = {"portAreaName": "Vuosaari", "eta": "2026-12-21T22:30:00.000Z",
            "ata": None, "etd": "2026-12-22T04:00:00.000Z", "atd": None,
            "arrivalDraught": 6.8, "departureDraught": 0.0}
    escala = {"vesselName": "FINBO", "imoLloyds": 9181106,
              "vesselTypeCode": 40,
              "portAreaDetails": [area, dict(area, portAreaName="Loviisa")]}
    regs = jb._registos_digitraffic([escala], 7200, ["Loviisa"])
    assert len(regs) == 1
    navios = jb.extrair_navios({"chegadas": {"registos": regs},
                                "partidas": {"registos": regs}})
    assert navios[0]["momento"] == datetime(2026, 12, 22, 0, 30)  # hora local
    assert navios[0]["calado"] == 6.8 and navios[0]["tipo"] == "Ro-Ro"
    assert navios[1]["sentido"] == "saída" and navios[1]["calado"] is None
    chegou = [dict(regs[0], ata="2026-12-21 23:00")]
    assert len(jb.filtrar_em_porto(chegou, datetime(2026, 12, 22))) == 1


def teste_digitraffic_ais():
    porto = {"latitude": 60.12, "longitude": 24.95,
             "ais_bbox": [[[59.87, 24.70], [60.37, 25.20]]]}
    def pos(mmsi, lat, idade_s, sog=10.0):
        return {"mmsi": mmsi, "geometry": {"coordinates": [24.95, lat]},
                "properties": {"sog": sog, "cog": 0.0, "navStat": 0,
                               "timestampExternal": (100000 - idade_s) * 1000}}
    fichas = [{"mmsi": 1, "name": "A", "imo": 9181106, "draught": 55,
               "destination": "FIHEL", "referencePointA": 144,
               "referencePointB": 25, "referencePointC": 20,
               "referencePointD": 7}]
    navios = jb._navios_digitraffic(
        [pos(1, 60.0, 60), pos(2, 60.1, 9999), pos(3, 58.0, 60),
         pos(4, 60.11, 60, sog=102.3)], fichas, porto, 100000)
    assert [n["mmsi"] for n in navios] == [4, 1]   # antigo e longe fora
    assert navios[0]["sog"] is None and navios[0]["nome"] == "MMSI 4"
    a = navios[1]
    assert (a["calado"], a["loa"], a["boca"], a["imo"]) == (5.5, 169, 27, "9181106")


def teste_html_digitraffic():
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    porto = {"slug": "helsinki", "nome": "Helsinki", "pais": "FI",
             "bandeira": "", "latitude": 60.12, "longitude": 24.95,
             "ais_bbox": [[[59.87, 24.70], [60.37, 25.20]]],
             "ais_bbox_derivada": True, "digitraffic_locode": "FIHEL"}
    ais = {"navios": [], "erro": None, "segundos": None,
           "quando": datetime(2026, 7, 18, 0, 0)}
    out = jb.gerar_html_porto(porto, prev, avals, [], {}, REGRAS, ais=ais,
                              utc_offset_s=7200)
    assert "Vessels (Digitraffic ETA/ETD)" in out and "CC BY 4.0" in out
    assert "positions from the last 30 min" in out
    assert "APL data" not in out


def teste_timeline_e_curvas_alinhadas():
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, REGRAS)
    largura = len(prev) * jb.PASSO_HORA
    assert f"--passo:{jb.PASSO_HORA}px" in out
    assert out.count(f"width='{largura}'") == 3   # maré, vento, ondas


def teste_tira_estados():
    h = jb.HORAS_TIRA
    t = jb._tira_estados([2] * 5 + [0] * (h // 2) + [2] * h, 5)
    assert f"{jb.COR[0]} 0.00% 50.00%,{jb.COR[2]} 50.00% 100.00%" in t
    # a previsão acaba antes do fim da faixa: o resto fica vazio, não verde
    t = jb._tira_estados([0] * (h // 2), 0)
    assert t.endswith("transparent 50.00% 100%)")
    assert jb._tira_estados([0] * 3, 9).endswith("transparent 0.00% 100%)")


def teste_hora_porto():
    utc = datetime(2026, 7, 18, 22, 30, tzinfo=timezone.utc)
    assert jb.hora_porto(10800, utc) == datetime(2026, 7, 19, 1, 30)
    assert jb.hora_porto(None, utc) == datetime(2026, 7, 18, 22, 30)


def teste_texto_cartao():
    inicio = datetime(2026, 7, 18)       # sábado
    estados = [0, 0, 2, 0, jb.SEM_DADOS, 1]
    causas = [None, None, 0, None, None, 1]

    def em(i, est=estados, cau=causas):
        return jb.texto_cartao(est, cau, i, inicio, ["wind", "waves"])
    assert em(1) == (0, "GO", "until Sat 02:00")
    assert em(2) == (2, "NO-GO: wind", "GO from Sat 03:00")
    assert em(4) == (jb.SEM_DADOS, "No data", "No GO in the forecast")
    assert em(5) == (1, "Conditional: waves", "No GO in the forecast")
    assert em(0, [0] * 3, [None] * 3)[2] == "to the end of the forecast"
    # fora da previsão nunca é GO
    assert em(6)[0] == jb.SEM_DADOS and em(-1)[0] == jb.SEM_DADOS


def teste_motivos_com_unidades():
    regras = {"regra": [
        {"parametro": "vento_kn", "descricao": "Wind", "ambar": 20, "vermelho": 30},
        {"parametro": "visibilidade_m", "descricao": "Visibility",
         "sentido": "abaixo", "ambar": 3704.0, "vermelho": 1852.0}]}
    hora = {"vento_kn": 22.0, "visibilidade_m": 926.0}
    estado, motivos = jb.avaliar_hora(hora, regras)
    # o mais grave primeiro, com unidades e limite
    assert estado == 2 and motivos == ["Visibility: 0.5 NM (limit 1 NM)",
                                       "Wind: 22 kn (limit 20 kn)"], motivos
    assert jb.causa_dominante(hora, regras) == 1
    assert jb.causa_dominante(dict(hora, vento_kn=1, visibilidade_m=9e4),
                              regras) is None


def teste_seta_da_corrente():
    # Open-Meteo: 90° = corrente a seguir PARA leste (ao contrário do vento)
    prev = [dict(h, corrente_kn=1.0, corrente_dir=90.0) for h in previsao_fixa()]
    out = jb.gerar_html_porto(PORTO_TESTE, prev, [(0, [])] * 12, [], {}, REGRAS)
    assert "1 kn towards E→" in out


def teste_offsets_do_lote():
    original = jb._get_json
    jb._get_json = lambda url: {"utc_offset_seconds": 3600,
                                "hourly": {"time": ["2026-07-18T00:00"]}}
    try:
        previsoes, offsets = jb.recolher_meteomar_lote([PORTO_TESTE], 24)
    finally:
        jb._get_json = original
    assert offsets == {"teste": 3600} and len(previsoes["teste"]) == 1


def teste_html_atualidade_e_fuso():
    prev = previsao_fixa()
    prev[3]["visibilidade_m"] = None
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    regras = dict(REGRAS, atualidade={"idade_max_h": 7})
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, regras,
                              utc_offset_s=3600)
    assert "data-offset-s='3600'" in out and "(local port time)" in out
    assert "Insufficient data" in out and "data-estado='none'" in out
    # a verificação de atualidade tem de correr antes do JS do painel
    assert out.index("verificar();") < out.index("mostrar(atual)")
    landing = jb.gerar_html_landing(
        [{"porto": PORTO_TESTE, "erro": None, "estados": [jb.SEM_DADOS],
          "causas": [None], "inicio": "2026-07-18T00:00"}], regras,
        instante=datetime(2026, 7, 18, 0, 30, tzinfo=timezone.utc))
    assert "No GO in the forecast" in landing
    for pagina in (out, landing):
        assert "data-idade-max-h='7'" in pagina and "data-gerado='" in pagina
        assert 'id="aviso-antigo"' in pagina
    # sem offset, a hora de geração é UTC e di-lo
    assert "(UTC)" in jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, regras)


def teste_setor_circular():
    # 350° cai no sector 300–060 que cruza o Norte
    hora = dict(previsao_fixa()[0], vento_kn=20.0, vento_dir=350.0)
    estado, motivos = jb.avaliar_hora(hora, REGRAS)
    assert estado == 1, f"vento 350° devia cair no sector 300–060 ({motivos})"
    hora_sul = dict(hora, vento_dir=180.0)
    assert jb.avaliar_hora(hora_sul, REGRAS)[0] == 0


def teste_ukc():
    # profundidade 15.0 (agora argumento, vinda do catálogo portos.toml)
    # + nível 0.5 = 15.5 m de água
    assert jb.avaliar_ukc(8.0, 0.5, REGRAS, profundidade_zh=15.0)[0] == 0
    assert jb.avaliar_ukc(12.0, 0.5, REGRAS, profundidade_zh=15.0)[0] == 1
    assert jb.avaliar_ukc(13.5, 0.5, REGRAS, profundidade_zh=15.0)[0] == 2
    assert jb.avaliar_ukc(None, 0.5, REGRAS, profundidade_zh=15.0) is None
    # porto sem profundidade no catálogo -> avaliação "sem dados" (âmbar)
    sem_prof = jb.avaliar_ukc(8.0, 0.5, REGRAS)
    assert sem_prof[0] == 1 and "no reference depth" in sem_prof[1]


def teste_ukc_margem_ondulacao():
    # calado 12.0: sem ondulação folga 29% -> ambar (estado 1)
    sem_onda = jb.avaliar_ukc(12.0, 0.5, REGRAS, profundidade_zh=15.0)
    assert sem_onda[0] == 1
    # com Hs alta (3.0 m), margem = 0.3*3.0 = 0.9 m subtraída à folga
    # folga bruta 3.5 m -> folga efetiva 2.6 m / 12.0 = 21.7% -> ainda ambar,
    # mas o texto deve mostrar a margem e a folga reduzida
    com_onda = jb.avaliar_ukc(12.0, 0.5, REGRAS, onda_altura=3.0,
                              profundidade_zh=15.0)
    assert "swell allowance" in com_onda[1]
    assert "2.6 m" in com_onda[1]
    # Hs suficientemente alta degrada o estado: calado 13.0 sem ondulação é
    # ambar (folga 19,2%), com Hs=3.0 m passa a vermelho (folga eff. 12,3%)
    assert jb.avaliar_ukc(13.0, 0.5, REGRAS, profundidade_zh=15.0)[0] == 1
    pior = jb.avaliar_ukc(13.0, 0.5, REGRAS, onda_altura=3.0,
                          profundidade_zh=15.0)
    assert pior[0] == 2
    # sem onda_altura, comportamento inalterado (compatibilidade)
    assert jb.avaliar_ukc(8.0, 0.5, REGRAS, onda_altura=None,
                          profundidade_zh=15.0)[0] == 0


def teste_sentido_abaixo():
    # regra "Visibilidade": sentido abaixo, ambar 3704, vermelho 1852
    hora_boa = dict(previsao_fixa()[0], visibilidade_m=8000.0)
    assert jb.avaliar_hora(hora_boa, REGRAS)[0] == 0
    hora_ambar = dict(previsao_fixa()[0], visibilidade_m=3000.0)
    estado, motivos = jb.avaliar_hora(hora_ambar, REGRAS)
    assert estado == 1 and any("Visibilidade" in m for m in motivos)
    hora_vermelho = dict(previsao_fixa()[0], visibilidade_m=1000.0)
    estado, motivos = jb.avaliar_hora(hora_vermelho, REGRAS)
    assert estado == 2 and any("Visibilidade" in m for m in motivos)


def teste_avaliar_navio_tipo():
    hora = dict(previsao_fixa()[0], vento_kn=22.0, rajada_kn=24.0)
    roro = {"tipo": "Navio RO-RO"}
    resultados = jb.avaliar_navio_tipo(roro, hora, REGRAS)
    assert resultados and resultados[0][0] == 2
    contentor = {"tipo": "Porta-Contentores"}
    assert jb.avaliar_navio_tipo(contentor, hora, REGRAS) == []


def teste_detetar_estofas():
    prev = previsao_fixa()  # PM em 02h/10h (+1.0), BM em 06h (-1.0)
    estofas = jb.detetar_estofas(prev, REGRAS)
    tipos_horas = [(es["tipo"], es["tempo"][11:13]) for es in estofas]
    assert ("PM", "02") in tipos_horas
    assert ("BM", "06") in tipos_horas
    assert ("PM", "10") in tipos_horas
    # abaixo da oscilação mínima não é maré (Báltico, Mediterrâneo)
    com_min = {"estofa": {"amplitude_min_m": 3.0}}
    assert jb.detetar_estofas(prev, com_min) == []
    tremor = [dict(h, nivel_mar=h["nivel_mar"] + (0.05 if i % 2 else 0))
              for i, h in enumerate(prev)]
    com_min["estofa"]["amplitude_min_m"] = 0.3
    assert [es["tipo"] for es in jb.detetar_estofas(tremor, com_min)] == [
        "PM", "BM", "PM"]


def teste_extrair_navios():
    apl = {"chegadas": {"titulo": "t", "registos": [
        {"navio": "ALFA", "eta": "2026-07-18 10:00:00.0", "ata": "",
         "atd": "", "caladoMaxEntrada": 8.2, "nv_tipoNavio": "Carga",
         "zona": "CAIS X", "imo": "9638147"},
        {"navio": "ALFA", "eta": "2026-07-18 10:00:00.0", "ata": "",
         "atd": "", "caladoMaxEntrada": 8.2},           # duplicado
        {"navio": "BRAVO", "eta": "2026-07-18 12:00:00.0",
         "ata": "2026-07-18 11:50:00.0"},               # já chegou
        {"navio": "CHARLIE", "eta": "data marada", "ata": "",
         "caladoMaxEntrada": "abc"},                    # tolerância a lixo
    ]}}
    navios = jb.extrair_navios(apl)
    assert [n["nome"] for n in navios] == ["ALFA", "CHARLIE"]
    assert navios[0]["calado"] == 8.2
    assert navios[1]["momento"] is None and navios[1]["calado"] is None
    assert navios[0]["imo"] == "9638147" and navios[1]["imo"] is None
    assert jb._imo({"imo": "2224596"}) is None       # checksum IMO inválido
    assert jb.link_marinetraffic("ALFA", "9638147").endswith("imo:9638147")
    assert "keyword=WOOYANG%20CLES" in jb.link_marinetraffic(
        "WOOYANG CLES", None)


def teste_cardeal_seta():
    assert jb.cardeal_seta(315) == ("NW", "↘")   # swell de NW segue para SE
    assert jb.cardeal_seta(0) == ("N", "↓")
    assert jb.cardeal_seta(90) == ("E", "←")
    assert jb.cardeal_seta(None) == ("", "")


def teste_html_timeline_interativa():
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, REGRAS)
    assert "NOT an operational tool" in out           # aviso obrigatório
    assert 'id="detalhe"' in out
    assert "data-t='2026-07-18T00:00'" in out
    assert "data-estado='ambar'" in out               # horas 6–11
    assert "cel-a" in out                             # contraste no âmbar
    assert "NW↘" in out                               # setas nos data-vals
    assert 'http-equiv="refresh"' in out
    assert "scrollIntoView" in out                    # JS presente


def teste_svg_mare():
    prev = previsao_fixa()
    svg = jb.gerar_svg_mare(prev)
    assert svg.startswith("<svg") and "polyline" in svg
    assert "02h +1.0" in svg and "06h -1.0" in svg     # PM e BM anotadas
    sem_dados = [dict(h, nivel_mar=None) for h in prev]
    assert jb.gerar_svg_mare(sem_dados) == ""
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    assert "<svg" in jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, REGRAS)


def teste_filtrar_em_porto():
    agora = datetime(2026, 7, 18, 12, 0)
    registos = [
        {"navio": "DELTA", "ata": "2026-07-17 08:00:00.0", "atd": "",
         "etd": "2026-07-19 10:00:00.0", "nv_tipoNavio": "Carga",
         "zona": "CAIS Y"},
        {"navio": "ECO", "ata": "2020-11-10 14:22:00.0", "atd": ""},   # fóssil
        {"navio": "FOX", "ata": "2026-07-17 09:00:00.0",
         "atd": "2026-07-18 06:00:00.0"},                              # já saiu
        {"navio": "DELTA", "ata": "2026-07-17 08:00:00.0", "atd": ""}, # dup
        {"navio": "GOLF", "ata": "", "atd": ""},                       # sem ATA
    ]
    porto = jb.filtrar_em_porto(registos, agora=agora)
    assert [n["nome"] for n in porto] == ["DELTA"]
    assert porto[0]["etd"] == datetime(2026, 7, 19, 10, 0)


def teste_html_em_porto():
    ata = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S.0")
    apl = {"em_porto": {"titulo": "t", "registos": [
        {"navio": "DELTA", "ata": ata, "atd": "",
         "etd": "2099-01-01 10:00:00.0", "nv_tipoNavio": "Carga",
         "zona": "CAIS Y"}]}}
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], apl, REGRAS)
    assert "In port now (1)" in out and "DELTA" in out
    assert "marinetraffic.com" in out          # nome do navio é link


def teste_frases_janela():
    # 0-2 âmbar, 3-8 verde (6 h), 9 vermelho, 10-11 verde (só 2 h)
    prev = [{"tempo": f"2026-07-18T{i:02d}:00"} for i in range(12)]
    estados = [1, 1, 1, 0, 0, 0, 0, 0, 0, 2, 0, 0]

    def em(i, est=estados):
        return jb.frases_janela(prev, est, i)
    assert em(0) == ["Next GO window: Sat 03:00 to Sat 09:00 (6 h).",
                     "Next NO-GO: Sat 09:00."]
    assert em(4) == ["GO until Sat 09:00, then NO-GO."]
    # a janela de 2 h que resta é curta demais para ser anunciada
    assert em(9) == ["No GO window of 3 h or more before the forecast ends, "
                     "Sat 12:00."]
    # o fim da previsão não é apresentado como o fim do GO
    assert em(0, [0] * 12) == ["GO until the forecast ends, Sat 12:00."]
    assert "until at least Sat 12:00" in em(0, [1] * 3 + [0] * 9)[0]
    assert em(0, [0, 1, 0, 2] + [0] * 8) == [
        "GO until Sat 01:00, then conditional GO.", "Next NO-GO: Sat 03:00."]


def teste_avaliar_navio():
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    estofas = jb.detetar_estofas(prev, REGRAS)
    # hora 6: swell 2.5 (âmbar) + nível -1.0 -> água 14.0 m; calado 14.0 m
    # esgota a folga UKC -> estado agravado para vermelho (NO-GO)
    navio = {"nome": "TESTE", "sentido": "entrada",
             "momento": datetime(2026, 7, 18, 6, 0), "calado": 14.0,
             "tipo": "Carga"}
    estado, motivos, nota, idx = jb.avaliar_navio(
        navio, prev, avals, REGRAS, estofas,
        profundidade_zh=PORTO_TESTE["profundidade_zh"])
    assert estado == 2 and idx == 6, (estado, idx)
    assert any("insufficient UKC" in m for m in motivos), motivos
    # sem data reconhecida
    sem_data = {"nome": "X", "sentido": "entrada", "momento": None, "calado": None}
    assert jb.avaliar_navio(sem_data, prev, avals, REGRAS, estofas)[0] is None
    # fora do horizonte
    fora = {"nome": "Y", "sentido": "entrada",
            "momento": datetime(2099, 1, 1, 0, 0), "calado": None}
    assert jb.avaliar_navio(fora, prev, avals, REGRAS, estofas)[0] is None


def teste_html_marcadores_navios():
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    navios = [{"nome": "ALFA", "sentido": "entrada",
              "momento": datetime(2026, 7, 18, 6, 0), "calado": 8.0,
              "tipo": "Carga", "zona": "", "imo": None}]
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, navios, {}, REGRAS)
    assert 'id="navio-1"' in out
    assert "nm-marca" in out and "data-alvo='navio-1'" in out
    assert 'aria-label="ALFA' in out
    assert "chip-filtro" in out and "aria-pressed" in out


def teste_html_aviso_apl():
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    apl = {"_erros": ["chegadas: timeout"]}
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], apl, REGRAS)
    assert "APL data unavailable" in out
    assert "timeout" not in out            # motivo técnico só no log
    out_ok = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, REGRAS)
    assert "APL data unavailable" not in out_ok


def teste_ws_parse_frame():
    # texto curto, não mascarado: "hello"
    buf = bytes([0x81, 5]) + b"hello"
    opcode, payload, resto = jb._ws_parse_frame(buf)
    assert opcode == 0x1 and payload == b"hello" and resto == b""
    # comprimento 16-bit (>=126): payload de 200 bytes
    corpo = b"x" * 200
    buf16 = bytes([0x81, 126]) + (200).to_bytes(2, "big") + corpo
    opcode, payload, resto = jb._ws_parse_frame(buf16)
    assert opcode == 0x1 and payload == corpo and resto == b""
    # frame incompleto (falta payload) -> None
    assert jb._ws_parse_frame(bytes([0x81, 5]) + b"hel") is None
    assert jb._ws_parse_frame(bytes([0x81])) is None
    # ping sem payload
    opcode, payload, resto = jb._ws_parse_frame(bytes([0x89, 0]))
    assert opcode == 0x9 and payload == b"" and resto == b""
    # dois frames concatenados: o resto do primeiro é exatamente o segundo
    dois = bytes([0x81, 2]) + b"ab" + bytes([0x81, 2]) + b"cd"
    opcode, payload, resto = jb._ws_parse_frame(dois)
    assert payload == b"ab"
    opcode2, payload2, resto2 = jb._ws_parse_frame(resto)
    assert payload2 == b"cd" and resto2 == b""


def teste_haversine():
    # 1 grau de latitude ~ 60 MN (tolerância generosa: 55-65 MN)
    d = jb._haversine_mn(38.0, -9.0, 39.0, -9.0)
    assert 55.0 < d < 65.0, d
    # mesma coordenada -> 0
    assert jb._haversine_mn(38.6, -9.4, 38.6, -9.4) == 0.0


def teste_bbox_contem():
    bbox = [[[38.35, -9.75], [38.95, -8.85]]]
    assert jb._bbox_contem(bbox, 38.62, -9.38) is True     # dentro
    assert jb._bbox_contem(bbox, 50.00, 4.00) is False     # fora
    # bordo da caixa (limites inclusivos)
    assert jb._bbox_contem(bbox, 38.35, -9.75) is True
    # várias caixas (formato de recolher_ais_global): basta uma conter
    multi = bbox + [[[51.73, 3.80], [52.23, 4.30]]]
    assert jb._bbox_contem(multi, 51.98, 4.05) is True
    assert jb._bbox_contem(multi, 0.0, 0.0) is False


def teste_posicao_msg():
    """_posicao_msg extrai (lat, lon) de uma mensagem AIS bruta: primeiro
    de MetaData (minúsculas), com fallback ao corpo do MessageType
    (maiúsculas); None sem posição reconhecível. _msg_em_bbox (usada por
    recolher_ais_global para repartir por porto) tem de continuar a dar o
    mesmo resultado, já que passou a ser construída sobre este helper."""
    bbox = [[[38.35, -9.75], [38.95, -8.85]]]

    # posição em MetaData (caso normal do aisstream.io)
    msg_meta = {"MetaData": {"latitude": 38.62, "longitude": -9.38}}
    assert jb._posicao_msg(msg_meta) == (38.62, -9.38)
    assert jb._msg_em_bbox(msg_meta, bbox) is True

    # sem MetaData.latitude/longitude, mas com corpo PositionReport
    # (Latitude/Longitude, maiúsculas) -> fallback
    msg_corpo = {"MessageType": "PositionReport",
                "MetaData": {"MMSI": 111},
                "Message": {"PositionReport": {"Latitude": 38.70,
                                               "Longitude": -9.20}}}
    assert jb._posicao_msg(msg_corpo) == (38.70, -9.20)
    assert jb._msg_em_bbox(msg_corpo, bbox) is True

    # sem posição reconhecível nenhuma -> None / fora de qualquer bbox
    msg_sem_posicao = {"MessageType": "ShipStaticData",
                       "MetaData": {"MMSI": 222},
                       "Message": {"ShipStaticData": {"Name": "ALFA"}}}
    assert jb._posicao_msg(msg_sem_posicao) is None
    assert jb._msg_em_bbox(msg_sem_posicao, bbox) is False

    # posição de MetaData fora da bbox -> _msg_em_bbox False, mas
    # _posicao_msg continua a devolver o par
    msg_fora = {"MetaData": {"latitude": 51.98, "longitude": 4.05}}
    assert jb._posicao_msg(msg_fora) == (51.98, 4.05)
    assert jb._msg_em_bbox(msg_fora, bbox) is False


def teste_bearing():
    # marcação inicial de (1) -> (2); tolerância generosa (geometria esférica)
    assert abs(jb._bearing_graus(38.0, -9.0, 39.0, -9.0) - 0.0) < 1.0     # N
    assert abs(jb._bearing_graus(38.0, -9.0, 38.0, -8.0) - 90.0) < 2.0    # E
    assert abs(jb._bearing_graus(39.0, -9.0, 38.0, -9.0) - 180.0) < 1.0   # S
    assert abs(jb._bearing_graus(38.0, -8.0, 38.0, -9.0) - 270.0) < 2.0   # W


REGRAS_AIS_TESTE = {"ais": {"sog_parado_kn": 0.5, "sog_a_navegar_kn": 3.0,
                            "cog_tolerancia_graus": 90,
                            "raio_movimento_mn": 20,
                            "fonte": "PLACEHOLDER"}}
PORTO_MOVIMENTO = {"slug": "teste-mov", "nome": "Movport",
                   "latitude": 51.98, "longitude": 4.05}


def teste_classificar_movimento():
    # navio a sul do porto (mesma longitude), a navegar para norte -> entrada
    entrando = {"lat": 51.90, "lon": 4.05, "sog": 10.0, "cog": 0.0,
               "distancia_mn": 5.0}
    assert jb.classificar_movimento(
        entrando, PORTO_MOVIMENTO, REGRAS_AIS_TESTE) == "entrada"
    # mesma posição, rumo oposto (para sul, a afastar-se) -> saida
    saindo = {"lat": 51.90, "lon": 4.05, "sog": 10.0, "cog": 180.0,
             "distancia_mn": 5.0}
    assert jb.classificar_movimento(
        saindo, PORTO_MOVIMENTO, REGRAS_AIS_TESTE) == "saida"
    # SOG abaixo do limiar de parado -> em_porto (independente do COG)
    parado = {"lat": 51.98, "lon": 4.05, "sog": 0.1, "cog": 90.0,
             "distancia_mn": 1.0}
    assert jb.classificar_movimento(
        parado, PORTO_MOVIMENTO, REGRAS_AIS_TESTE) == "em_porto"
    # fora do raio_movimento_mn -> indeterminado, mesmo a navegar
    longe = {"lat": 40.00, "lon": 4.05, "sog": 10.0, "cog": 0.0,
            "distancia_mn": 500.0}
    assert jb.classificar_movimento(
        longe, PORTO_MOVIMENTO, REGRAS_AIS_TESTE) == "indeterminado"
    # sem COG -> indeterminado
    sem_cog = {"lat": 51.90, "lon": 4.05, "sog": 10.0, "cog": None,
              "distancia_mn": 5.0}
    assert jb.classificar_movimento(
        sem_cog, PORTO_MOVIMENTO, REGRAS_AIS_TESTE) == "indeterminado"
    # sem SOG -> indeterminado
    sem_sog = {"lat": 51.90, "lon": 4.05, "sog": None, "cog": 0.0,
              "distancia_mn": 5.0}
    assert jb.classificar_movimento(
        sem_sog, PORTO_MOVIMENTO, REGRAS_AIS_TESTE) == "indeterminado"
    # SOG entre "parado" e "a navegar" -> indeterminado (nem um nem outro)
    sog_intermedio = {"lat": 51.90, "lon": 4.05, "sog": 1.5, "cog": 0.0,
                      "distancia_mn": 5.0}
    assert jb.classificar_movimento(
        sog_intermedio, PORTO_MOVIMENTO, REGRAS_AIS_TESTE) == "indeterminado"
    # com tolerância estreita (30°), um rumo perpendicular ao bearing não
    # cai nem no cone de entrada nem no de saída -> indeterminado (mostra
    # que, com a tolerância larga por defeito de regras.toml (90°), isto
    # não acontece — é a nota do design sobre a heurística)
    regras_tol30 = {"ais": dict(REGRAS_AIS_TESTE["ais"], cog_tolerancia_graus=30)}
    perpendicular = {"lat": 51.90, "lon": 4.05, "sog": 10.0, "cog": 90.0,
                     "distancia_mn": 5.0}
    assert jb.classificar_movimento(
        perpendicular, PORTO_MOVIMENTO, regras_tol30) == "indeterminado"


def teste_classificar_movimento_nav_status():
    """NavigationalStatus (autoritativo) manda sobre o SOG quando presente;
    sem nav_status, o comportamento antigo (fallback por SOG) mantém-se
    inalterado — compatibilidade."""
    # nav_status "moored" (1) com SOG alto (ex.: ruído/erro de sensor) ->
    # em_porto de qualquer forma — o estado declarado manda sobre o SOG
    fundeado_sog_alto = {"lat": 51.98, "lon": 4.05, "sog": 15.0, "cog": 90.0,
                         "nav_status": 1, "distancia_mn": 1.0}
    assert jb.classificar_movimento(
        fundeado_sog_alto, PORTO_MOVIMENTO, REGRAS_AIS_TESTE) == "em_porto"
    # nav_status 0 ("under way using engine", valor válido) + COG para o
    # porto -> entrada, mesmo com SOG abaixo do limiar "a navegar"
    entrando_status0 = {"lat": 51.90, "lon": 4.05, "sog": 1.0, "cog": 0.0,
                        "nav_status": 0, "distancia_mn": 5.0}
    assert jb.classificar_movimento(
        entrando_status0, PORTO_MOVIMENTO, REGRAS_AIS_TESTE) == "entrada"
    # sem nav_status: repete o comportamento antigo por SOG (compatibilidade)
    sem_status = {"lat": 51.90, "lon": 4.05, "sog": 10.0, "cog": 0.0,
                 "distancia_mn": 5.0}
    assert jb.classificar_movimento(
        sem_status, PORTO_MOVIMENTO, REGRAS_AIS_TESTE) == "entrada"


def teste_agregar_ais():
    porto = PORTO_TESTE
    mensagens = [
        {"MessageType": "PositionReport",
         "MetaData": {"MMSI": 111, "ShipName": "ALFA",
                      "latitude": 38.62, "longitude": -9.40},
         "Message": {"PositionReport": {"Sog": 12.3, "Cog": 45.0,
                                        "Latitude": 38.62, "Longitude": -9.40}}},
        {"MessageType": "ShipStaticData",
         "MetaData": {"MMSI": 111, "ShipName": "ALFA"},
         "Message": {"ShipStaticData": {
             "ImoNumber": 9638147, "Destination": "LISBOA",
             "MaximumStaticDraught": 8.2,
             "Dimension": {"A": 100, "B": 50, "C": 15, "D": 15}}}},
        # navio mais longe, só posição (sem ficha estática)
        {"MessageType": "PositionReport",
         "MetaData": {"MMSI": 222, "ShipName": "BRAVO",
                      "latitude": 38.90, "longitude": -8.90},
         "Message": {"PositionReport": {"Sog": 5.0, "Cog": 200.0,
                                        "Latitude": 38.90, "Longitude": -8.90}}},
    ]
    navios = jb._agregar_ais(mensagens, porto)
    assert [n["mmsi"] for n in navios] == [111, 222]   # ordenado por distância
    alfa = navios[0]
    assert alfa["nome"] == "ALFA" and alfa["sog"] == 12.3 and alfa["cog"] == 45.0
    assert alfa["imo"] == "9638147" and alfa["destino"] == "LISBOA"
    assert alfa["loa"] == 150 and alfa["boca"] == 30
    assert alfa["distancia_mn"] is not None


def teste_agregar_ais_nav_status():
    """NavigationalStatus (PositionReport) é captado em nav_status; 0 é um
    valor válido ("under way using engine") e tem de ser distinguido de
    ausência de dado — testa explicitamente o caso zero (não pode cair por
    truthiness)."""
    porto = PORTO_TESTE
    mensagens = [
        {"MessageType": "PositionReport",
         "MetaData": {"MMSI": 111, "ShipName": "MOORED",
                      "latitude": 38.62, "longitude": -9.40},
         "Message": {"PositionReport": {"Sog": 0.2, "Cog": 45.0,
                                        "Latitude": 38.62, "Longitude": -9.40,
                                        "NavigationalStatus": 5}}},
        {"MessageType": "PositionReport",
         "MetaData": {"MMSI": 222, "ShipName": "UNDERWAY",
                      "latitude": 38.90, "longitude": -8.90},
         "Message": {"PositionReport": {"Sog": 12.0, "Cog": 90.0,
                                        "Latitude": 38.90, "Longitude": -8.90,
                                        "NavigationalStatus": 0}}},
    ]
    navios = jb._agregar_ais(mensagens, porto)
    por_mmsi = {n["mmsi"]: n for n in navios}
    assert por_mmsi[111]["nav_status"] == 5
    assert por_mmsi[222]["nav_status"] == 0   # 0 é válido, não "em falta"


def teste_html_ais_ativo():
    REGRAS = dict(globals()["REGRAS"], ais=REGRAS_AIS_TESTE["ais"])
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    ais = {"erro": None, "quando": datetime(2026, 7, 18, 12, 0), "segundos": 60,
           "navios": [{"mmsi": 111, "nome": "ALFA", "sog": 12.3, "cog": 45.0,
                      "imo": "9638147", "destino": "LISBOA",
                      "loa": 200, "boca": 30, "calado": 8.2,
                      "lat": 38.5, "lon": -9.45, "distancia_mn": 3.4}]}
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, REGRAS, ais=ais)
    assert "ALFA" in out and "3.4 NM off the port" in out
    assert "Live AIS snapshot" not in out     # fundida com os movimentos
    assert "SOG 12.3 kn" in out
    assert "LOA >" not in out  # limiar não definido nesta REGRAS de teste
    reg_com_dim = dict(REGRAS, dimensoes={"loa_atracacao_estofa": 150.0})
    out2 = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, reg_com_dim,
                               ais=ais)
    assert "LOA >150" in out2 and "slack water" in out2


def teste_html_ais_inativo():
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, REGRAS, ais=None)
    assert "Live vessel positions are not available" in out
    assert "AISSTREAM_KEY" not in out         # é assunto de quem mantém o site
    out_erro = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, REGRAS,
                                   ais={"erro": "timeout", "navios": [],
                                        "quando": datetime.now(), "segundos": 60})
    # mensagem calma e fixa para o público; o motivo técnico ("timeout")
    # NÃO pode aparecer no HTML — só vai para o log do CI (main()).
    assert "temporarily unavailable" in out_erro
    assert "external AIS data service" in out_erro
    assert "timeout" not in out_erro


def teste_fusao_apl_ais():
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    navios = [{"nome": "ALFA", "sentido": "entrada",
              "momento": datetime(2026, 7, 18, 6, 0), "calado": 8.0,
              "tipo": "Carga", "zona": "", "imo": "9638147"}]
    ais = {"erro": None, "quando": datetime.now(), "segundos": 60,
           "navios": [{"mmsi": 111, "nome": "ALFA", "sog": 12.3, "cog": 45.0,
                      "imo": "9638147", "distancia_mn": 3.4}]}
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, navios, {}, REGRAS,
                              ais=ais)
    assert "AIS: 3.4 NM off the entrance, SOG 12.3 kn" in out


def teste_html_movimentos_ais():
    """gerar_html_porto de um porto SEM apl (ex. Rotterdam), com ais_bbox
    derivado (como faria carregar_portos para um porto fora de Lisboa),
    mostra a secção "Live movements (AIS-derived)" com os navios agrupados
    por direção; sem chave (ais=None) degrada com a nota de inativo; o
    banner obrigatório continua presente. Como o ais_bbox é derivado, a
    secção antiga "Live AIS snapshot" (lista plana, só Lisboa) não deve
    aparecer — evita duplicar a mesma informação em formatos diferentes."""
    porto_rotterdam = {"slug": "rotterdam", "nome": "Rotterdam", "pais": "NL",
                       "bandeira": "🇳🇱", "latitude": 51.98, "longitude": 4.05,
                       "ais_bbox": [[[51.73, 3.80], [52.23, 4.30]]],
                       "ais_bbox_derivada": True}
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS_AIS_TESTE) for h in prev]
    ais = {"erro": None, "quando": datetime(2026, 7, 19, 12, 0), "segundos": 75,
           "navios": [
               {"mmsi": 1, "nome": "INBOUND", "lat": 51.90, "lon": 4.05,
                "sog": 10.0, "cog": 0.0, "distancia_mn": 5.0},
               {"mmsi": 2, "nome": "OUTBOUND", "lat": 51.90, "lon": 4.05,
                "sog": 10.0, "cog": 180.0, "distancia_mn": 5.0},
               {"mmsi": 3, "nome": "ANCHORED", "lat": 51.98, "lon": 4.05,
                "sog": 0.1, "cog": 90.0, "distancia_mn": 1.0},
           ]}
    out = jb.gerar_html_porto(porto_rotterdam, prev, avals, [], {},
                              REGRAS_AIS_TESTE, ais=ais)
    assert 'id="mov-titulo"' in out and "Live movements (AIS-derived)" in out
    assert "Arriving (1)" in out and "INBOUND" in out
    assert "Departing (1)" in out and "OUTBOUND" in out
    assert "In port / anchored (1)" in out and "ANCHORED" in out
    assert "5.0 NM off the port" in out
    assert "Live AIS snapshot" not in out    # ais_bbox derivado, não explícito
    assert "NOT an operational tool" in out  # banner obrigatório

    # sem chave/coleta (ais=None): degrada com a nota de inativo, sem crash
    out_inativo = jb.gerar_html_porto(porto_rotterdam, prev, avals, [], {},
                                      REGRAS_AIS_TESTE, ais=None)
    assert "Live vessel positions are not available" in out_inativo
    assert "NOT an operational tool" in out_inativo


def teste_html_porto_sem_apl():
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    porto_min = {"slug": "rotterdam", "nome": "Rotterdam", "pais": "NL",
                 "bandeira": "🇳🇱", "latitude": 51.98, "longitude": 4.05}
    out = jb.gerar_html_porto(porto_min, prev, avals, [], {}, REGRAS)
    assert "Rotterdam" in out and "Arrivals" not in out
    assert "APL ETA/ETD" not in out and "In port now" not in out
    assert "Live AIS snapshot" not in out
    assert "NOT an operational tool" in out           # banner obrigatório
    assert "All ports" in out                          # link para a landing


def teste_html_tabela_regras_formatada():
    """Tabela 'Rules in force': unidades (NM/m/kn), sector direcional no
    nome da regra, e fonte como badge + nota (não texto PT a dominar a
    coluna). Usa um conjunto de regras próprio (espelha regras.toml real
    para swell/visibilidade), independente do REGRAS partilhado por outros
    testes de estado."""
    regras_fmt = {
        "ukc": REGRAS["ukc"],
        "estofa": REGRAS["estofa"],
        "regra": [
            {"parametro": "swell_altura",
             "descricao": "W/SW swell on the approach",
             "dir_min": 190.0, "dir_max": 300.0, "ambar": 2.5, "vermelho": 3.5,
             "fonte": "PLACEHOLDER — validar com piloto"},
            {"parametro": "visibilidade_m", "descricao": "Horizontal visibility",
             "sentido": "abaixo", "ambar": 3704.0, "vermelho": 1852.0,
             "fonte": "PIANC/prática — nota de exemplo"},
        ],
        "regra_navio": REGRAS["regra_navio"],
    }
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, regras_fmt) for h in prev]
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, regras_fmt)
    assert "≥ 2.5 m" in out                    # swell (regra dir.)
    assert "≤ 1 NM" in out                     # visibilidade vermelha convertida
    assert "badge-ph" in out
    assert "(190°–300°)" in out
    assert "3704" not in out                   # metros brutos não aparecem
    assert "<th>Rule</th><th>Amber</th><th>Red</th>" in out
    assert "<th>Source</th>" in out
    assert "<th>Direction</th>" not in out


def teste_carregar_portos():
    portos = jb.carregar_portos()
    assert len(portos) >= 45
    slugs = [p["slug"] for p in portos]
    assert len(slugs) == len(set(slugs))
    lisboa = next(p for p in portos if p["slug"] == "lisboa")
    assert lisboa.get("apl") is True and lisboa.get("ais_bbox")
    assert all("latitude" in p and "longitude" in p for p in portos)


def teste_carregar_portos_bbox_derivada():
    """Todo porto sem ais_bbox no catálogo (portos.toml) recebe uma caixa
    derivada de ±MARGEM_BBOX_GRAUS pela própria carregar_portos; Lisboa,
    que já traz ais_bbox explícito, mantém a caixa do catálogo intocada."""
    portos = jb.carregar_portos()
    lisboa = next(p for p in portos if p["slug"] == "lisboa")
    assert lisboa["ais_bbox"] == [[[38.35, -9.75], [38.95, -8.85]]]
    assert lisboa["ais_bbox_derivada"] is False

    rotterdam = next(p for p in portos if p["slug"] == "rotterdam")
    assert rotterdam["ais_bbox_derivada"] is True
    lat, lon = rotterdam["latitude"], rotterdam["longitude"]
    caixa = rotterdam["ais_bbox"][0]
    m = jb.MARGEM_BBOX_GRAUS
    assert caixa == [[lat - m, lon - m], [lat + m, lon + m]]


def teste_html_landing():
    def porto(slug, nome, pais):
        return {"slug": slug, "nome": nome, "pais": pais, "bandeira": "🏳"}
    base = {"erro": None, "inicio": "2026-07-18T00:00", "offset_s": 0}
    resultados = [
        dict(base, porto=porto("lisboa", "Lisbon", "PT"),
             estados=[0] * 24, causas=[None] * 24),
        {"porto": porto("rotterdam", "Rotterdam", "NL"),
         "erro": "timeout Open-Meteo"},
        dict(base, porto=porto("hamburg", "Hamburg", "DE"),
             estados=[2] * 14 + [0] * 10, causas=[1] * 14 + [None] * 10),
        # duas horas à frente: já passou a hora má
        dict(base, porto=porto("limassol", "Limassol", "CY"), offset_s=7200,
             estados=[1, 1] + [0] * 22, causas=[0, 0] + [None] * 22),
    ]
    out = jb.gerar_html_landing(
        resultados, REGRAS,
        instante=datetime(2026, 7, 18, 0, 10, tzinfo=timezone.utc))
    assert "Port Approach Windows — Europe" in out
    assert "href='ports/lisboa.html'" in out and "Portugal" in out
    assert "to the end of the forecast" in out
    nome = REGRAS["regra"][1]["descricao"]
    assert f"NO-GO: {nome}" in out and "GO from Sat 14:00" in out
    assert "<b>2</b>GO now" in out and "<b>1</b>NO-GO" in out
    assert "<b>0</b>Conditional" in out and "<b>1</b>No data" in out
    # porto com erro nesta corrida: sem página gerada, não pode ligar (404)
    assert "href='ports/rotterdam.html'" not in out
    assert "Not in this update" in out and "timeout" not in out
    assert "NOT an operational tool" in out            # banner obrigatório
    assert 'id="filtro"' in out                        # filtro client-side
    # o que exige atenção primeiro; depois por nome
    ordem = [out.index(f"data-slug='{x}'")
             for x in ("hamburg", "rotterdam", "limassol", "lisboa")]
    assert ordem == sorted(ordem), ordem


def teste_html_navios_agrupados():
    prev = previsao_fixa()                 # 18/07/2026, 00h-11h
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]

    def navio(nome, quando):
        return {"nome": nome, "sentido": "entrada", "momento": quando,
                "calado": 8.0, "tipo": "Porta-Contentores", "zona": "",
                "imo": None}
    navios = [navio("ANTIGO", datetime(2020, 1, 1)),
              navio("TARDIO", datetime(2099, 1, 1)), navio("SEMDATA", None)]
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, navios, {}, REGRAS)
    assert "not yet recorded as moved <span>1 vessel<" in out
    assert "After the forecast ends <span>2 vessels<" in out
    assert "Container ship" in out and "Porta-Contentores" not in out


def teste_dark_mode():
    prev = previsao_fixa()
    avals = [jb.avaliar_hora(h, REGRAS) for h in prev]
    out = jb.gerar_html_porto(PORTO_TESTE, prev, avals, [], {}, REGRAS)
    assert "prefers-color-scheme: dark" in out
    assert out.count('name="theme-color"') == 2


def teste_linhas_meteomar():
    """_linhas_meteomar (extraída de recolher_meteomar) sobre blocos hourly
    sintéticos: campos mapeados corretamente, conversão de corrente km/h ->
    kn (fator ~0.539957, arredondado a 1 casa), truncagem a `horas` mesmo
    havendo mais horas disponíveis nos blocos, e campo em falta -> None
    (sem KeyError)."""
    hm = {
        "time": ["2026-07-19T00:00", "2026-07-19T01:00", "2026-07-19T02:00"],
        "wave_height": [1.0, 1.2, 1.4],
        "wave_direction": [300.0, 301.0, 302.0],
        "wave_period": [8.0, 8.1, 8.2],
        "swell_wave_height": [0.8, 0.9, 1.0],
        "swell_wave_direction": [315.0, 316.0, 317.0],
        "swell_wave_period": [12.0, 12.1, 12.2],
        "sea_level_height_msl": [0.0, 0.5, 1.0],
        "ocean_current_velocity": [10.0, 5.0, 1.0],
        "ocean_current_direction": [90.0, 91.0, 92.0],
    }
    hv = {
        "wind_speed_10m": [10.0, 11.0, 12.0],
        "wind_gusts_10m": [14.0, 15.0, 16.0],
        "wind_direction_10m": [350.0, 351.0, 352.0],
        "visibility": [10000.0, 9000.0, 8000.0],
        "is_day": [1, 1, 0],
    }
    linhas = jb._linhas_meteomar(hm, hv, horas=2)
    assert len(linhas) == 2  # truncado a horas=2, apesar de 3 disponíveis
    assert linhas[0]["tempo"] == "2026-07-19T00:00"
    assert linhas[0]["onda_altura"] == 1.0
    assert linhas[0]["swell_altura"] == 0.8
    assert linhas[0]["nivel_mar"] == 0.0
    assert linhas[0]["vento_kn"] == 10.0
    assert linhas[0]["rajada_kn"] == 14.0
    assert linhas[0]["visibilidade_m"] == 10000.0
    assert linhas[0]["e_dia"] == 1
    # 10 km/h * 0.539957 = 5.39957 -> arredondado a 1 casa = 5.4 kn
    # (confirma o fator de conversão ~0.54 kn por km/h)
    assert linhas[0]["corrente_kn"] == 5.4
    assert linhas[1]["corrente_kn"] == round(5.0 * 0.539957, 1)

    # campo em falta no bloco (ex.: resposta Open-Meteo sem 'visibility')
    # -> None, sem KeyError
    hv_sem_visibilidade = dict(hv)
    del hv_sem_visibilidade["visibility"]
    linhas2 = jb._linhas_meteomar(hm, hv_sem_visibilidade, horas=2)
    assert linhas2[0]["visibilidade_m"] is None


def teste_erro_aisstream():
    """_erro_aisstream deteta a rejeição da subscrição aisstream.io (ex.:
    chave inválida), que chega como {"error": "..."} sem MetaData/MMSI —
    mensagem que _agregar_ais ignoraria silenciosamente."""
    assert jb._erro_aisstream([{"error": "Invalid API key"}]) == "Invalid API key"
    assert jb._erro_aisstream([{"Error": "quota exceeded"}]) == "quota exceeded"
    mensagens_normais = [
        {"MessageType": "PositionReport",
         "MetaData": {"MMSI": 111, "ShipName": "ALFA"},
         "Message": {"PositionReport": {"Sog": 5.0}}},
    ]
    assert jb._erro_aisstream(mensagens_normais) is None
    assert jb._erro_aisstream([]) is None


def teste_lotes():
    """_lotes (usada por recolher_meteomar_lote) reparte uma sequência em
    sublistas de tamanho `n`, preservando a ordem; o último lote pode ficar
    incompleto; sequência vazia -> lista vazia."""
    seq = list(range(10))
    assert jb._lotes(seq, 4) == [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9]]
    assert jb._lotes([], 4) == []
    assert jb._lotes([1, 2, 3], 5) == [[1, 2, 3]]  # um único lote parcial
    assert jb._lotes(list(range(12)), 12) == [list(range(12))]  # 1 lote exato


def teste_com_tentativas():
    contador = {"n": 0}

    def falha_duas_vezes():
        contador["n"] += 1
        if contador["n"] < 3:
            raise ValueError("transitório")
        return "ok"

    assert jb._com_tentativas(falha_duas_vezes, tentativas=3, pausa_base=0) == "ok"
    assert contador["n"] == 3

    def falha_sempre():
        raise ValueError("persistente")

    try:
        jb._com_tentativas(falha_sempre, tentativas=2, pausa_base=0)
        assert False, "devia ter levantado ValueError"
    except ValueError:
        pass


TESTES = [teste_avaliar_hora_basico, teste_avaliar_hora_sem_dados,
          teste_navio_sem_nivel_mar, teste_regras_do_porto,
          teste_catalogo_real_com_regras_reais, teste_ais_indisponivel,
          teste_estofa_ao_minuto, teste_ukc_por_avaliar_nunca_e_go,
          teste_digitraffic_escalas, teste_digitraffic_ais,
          teste_html_digitraffic, teste_timeline_e_curvas_alinhadas,
          teste_tira_estados, teste_hora_porto, teste_texto_cartao,
          teste_motivos_com_unidades, teste_seta_da_corrente,
          teste_html_navios_agrupados,
          teste_offsets_do_lote, teste_html_atualidade_e_fuso,
          teste_setor_circular, teste_ukc,
          teste_ukc_margem_ondulacao, teste_sentido_abaixo,
          teste_avaliar_navio_tipo, teste_detetar_estofas,
          teste_extrair_navios, teste_cardeal_seta,
          teste_html_timeline_interativa, teste_svg_mare,
          teste_filtrar_em_porto, teste_html_em_porto,
          teste_frases_janela, teste_avaliar_navio,
          teste_html_marcadores_navios, teste_html_aviso_apl,
          teste_ws_parse_frame, teste_haversine,
          teste_bbox_contem, teste_posicao_msg, teste_bearing,
          teste_classificar_movimento,
          teste_classificar_movimento_nav_status,
          teste_agregar_ais, teste_agregar_ais_nav_status,
          teste_html_ais_ativo, teste_html_ais_inativo, teste_fusao_apl_ais,
          teste_html_movimentos_ais,
          teste_carregar_portos, teste_carregar_portos_bbox_derivada,
          teste_html_porto_sem_apl,
          teste_html_tabela_regras_formatada,
          teste_html_landing, teste_dark_mode, teste_com_tentativas,
          teste_linhas_meteomar, teste_erro_aisstream, teste_lotes]


def main():
    for t in TESTES:
        t()
        print(f"OK  {t.__name__}")
    print(f"\n{len(TESTES)} testes OK")


if __name__ == "__main__":
    main()
