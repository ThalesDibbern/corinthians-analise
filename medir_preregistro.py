"""
medir_preregistro.py — mede as regras A, B e C do pré-registro de 2027
(`claude/preregistro_filtros_2027.md`, escrito em 14/12/2026).

    SOMENTE LEITURA. Nenhuma tabela é criada, alterada ou gravada. A conexão
    vira só-leitura pelo próprio banco e o script termina em rollback.

    python medir_preregistro.py                      # mede 2027 (padrão)
    python medir_preregistro.py medir [--ate AAAA-MM-DD]
    python medir_preregistro.py referencia           # confere contra 2026

  medir       jogos do Brasileirão 2027 (`jogos_liga.temporada = 2027` pelo
              fixture_id_api). Lê aos 50 e aos 100 jogos fechados e aplica o
              critério do §5 do pré-registro. --ate congela a leitura numa
              data (BRT do apito).
  referencia  a bancada em produção: refaz as três regras sobre 2026 e
              compara com a tabela do §2 do pré-registro (tolerância 0,2
              ponto de ROI e 1% no número de apostas). Confere também que a
              regra A sem teto é o M5 do `avaliar_registro_modelo`. Sai com
              código 2 se algo não bater.

--------------------------------------------------------------------------
AS REGRAS (fixas pelo pré-registro, §2 — não se mexe aqui depois de 27/01)
--------------------------------------------------------------------------
  A  produção: VE > 0 (encolhido, arredondado em 3 casas, perspectiva a
     perspectiva — `avaliar_registro_modelo.passa_no_filtro`, importada) e
     teto 3,0 em TIME e JOGADOR (`motor_recomendacoes.aplicar_teto_de_odd`,
     importada, com teto=3,0 FIXO: a variável de ambiente não muda a medida).
  B  em cada mercado de JOGO INTEIRO ou TIME (mesmo tipo e linha, no mesmo
     jogo — ou na mesma perspectiva, para TIME), só o resultado de maior
     probabilidade JÁ ENCOLHIDA (média das perspectivas); empate → menor
     odd. Recomenda se a odd for < 3,0. Sem VE. Sem jogador.
  C  A, e JOGO INTEIRO com odd ≥ 3,0 também sai.

O QUE É IMPORTADO (nada de regra é reescrito)
  - foto e unidade: `avaliar_registro_modelo` (SQL_FOTO, chave_da_unidade,
    passa_no_filtro, montar_unidades no controle do M5)
  - encolhimento: `motor_recomendacoes.encolher_para_o_mercado`
  - teto: `motor_recomendacoes.aplicar_teto_de_odd`
  - veredito: `avaliacao.avaliar_resultado`

DETALHES QUE DECIDEM NÚMERO (os mesmos da análise de 14/12, conferidos)
  - odd da unidade = a MAIOR odd_ref entre as perspectivas (é a da análise
    de 14/12, que gerou a tabela do §2). Divergência entre perspectivas é
    contada e impressa.
  - ROI = (soma das odds dos acertos − apostas avaliadas) / apostas
    avaliadas, stake 1. "pendente" fica fora e é contado.
  - previsto: A e C usam a probabilidade encolhida das perspectivas que
    passaram (como o M5); B usa a média encolhida.
  - jogo fechado = jogo com pelo menos uma unidade avaliada e nenhuma
    pendente. Os marcos de 50 e 100 jogos contam jogos fechados, por ordem
    de apito, sem os adiados.
  - adiado = jogo cujo dia (BRT) fica mais de 7 dias depois da mediana dos
    dias da sua rodada. Sai dos marcos e é reportado à parte.
  - "sem histórico" = jogos de Novorizontino e Vila Nova (nome em `times`).
"""

import math
import os
import sys
from datetime import date, datetime, timedelta

import psycopg2

from avaliacao import avaliar_resultado                     # fonte ÚNICA de acerto
import avaliar_registro_modelo as arm                       # foto, unidade, filtro de VE
import motor_recomendacoes as mr                            # encolhimento e teto

DATABASE_URL = os.environ["DATABASE_URL"]

CASA = "superbet.rs"
TEMPORADA = 2027
ODD_LIMITE = 3.0                       # B (odd < 3), teto de A e de C — fixo no pré-registro
MARCOS = (50, 100)
DIAS_ADIADO = 7
SEM_HISTORICO = ("novorizontino", "vila nova")
REGRAS = ("A", "B", "C")
CLASSES = ("JOGO INTEIRO", "TIME", "JOGADOR")

# Tabela do §2 do pré-registro (2026, dentro da amostra): (apostas, ROI %)
REFERENCIA = {
    ("A", "TOTAL"): (3004, -12.8),
    ("B", "TOTAL"): (4750, -5.5),
    ("B", "JOGO INTEIRO"): (1722, -5.1),
    ("B", "TIME"): (3028, -5.7),
    ("C", "TOTAL"): (2678, -11.5),
}
REFERENCIA_ATE = date(2026, 12, 31)
TOL_PONTOS = 0.2
TOL_N = 0.01

# M5 (sem teto) das rodadas da T3, como registrado no 3_HISTORICO §3.155.
# Só informativo: as janelas exatas daquelas execuções não foram registradas.
M5_REGISTRADO = [
    ("33", date(2026, 10, 28), date(2026, 10, 31), 392, -33.0),
    ("34", date(2026, 11, 2), date(2026, 11, 6), 430, -21.7),
    ("35 + adiado", date(2026, 11, 14), date(2026, 11, 20), 483, -19.3),
]

SQL_UNIVERSO = (
    "SELECT s.*, j2.mandante_id, j2.visitante_id, jl.temporada "
    "FROM (" + arm.SQL_FOTO + ") s "
    "JOIN public.jogos j2 ON j2.id = s.jogo_id "
    "LEFT JOIN public.jogos_liga jl ON jl.fixture_id_api = s.fixture_id_api"
)
COLUNAS = list(arm.COLUNAS) + ["mandante_id", "visitante_id", "temporada"]

SQL_TIMES_SEM_HISTORICO = (
    "SELECT id, nome FROM public.times WHERE "
    + " OR ".join(["lower(nome) LIKE %s"] * len(SEM_HISTORICO))
)


# ---------------------------------------------------------------------------
# unidades e regras
# ---------------------------------------------------------------------------
def encolhida(f):
    if f["odd_ref"] is None:
        return float(f["p_modelo"])
    return mr.encolher_para_o_mercado(float(f["p_modelo"]), float(f["odd_ref"]), f["tipo_padrao"])[0]


def montar(fotos):
    """Uma unidade por `arm.chave_da_unidade`, com p cru, p encolhida,
    odd (a maior das perspectivas) e o resultado do filtro de VE."""
    grupos = {}
    for f in fotos:
        grupos.setdefault(arm.chave_da_unidade(f), []).append(f)
    unidades, odd_divergente = [], 0
    for chave, membros in grupos.items():
        rep = min(membros, key=lambda m: m["jogo_id"])
        odds = [float(m["odd_ref"]) for m in membros if m["odd_ref"] is not None]
        if len(set(odds)) > 1:
            odd_divergente += 1
        filtro = [arm.passa_no_filtro(m) for m in membros]
        passaram = [p for ok, p in filtro if ok]
        qs = [encolhida(m) for m in membros]
        unidades.append({
            "classe": chave[0],
            "fixture_id_api": rep["fixture_id_api"],
            "jogo_id": rep["jogo_id"],
            "tipo_padrao": rep["tipo_padrao"],
            "linha": rep["linha"],
            "direcao": rep["direcao"],
            "jogador_id": rep["jogador_id"],
            "descricao": rep["descricao"],
            "rodada_numero": rep["rodada_numero"],
            "dia_brt": rep["dia_brt"],
            "datahora_jogo": rep["datahora_jogo"],
            "times": {m["mandante_id"] for m in membros} | {m["visitante_id"] for m in membros},
            "odd": max(odds) if odds else None,
            "p": sum(float(m["p_modelo"]) for m in membros) / len(membros),
            "q": sum(qs) / len(qs),
            "passou": bool(passaram),
            "p_filtro": (sum(passaram) / len(passaram)) if passaram else None,
        })
    return unidades, odd_divergente


def cortada_pelo_teto(u):
    _, cortadas = mr.aplicar_teto_de_odd(
        [{"tipo_padrao": u["tipo_padrao"], "jogador_id": u["jogador_id"], "odd_oferecida": u["odd"]}],
        teto=ODD_LIMITE)
    return bool(cortadas)


def marcar_regras(unidades):
    """Põe em cada unidade `regras` (subconjunto de A, B, C) e `prev`
    (previsto por regra)."""
    for u in unidades:
        u["regras"], u["prev"] = set(), {}
        if u["passou"] and u["odd"] is not None and not cortada_pelo_teto(u):
            u["regras"].add("A")
            u["prev"]["A"] = u["p_filtro"]
            if not (u["classe"] == "JOGO INTEIRO" and u["odd"] >= ODD_LIMITE):
                u["regras"].add("C")
                u["prev"]["C"] = u["p_filtro"]
    mercados = {}
    for u in unidades:
        if u["classe"] == "JOGADOR":
            continue
        base = (u["classe"], u["fixture_id_api"] if u["classe"] == "JOGO INTEIRO" else u["jogo_id"],
                u["tipo_padrao"], u["linha"])
        mercados.setdefault(base, []).append(u)
    for membros in mercados.values():
        melhor = min(membros, key=lambda u: (-u["q"], u["odd"] if u["odd"] is not None else math.inf,
                                              str(u["direcao"])))
        if melhor["odd"] is not None and melhor["odd"] < ODD_LIMITE:
            melhor["regras"].add("B")
            melhor["prev"]["B"] = melhor["q"]
    return len(mercados)


def medir(unidades, regra, classe=None):
    sel = [u for u in unidades if regra in u["regras"] and (classe is None or u["classe"] == classe)]
    av = [u for u in sel if u["resultado"] in ("acertou", "errou")]
    n = len(av)
    if n == 0:
        return {"n": 0, "pend": len(sel), "jogos": 0, "roi": None, "acerto": None, "prev": None}
    acertos = [u for u in av if u["resultado"] == "acertou"]
    return {
        "n": n,
        "pend": len(sel) - n,
        "jogos": len({u["fixture_id_api"] for u in av}),
        "roi": 100.0 * (sum(u["odd"] for u in acertos) - n) / n,
        "acerto": 100.0 * len(acertos) / n,
        "prev": sum(u["prev"][regra] for u in av) / n,
    }


def fmt(m):
    if not m["n"]:
        return f"{'—':>34}"
    return f"{m['n']:>6} {m['jogos']:>4}j {m['acerto']:>6.1f}/{m['prev']:<5.1f} {m['roi']:>+7.1f}%"


# ---------------------------------------------------------------------------
# adiados, jogos fechados, critério
# ---------------------------------------------------------------------------
def achar_adiados(unidades):
    dias = {}
    for u in unidades:
        dias[u["fixture_id_api"]] = (u["rodada_numero"], u["dia_brt"])
    por_rodada = {}
    for fx, (rod, dia) in dias.items():
        por_rodada.setdefault(rod, []).append(dia)
    adiados = set()
    for fx, (rod, dia) in dias.items():
        lista = sorted(por_rodada[rod])
        mediana = lista[(len(lista) - 1) // 2]
        if dia > mediana + timedelta(days=DIAS_ADIADO):
            adiados.add(fx)
    return adiados


def jogos_fechados(unidades, excluir):
    por_jogo = {}
    for u in unidades:
        if u["fixture_id_api"] in excluir:
            continue
        por_jogo.setdefault(u["fixture_id_api"], []).append(u)
    fechados = []
    for fx, us in por_jogo.items():
        if any(u["resultado"] == "pendente" for u in us):
            continue
        if any(u["resultado"] in ("acertou", "errou") for u in us):
            fechados.append((min(u["datahora_jogo"] for u in us), fx))
    return [fx for _, fx in sorted(fechados)]


def criterio(unidades, ids_sem_historico, marco):
    """Aplica o §5 do pré-registro sobre `unidades` (já cortadas no marco).
    Devolve as linhas de texto e o veredito."""
    linhas = []
    tot = {r: medir(unidades, r) for r in REGRAS}
    if not all(tot[r]["n"] for r in REGRAS):
        return ["  alguma regra sem aposta avaliada — critério não se aplica."], None
    rodadas = sorted({u["rodada_numero"] for u in unidades}, key=lambda x: (x is None, x or 0))
    por_rod = {(r, rod): medir([u for u in unidades if u["rodada_numero"] == rod], r)
               for r in REGRAS for rod in rodadas}
    nr = len(rodadas)
    b_melhor = sum(1 for rod in rodadas if por_rod[("B", rod)]["n"] and por_rod[("A", rod)]["n"]
                   and por_rod[("B", rod)]["roi"] > por_rod[("A", rod)]["roi"])
    c_pior = sum(1 for rod in rodadas if por_rod[("C", rod)]["n"] and por_rod[("A", rod)]["n"]
                 and por_rod[("C", rod)]["roi"] < por_rod[("A", rod)]["roi"])
    sem = [u for u in unidades if not (u["times"] & ids_sem_historico)]
    tot_sem = {r: medir(sem, r) for r in ("A", "B")}

    forte = marco == 50
    lim_total = 6.0 if forte else 3.0
    frac = 0.8 if forte else 0.6                     # 4 de 5 · 6 de 10
    precisa = math.ceil(frac * nr)
    d_ba = tot["B"]["roi"] - tot["A"]["roi"]
    i1 = d_ba >= lim_total
    i2 = b_melhor >= precisa
    classe_ok = []
    for cl in ("JOGO INTEIRO", "TIME"):
        a, b = medir(unidades, "A", cl), medir(unidades, "B", cl)
        d = (b["roi"] - a["roi"]) if (a["n"] and b["n"]) else None
        classe_ok.append(d is not None and d >= -2.0)
        linhas.append(f"    {cl:<13} B − A = {d:+.1f} pontos" if d is not None else f"    {cl:<13} sem dado")
    i3 = all(classe_ok)
    d_sem = (tot_sem["B"]["roi"] - tot_sem["A"]["roi"]) if (tot_sem["A"]["n"] and tot_sem["B"]["n"]) else None
    i4 = d_sem is not None and d_sem >= 3.0
    ok = lambda x: "✅" if x else "❌"
    texto = [
        f"  B contra A ({'antecipação, critério forte' if forte else 'decisão'}):",
        f"    1. B − A no total = {d_ba:+.1f} pontos (precisa ≥ {lim_total:.0f})  {ok(i1)}",
        f"    2. B melhor em {b_melhor} de {nr} rodadas (precisa ≥ {precisa})  {ok(i2)}",
        f"    3. não pior que 2 pontos em JOGO INTEIRO nem em TIME  {ok(i3)}",
    ] + linhas + [
        "    4. sem Novorizontino e Vila Nova: B − A = "
        + (f"{d_sem:+.1f}" if d_sem is not None else "—") + f" pontos (precisa ≥ 3)  {ok(i4)}",
    ]
    if not ids_sem_historico:
        texto.append("    ⚠️ nenhum time 'sem histórico' achado em `times` — o item 4 é o total.")
    b_ganha = i1 and i2 and i3 and i4
    texto.append(f"    → {'B SUBSTITUI A' if b_ganha else 'B não substitui A'}"
                 + (" (antecipado)" if forte and b_ganha else ""))
    c_ganha = None
    if not forte:
        d_ca = tot["C"]["roi"] - tot["A"]["roi"]
        lim_pior = math.floor(0.4 * nr)
        c_ganha = d_ca >= 1.0 and c_pior <= lim_pior
        texto += [
            "  C contra A:",
            f"    C − A no total = {d_ca:+.1f} pontos (precisa ≥ 1)  {ok(d_ca >= 1.0)}",
            f"    C pior em {c_pior} de {nr} rodadas (pode até {lim_pior})  {ok(c_pior <= lim_pior)}",
            f"    → {'C SUBSTITUI A' if c_ganha else 'C não substitui A'}"
            + (" (sem efeito se B ganhar: B já exige odd < 3)" if c_ganha else ""),
        ]
    return texto, {"B": b_ganha, "C": c_ganha}


# ---------------------------------------------------------------------------
# impressão de uma leitura
# ---------------------------------------------------------------------------
def imprimir_leitura(titulo, unidades, ids_sem_historico):
    print(f"\n## {titulo}")
    print(f"  {'':<16} {'apostas':>6} {'jogos':>5} {'acerto/prev':>12} {'ROI':>8}")
    for r in REGRAS:
        print(f"  {r + ' total':<16} {fmt(medir(unidades, r))}")
        for cl in CLASSES:
            m = medir(unidades, r, cl)
            if m["n"]:
                print(f"    {cl:<14} {fmt(m)}")
    sem = [u for u in unidades if not (u["times"] & ids_sem_historico)]
    print("  sem Novorizontino e Vila Nova:")
    for r in REGRAS:
        print(f"  {r + ' total':<16} {fmt(medir(sem, r))}")
    print("  por rodada (ROI):")
    print(f"    {'rodada':>6} {'jogos':>5} {'A':>8} {'B':>8} {'C':>8}  B>A  C<A")
    for rod in sorted({u["rodada_numero"] for u in unidades}, key=lambda x: (x is None, x or 0)):
        us = [u for u in unidades if u["rodada_numero"] == rod]
        m = {r: medir(us, r) for r in REGRAS}
        roi = lambda r: f"{m[r]['roi']:+7.1f}%" if m[r]["n"] else f"{'—':>8}"
        bma = "sim" if m["A"]["n"] and m["B"]["n"] and m["B"]["roi"] > m["A"]["roi"] else "—"
        cma = "sim" if m["A"]["n"] and m["C"]["n"] and m["C"]["roi"] < m["A"]["roi"] else "—"
        print(f"    {rod or '—':>6} {len({u['fixture_id_api'] for u in us}):>5} {roi('A')} {roi('B')} "
              f"{roi('C')}  {bma:>3}  {cma:>3}")


# ---------------------------------------------------------------------------
# modos
# ---------------------------------------------------------------------------
def carregar(cur, desde, ate):
    cur.execute(SQL_UNIVERSO, (desde, desde, ate, ate))
    fotos = [dict(zip(COLUNAS, r)) for r in cur.fetchall()]
    fora = [f for f in fotos if f["fixture_jogos"] != f["fixture_id_api"]]
    outra_casa = [f for f in fotos if f["casa_ref"] != CASA]
    if fora:
        print(f"🔴 {len(fora)} linha(s) com fixture_id_api diferente do de `jogos` — ficam FORA.")
    if outra_casa:
        print(f"⚠️ {len(outra_casa)} linha(s) com casa_ref diferente de {CASA} — ficam FORA.")
    return [f for f in fotos if f["fixture_jogos"] == f["fixture_id_api"] and f["casa_ref"] == CASA]


def avaliar(cur, unidades):
    for u in unidades:
        u["resultado"] = avaliar_resultado(cur, u["tipo_padrao"], u["jogador_id"], u["jogo_id"],
                                           u["linha"], u["descricao"], u["direcao"])


def ids_sem_historico(cur):
    cur.execute(SQL_TIMES_SEM_HISTORICO, tuple(f"%{n}%" for n in SEM_HISTORICO))
    achados = cur.fetchall()
    print("times 'sem histórico' em `times`: "
          + (", ".join(f"{i} {n}" for i, n in achados) if achados else "nenhum"))
    return {i for i, _ in achados}


def modo_medir(cur, ate):
    fotos = [f for f in carregar(cur, None, ate) if f["temporada"] == TEMPORADA]
    if not fotos:
        print(f"\nnenhuma foto de jogo de {TEMPORADA} já iniciado — nada a medir.")
        return 0
    unidades, odd_div = montar(fotos)
    mercados = marcar_regras(unidades)
    avaliar(cur, unidades)
    semh = ids_sem_historico(cur)
    adiados = achar_adiados(unidades)
    fechados = jogos_fechados(unidades, adiados)
    pend = sum(1 for u in unidades if u["resultado"] == "pendente")
    print(f"\nfotos: {len(fotos)} · fixtures: {len({f['fixture_id_api'] for f in fotos})} · unidades: "
          f"{len(unidades)} (pendentes {pend}) · mercados para B: {mercados} · "
          f"odd divergente entre perspectivas: {odd_div}")
    print(f"jogos fechados (sem adiados): {len(fechados)} · adiados: {len(adiados)}"
          + (f" ({', '.join(str(a) for a in sorted(adiados))})" if adiados else ""))

    leituras = [m for m in MARCOS if len(fechados) >= m]
    for marco in leituras:
        conj = set(fechados[:marco])
        us = [u for u in unidades if u["fixture_id_api"] in conj]
        imprimir_leitura(f"LEITURA AOS {marco} JOGOS", us, semh)
        texto, _ = criterio(us, semh, marco)
        print("\n".join(texto))
    if not leituras or len(fechados) > max(leituras):
        conj = set(fechados)
        imprimir_leitura(f"PARCIAL — {len(fechados)} jogos fechados (próximo marco: "
                         f"{next((m for m in MARCOS if m > len(fechados)), '—')})",
                         [u for u in unidades if u["fixture_id_api"] in conj], semh)
        print("  (parcial: informativa, nenhum critério se aplica fora dos marcos de 50 e 100)")
    if adiados:
        imprimir_leitura("ADIADOS (à parte, fora dos marcos)",
                         [u for u in unidades if u["fixture_id_api"] in adiados], semh)
    return 0


def modo_referencia(cur):
    fotos = carregar(cur, None, REFERENCIA_ATE)
    if not fotos:
        print("nenhuma foto de 2026 — nada a conferir.")
        return 2
    unidades, odd_div = montar(fotos)
    marcar_regras(unidades)
    avaliar(cur, unidades)
    pend = sum(1 for u in unidades if u["resultado"] == "pendente")
    print(f"\n2026 até {REFERENCIA_ATE}: fixtures {len({u['fixture_id_api'] for u in unidades})} · "
          f"unidades {len(unidades)} (pendentes {pend}) · odd divergente {odd_div}")

    falhou = False
    print("\n## 1. TABELA DO §2 DO PRÉ-REGISTRO")
    print(f"  {'':<18} {'esperado':>16} {'agora':>16}  status")
    for (r, cl), (n_esp, roi_esp) in REFERENCIA.items():
        m = medir(unidades, r, None if cl == "TOTAL" else cl)
        if not m["n"]:
            print(f"  {r} {cl:<16} {n_esp:>6} {roi_esp:>+7.1f}%   sem aposta  ❌")
            falhou = True
            continue
        bate = abs(m["roi"] - roi_esp) <= TOL_PONTOS and abs(m["n"] - n_esp) <= TOL_N * n_esp
        falhou |= not bate
        print(f"  {r} {cl:<16} {n_esp:>6} {roi_esp:>+7.1f}%  {m['n']:>6} {m['roi']:>+7.1f}%  "
              f"{'✅' if bate else '❌'}")

    print("\n## 2. REGRA A SEM TETO = M5 DO avaliar_registro_modelo (mesmas fotos)")
    for rotulo, d0, d1, n_log, roi_log in M5_REGISTRADO:
        sel = [u for u in unidades if d0 <= u["dia_brt"] <= d1]
        fx = {u["fixture_id_api"] for u in sel}
        fotos_j = [f for f in fotos if f["fixture_id_api"] in fx]
        # o M5 de verdade: as funções do medidor, sem nada daqui
        unid_m5, _ = arm.montar_unidades(fotos_j)
        for u in unid_m5:
            u["resultado"] = avaliar_resultado(cur, u["tipo_padrao"], u["jogador_id"], u["jogo_id"],
                                               u["linha"], u["descricao"], u["direcao"])
        m5 = [u for u in unid_m5 if u["passou_filtro"] and u["resultado"] in ("acertou", "errou")]
        roi_m5 = (100.0 * sum((float(u["odd_ref"]) - 1) if u["resultado"] == "acertou" else -1.0
                              for u in m5) / len(m5)) if m5 else None
        meus = [u for u in sel if u["passou"] and u["resultado"] in ("acertou", "errou")]
        igual = len(meus) == len(m5)
        falhou |= not igual
        texto = (f"  {rotulo:<12} M5 do medidor: {len(m5)} · aqui: {len(meus)} apostas  "
                 f"{'✅' if igual else '❌'}")
        if roi_m5 is not None:
            texto += (f" · ROI M5 {roi_m5:+.1f}% · registrado {n_log} {roi_log:+.1f}% "
                      f"(janela registrada não é exata: informativo)")
        print(texto)
    print("\n" + ("🔴 REFERÊNCIA NÃO BATEU — o script não serve para 2027 até explicar a diferença."
                  if falhou else "✅ REFERÊNCIA BATEU — o script reproduz a análise de 14/12."))
    return 2 if falhou else 0


# ---------------------------------------------------------------------------
def ler_opcoes(argv):
    opcoes = {"modo": "medir", "ate": None}
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in ("medir", "referencia"):
            opcoes["modo"] = a
            i += 1
        elif a == "--ate" and i + 1 < len(argv):
            opcoes["ate"] = date.fromisoformat(argv[i + 1])
            i += 2
        elif a in ("-h", "--help"):
            print(__doc__)
            sys.exit(0)
        else:
            print(__doc__)
            raise SystemExit(f"argumento não reconhecido: {a}")
    return opcoes


def main():
    opcoes = ler_opcoes(sys.argv)
    print("=" * 78)
    print("medir_preregistro.py | SOMENTE LEITURA (rollback no fim)")
    print(f"argv: {sys.argv}")
    print(f"relógio do processo: {datetime.now().isoformat(timespec='seconds')}")
    print(f"modo: {opcoes['modo']} · até (BRT): {opcoes['ate'] or '—'}")
    print("=" * 78)
    for modulo, nome in ((mr, "encolher_para_o_mercado"), (mr, "aplicar_teto_de_odd"),
                         (arm, "SQL_FOTO"), (arm, "COLUNAS"), (arm, "chave_da_unidade"),
                         (arm, "passa_no_filtro"), (arm, "montar_unidades")):
        if not hasattr(modulo, nome):
            raise SystemExit(f"{modulo.__name__}.{nome} não existe mais — script desatualizado.")

    conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()
    # Só vale a partir da PRÓXIMA transação — por isso o commit e a conferência.
    cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
    conn.commit()
    cur.execute("SHOW transaction_read_only")
    if str(cur.fetchone()[0]).lower() != "on":
        conn.close()
        raise SystemExit("🔴 a conexão NÃO ficou só-leitura — nada foi lido nem medido.")
    codigo = 0
    try:
        cur.execute("SELECT to_regclass('public.registro_modelo') IS NOT NULL")
        if not cur.fetchone()[0]:
            print("`public.registro_modelo` não existe — nada a medir.")
        elif opcoes["modo"] == "referencia":
            codigo = modo_referencia(cur)
        else:
            codigo = modo_medir(cur, opcoes["ate"])
    finally:
        conn.rollback()   # incondicional: este script nunca grava
        cur.close()
        conn.close()
        print("\n" + "=" * 78)
        print("SOMENTE LEITURA — nada foi gravado.")
        print("=" * 78)
    sys.exit(codigo)


if __name__ == "__main__":
    main()
