"""
Valuation Agent — cálculo de valor intrínseco sin LLM.

Qué hace este módulo:
    Implementa el nodo LangGraph `valuation_agent` que cubre la sección §6
    (Valuation) del checklist canónico. Es un agente tool-lane: toda la aritmética
    la hace Python, no el LLM. Zero hallucination numérica por diseño (ADR-005).

Fuentes de datos:
    - state["financials"] (FinancialsReport) → OCF, capex, intereses, SBC, EBIT, impuestos,
      deuda, caja, STI/LTI, NCI, preferentes, acciones (inputs FCFF y bridge, T8)
    - state["market"] (MarketReport) → precio actual, market cap
    - state["checkpoint2_user_input"] → WACC, terminal growth, proyección, mid-year, fecha

Qué calcula (plano enterprise, ADR-033 — la aritmética vive en valuation_math):
    1. DCF 3-stage sobre FCFF a WACC real → EV → equity bridge → valor por acción
    2. Upside por acción frente al PRECIO (nunca EV vs market cap)
    3. Reverse DCF → growth implícito en el EV de mercado (misma función que el directo)
    4. EPV (Greenwald) en el mismo bridge + growth premium
    5. Múltiplos sobre market EV: EV/EBIT, EV/FCFF, P/E (equity de mercado / NI), earnings yield
    6. Tabla de sensibilidad WACC × near-term growth (3×3) en USD/share
    7. Convergencia de los 4 métodos (ADR-030, umbrales ADR-033)
    8. Rentabilidad implícita al precio de hoy (caso base y pesimista) frente al listón del inversor
       y precio de entrada (bloque B, ADR-044): la cifra que decide BUY / WATCHLIST

Por qué el crecimiento de la etapa 1 sale de la tendencia de VENTAS (bloque A, ADR-043):
    La base del DCF es "margen FCFF normalizado × ventas actuales"; con margen constante el FCFF
    crece como las ventas. La tendencia por mínimos cuadrados (hasta 10 años) no depende del año de
    inicio, como sí le pasaba al CAGR del FCF entre dos años extremos. El usuario puede hacer
    override con revenue_growth_yr1_pct en el checkpoint 2.

Por qué no hay LLM aquí:
    Los números de valoración deben ser deterministas y auditables. Si el LLM
    generara el DCF, no podríamos reproducirlo ni auditar el cálculo. Un número
    financiero que "calculó el LLM" viola ADR-005 y el principio de zero
    hallucination numérica de este sistema.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Optional, TypedDict

import structlog

from due_diligence.graph.state import AnalysisState
from due_diligence.schemas.base import FinancialsReport, MetricValue
from statistics import quantiles

from due_diligence.schemas.reports import DcfScenario, FcffBreakdown, ValuationInput, ValuationReport, PeerValuation
from due_diligence.utils.formatting import fmt_usd
from due_diligence.utils.periods import cagr_by_fiscal_years, current, latest_vs_trend, least_squares_growth
# Aritmética enterprise pura (ADR-033): este módulo orquesta, valuation_math calcula.
from due_diligence.agents.valuation_math import (
    BETA_DEFAULT,
    ERP_PCT,
    MARGINAL_TAX_RATE,
    RF_PCT,
    ValuationInputError,
    compute_wacc,
    dcf_components,
    describe_wacc,
    effective_tax_rate_multi,
    equity_bridge,
    estimate_pre_tax_cost_of_debt,
    fcff_breakdown,
    assess_cyclicality,
    median,
    net_claims,
    per_share,
    resolve_share_count,
    solve_decreasing,
    validate_dcf_rates,
    wacc_for_cost_of_equity,
)
from due_diligence.config import settings
from due_diligence.schemas.reports import (CyclicalityAssessment, DcfComponents, EquityBridge, MarketReport,
                                           WaccBreakdown)

log = structlog.get_logger()

# Caps para near-term growth — evitan proyecciones absurdas si el FCF histórico
# es ruidoso (p.ej. un año con FCF anormalmente bajo infla el CAGR calculado).
_MAX_NEAR_TERM_GROWTH = 0.30   # 30% máximo (override del usuario, que lo justifica en el checkpoint 2)
_MIN_NEAR_TERM_GROWTH = -0.15  # -15% mínimo
# Bloque A (ADR-043): techo del crecimiento AUTOMÁTICO. El crecimiento de ventas persiste poco
# (Mauboussin: correlación 0,16 a 3 años y 0,14 a 5 años, 1950–2025); extrapolar más del 15 %
# durante 5 años sin una tesis explícita es optimismo, no historia. El inversor puede superarlo
# con override (hasta _MAX_NEAR_TERM_GROWTH).
_MAX_AUTO_GROWTH = 0.15
# EC-116: umbral del aviso de base en pico — ventas del último año más de un 15 % sobre su propia
# tendencia log-lineal (el mismo 15 % que antes se aplicaba, mal, sobre la mediana de 5 años).
_PEAK_ABOVE_TREND = 0.15
# ADR-047 (D3): más días que un trimestre (91) + plazo del 10-Q (45) + margen → la base anual es vieja.
_STALE_BASE_DAYS = 150
# Años de la base normalizada no cíclica (mediana del margen FCFF): mismos que el EPV (EBIT 5 años).
_NORMALIZATION_YEARS = 5
# Bloque B (B1): búsqueda de la rentabilidad implícita del accionista. Por encima del 60 % la cifra
# exacta no cambia la decisión; por debajo del suelo el WACC no supera al crecimiento terminal en 1 pp.
_MAX_IMPLIED_RETURN = 0.60
# Aviso de ruptura estructural: tendencia de 10 años y CAGR de 5 años separadas más de 4 pp
# (refranchising de KO y MCD, escisión de Kenvue en JNJ). Solo avisa: no cambia g.
_STRUCTURAL_BREAK_PP = 0.04
# Escenarios de una cíclica: medias móviles de este nº de años para el pesimista y el optimista.
_CYCLE_SMOOTHING_YEARS = 3


def _fcf_cagr_with_window(fcf_series: list[MetricValue]) -> tuple[Optional[float], int]:
    """
    Calcula el CAGR del FCF usando la ventana válida más larga disponible (EC-60).

    Problema del enfoque full-span anterior: usaba siempre el punto más
    antiguo como denominador. Si ese año tenía FCF negativo (empresa en turnaround o
    early stage), devolvía None aunque los años recientes fueran perfectamente positivos.
    Ejemplo PATH: FCF negativo FY2022-2023, positivo FY2024-2026 → caída al revenue
    CAGR fallback (15%) cuando el FCF real crecía al ~9.8%.

    Algoritmo: escanea desde el extremo más antiguo hacia el más reciente buscando
    el primer punto con FCF positivo. Calcula el CAGR desde ese punto.
    Ejemplo: [352M, 310M, 292M, -50M, -100M] → i=2 (FY2024=292M>0) → CAGR 2y ≈ 9.8%.

    Returns:
        (cagr, n_periods_used) — CAGR como fracción y períodos reales usados.
        (None, 0) si no existe ninguna ventana válida (newest negativo, o solo 1 punto).
    """
    # EC-83: distancia en AÑOS FISCALES (no índices) y ventana máxima de 5 años.
    # max_years=5 es obligatorio: con periods=10 (EC-79) la serie tiene hasta 10 años y
    # sin tope el growth de stage 1 pasaría a un CAGR de 9 años en todos los tickers.
    r = cagr_by_fiscal_years(fcf_series, max_years=5, scan_for_positive_start=True)
    return r if r else (None, 0)


def _three_stage_dcf(
    base_fcf: float,
    g1: float,
    terminal_growth: float,
    wacc: float,
    stage1_years: int,
    fade_years: int = 0,
    mid_year: bool = False,
) -> float:
    """
    DCF en tres etapas — Damodaran fade method (ADR-029), delegado a valuation_math (ADR-033).

    Stage 1 (años 1..stage1_years): crecimiento constante a g1.
    Stage 2 (años stage1_years+1..stage1_years+fade_years): fade lineal g1 → terminal_growth.
    Stage 3: perpetuidad a terminal_growth (Gordon Growth Model).

    fade_years=0 degrada al 2-stage clásico.
    El fade reconoce que mantener g1 durante una década completa es menos probable
    que normalizar hacia el crecimiento de la economía tras los primeros años de ventaja.

    Returns:
        **Enterprise value** (USD): descuenta FCFF al WACC. Para llegar a equity hace falta
        el bridge (valuation_math.equity_bridge); antes de ADR-033 se trataba como equity.

    Raises:
        ValuationInputError: si WACC − g < 1pp. Antes se recortaba g a WACC − 0,5pp en
        silencio, lo que producía TVs de ~200× el FCF (EC-76). Ahora falla loud.
    """
    return dcf_components(
        base_fcf, g1, terminal_growth, wacc, stage1_years, fade_years, mid_year=mid_year,
    ).enterprise_value


def _resolve_stages(
    projection_years: int,
    stage1_years: Optional[int],
    fade_years: Optional[int],
) -> tuple[int, int]:
    """
    Calcula stage1_years y fade_years con defaults inteligentes (ADR-029).

    Lógica:
    - Si el usuario especificó ambos: usarlos directamente.
    - Si especificó solo stage1: fade = projection_years - stage1.
    - Si no especificó nada: split 50/50 (stage1 = projection_years // 2).
    - Si la suma excede projection_years: recortar fade para respetar el total.

    El resultado siempre cumple stage1 >= 1 y fade >= 0.
    """
    if stage1_years is not None and fade_years is not None:
        return max(1, stage1_years), max(0, fade_years)
    if stage1_years is not None:
        s1 = max(1, stage1_years)
        return s1, max(0, projection_years - s1)
    # Auto 50/50: stage1 al menos 1
    s1 = max(1, projection_years // 2)
    return s1, projection_years - s1


def _reverse_dcf(
    base_fcf: float,
    target_value: float,
    terminal_growth: float,
    wacc: float,
    years: int,
    stage1_years: Optional[int] = None,
    fade_years: Optional[int] = None,
    mid_year: bool = False,
    nopat_base: Optional[float] = None,
) -> Optional[float]:
    """
    Búsqueda binaria del g1 (stage 1 growth) que iguala el DCF al target_value.

    target_value = **market EV** (equity de mercado + net claims, EC-74), expresado a la fecha
    de cierre fiscal (el llamador deshace la capitalización). Antes se buscaba el market cap con
    un modelo que produce EV: con deuda neta el growth implícito salía sesgado.
    Usa EXACTAMENTE la misma estructura que el forward DCF (3-stage, mid-year y valor terminal
    con reinversión si se pasa nopat_base) para que ambos sean comparables.

    Si stage1_years/fade_years son None, usa years como stage1 y fade=0
    (comportamiento idéntico al 2-stage original).

    Returns:
        Growth rate implícito (fracción, ej 0.12 = 12%) o None si no calculable: FCF o target ≤ 0
        (net-net), o solución pegada a los bordes de búsqueda [-50 %, +200 %] (< 1e-3): un g en
        el borde no es una respuesta, es "fuera de rango".
    """
    if base_fcf <= 0 or target_value <= 0:
        return None

    s1 = stage1_years if stage1_years is not None else years
    fd = fade_years if fade_years is not None else 0

    def _ev(g: float) -> float:
        return dcf_components(base_fcf, g, terminal_growth, wacc, s1, fd,
                              mid_year=mid_year, nopat_base=nopat_base).enterprise_value

    lo_bound, hi_bound = -0.50, 2.00  # rango: -50% a +200% growth anual
    lo, hi = lo_bound, hi_bound
    for _ in range(60):   # 60 iteraciones → precisión ~4 decimal places
        mid = (lo + hi) / 2
        if _ev(mid) < target_value:
            lo = mid
        else:
            hi = mid

    result = (lo + hi) / 2
    if result - lo_bound < 1e-3 or hi_bound - result < 1e-3:
        return None
    return round(result, 4)


def _ten_year_equivalent_cagr(
    g1: float, terminal_growth: float, stage1_years: int, fade_years: int,
) -> Optional[float]:
    """CAGR media equivalente del camino stage1 + fade: (Π(1+g_t))^(1/N) − 1 (revisión M2).

    Un g1 implícito del 8 % con 5 + 5 años de fade a 2,5 % no es comparable con una CAGR
    histórica a 5 años: el equivalente medio es ≈ 6,35 %. La clasificación usa este número.
    """
    n = stage1_years + fade_years
    if n <= 0:
        return None
    path = [g1] * stage1_years + [
        g1 - (g1 - terminal_growth) * t / fade_years for t in range(1, fade_years + 1)]
    growth = 1.0
    for g_t in path:
        growth *= 1 + g_t
    if growth <= 0:
        return None
    return round(growth ** (1 / n) - 1, 4)


def _fcf_quality_flag(
    fcf_latest: float,
    revenue_latest: float,
    gross_profit_latest: Optional[float],
) -> Optional[str]:
    """
    Detecta FCF posiblemente inflado por advance payments o timing de proyectos (EC-65).

    Patrón SYM: FCF margin 36.7% con gross margin ~20% es imposible desde operaciones
    normalizadas. La diferencia proviene de cobros anticipados de clientes (advance
    payments) que entran como caja pero no como revenue hasta commissioning. Este FCF
    es "FCF de ciclo de proyecto" — no FCF libre recurrente.

    Lógica de detección:
        1. Si FCF/Revenue > 25% Y gross_profit disponible:
             flag si FCF margin > gross margin × 1.3
             (FCF no puede superar sistemáticamente el gross profit sin cobros anticipados)
        2. Si FCF/Revenue > 30% sin gross_profit:
             flag genérico (FCF margin anómalamente alto sin contexto de margen)

    No modifica el DCF — solo emite una advertencia textual para el analista.

    Returns:
        Mensaje de advertencia, o None si no hay anomalía.
    """
    if revenue_latest <= 0:
        return None
    fcf_margin = fcf_latest / revenue_latest
    if fcf_margin < 0.25:
        return None
    if gross_profit_latest is not None and gross_profit_latest > 0:
        gross_margin = gross_profit_latest / revenue_latest
        if fcf_margin > gross_margin * 1.3:
            return (
                f"⚠️ FCF quality: FCF margin ({fcf_margin:.0%}) exceeds gross margin "
                f"({gross_margin:.0%}) × 1.3×. FCF may be inflated by advance payments "
                f"or favorable project timing — not necessarily recurrent free cash flow. "
                f"DCF base may overstate normalized earnings power."
            )
    elif fcf_margin > 0.30:
        return (
            f"⚠️ FCF quality: FCF margin ({fcf_margin:.0%}) is unusually high (>30%). "
            f"May reflect advance payments or deferred revenue. "
            f"DCF base may overstate normalized earnings power."
        )
    return None



def _ebit_median(
    ebit_series: list,  # list[MetricValue]
    min_periods: int = 3,
) -> tuple[Optional[float], str]:
    """
    Mediana del EBIT en últimos periodos para normalización EPV (ADR-029).

    Greenwald usa EBIT "normalizado" (suavizado sobre el ciclo) para evitar que
    un pico o trough cíclico distorsione el EPV. La mediana es más robusta que
    la media ante outliers.

    Jerarquía: median_5y → median_Ny (≥3) → latest.

    Los años con EBIT negativo SE INCLUYEN (revisión adversarial): descartarlos sesgaba al
    alza el EPV de las cíclicas (un trough es parte del ciclo, no un outlier a ignorar).
    Si la mediana resultante es ≤ 0 no hay poder de beneficio normalizado → (None, label).

    Returns:
        (median_ebit_usd, source_label) donde source: "ebit_median_5y",
        "ebit_median_Ny", "ebit_latest", o (None, "unavailable").
    """
    if not ebit_series:
        return None, "unavailable"
    values = [mv.value for mv in ebit_series if mv.value is not None]
    if not values:
        return None, "unavailable"

    if len(values) >= 5:
        subset = values[:5]
        label = "ebit_median_5y"
    elif len(values) >= min_periods:
        subset = values[:len(values)]
        label = f"ebit_median_{len(values)}y"
    else:
        subset = values[:1]
        label = "ebit_latest"

    sorted_vals = sorted(subset)
    n = len(sorted_vals)
    med = sorted_vals[n // 2] if n % 2 == 1 else (sorted_vals[n // 2 - 1] + sorted_vals[n // 2]) / 2
    if med <= 0:
        # Mediana ≤ 0: EPV = NOPAT/WACC sería negativo → None; el consumidor muestra "n/a"
        # en lugar de un EPV sin sentido económico.
        return None, label
    return med, label


def _compute_epv(
    ebit_series: list,  # list[MetricValue]
    wacc: float,
    net_claims: float,
    shares: Optional[float],
    price_current: Optional[float] = None,  # EC-63: upside SIEMPRE por acción frente al precio
    mid_year: bool = False,
    *,
    capitalization: float = 1.0,
    tax_rate: Optional[float] = None,
    normalized_ebit: Optional[tuple[float, str]] = None,
) -> tuple:  # (Optional[MetricValue], Optional[MetricValue], Optional[float], Optional[str], Optional[float])
    """
    Earnings Power Value — Greenwald (ADR-029), en el MISMO plano que el DCF (ADR-033).

    EPV_enterprise = NOPAT_normalizado / WACC   (× (1+WACC)^0.5 si mid_year; × capitalización
                                                 desde el cierre fiscal, igual que el DCF)
    EPV_equity     = EPV_enterprise − net_claims (el mismo bridge que el DCF: deuda, NCI,
                                                 preferentes, caja, STI, LTI)
    EPV_per_share  = EPV_equity / shares

    NOPAT normalizado = EBIT normalizado (margen mediano × ventas actuales; fallback: mediana del EBIT
    en dólares, incluidos años negativos) × (1 − MARGINAL_TAX_RATE).
    growth_premium = 1 − EPV/sh ÷ precio (Greenwald): fracción del precio que paga por
    crecimiento. Positivo = el mercado paga crecimiento (coherente solo con moat); negativo =
    el precio está por debajo del valor sin crecimiento.

    Sin precio → upside None (se elimina el fallback EV vs market cap, EC-73).

    Returns:
        (epv_enterprise_mv, epv_per_share_mv, epv_upside_pct, source_label, growth_premium)
        Todos pueden ser None si no hay datos suficientes.
    """
    # normalized_ebit: margen EBIT mediano × ventas actuales (mid-cycle en cíclicas, EC-92; 5 años en el
    # resto, bloque B). La mediana en dólares queda como fallback sin márgenes suficientes.
    if normalized_ebit is not None and normalized_ebit[0] > 0:
        ebit_med, source = normalized_ebit
    else:
        ebit_med, source = _ebit_median(ebit_series)
    if ebit_med is None or wacc <= 0:
        return None, None, None, None, None

    # Tax: el EPV es una perpetuidad → tipo MARGINAL (el efectivo converge a él, Damodaran).
    # La antigua 1 − NI/EBIT metía los intereses en el impuesto (EC-77).
    t = tax_rate if tax_rate is not None else MARGINAL_TAX_RATE
    nopat = ebit_med * (1 - t)
    epv_enterprise = nopat / wacc * ((1 + wacc) ** 0.5 if mid_year else 1.0) * capitalization

    period = ebit_series[0].period if ebit_series else "N/A"
    epv_ent_mv = MetricValue(
        value=round(epv_enterprise),
        unit="USD",
        period=period,
        source=f"EPV ({source})",
    )

    epv_ps_mv: Optional[MetricValue] = None
    if shares is not None and shares > 0:
        epv_ps_mv = MetricValue(
            value=round(per_share(epv_enterprise - net_claims, shares), 2),
            unit="USD/share",
            period=period,
            source=f"EPV ({source}, bridge)",
        )

    epv_upside = _upside_pct(epv_ps_mv.value if epv_ps_mv else None, price_current)
    growth_premium: Optional[float] = None
    if epv_ps_mv is not None and price_current is not None and price_current > 0:
        growth_premium = round(1 - epv_ps_mv.value / price_current, 6)

    return epv_ent_mv, epv_ps_mv, epv_upside, source, growth_premium


def _compute_suggested_wacc(
    market_cap: Optional[float],
    rf_pct: float = RF_PCT,
    erp_pct: float = ERP_PCT,
    beta: float = BETA_DEFAULT,
    size_premium: bool = False,
) -> tuple[float, str]:
    """
    Devuelve el **coste de equity** CAPM (nombre histórico: antes se presentaba como "WACC").

    Fórmula: Ke = Rf + β × ERP (+ size_premium solo si `size_premium=True`)
    Con β=1 (simplificación — sin cálculo de beta específico por empresa).
    El WACC real (con deuda) lo calcula `suggest_wacc` (ADR-033).

    Prima de tamaño OFF por defecto (revisión adversarial): Damodaran la rechaza y con β por
    industria (H3-5) se contaría dos veces. Se sigue mostrando en el desglose para que sea visible.

    size_premium por market cap bucket (Damodaran 2024):
    >$10B (large cap):   0%
    $2-10B (mid cap):    0.5%
    $300M-$2B (small cap): 1.5%
    <$300M (micro cap):  3.0%

    Se presenta al usuario como "sugerencia" en Checkpoint 2.
    El usuario puede hacer override con el WACC que considere apropiado.

    Returns:
        (wacc_pct_float, breakdown_string) — ej (9.7, "Rf=4.2% + β=1.0×ERP=5.0% + size_premium=0.5% (mid cap)")
    """
    if market_cap is None or market_cap >= 10e9:
        size_label, size_prem = "large cap", 0.0
    elif market_cap >= 2e9:
        size_label, size_prem = "mid cap", 0.5
    elif market_cap >= 300e6:
        size_label, size_prem = "small cap", 1.5
    else:
        size_label, size_prem = "micro cap", 3.0

    applied_prem = size_prem if size_premium else 0.0
    suggested = rf_pct + beta * erp_pct + applied_prem
    breakdown = (
        f"Rf={rf_pct}% + β={beta}×ERP={erp_pct}% + size_premium={size_prem}% ({size_label})"
        + ("" if size_premium else " — OFF, not applied")
    )
    return round(suggested, 1), breakdown


def suggest_wacc(financials, market_cap: Optional[float], *, size_premium: bool = False,
                 rf: Optional[MetricValue] = None):
    """
    WACC real sugerido (ADR-033) → Optional[WaccBreakdown].

    Ke CAPM (ADR-029, prima de tamaño OFF por defecto) + Kd por rating sintético (cobertura
    EBIT/intereses del último ejercicio) + escudo fiscal al tipo MARGINAL + pesos a mercado
    (E = market cap; D = deuda contable del último año, proxy del valor de mercado).
    None sin market cap: no hay pesos de mercado y no se inventan (el llamador cae a 9,0 %).
    """
    if market_cap is None or market_cap <= 0 or financials is None:
        return None
    # A5 (ADR-043): Rf vivo (FRED DGS10) si el nodo de mercado lo obtuvo; si no, el estático, dicho.
    rf_pct = rf.value if rf is not None else RF_PCT
    rf_label = (f"{rf.source} {rf.period}" if rf is not None
                else "static default as of 2026-05, FRED unavailable")
    ke_pct, ke_src = _compute_suggested_wacc(market_cap, rf_pct=rf_pct, size_premium=size_premium)
    ke_src = f"{ke_src}; Rf source: {rf_label}"
    # Cobertura EBIT/intereses del MISMO ejercicio: interest_expense[0] puede ser de otro año si la
    # serie tiene huecos (revisión final H1, #4). Sin intereses de ese año → Kd por defecto.
    ltm = financials.ltm
    if ltm is not None and ltm.interest_expense is not None:
        # ADR-047: cobertura del periodo LTM (EBIT e intereses de los mismos doce meses).
        ebit, interest = ltm.operating_income.value, ltm.interest_expense.value
    else:
        ebit_mv = financials.operating_income[0] if financials.operating_income else None
        ebit = ebit_mv.value if ebit_mv is not None else None
        interest = (next((m.value for m in financials.interest_expense if m.period == ebit_mv.period), None)
                    if ebit_mv is not None else None)
    # Peso de la deuda: el balance del puente (10-Q con LTM, ADR-047); sin LTM, la serie por año (T9) y
    # el punto del balance como fallback; sin deuda → 0 (peso 0).
    if ltm is not None and financials.total_debt is not None:
        debt_latest = financials.total_debt.value
    else:
        debt_latest = (financials.total_debt_series[0].value if financials.total_debt_series
                       else (financials.total_debt.value if financials.total_debt else 0.0))
    kd, kd_src = estimate_pre_tax_cost_of_debt(ebit=ebit, interest_expense=interest, rf=rf_pct / 100)
    return compute_wacc(ke_pct / 100, kd, MARGINAL_TAX_RATE, market_cap, max(debt_latest, 0.0),
                        cost_of_equity_source=f"CAPM: {ke_src}", cost_of_debt_source=kd_src)


def _classify_dcf_upside(upside_pct: Optional[float]) -> str:
    """Clasifica upside DCF: >20% cheap, (-20,20) fair, <-20% expensive."""
    if upside_pct is None:
        return "n/a"
    if upside_pct > 20:
        return "cheap"
    if upside_pct < -20:
        return "expensive"
    return "fair"


def _classify_epv_upside(upside_pct: Optional[float]) -> str:
    """
    Clasifica el upside del EPV por acción frente al precio (ADR-033 §8: banda ±10 % simétrica).

    >10%: cheap (el precio está por debajo del valor sin crecimiento).
    [-10%, 10%]: fair.
    <-10%: expensive (el precio paga crecimiento; leer junto a epv_growth_premium y el moat).
    Antes <0 % ya era "expensive": asimétrico frente al DCF (±20 %) y penalizaba cualquier
    prima de crecimiento por pequeña que fuera.
    """
    if upside_pct is None:
        return "n/a"
    if upside_pct > 10:
        return "cheap"
    if upside_pct < -10:
        return "expensive"
    return "fair"


def _classify_reverse_vs_historical(
    implied_growth: Optional[float],
    historical_cagr: Optional[float],
    threshold: float = 0.03,
) -> str:
    """
    Compara el growth implícito por el precio actual con el CAGR histórico.

    cheap: mercado descuenta menos crecimiento del que la empresa ha demostrado (±3pp).
    expensive: mercado asume más crecimiento del que la empresa ha generado históricamente.
    """
    if implied_growth is None or historical_cagr is None:
        return "n/a"
    spread = implied_growth - historical_cagr
    if spread < -threshold:
        return "cheap"
    if spread > threshold:
        return "expensive"
    return "fair"


def _classify_ev_ebit_vs_peers(
    subject_ev_ebit: Optional[float],
    peer_ev_ebit_median: Optional[float],
) -> str:
    """
    Compara EV/EBIT del sujeto con la mediana de sus peers.

    <0.7× mediana = cheap (descuento relevante vs comparables).
    >1.3× mediana = expensive (prima significativa sobre comparables).
    """
    # EV/EBIT no tiene significado económico cuando el EBIT es negativo o cero (EC-62).
    # Un ratio negativo vs peers positivo produce "cheap" incorrecto.
    if subject_ev_ebit is None or subject_ev_ebit <= 0:
        return "n/a"
    if peer_ev_ebit_median is None or peer_ev_ebit_median <= 0:
        return "n/a"
    ratio = subject_ev_ebit / peer_ev_ebit_median
    if ratio < 0.70:
        return "cheap"
    if ratio > 1.30:
        return "expensive"
    return "fair"


def _build_methods_summary(
    dcf_per_share,      # Optional[MetricValue]
    dcf_upside_pct: Optional[float],
    epv_per_share,      # Optional[MetricValue]
    epv_upside_pct: Optional[float],
    reverse_growth: Optional[float],
    historical_cagr: Optional[float],
    ev_ebit,            # Optional[MetricValue]
    peer_ev_ebit_median: Optional[float],
    reverse_10y_equivalent: Optional[float] = None,
    historical_years: Optional[int] = None,
) -> list[dict]:
    """
    Tabla de 4 métodos de valoración con clasificación uniforme (ADR-030, umbrales ADR-033 §8).

    Cada fila: method, per_share, display_upside, classification.
    Consumida por Value Expert (_format_context) y Archiver.

    Reverse DCF (revisión M2): si se pasa `reverse_10y_equivalent`, la clasificación compara la
    CAGR equivalente a 10 años del camino implícito (stage1 + fade) con la CAGR histórica de
    ingresos — un g1 del 8 % con fade no es comparable con una CAGR plana de 5 años.

    `historical_years`: años de la CAGR histórica. Se imprimen siempre: en cíclicas la tabla usa la
    ventana completa (hasta 10 años) y el resto del informe la de 5; sin los años parecían dos cifras
    contradictorias del mismo dato (CALM: 16,6 % y 11,7 %).

    Los classifiers siguen umbrales simples: ver _classify_* functions.
    La síntesis de la convergencia la hace el LLM (Value Expert regla #21)
    en lugar de determinizarse en código para preservar la division tool/LLM lane.
    """
    def _fmt_usd(v: Optional[float]) -> str:
        return f"${v:.2f}" if v is not None else "N/A"

    def _fmt_pct(v: Optional[float]) -> str:
        return f"{v:.1%}" if v is not None else "N/A"

    def _fmt_x(v: Optional[float]) -> str:
        return f"{v:.1f}x" if v is not None else "N/A"

    ev_ebit_val = ev_ebit.value if ev_ebit is not None else None
    hist_label = f"{historical_years}y revenue CAGR" if historical_years else "revenue CAGR"

    return [
        {
            "method": "DCF (3-stage Damodaran fade)",
            "per_share": _fmt_usd(dcf_per_share.value if dcf_per_share else None),
            "upside_pct": dcf_upside_pct,
            "display_upside": f"{dcf_upside_pct:+.1f}%" if dcf_upside_pct is not None else "N/A",
            "classification": _classify_dcf_upside(dcf_upside_pct),
        },
        {
            "method": "EPV (Greenwald — zero growth)",
            "per_share": _fmt_usd(epv_per_share.value if epv_per_share else None),
            "upside_pct": epv_upside_pct,
            "display_upside": f"{epv_upside_pct:+.1f}%" if epv_upside_pct is not None else "N/A",
            "classification": _classify_epv_upside(epv_upside_pct),
        },
        {
            "method": "Reverse DCF (market-implied growth)",
            "per_share": "N/A",
            "upside_pct": None,
            "display_upside": (
                f"implied {_fmt_pct(reverse_growth)} vs historical {_fmt_pct(historical_cagr)} {hist_label}"
                if reverse_10y_equivalent is None else
                f"implied g1 {_fmt_pct(reverse_growth)} (10y-equiv {_fmt_pct(reverse_10y_equivalent)}) "
                f"vs historical {_fmt_pct(historical_cagr)} {hist_label}"
            ),
            "classification": _classify_reverse_vs_historical(
                reverse_10y_equivalent if reverse_10y_equivalent is not None else reverse_growth,
                historical_cagr,
            ),
        },
        {
            "method": "EV/EBIT vs peer median",
            "per_share": "N/A",
            "upside_pct": None,
            "display_upside": (
                f"{_fmt_x(ev_ebit_val)} vs peer median {_fmt_x(peer_ev_ebit_median)}"
            ),
            "classification": _classify_ev_ebit_vs_peers(ev_ebit_val, peer_ev_ebit_median),
        },
    ]


def _operating_margins(financials, max_years: int = 10) -> list[tuple[str, float]]:
    """[(periodo, EBIT/ventas)] del más reciente al más antiguo, emparejados por etiqueta FY."""
    if financials is None:
        return []
    rev_by = {m.period: m.value for m in financials.revenue}
    out = [(oi.period, oi.value / rev_by[oi.period]) for oi in financials.operating_income
           if oi.value is not None and rev_by.get(oi.period)]
    return out[:max_years]


def _cyclicality(financials) -> CyclicalityAssessment:
    """Diagnóstico de ciclicidad de la empresa (EC-92). Ver valuation_math.assess_cyclicality."""
    return assess_cyclicality(_operating_margins(financials))


def _normalized_ebit(financials, cyc: Optional[CyclicalityAssessment]) -> tuple[Optional[float], str]:
    """EBIT normalizado = margen operativo mediano × ventas del último ejercicio → (valor, etiqueta).

    Por qué margen × ventas actuales y no la mediana del EBIT en dólares: la empresa puede haber
    cambiado de tamaño (CALM triplicó ventas en 10 años); el margen normaliza el ciclo y las ventas
    actuales el tamaño (Damodaran, "normalized margin").
      - Cíclica (EC-92): margen mediano de hasta 10 años (nivel mid-cycle).
      - Resto (bloque B, B1): margen mediano de hasta 5 años, como la base FCFF del DCF. Antes el EPV
        usaba la mediana del EBIT en DÓLARES de 5 años e infravaloraba a toda empresa que crece
        (MSFT −26 %); y como el EPV solía fijar el precio de entrada, el sesgo llegaba al veredicto.
    Lo usan el EPV y el NOPAT del valor terminal: misma base que el FCFF normalizado.
    (None, "") si hay < 3 márgenes o no hay ventas: el llamador cae a la mediana en dólares / último año.
    """
    if financials is None or not financials.revenue:
        return None, ""
    if cyc is not None and cyc.is_cyclical and cyc.median_margin is not None:
        return cyc.median_margin * _current_revenue(financials), f"mid_cycle_margin_{cyc.years}y"
    margins = [m for _, m in _operating_margins(financials, max_years=_NORMALIZATION_YEARS)]
    if len(margins) < 3:
        return None, ""
    med = median(margins)
    if med <= 0:
        # Historia en pérdidas (giro reciente a beneficios): no hay margen normal que perpetuar. Un EBIT
        # normalizado negativo dejaría el terminal sin NOPAT y caería al legacy FCFF × (1+g), que sobrevalora;
        # se usa el EBIT del último año (comportamiento anterior al bloque B) y la ciclicidad ya lo marca
        # como `loss_making` (revisión de código del bloque B, #7).
        return None, ""
    return med * _current_revenue(financials), f"ebit_margin_median_{len(margins)}y"


def _compute_near_term_growth(
    financials,  # Optional[FinancialsReport]
    revenue_cagr: Optional[float],
    user_override_pct: Optional[float],
    terminal_growth: float = 0.025,
    revenue_cagr_years: Optional[int] = None,
) -> tuple[float, str]:
    """
    Calcula near_term_growth (g1 de la etapa 1) y su fuente, sin efectos secundarios.

    Jerarquía (bloque A, ADR-043; sustituye a "mín(CAGR FCF, CAGR ventas)" de ADR-022):
        1. user_override_pct — el usuario manda siempre (acotado a [−15 %, 30 %]).
        2. Cíclicas (EC-92): g1 = crecimiento terminal (el CAGR depende del punto del ciclo).
        3. Tendencia de ventas por mínimos cuadrados (hasta 10 años, ≥ 3 puntos), acotada a
           [−15 %, 15 %]. Por qué ventas y no FCF: la base del DCF es "margen FCFF normalizado ×
           ventas", así que con margen constante el FCFF crece como las ventas; el CAGR del FCF
           mezclaba una base normalizada con un crecimiento entre dos años extremos (KO −9,4 %).
           Por qué tendencia y no CAGR: el CAGR depende del año de inicio (con 5 años empezaba en el
           mínimo de 2020: XOM 13,2 %, PFE 8,3 %); la tendencia usa todos los años (XOM 5,9 %).
        4. CAGR de ventas recibido (5 años) si no hay serie suficiente para la tendencia.
        5. CAGR del FCF (solo si no hay ventas), con los mismos límites.
        6. 7 % — fallback genérico sin base empírica (se avisa con fuerza).

    Returns:
        (near_term_growth, source). Fuentes: "user_override" | "cyclical_terminal" |
        "revenue_trend_Ny" | "revenue_cagr_Ny" | "fcf_cagr_Ny" (con "_capped" si se acotó) | "default_7pct".
        `_capped` indica que el CAGR real quedaba fuera de [−15 %, 15 %].

    Función pura: el CLI la usa para mostrar el valor automático antes del override (EC-54).
    """
    if user_override_pct is not None:
        growth = max(_MIN_NEAR_TERM_GROWTH, min(_MAX_NEAR_TERM_GROWTH, user_override_pct / 100))
        return growth, "user_override"
    if _cyclicality(financials).is_cyclical:
        return terminal_growth, "cyclical_terminal"

    def _bounded(raw: float, label: str) -> tuple[float, str]:
        g = max(_MIN_NEAR_TERM_GROWTH, min(_MAX_AUTO_GROWTH, raw))
        return g, (label + "_capped" if g != raw else label)

    trend = least_squares_growth(financials.revenue) if financials is not None and financials.revenue else None
    if trend is not None:
        return _bounded(trend[0], f"revenue_trend_{trend[1]}y")
    if revenue_cagr is not None:
        return _bounded(revenue_cagr, f"revenue_cagr_{revenue_cagr_years or 5}y")
    if financials is not None and financials.free_cash_flow:
        # _fcf_cagr_with_window devuelve la ventana real usada, no len-1 fijo (EC-60).
        raw_cagr, n_periods = _fcf_cagr_with_window(financials.free_cash_flow)
        if raw_cagr is not None:
            return _bounded(raw_cagr, f"fcf_cagr_{n_periods}y")
    return 0.07, "default_7pct"


def _sensitivity_table(
    base_fcf: float,
    terminal_growth: float,
    years: int,
    wacc_center: float,
    growth_center: float,
    stage1_years: int = 0,
    fade_years: int = 0,
    *,
    net_claims: float,
    share_count: float,
    mid_year: bool = False,
    nopat_base: Optional[float] = None,
    days_since_fye: int = 0,
) -> list[dict]:
    """
    Tabla 3×3: eje X = WACC ± 2%, eje Y = g1 (stage 1 growth) ± 5%. Celdas en **USD/share**.

    EC-64: delta ampliado de ±1% a ±2% para cubrir empresas de alto riesgo donde el
    WACC apropiado puede superar en 4-5pp el advisory (e.g. SYM: advisory 9.7%,
    WACC razonable 14-17%). Con ±1% el analista veía solo 13-15%; con ±2% ve 12-16%.

    Cada celda recorre el MISMO camino que el titular del DCF (ADR-033): dcf_components (con
    reinversión terminal si nopat_base y mid-year si procede) → EV × (1+w)^(días/365) →
    − net_claims → / share_count. Así la celda central reproduce el valor por acción del informe.
    Antes era el "equity value" total en USD B sin bridge: no comparable con el precio.
    Celda con WACC − g < 1pp → None ("n/m"). El fade se mantiene fijo; solo g1 y WACC varían.

    stage1_years=0 + fade_years=0 equivale al comportamiento 2-stage original
    (stage1=years, fade=0) para compatibilidad en tests.
    """
    # Si no se pasan stages, usar el total de years como stage1 sin fade
    s1 = stage1_years if stage1_years > 0 else years
    fd = fade_years

    rows = []
    for g_delta in (0.05, 0.0, -0.05):
        g = growth_center + g_delta
        row = {"near_term_growth_pct": round(g * 100, 1), "values": {}}
        for w_delta in (-0.02, 0.0, 0.02):
            w = wacc_center + w_delta
            key = f"wacc_{round(w*100,1)}pct"
            try:
                ev = dcf_components(base_fcf, g, terminal_growth, w, s1, fd,
                                    mid_year=mid_year, nopat_base=nopat_base).enterprise_value
                ev *= (1 + w) ** (days_since_fye / 365)
                row["values"][key] = round(per_share(ev - net_claims, share_count), 2)
            except ValuationInputError:
                # WACC − 2pp puede caer por debajo de g + 1pp (p.ej. WACC 4.5 %, g 2.5 %):
                # celda None ("n/m") en lugar de tumbar el nodo entero (revisión adversarial, T10).
                row["values"][key] = None
        rows.append(row)
    return rows


def _compute_magic_formula_rank(
    subject_ticker: str,
    subject_earnings_yield: Optional[float],
    subject_roic: Optional[float],
    peer_valuations: list[PeerValuation],
) -> tuple[Optional[int], list[PeerValuation]]:
    """
    Compute Magic Formula rank (Greenblatt) for subject and all valid peers.

    Algorithm: rank by earnings yield (EBIT/EV, higher=better) + rank by ROIC
    (higher=better). Combined score = sum of both ranks (lower=better). Returns
    (subject_rank, updated_peer_valuations_with_mf_rank_filled).

    Requires >= 2 valid participants; returns (None, unchanged_peers) otherwise.
    Excluded: peers with no_market_data=True or ev_ebit=None or roic=None; subject with
    earnings_yield=None or roic=None.
    Ties in combined score are broken by input order (Python stable sort) — no deterministic secondary key.
    """
    participants: list[dict] = []

    # Add subject if it has valid data for both ranking components
    if (
        subject_earnings_yield is not None
        and subject_earnings_yield > 0
        and subject_roic is not None
    ):
        participants.append({
            "ticker": subject_ticker,
            "earnings_yield": subject_earnings_yield,  # percentage, higher = better
            "roic": subject_roic,                       # ratio, higher = better
            "is_subject": True,
        })

    # Add peers that have valid EV/EBIT (ev_ebit > 0, market data available)
    for pv in peer_valuations:
        if pv.no_market_data or pv.ev_ebit is None or pv.ev_ebit <= 0 or pv.roic is None:
            # roic=None guard: defensive for future Optional[float] schema changes
            continue
        # Convert EV/EBIT to earnings yield: earnings_yield = 100 / ev_ebit
        participants.append({
            "ticker": pv.ticker,
            "earnings_yield": round(100.0 / pv.ev_ebit, 4),
            "roic": pv.roic,
            "is_subject": False,
        })

    if len(participants) < 2:
        return None, peer_valuations

    # Rank by earnings yield descending (rank 1 = highest earnings yield = cheapest)
    by_ey = sorted(participants, key=lambda x: x["earnings_yield"], reverse=True)
    for i, p in enumerate(by_ey):
        p["ey_rank"] = i + 1

    # Rank by ROIC descending (rank 1 = highest ROIC = best quality)
    by_roic = sorted(participants, key=lambda x: x["roic"], reverse=True)
    for i, p in enumerate(by_roic):
        p["roic_rank"] = i + 1

    # Combined score — lower is better (Greenblatt)
    for p in participants:
        p["combined"] = p["ey_rank"] + p["roic_rank"]

    by_combined = sorted(participants, key=lambda x: x["combined"])
    for i, p in enumerate(by_combined):
        p["mf_rank"] = i + 1

    # Subject rank
    subject_rank: Optional[int] = next(
        (p["mf_rank"] for p in by_combined if p["is_subject"]),
        None,
    )

    # Build map of peer ranks by ticker
    peer_rank_map = {
        p["ticker"]: p["mf_rank"]
        for p in by_combined
        if not p["is_subject"]
    }

    # Return updated peer_valuations with mf_rank filled for valid participants
    updated: list[PeerValuation] = [
        pv.model_copy(update={"mf_rank": peer_rank_map[pv.ticker]})
        if pv.ticker in peer_rank_map
        else pv
        for pv in peer_valuations
    ]

    log.info(
        "magic_formula_rank_computed",
        subject=subject_ticker,
        subject_rank=subject_rank,
        participants=len(participants),
    )

    return subject_rank, updated


# ---------------------------------------------------------------------------
# Helpers del plano enterprise (T12a, ADR-033)
# ---------------------------------------------------------------------------

def _current_revenue(financials) -> float:
    """Ventas que escalan la base normalizada: LTM si existe (ADR-047), si no las del último ejercicio.

    La MEDIANA de márgenes sigue saliendo de ejercicios completos; solo la escala es la actual.
    """
    mv = current(financials, "revenue")
    assert mv is not None   # los llamadores comprueban antes que hay ventas
    return mv.value


def _revenue_label(financials) -> str:
    """Texto de la escala para la fuente de la base: "LTM revenue (to 2026-10-04)" o "latest revenue"."""
    return (f"LTM revenue (to {financials.ltm.period_end.isoformat()})" if financials.ltm is not None
            else "latest revenue")


def _latest(series) -> Optional[float]:
    """Valor más reciente de una serie MetricValue (index 0 = latest), o None."""
    return series[0].value if series else None


def _mv_val(mv) -> Optional[float]:
    """Valor de un MetricValue OPCIONAL (no de una lista: para listas usar _latest)."""
    return mv.value if mv is not None else None


def _upside_pct(per_share_value: Optional[float], price: Optional[float]) -> Optional[float]:
    """(per_share − price)/price en %, o None si no hay precio (nunca EV vs market cap, EC-73)."""
    if per_share_value is None or not price or price <= 0:
        return None
    return round((per_share_value - price) / price * 100, 1)


def _canonical_tax_rate(financials) -> tuple[float, str]:
    """Tipo efectivo canónico (effective_tax_rate_multi) con las series alineadas por PERIODO.

    effective_tax_rate_multi empareja por posición; si income_tax y pretax_income no tienen
    los mismos años (huecos en XBRL), emparejar por índice mezclaría ejercicios. Se alinean
    aquí por etiqueta FY y se pasan ya emparejados.

    Returns:
        (tipo, procedencia). La procedencia distingue un 25 % CALCULADO de un 25 % POR DEFECTO
        (sin datos o pretax ≤ 0): sin ella el informe presentaba el default como si fuera dato
        (revisión final H1, #2; invariante 5).
    """
    if financials is None:
        return effective_tax_rate_multi([], []), "default 25% (no financials)"
    pretax_by = {m.period: m.value for m in financials.pretax_income}
    # EC-114: pretax sin deterioros, coherente con el EBIT normalizado (un deterioro de fondo de comercio
    # no desgrava: dentro del pretax inflaba el tipo, OC 37 %). Mismo ajuste que el ROIC (tools/edgar.py).
    for imp in financials.impairment_charges:
        if imp.period in pretax_by:
            pretax_by[imp.period] += imp.value
    pairs = [(m.value, pretax_by[m.period], m.period)
             for m in financials.income_tax if m.period in pretax_by][:3]
    rate = effective_tax_rate_multi([t for t, _, _ in pairs], [p for _, p, _ in pairs])
    if not pairs:
        return rate, "default 25% (income tax / pretax income unavailable)"
    if sum(p for _, p, _ in pairs) <= 0:
        return rate, "default 25% (cumulative pretax income ≤ 0)"
    if sum(t for t, _, _ in pairs) < 0:
        # EC-113: la procedencia dice por qué no se usa el efectivo (que sería negativo).
        return rate, ("default 25% (net tax benefit over "
                      f"{', '.join(per for _, _, per in pairs)}, e.g. a valuation-allowance release: "
                      "not a normal rate)")
    return rate, f"effective Σtax/Σpretax ({', '.join(per for _, _, per in pairs)})"


def _fcff_for_year(financials, i: int, tax_rate: float) -> Optional[FcffBreakdown]:
    """FCFF del ejercicio en posición i de operating_cash_flow, con cada input del MISMO periodo.

    Emparejar por etiqueta FY evita mezclar el capex de un año con el OCF de otro (EC-82).
    Un input ausente PARA ESE AÑO cuenta 0.0 en la aritmética, pero se registra en
    `missing_inputs` del breakdown: antes solo se avisaba si la serie entera estaba vacía y un
    hueco de un año (capex FY2024) inflaba el FCFF en silencio (revisión final H1, #1).
    El principal de leases financieros no se registra: no tenerlos es lo normal.
    """
    ocf = financials.operating_cash_flow
    if i >= len(ocf):
        return None
    period = ocf[i].period
    missing: list[str] = []

    def _at(name: str, series) -> float:
        v = next((m.value for m in series if m.period == period), None)
        if v is None:
            missing.append(name)
            return 0.0
        return v

    bd = fcff_breakdown(
        ocf=ocf[i].value, capex=_at("capex", financials.capex),
        interest_expense=_at("interest_expense", financials.interest_expense), tax_rate=tax_rate,
        sbc=_at("sbc", financials.sbc), interest_income=_at("interest_income", financials.interest_income),
        finance_lease_principal=next((m.value for m in financials.finance_lease_principal_payments
                                      if m.period == period), 0.0),
    )
    return bd.model_copy(update={"missing_inputs": missing})


def _fcff_margin_history(financials, tax_rate: float, *, cyclical: bool = False
                         ) -> tuple[list[float], list[str]]:
    """Márgenes FCFF/ventas por año (más reciente primero) de la ventana de normalización.

    Ventana: 10 años en cíclicas (mid-cycle, EC-92), _NORMALIZATION_YEARS en el resto. La usan la
    base del DCF (_build_fcff, mediana) y los escenarios (A3, cuartiles): misma ventana, mismos años.
    Devuelve también los huecos "input FYxxxx" de los años usados.
    """
    rev_by = {m.period: m.value for m in financials.revenue}
    margins: list[float] = []
    year_gaps: list[str] = []
    window = 10 if cyclical else _NORMALIZATION_YEARS
    for i in range(min(window, len(financials.operating_cash_flow))):
        bd = _fcff_for_year(financials, i, tax_rate)
        period = financials.operating_cash_flow[i].period
        rev = rev_by.get(period)
        if bd is not None and rev:
            margins.append(bd.fcff / rev)
            year_gaps += [f"{name} {period}" for name in bd.missing_inputs]
    return margins, year_gaps


def _dcf_scenarios(margins: list[float], revenue: list[MetricValue], *, g_base: float,
                   cyclical: bool, value_fn, latest_revenue: Optional[float] = None) -> list[DcfScenario]:
    """Tres escenarios del DCF a partir de la historia de la propia empresa (A3, ADR-043).

    Solo varían los dos supuestos que tienen historia; WACC y terminal ya tienen su tabla de
    sensibilidad. No hay deltas inventados ("±3 pp"):
      - margen FCFF: P25 / mediana / P75 de los márgenes de la ventana de normalización (en cíclicas,
        P25 y P75 de medias móviles de 3 años: ver abajo);
      - crecimiento: mín / base / máx entre el g1 base y los CAGR de ventas a 3, 5 y 10 años,
        acotados igual que el automático ([−15 %, 15 %]). En cíclicas el crecimiento es el terminal
        en los tres (el CAGR depende del punto del ciclo, EC-92).
    `value_fn(base_fcf, g1, terminal_scale) -> (per_share, upside_pct)` recorre el mismo camino que el
    titular. `terminal_scale` = margen del escenario / mediana: el NOPAT del valor terminal escala igual
    que la base (revisión de código: si no, el terminal —a menudo > 50 % del EV— era el mismo en los
    tres y el rango salía artificialmente estrecho).
    El g base (que puede ser un override del usuario de hasta 30 %) no se acota: solo los CAGR
    históricos; así el optimista nunca queda por debajo del base.
    Menos de 3 márgenes → [] (no hay distribución que resumir).
    """
    if len(margins) < 3 or not revenue:
        return []
    p25, p50, p75 = quantiles(margins, n=4, method="inclusive")
    if cyclical and len(margins) >= _CYCLE_SMOOTHING_YEARS + 2:
        # Bloque B: en una cíclica el margen de UN año depende de la fase del ciclo, y el valor terminal es
        # una perpetuidad: perpetuar el año valle no es un escenario pesimista, es suponer que el ciclo no
        # vuelve (CALM: −2,5 % para siempre → equity casi nulo con 0,9 B$ de caja neta). Pesimista y
        # optimista salen de medias móviles de 3 años (Graham: beneficio de varios años); el base sigue
        # siendo la mediana de los años sueltos, la misma del titular.
        k = _CYCLE_SMOOTHING_YEARS
        rolling = [sum(margins[i:i + k]) / k for i in range(len(margins) - k + 1)]
        r25, _, r75 = quantiles(rolling, n=4, method="inclusive")
        p25, p75 = min(r25, p50), max(r75, p50)
    if cyclical:
        g_low = g_high = g_base
    else:
        bound = lambda g: max(_MIN_NEAR_TERM_GROWTH, min(_MAX_AUTO_GROWTH, g))  # noqa: E731
        hist = [bound(r[0]) for n in (3, 5, 10) if (r := cagr_by_fiscal_years(revenue, max_years=n))]
        g_low, g_high = min([g_base, *hist]), max([g_base, *hist])
    # Escala de los tres escenarios = la del titular (LTM si existe, ADR-047); el CAGR sigue en `revenue`.
    latest_revenue = revenue[0].value if latest_revenue is None else latest_revenue
    out = []
    for name, margin, g in (("bear", p25, g_low), ("base", p50, g_base), ("bull", p75, g_high)):
        scale = margin / p50 if p50 > 0 else 1.0
        per_share_value, upside = value_fn(margin * latest_revenue, g, scale)
        out.append(DcfScenario(name=name, fcff_margin=round(margin, 4), near_term_growth=round(g, 4),
                               per_share=per_share_value, upside_pct=upside))
    return out


def _build_fcff(financials, tax_rate: float, *, cyclical: bool = False,
                ) -> tuple[Optional[FcffBreakdown], Optional[float], list[str], list[str], str]:
    """
    Base FCFF del DCF (revisión adversarial A2).

    Si hay ≥3 ejercicios con ingresos: mediana del margen FCFF/ingresos de hasta 5 años × ingresos
    del último. Bloque A (ADR-043): antes eran 3 años y dos años anómalos dominaban la mediana (KO:
    pagos extraordinarios en 2024 y 2025 → margen 12 % frente a ~22 % normal). Con 5 años la base es
    like-with-like con el EPV (mediana de EBIT de 5 años) y sigue la regla de Graham de usar el
    beneficio de varios años. El efecto es simétrico: también baja la base si el último año fue
    excepcionalmente bueno (HD, BBW, KBR). Si no hay 3 años: FCFF del último ejercicio.

    cyclical=True (EC-92): mediana del margen FCFF de hasta 10 ejercicios (≥5) × ingresos del
    último — el nivel mid-cycle. Con 3 años, una cíclica partía de su pico (CALM: año de gripe aviar).

    Returns:
        (breakdown del ÚLTIMO año — componentes coherentes entre sí —, base usada en el DCF,
         inputs ausentes en el último año, huecos "input FYxxxx" de todos los años usados,
         etiqueta de fuente).
    """
    if financials is None or not financials.operating_cash_flow:
        return None, None, ["operating_cash_flow"], [], "unavailable"
    latest = _fcff_for_year(financials, 0, tax_rate)
    # Invariante: operating_cash_flow no vacío (guarda de arriba) → el índice 0 existe → hay breakdown.
    assert latest is not None
    missing = list(latest.missing_inputs)
    latest_gaps = [f"{n} {financials.operating_cash_flow[0].period}" for n in missing]
    margins, year_gaps = _fcff_margin_history(financials, tax_rate, cyclical=cyclical)
    if cyclical and len(margins) >= 5 and financials.revenue:
        mid = median(margins)
        return (latest, mid * _current_revenue(financials), missing, year_gaps,
                f"mid-cycle median FCFF margin ({len(margins)}y) × {_revenue_label(financials)} = {mid:.1%}")
    if len(margins) >= 3 and financials.revenue:
        n = len(margins)          # 3–5 años (window ya acota a _NORMALIZATION_YEARS)
        median_margin = median(margins)
        base = median_margin * _current_revenue(financials)
        return (latest, base, missing, year_gaps,
                f"median FCFF margin ({n}y) × {_revenue_label(financials)} = {median_margin:.1%}")
    if financials.ltm is not None and financials.revenue and financials.revenue[0].value > 0:
        # I6 (revisión LTM): la base se capitaliza desde el 10-Q y el puente usa su balance; el flujo también
        # tiene que ser de ese periodo → margen FCFF del último ejercicio × ventas LTM.
        margin = latest.fcff / financials.revenue[0].value
        return (latest, margin * _current_revenue(financials), missing, latest_gaps,
                f"latest FY FCFF margin × {_revenue_label(financials)} = {margin:.1%}")
    return latest, latest.fcff, missing, latest_gaps, "latest FY FCFF"


class _Returns:
    """Resultado de _implied_returns: rentabilidad base, escenarios con su rentabilidad y entrada."""

    def __init__(self, base, base_note, entry, entry_basis, scenarios):
        self.base, self.base_note = base, base_note
        self.entry, self.entry_basis = entry, entry_basis
        self.scenarios = scenarios


def _implied_returns(base_fcf: float, g1: float, scenarios: list[DcfScenario], *, terminal_growth: float,
                     stage1_years: int, fade_years: int, mid_year: bool, terminal_nopat: Optional[float],
                     ronic: float, wacc_breakdown, days_since_fye: int, claims_kwargs: _ClaimsKwargs,
                     share_count: float, lease_liabilities: Optional[float], price: Optional[float],
                     hurdle: float, rf: float) -> _Returns:
    """Rentabilidad anual del accionista al precio de hoy y precio de entrada (bloque B, B1, ADR-044).

    Pregunta que responde: "si compro hoy y la empresa cumple el escenario, ¿qué rentabilidad anual
    obtengo?". Es la Ke que iguala el valor por acción al precio, por el MISMO camino que el titular
    (dcf_components → capitalización → bridge → por acción) con WACC = wE·Ke + wD·Kd(1−t) a pesos de
    mercado. RONIC del valor terminal = WACC de MERCADO: es una propiedad económica de la empresa, no
    de lo que exige el inversor.

    Precio de entrada = el máximo precio con el que (a) el caso base rinde al menos el listón y (b) el
    pesimista rinde al menos Rf (en el escenario malo no se pierde frente al bono). Es el margen de
    seguridad de Graham expresado en rentabilidad y medido con la propia historia de la empresa: una
    cíclica tiene un pesimista mucho peor y por tanto una entrada más baja, sin tablas por clase.
    Sin escenarios (base NOPAT o < 3 años de márgenes) la entrada usa solo (a) y lo dice.
    """
    lease = lease_liabilities

    def value_at(ke: float, fcf: float, g: float, scale: float) -> float:
        w = wacc_for_cost_of_equity(ke, wacc_breakdown)
        ev = dcf_components(fcf, g, terminal_growth, w, stage1_years, fade_years, mid_year=mid_year,
                            nopat_base=terminal_nopat * scale if terminal_nopat is not None else None,
                            ronic=ronic).enterprise_value * (1 + w) ** (days_since_fye / 365)
        eq = equity_bridge(ev, **claims_kwargs, lease_liabilities=lease).equity_value
        return per_share(eq, share_count)

    # Suelo de Ke: el WACC resultante debe superar al crecimiento terminal en ≥ 1 pp (validate_dcf_rates).
    if wacc_breakdown is not None and wacc_breakdown.equity_weight > 0:
        ke_lo = (terminal_growth + 0.0101 - wacc_breakdown.debt_weight * wacc_breakdown.after_tax_cost_of_debt
                 ) / wacc_breakdown.equity_weight
    else:
        ke_lo = terminal_growth + 0.0101
    ke_lo = max(ke_lo, terminal_growth + 0.0101)

    def solve(fcf: float, g: float, scale: float) -> tuple[Optional[float], Optional[str]]:
        if not price:
            return None, "price unavailable"
        r, status = solve_decreasing(lambda k: value_at(k, fcf, g, scale), price, ke_lo, _MAX_IMPLIED_RETURN)
        if status == "above":
            return None, f"above {_MAX_IMPLIED_RETURN:.0%}, the search bound"
        if status == "below":
            return None, f"below {ke_lo:.1%}: the price exceeds the value even at the lowest valid discount rate"
        return r, None

    base, base_note = solve(base_fcf, g1, 1.0)
    p50 = next((sc.fcff_margin for sc in scenarios if sc.name == "base"), None)
    revenue_scale = base_fcf / p50 if p50 else None       # ventas del último año (base = p50 × ventas)
    updated: list[DcfScenario] = []
    bear_entry: Optional[float] = None
    for sc in scenarios:
        if revenue_scale is None:
            updated.append(sc)
            continue
        scale = sc.fcff_margin / p50 if p50 and p50 > 0 else 1.0
        fcf = sc.fcff_margin * revenue_scale
        r, note = (base, base_note) if sc.name == "base" else solve(fcf, sc.near_term_growth, scale)
        updated.append(sc.model_copy(update={"implied_return": r, "implied_return_note": note}))
        if sc.name == "bear":
            # Revisión de código (bloque B): con deuda o un g terminal alto el suelo de Ke supera a Rf; antes
            # el pesimista dejaba de evaluarse y el informe decía "sin escenario pesimista". Se evalúa al
            # mayor de los dos tipos: a un tipo más alto vale menos, así que la entrada es más prudente.
            bear_rate = max(rf, ke_lo)
            bear_entry = value_at(bear_rate, fcf, sc.near_term_growth, scale)

    base_entry = value_at(hurdle, base_fcf, g1, 1.0) if hurdle >= ke_lo else None
    candidates = [(v, why) for v, why in (
        (base_entry, f"base case returns the {hurdle:.1%} hurdle"),
        (bear_entry, f"bear case returns the risk-free {rf:.2%}" if rf >= ke_lo else
         f"bear case returns {ke_lo:.2%} (the lowest valid discount rate, above the risk-free {rf:.2%})"),
    ) if v is not None]
    if not candidates:
        return _Returns(base, base_note, None, "not computable (discount-rate floor)", updated)
    entry, why = min(candidates, key=lambda c: c[0])
    if bear_entry is None:
        why += " (no bear scenario: downside not tested)"
    if entry <= 0:
        # Dice QUÉ condición no tiene solución: si el pesimista vale ≤ 0 incluso al tipo sin riesgo, ningún
        # precio supera la prueba de pérdida (no hay compra posible, aunque el base sí tenga valor).
        reason = ("bear case has no positive equity value even at the risk-free rate: no price passes the "
                  "downside test" if bear_entry is not None and bear_entry <= 0 else
                  "no positive equity value at the hurdle (net claims exceed EV)")
        return _Returns(base, base_note, None, reason, updated)
    return _Returns(base, base_note, round(entry, 2), why, updated)


def valuation_agent(state: AnalysisState) -> dict:
    """
    Nodo LangGraph: calcula valor intrínseco usando aritmética pura (ADR-033).

    Lee FinancialsReport y MarketReport del estado + assumptions del usuario
    (checkpoint2_user_input). Si algún dato no está disponible, produce un
    ValuationReport parcial en lugar de fallar.

    Fail loud SIN tumbar el grafo: un input inválido (WACC − g < 1pp, signo de capex
    negativo...) lanza ValuationInputError en la aritmética; aquí se captura y se devuelve
    ValuationReport(stub=True, error=...) para que archiver y síntesis lo traten como
    DATA GAP visible (un caller programático o la web no pasan por la validación de la CLI).

    Returns:
        {"valuation": ValuationReport(...)} (+ "peer_valuations" con mf_rank si hay peers)
    """
    ticker = state["ticker"]
    try:
        return _run_valuation(state)
    except ValuationInputError as e:
        log.error("valuation_input_error", ticker=ticker, error=str(e))
        return {"valuation": ValuationReport(ticker=ticker, stub=True, error=f"ValuationInputError: {e}")}


# ---------------------------------------------------------------------------
# Pasos de _run_valuation (refactor C5)
#
# `_run_valuation` era un script de ~650 líneas con secciones numeradas. Cada sección es ahora una
# función con entradas y salidas explícitas (mismo patrón que valuation_math.py: sin estado oculto,
# los resultados viajan en dataclasses inmutables). Las NOTAS de fiabilidad (`note_parts`) ya no se
# mutan desde dentro de los pasos: cada paso DEVUELVE las suyas y el orquestador las concatena en el
# orden histórico (el orden y el texto son parte del contrato: lo lee el Value Expert, EC-54).
# ---------------------------------------------------------------------------


class _ClaimsKwargs(TypedDict):
    """Componentes del puente EV ↔ equity (ADR-033 §5): mismas claves que net_claims / equity_bridge."""
    total_debt: float
    cash: float
    sti: Optional[float]
    lt_investments: Optional[float]
    minority_interest: Optional[float]
    preferred: Optional[float]


@dataclass(frozen=True)
class _MarketInputs:
    """Paso 1: lo que se lee del MarketReport (market cap, precio y fecha de referencia)."""
    market_cap: Optional[float]
    price_current: Optional[MetricValue]
    as_of_date: str
    price: Optional[float]   # solo si > 0: es el divisor de todos los upsides


@dataclass(frozen=True)
class _ModelParams:
    """Paso 1b: supuestos resueltos del DCF (usuario > WACC sugerido > defaults únicos)."""
    assumptions: ValuationInput
    wacc_suggestion: Optional[WaccBreakdown]
    wacc: float              # fracción (no %)
    terminal_growth: float   # fracción (no %)
    years: int
    stage1_years: int
    fade_years: int


@dataclass(frozen=True)
class _FinancialInputs:
    """Paso 2: métricas escalares del último ejercicio del FinancialsReport."""
    base_fcf: Optional[float]        # FCF apalancado (OCF − capex): solo growth y flags legacy
    ebit: Optional[float]
    net_income: Optional[float]
    total_debt: Optional[float]
    cash: Optional[float]
    fcf_period: str
    revenue_latest: Optional[float]
    gross_profit_latest: Optional[float]


@dataclass(frozen=True)
class _EnterprisePlane:
    """Paso 2b: plano enterprise (ADR-033): impuestos, ciclicidad, FCFF, acciones, derechos y market EV."""
    tax_rate: float
    tax_rate_source: str
    cyclicality: Optional[CyclicalityAssessment]
    is_cyclical: bool
    fcff_bd: Optional[FcffBreakdown]
    fcff_base_value: Optional[float]
    fcff_missing: list[str]
    fcff_year_gaps: list[str]
    fcff_source: str
    normalized_ebit: Optional[float]
    normalized_ebit_label: str
    share_count: Optional[float]
    share_source: str
    claims_kwargs: _ClaimsKwargs
    claims: float
    equity_mkt: Optional[float]
    market_ev: Optional[float]
    days_since_fye: int
    capitalization: float
    notes: list[str]


@dataclass(frozen=True)
class _NearTermGrowth:
    """Paso 4: crecimiento de la etapa 1, su fuente y el CAGR sin acotar (para explicar el techo)."""
    growth: float
    source: str
    raw_cagr: Optional[float]
    was_capped: bool
    revenue_cagr: Optional[float]
    revenue_cagr_years: Optional[int]


@dataclass(frozen=True)
class _DcfBase:
    """Paso 5a: base del DCF (FCFF o NOPAT proxy) y NOPAT del valor terminal."""
    value: Optional[float]
    source: str              # "" si no hay base
    terminal_nopat: Optional[float]
    notes: list[str]


@dataclass(frozen=True)
class _DcfResult:
    """Paso 5b: DCF directo → puente → por acción, más sus notas."""
    value: Optional[MetricValue]
    per_share: Optional[MetricValue]
    upside: Optional[float]
    ev: Optional[MetricValue]
    bridge: Optional[EquityBridge]
    comps: Optional[DcfComponents]
    notes: list[str]


@dataclass(frozen=True)
class _Multiples:
    """Paso 7: múltiplos sobre market EV (None = n/m)."""
    ev_ebit: Optional[MetricValue]
    ev_fcf: Optional[MetricValue]
    pe: Optional[MetricValue]
    earnings_yield: Optional[float]


@dataclass(frozen=True)
class _EpvStep:
    """Paso 8b: resultado del EPV (Greenwald) y su nota de growth premium."""
    enterprise: Optional[MetricValue]
    per_share: Optional[MetricValue]
    upside_pct: Optional[float]
    source: Optional[str]
    growth_premium: Optional[float]
    notes: list[str]


@dataclass(frozen=True)
class _WaccStep:
    """Paso 8c: WACC sugerido (en %), su desglose legible y la nota si el usado difiere > 3 pp."""
    suggested_pct: Optional[float]
    breakdown: Optional[str]
    notes: list[str]


def _resolve_market_inputs(market: Optional[MarketReport]) -> _MarketInputs:
    """Paso 1: market cap, precio y fecha de referencia desde el MarketReport (todo opcional)."""
    market_cap: Optional[float] = None
    price_current_mv: Optional[MetricValue] = None
    as_of_date: str = "N/A"
    if market is not None and market.market_cap is not None:
        market_cap = market.market_cap.value
        if market.market_cap.period:
            as_of_date = market.market_cap.period
    if market is not None and market.price_current is not None:
        price_current_mv = market.price_current
    price: Optional[float] = (
        price_current_mv.value if price_current_mv is not None and price_current_mv.value > 0 else None
    )
    return _MarketInputs(market_cap, price_current_mv, as_of_date, price)


def _resolve_model_params(user_raw: dict, financials: Optional[FinancialsReport],
                          market: Optional[MarketReport], market_cap: Optional[float]) -> _ModelParams:
    """
    Paso 1b: assumptions de checkpoint2_user_input + defaults únicos (CHECKPOINT2_DEFAULTS).

    WACC por defecto = WACC real sugerido (ADR-033); 9,0 solo sin market cap. Valida WACC − g
    (EC-76, lanza ValuationInputError) y resuelve el split stage1/fade (ADR-029).
    """
    # Import diferido: checkpoint importa valuation (suggest_wacc) dentro de una función;
    # importarlo aquí a nivel de módulo crearía un ciclo checkpoint ↔ valuation.
    from due_diligence.agents.checkpoint import CHECKPOINT2_DEFAULTS

    wacc_suggestion = suggest_wacc(financials, market_cap,
                                   rf=market.risk_free_rate if market is not None else None)
    if user_raw.get("wacc_pct") is not None:
        wacc_pct = float(user_raw["wacc_pct"])
    elif wacc_suggestion is not None:
        wacc_pct = round(wacc_suggestion.wacc * 100, 1)
    else:
        wacc_pct = float(CHECKPOINT2_DEFAULTS["wacc_pct"])
    raw_date = user_raw.get("valuation_date")
    valuation_date = (raw_date if isinstance(raw_date, date)
                      else date.fromisoformat(str(raw_date)) if raw_date else date.today())
    assumptions = ValuationInput(
        checkpoint_id="checkpoint2",
        wacc_pct=wacc_pct,
        terminal_growth_pct=float(user_raw.get("terminal_growth_pct", CHECKPOINT2_DEFAULTS["terminal_growth_pct"])),
        projection_years=int(user_raw.get("projection_years", CHECKPOINT2_DEFAULTS["projection_years"])),
        stage1_years=user_raw.get("stage1_years"),
        fade_years=user_raw.get("fade_years"),
        revenue_growth_yr1_pct=user_raw.get("revenue_growth_yr1_pct"),
        margin_assumption_pct=user_raw.get("margin_assumption_pct"),
        # Cableado explícito (revisión adversarial): antes el flag nunca llegaba al ValuationInput.
        mid_year_convention=bool(user_raw.get("mid_year_convention", CHECKPOINT2_DEFAULTS["mid_year_convention"])),
        valuation_date=valuation_date,
    )
    wacc = assumptions.wacc_pct / 100
    terminal_growth = assumptions.terminal_growth_pct / 100
    years = assumptions.projection_years
    # Fail loud temprano (EC-76): lanza ValuationInputError → valuation_agent lo convierte en error visible.
    validate_dcf_rates(wacc, terminal_growth)

    # 3-stage split: resolved from user input with auto 50/50 fallback (ADR-029)
    stage1_years, fade_years = _resolve_stages(
        years, assumptions.stage1_years, assumptions.fade_years
    )
    return _ModelParams(assumptions, wacc_suggestion, wacc, terminal_growth, years, stage1_years, fade_years)


def _extract_financial_inputs(financials: Optional[FinancialsReport]) -> _FinancialInputs:
    """Paso 2: extrae las métricas escalares del último ejercicio (todas opcionales)."""
    base_fcf: Optional[float] = None       # FCF apalancado (OCF − capex): solo growth y flags legacy
    ebit: Optional[float] = None
    net_income: Optional[float] = None
    total_debt: Optional[float] = None
    cash: Optional[float] = None
    fcf_period: str = "N/A"

    revenue_latest: Optional[float] = None
    gross_profit_latest: Optional[float] = None

    if financials is not None:
        # ADR-047: EBIT, beneficio y FCF "actuales" (EV/EBIT, P/E, EV/FCFF) son LTM si existe, vía `current`.
        if (fcf_mv := current(financials, "free_cash_flow")) is not None:
            base_fcf = fcf_mv.value
            fcf_period = fcf_mv.period
        if financials.operating_cash_flow:
            fcf_period = financials.operating_cash_flow[0].period   # periodo del FCFF (desglose anual)
        if financials.ltm is not None:
            fcf_period = financials.ltm.revenue.period              # la base se escala con el LTM
        if (ebit_mv := current(financials, "operating_income")) is not None:
            ebit = ebit_mv.value
        if (ni_mv := current(financials, "net_income")) is not None:
            net_income = ni_mv.value
        if financials.total_debt is not None:
            total_debt = financials.total_debt.value
        if financials.cash_and_equivalents is not None:
            # SOLO caja desde T6 (EC-81); STI y LTI se restan UNA vez en el bridge de abajo.
            cash = financials.cash_and_equivalents.value
        if financials.revenue:
            revenue_latest = _current_revenue(financials)
        # I3 (revisión LTM): margen bruto = bruto / ventas del MISMO periodo. Con LTM, el bruto LTM o ninguno;
        # el del ejercicio sobre ventas LTM infravaloraba el margen y disparaba en falso el aviso EC-65.
        if financials.ltm is not None:
            gross_profit_latest = financials.ltm.gross_profit.value if financials.ltm.gross_profit else None
        elif financials.gross_profit:
            gross_profit_latest = financials.gross_profit[0].value
    return _FinancialInputs(base_fcf, ebit, net_income, total_debt, cash, fcf_period,
                            revenue_latest, gross_profit_latest)


def _build_enterprise_plane(financials: Optional[FinancialsReport], fin: _FinancialInputs,
                            mkt: _MarketInputs, params: _ModelParams) -> _EnterprisePlane:
    """
    Paso 2b: plano enterprise (ADR-033): tipo, ciclicidad, FCFF, acciones, derechos netos, market EV.

    Devuelve además las notas que nacen aquí (ciclicidad, tipo fiscal por defecto, equity-method,
    net-net), en su orden histórico.
    """
    notes: list[str] = []
    tax_rate, tax_rate_source = _canonical_tax_rate(financials)
    # EC-92: ciclicidad ANTES de la base FCFF: si es cíclica, toda la valoración parte del nivel mid-cycle.
    cyclicality = _cyclicality(financials) if financials is not None else None
    is_cyclical = cyclicality is not None and cyclicality.is_cyclical
    fcff_bd, fcff_base_value, fcff_missing, fcff_year_gaps, fcff_source = _build_fcff(
        financials, tax_rate, cyclical=is_cyclical)
    normalized_ebit, normalized_ebit_label = _normalized_ebit(financials, cyclicality)
    if cyclicality is not None and cyclicality.is_cyclical:
        notes.append(
            f"⚠️ Cyclical business ({cyclicality.evidence}). Valuation uses the mid-cycle level "
            f"(median margins × latest revenue) and stage-1 growth = terminal growth unless overridden. "
            f"Latest-year results are not the normal earning power.")
    elif cyclicality is not None and (not cyclicality.assessed or cyclicality.loss_making):
        # Bloque B (B1): "no evaluada" o "en pérdidas" no equivale a "no cíclica" (invariante 5).
        notes.append(f"⚠️ Cyclicality: {cyclicality.evidence}. The valuation does not normalize a "
                     f"cycle; read latest-year margins with care.")
    if tax_rate_source.startswith("default"):
        notes.append(f"ℹ️ Tax rate: {tax_rate_source}.")
    share_count, share_source = resolve_share_count(
        _mv_val(financials.shares_outstanding) if financials is not None else None,
        _latest(financials.diluted_shares) if financials is not None else None,
        _mv_val(financials.basic_shares_weighted) if financials is not None else None,
        mkt.market_cap, mkt.price,
    )
    lt_inv: Optional[float] = None
    equity_method: Optional[float] = None
    if financials is not None:
        lt_inv = _mv_val(financials.long_term_investments)
        equity_method = _mv_val(financials.equity_method_investments)
    # Participaciones por el método de la participación: su resultado NO está en EBIT/FCFF, así que
    # se suman como activo no operativo junto a las LTI (revisión adversarial), con aviso visible.
    if equity_method:
        lt_inv = (lt_inv or 0.0) + equity_method
        notes.append(
            f"ℹ️ Equity-method investments ({fmt_usd(equity_method)}) added to the bridge as a "
            f"non-operating asset — verify they do not generate operating income."
        )
    claims_kwargs: _ClaimsKwargs = {
        "total_debt": fin.total_debt or 0.0, "cash": fin.cash or 0.0,
        "sti": _mv_val(financials.short_term_investments) if financials is not None else None,
        "lt_investments": lt_inv,
        "minority_interest": _mv_val(financials.minority_interest) if financials is not None else None,
        "preferred": _mv_val(financials.preferred_stock) if financials is not None else None,
    }
    claims = net_claims(**claims_kwargs)
    # Equity de mercado coherente con el per-share (EC-63): precio × mismas acciones que el DCF.
    equity_mkt: Optional[float] = (mkt.price * share_count if (mkt.price and share_count)
                                   else mkt.market_cap)
    market_ev: Optional[float] = equity_mkt + claims if equity_mkt is not None else None
    if market_ev is not None and market_ev <= 0:
        notes.append("ℹ️ Net-net: net cash exceeds market equity (market EV ≤ 0); EV multiples n/m.")

    # Capitalización desde el cierre fiscal (revisión M5): los flujos se descuentan al cierre,
    # pero el precio es de hoy → EV × (1+WACC)^(días/365). Mismo factor para DCF, EPV y reverse.
    # ADR-047: con LTM los flujos de la base acaban en la fecha del 10-Q, no en el cierre del ejercicio.
    days_since_fye = 0
    if financials is not None and params.assumptions.valuation_date is not None:
        base_end = financials.ltm.period_end if financials.ltm is not None else financials.as_of_date
        days_since_fye = max((params.assumptions.valuation_date - base_end).days, 0)
        # D3 (ADR-047): base anual vieja sin LTM → aviso visible (el informe y el Expert lo leen).
        if financials.ltm is None and financials.ltm_status and days_since_fye > _STALE_BASE_DAYS:
            notes.append(f"⚠️ Stale annual base: the valuation uses a 10-K {days_since_fye} days old and no "
                         f"LTM could be built ({financials.ltm_status}).")
    capitalization = (1 + params.wacc) ** (days_since_fye / 365)
    return _EnterprisePlane(
        tax_rate=tax_rate, tax_rate_source=tax_rate_source, cyclicality=cyclicality,
        is_cyclical=is_cyclical, fcff_bd=fcff_bd, fcff_base_value=fcff_base_value,
        fcff_missing=fcff_missing, fcff_year_gaps=fcff_year_gaps, fcff_source=fcff_source,
        normalized_ebit=normalized_ebit, normalized_ebit_label=normalized_ebit_label,
        share_count=share_count, share_source=share_source, claims_kwargs=claims_kwargs,
        claims=claims, equity_mkt=equity_mkt, market_ev=market_ev, days_since_fye=days_since_fye,
        capitalization=capitalization, notes=notes)


def _resolve_near_term_growth(financials: Optional[FinancialsReport], params: _ModelParams,
                              revenue_cagr: Optional[float],
                              revenue_cagr_years: Optional[int]) -> _NearTermGrowth:
    """
    Paso 4: near-term growth: override > cíclica > CAGR de ventas > CAGR del FCF > 7 % (ADR-043).

    El CAGR de ventas es coherente con la base "margen FCFF normalizado × ventas": con margen
    constante, el FCFF crece como las ventas. Sustituye a mín(CAGR FCF, CAGR ventas) de ADR-022.
    También recupera el CAGR real antes de acotar, para explicar el techo/suelo en la nota.
    """
    growth, source = _compute_near_term_growth(
        financials=financials,
        revenue_cagr=revenue_cagr,
        user_override_pct=params.assumptions.revenue_growth_yr1_pct,
        terminal_growth=params.terminal_growth,
        revenue_cagr_years=revenue_cagr_years,
    )
    # CAGR real antes de acotar, para explicar el techo/suelo en la nota.
    raw_cagr: Optional[float] = None
    if source.startswith("revenue_trend_") and financials is not None:
        trend = least_squares_growth(financials.revenue)
        # Invariante: la fuente "revenue_trend_*" solo la emite _compute_near_term_growth cuando la
        # tendencia existe, así que aquí no puede ser None.
        assert trend is not None
        raw_cagr = trend[0]
    elif source.startswith("revenue_cagr_"):
        raw_cagr = revenue_cagr
    elif source.startswith("fcf_cagr_") and financials is not None:
        raw_cagr, _ = _fcf_cagr_with_window(financials.free_cash_flow)
    was_capped = source.endswith("_capped") and raw_cagr is not None
    return _NearTermGrowth(growth, source, raw_cagr, was_capped, revenue_cagr, revenue_cagr_years)


def _growth_context_line(g: _NearTermGrowth) -> str:
    """
    Línea de contexto del growth — SIEMPRE la primera de la nota de fiabilidad (EC-54).

    El near_term_growth es el parámetro más sensible del DCF: mover de 8% a 15%
    cambia el equity value un 30-50%. El usuario y el Value Expert deben saber siempre
    qué valor se usó, de dónde viene, y cuán confiable es esa señal. Nivel de alerta según fuente.
    """
    near_term_growth, near_term_growth_source = g.growth, g.source
    if near_term_growth_source == "user_override":
        growth_context = (
            f"Near-term FCF growth: {near_term_growth:.1%} (user-specified override)."
        )
    elif near_term_growth_source == "default_7pct":
        growth_context = (
            f"⚠️ Near-term FCF growth: {near_term_growth:.1%} (generic fallback — no company-specific "
            f"historical data available). The DCF is not anchored to any empirical signal for this "
            f"company. Treat DCF upside as purely illustrative."
        )
    elif near_term_growth_source.startswith("revenue_trend_"):
        n_y = near_term_growth_source.split("_")[2].replace("y", "")
        growth_context = (
            f"Near-term FCF growth: {near_term_growth:.1%} (least-squares revenue trend over {n_y} years: "
            f"FCFF grows with revenue from the DCF base)."
        )
    elif near_term_growth_source.startswith("revenue_cagr_") and near_term_growth_source != "revenue_cagr_fallback":
        n_y = near_term_growth_source.split("_")[2].replace("y", "")
        growth_context = (
            f"Near-term FCF growth: {near_term_growth:.1%} (revenue CAGR, {n_y} years: FCFF grows with "
            f"revenue from the DCF base)."
        )
    elif near_term_growth_source == "cyclical_terminal":
        growth_context = (
            f"Near-term FCF growth: {near_term_growth:.1%} (cyclical: set to terminal growth — "
            f"historical CAGRs depend on where the cycle endpoints fall; override at checkpoint 2 "
            f"with a justification if there is structural growth)."
        )
    elif near_term_growth_source == "revenue_cagr_fallback":
        growth_context = (
            f"⚠️ Near-term FCF growth: {near_term_growth:.1%} (revenue CAGR proxy — FCF CAGR "
            f"unavailable because reported FCF is negative or <2 periods). Less direct signal "
            f"than FCF CAGR."
        )
    else:  # fcf_cagr_Ny
        n_y = near_term_growth_source.split("_")[2].replace("y", "")
        growth_context = (
            f"Near-term FCF growth: {near_term_growth:.1%} (historical FCF CAGR, {n_y} years)."
        )
    return growth_context


def _growth_cap_notes(ticker: str, g: _NearTermGrowth) -> list[str]:
    """Nota de crecimiento acotado al techo/suelo automático (vacía si no se acotó)."""
    if not g.was_capped or g.raw_cagr is None:
        return []
    log.warning("valuation_dcf_growth_capped", ticker=ticker, raw_cagr=f"{g.raw_cagr:.0%}")
    return [
        f"⚠️ DCF growth bounded to {g.growth:.0%} (historical CAGR was {g.raw_cagr:.0%}). "
        f"Automatic stage-1 growth is kept within [{_MIN_NEAR_TERM_GROWTH:.0%}, {_MAX_AUTO_GROWTH:.0%}]: "
        f"sales growth persists weakly (base rates). Override at checkpoint 2 with a thesis if the "
        f"business can sustain more."
    ]


def _structural_break_note(g: _NearTermGrowth) -> Optional[str]:
    """
    Ruptura estructural (bloque B, B1): aviso si la tendencia de 10 años se separa > 4 pp del CAGR de 5.

    La tendencia de 10 años no ve refranchisings, escisiones ni adquisiciones grandes. g NO cambia
    (usar el CAGR de 5 años reintroduciría el rebote post-COVID que A1 corrigió: XOM 13 %).
    """
    raw_cagr, revenue_cagr = g.raw_cagr, g.revenue_cagr
    # Si las dos cifras quedan fuera de [−15 %, 15 %] por el mismo lado, el g usado es el límite en ambos
    # casos y el aviso solo añade ruido (ACMR 2026-10-17: tendencia 50 % frente a CAGR 42 %).
    both_beyond_bounds = raw_cagr is not None and revenue_cagr is not None and (
        min(raw_cagr, revenue_cagr) > _MAX_AUTO_GROWTH or max(raw_cagr, revenue_cagr) < _MIN_NEAR_TERM_GROWTH)
    if (g.source.startswith("revenue_trend_") and revenue_cagr is not None
            and raw_cagr is not None and abs(raw_cagr - revenue_cagr) > _STRUCTURAL_BREAK_PP
            and not both_beyond_bounds):
        return (
            f"⚠️ Possible structural break: the {g.source.split('_')[2]} revenue trend "
            f"({raw_cagr:.1%}) and the {g.revenue_cagr_years or 5}y revenue CAGR ({revenue_cagr:.1%}) differ by "
            f"{abs(raw_cagr - revenue_cagr) * 100:.1f} pp (refranchising, spin-off or large M&A?). Stage-1 "
            f"growth uses the trend; check the bear/bull scenarios and override at checkpoint 2 if the "
            f"business changed.")
    return None


def _fcf_quality_note(ticker: str, fin: _FinancialInputs) -> Optional[str]:
    """
    EC-65: FCF quality flag — detecta FCF inflado por advance payments o project timing.

    No modifica el DCF; solo devuelve la advertencia cuando FCF margin >> gross margin.
    """
    base_fcf, revenue_latest = fin.base_fcf, fin.revenue_latest
    if base_fcf is not None and base_fcf > 0 and revenue_latest is not None and revenue_latest > 0:
        warning = _fcf_quality_flag(base_fcf, revenue_latest, fin.gross_profit_latest)
        if warning:
            log.warning("valuation_fcf_quality_flag", ticker=ticker,
                        fcf_margin=f"{base_fcf/revenue_latest:.0%}")
        return warning
    return None


def _cyclical_peak_notes(ticker: str, financials: Optional[FinancialsReport], params: _ModelParams,
                         is_cyclical: bool) -> list[str]:
    """
    P5: Cyclical peak base qualifier.

    Si las ventas del último año quedan > 15 % por encima de su PROPIA tendencia log-lineal (≤ 10 años,
    la misma que da el g1), la base puede ser un año de boom y el DCF sobrestimar el crecimiento
    sostenible. EC-116: antes se comparaba con la mediana de 5 años, y cualquier empresa que crece más
    de un ~7 % anual queda 1,15× sobre su mediana sin ningún pico (QLYS, +13 %/año: aviso falso).
    """
    if (
        financials is None
        or params.assumptions.revenue_growth_yr1_pct is not None  # no si el usuario ya overrideó
        or is_cyclical  # EC-92: la nota de ciclicidad ya lo explica y normaliza la base
    ):
        return []
    excess = latest_vs_trend(financials.revenue)
    if excess is None or excess <= _PEAK_ABOVE_TREND:
        return []
    log.info("valuation_cyclical_peak_base_detected", ticker=ticker, above_trend=f"{excess:.1%}")
    return [
        f"⚠️ Cyclical peak base: current revenue is {excess:.0%} above its 10-year trend "
        f"(log-linear fit). The base may be a boom year — "
        f"forward DCF could overstate sustainable growth. "
        f"Consider using a normalized (mid-cycle) revenue base for projections."
    ]


def _select_dcf_base(ticker: str, fin: _FinancialInputs, plane: _EnterprisePlane) -> _DcfBase:
    """
    Paso 5a: base del DCF sobre FCFF; fallback NOPAT (ya unlevered → misma base, EC-13).

    NOPAT normalizado con el tipo canónico: ancla del valor terminal con reinversión (Damodaran/Koller)
    y fallback del DCF cuando el FCFF es negativo (trough / reinversión fuerte). Base = margen EBIT
    mediano × ventas actuales (mid-cycle en cíclicas, EC-92; 5 años en el resto, bloque B): la misma
    normalización que el FCFF. Sin márgenes suficientes, el EBIT del último año.
    """
    ebit_for_value = plane.normalized_ebit if plane.normalized_ebit is not None else fin.ebit
    nopat_base: Optional[float] = (ebit_for_value * (1 - plane.tax_rate)
                                   if ebit_for_value is not None else None)
    # El valor terminal es perpetuidad: ahí el efectivo converge al MARGINAL (Damodaran; ADR-033).
    # Usar el efectivo de un año con créditos fiscales (10 %) inflaba el TV (revisión final H1, #3).
    # El fallback del DCF (NOPAT proxy) sigue con el efectivo: describe el año observado.
    terminal_nopat = (ebit_for_value * (1 - MARGINAL_TAX_RATE)
                      if ebit_for_value is not None and ebit_for_value > 0 else None)
    notes: list[str] = []
    dcf_base: Optional[float] = None
    dcf_base_source: str = ""  # etiqueta para `MetricValue.source` y reliability note
    if plane.fcff_base_value is not None and plane.fcff_base_value > 0:
        dcf_base, dcf_base_source = plane.fcff_base_value, f"FCFF ({plane.fcff_source})"
    elif nopat_base is not None and nopat_base > 0:
        dcf_base, dcf_base_source = nopat_base, "NOPAT proxy (EBIT × (1-t))"
    else:
        notes.append("⚠️ DCF not computed: no positive FCFF or NOPAT (loss-making or data gap).")
        log.warning("valuation_agent_no_dcf_base", ticker=ticker, fcff=plane.fcff_base_value, ebit=fin.ebit)
    return _DcfBase(dcf_base, dcf_base_source, terminal_nopat, notes)


def _run_dcf(financials: Optional[FinancialsReport], fin: _FinancialInputs, plane: _EnterprisePlane,
             params: _ModelParams, base: _DcfBase, near_term_growth: float,
             price: Optional[float]) -> _DcfResult:
    """
    Paso 5b: DCF de 3 etapas → capitalización → equity bridge → valor por acción y upside.

    Sin base (`base.value is None`) devuelve todo None sin notas (la nota ya la dio _select_dcf_base).
    """
    notes: list[str] = []
    dcf_value: Optional[MetricValue] = None
    dcf_per_share: Optional[MetricValue] = None
    dcf_upside: Optional[float] = None
    ev_dcf_mv: Optional[MetricValue] = None
    bridge: Optional[EquityBridge] = None
    comps: Optional[DcfComponents] = None
    if base.value is not None:
        comps = dcf_components(base.value, near_term_growth, params.terminal_growth, params.wacc,
                               params.stage1_years, params.fade_years,
                               mid_year=params.assumptions.mid_year_convention,
                               nopat_base=base.terminal_nopat)
        ev = comps.enterprise_value * plane.capitalization
        if plane.days_since_fye > 0:
            base_end = (f"the LTM period end ({financials.ltm.period_end.isoformat()})"
                        if financials is not None and financials.ltm is not None else "fiscal year-end")
            notes.append(f"ℹ️ EV capitalized {plane.days_since_fye} days from {base_end} to valuation date.")
        bridge = equity_bridge(
            ev, **plane.claims_kwargs,
            lease_liabilities=_mv_val(financials.operating_lease_liabilities) if financials is not None else None,
        )
        ev_dcf_mv = MetricValue(value=round(ev), unit="USD", period=fin.fcf_period,
                                source=f"calculated ({base.source} at WACC)")
        dcf_value = MetricValue(value=round(bridge.equity_value), unit="USD", period=fin.fcf_period,
                                source=f"calculated ({base.source}, EV − net claims)")
        if plane.share_count:
            ps = per_share(bridge.equity_value, plane.share_count)
            dcf_per_share = MetricValue(value=round(ps, 2), unit="USD/share", period=fin.fcf_period,
                                        source=f"calculated ({base.source}, bridge)")
            dcf_upside = _upside_pct(dcf_per_share.value, price)
            if dcf_upside is None:
                notes.append("⚠️ Upside not computed: price unavailable.")
        else:
            notes.append("⚠️ Per-share value not computed: share count unavailable.")
        if bridge.equity_value < 0:
            notes.append("⚠️ Equity value negative: net claims exceed DCF enterprise value.")
        if comps.terminal_value_share and comps.terminal_value_share > 0.75:
            notes.append(f"⚠️ {comps.terminal_value_share:.0%} of value comes from the terminal value.")
    return _DcfResult(dcf_value, dcf_per_share, dcf_upside, ev_dcf_mv, bridge, comps, notes)


def _input_gap_notes(fin: _FinancialInputs, plane: _EnterprisePlane,
                     bridge: Optional[EquityBridge]) -> list[str]:
    """Notas obligatorias de inputs (ADR-033): lo ausente se dice, no se maquilla."""
    notes: list[str] = []
    if plane.fcff_year_gaps:
        notes.append(f"ℹ️ FCFF inputs absent for specific years (counted as 0): {', '.join(plane.fcff_year_gaps)}.")
    if "sbc" in plane.fcff_missing:
        notes.append("⚠️ SBC unavailable: FCFF may be overstated (stock comp not charged).")
    if "interest_expense" in plane.fcff_missing and (fin.total_debt or 0) > 0:
        notes.append("⚠️ Interest expense unavailable: after-tax interest not added back (FCFF understated).")
    if "interest_income" in plane.fcff_missing and bridge is not None and bridge.enterprise_value > 0:
        liquid = (fin.cash or 0.0) + (plane.claims_kwargs["sti"] or 0.0)
        if liquid > 0.10 * bridge.enterprise_value:
            notes.append("⚠️ Interest income unavailable while cash+STI > 10% of EV: "
                         "possible double count of cash yield (in FCFF and in the bridge).")
    if bridge is not None and bridge.components_missing:
        notes.append(f"ℹ️ Bridge components unavailable (treated as 0): {', '.join(bridge.components_missing)}.")
    if plane.share_count and any(k in plane.share_source
                                 for k in ("dilution not applied", "approximation", "overstates")):
        notes.append(f"ℹ️ Share count: {plane.share_source}.")
    return notes


def _solve_reverse_growth(base: _DcfBase, plane: _EnterprisePlane, params: _ModelParams) -> Optional[float]:
    """
    Paso 6: Reverse DCF — objetivo = MARKET EV (EC-74), misma función y base que el directo.

    El market EV es de hoy; el modelo produce EV a fecha de cierre → se deshace la
    capitalización para comparar en la misma fecha. Market EV ≤ 0 (net-net) → None.
    """
    if base.value is not None and plane.market_ev is not None and plane.market_ev > 0:
        return _reverse_dcf(base.value, plane.market_ev / plane.capitalization, params.terminal_growth,
                            params.wacc, params.years,
                            stage1_years=params.stage1_years, fade_years=params.fade_years,
                            mid_year=params.assumptions.mid_year_convention, nopat_base=base.terminal_nopat)
    return None


def _dcf_spread_notes(ticker: str, near_term_growth: float, reverse_growth: Optional[float],
                      params: _ModelParams) -> list[str]:
    """
    DCF spread note (Fix C / EC-16): forward DCF con growth > 5 pp por encima del implícito.

    Si el forward DCF asume un growth >5pp por encima del implied growth, el upside existe solo por
    assumptions que el mercado no está pagando. Va a la nota de fiabilidad (solo sin override).
    """
    _CONTRADICTION_THRESHOLD = 0.05
    if (
        reverse_growth is not None
        and (near_term_growth - reverse_growth) > _CONTRADICTION_THRESHOLD
        and params.assumptions.revenue_growth_yr1_pct is None  # solo si no hay override del usuario
    ):
        spread_pp = (near_term_growth - reverse_growth) * 100
        log.warning(
            "valuation_dcf_spread",
            ticker=ticker,
            forward_growth=f"{near_term_growth:.1%}",
            implied_growth=f"{reverse_growth:.1%}",
            spread_pp=f"{spread_pp:.0f}",
        )
        return [
            f"⚠️ DCF spread note: forward DCF uses {near_term_growth:.1%} near-term growth "
            f"(historical CAGR) but the market currently prices only {reverse_growth:.1%} "
            f"(spread: {spread_pp:.0f}pp). The DCF upside is conditional on the analyst's "
            f"growth assumption being correct vs what the market discounts — not a free margin "
            f"of safety. The expected return at today's price and the bear case are the decision "
            f"figures; the DCF upside is not."
        ]
    return []


def _nopat_fallback_notes(ticker: str, fin: _FinancialInputs, plane: _EnterprisePlane,
                          base: _DcfBase) -> list[str]:
    """
    Nota EC-13: cuando usamos NOPAT proxy en lugar de FCFF, documentarlo explícitamente.

    El lector debe saber que la valoración es directional, no point estimate.
    """
    if base.source.startswith("NOPAT") and base.value is not None and plane.fcff_base_value is not None:
        log.info(
            "valuation_dcf_nopat_fallback",
            ticker=ticker,
            fcff=plane.fcff_base_value,
            ebit=fin.ebit,
            nopat_proxy=base.value,
        )
        return [
            f"⚠️ DCF computed on NORMALIZED NOPAT ({fmt_usd(base.value)} = EBIT × (1-tax)) "
            f"because FCFF was negative ({fmt_usd(plane.fcff_base_value)} in {fin.fcf_period}). "
            f"This is appropriate for cyclical troughs or heavy reinvestment but ignores "
            f"working capital and maintenance vs growth capex split — treat as directional, "
            f"not point estimate. Reverse DCF implied growth uses same NOPAT base."
        ]
    return []


def _compute_multiples(fin: _FinancialInputs, plane: _EnterprisePlane, period_label: str) -> _Multiples:
    """
    Paso 7: múltiplos (requieren market cap).

    EV de mercado = equity de mercado (precio × acciones) + net claims: la MISMA definición de
    derechos que el bridge del DCF/EPV (ADR-033 §5). Market EV ≤ 0 (net-net) → múltiplos "n/m".
    """
    market_ev, equity_mkt = plane.market_ev, plane.equity_mkt
    ev_ebit_mv: Optional[MetricValue] = None
    ev_fcf_mv: Optional[MetricValue] = None
    pe_mv: Optional[MetricValue] = None
    earnings_yield: Optional[float] = None

    if market_ev is not None and market_ev > 0:
        # EBIT ≤ 0: EV/EBIT negativo o división por cero no significa nada → "n/m" (revisión final H1, #5)
        if fin.ebit is not None and fin.ebit > 0:
            ev_ebit_mv = MetricValue(
                value=round(market_ev / fin.ebit, 2),
                unit="x",
                period=period_label,
                source="calculated (market EV / EBIT)",
            )
            earnings_yield = round(fin.ebit / market_ev * 100, 2)  # EBIT/EV × 100

        # EV/FCFF (antes EV/FCF apalancado): numerador y denominador en el mismo plano enterprise.
        if plane.fcff_base_value is not None and plane.fcff_base_value > 0:
            ev_fcf_mv = MetricValue(
                value=round(market_ev / plane.fcff_base_value, 2),
                unit="x",
                period=period_label,
                source="calculated (market EV / FCFF)",
            )

    if equity_mkt is not None and equity_mkt > 0 and fin.net_income is not None and fin.net_income > 0:
        pe_mv = MetricValue(
            value=round(equity_mkt / fin.net_income, 2),
            unit="x",
            period=period_label,
            source="calculated (price × shares / NI)",
        )
    return _Multiples(ev_ebit_mv, ev_fcf_mv, pe_mv, earnings_yield)


def _compute_sensitivity(plane: _EnterprisePlane, params: _ModelParams, base: _DcfBase,
                         near_term_growth: float) -> tuple[list[dict], list[str]]:
    """
    Paso 8: tabla de sensibilidad — usa la base del DCF (FCF o NOPAT proxy según fallback EC-13).

    Celdas en USD/share por el mismo camino que el titular (bridge + capitalización + reinversión).
    Devuelve (tabla, notas); sin acciones la tabla queda vacía y lo dice.
    """
    sensitivity: list[dict] = []
    notes: list[str] = []
    if base.value is not None and base.value > 0:
        if plane.share_count:
            sensitivity = _sensitivity_table(
                base.value, params.terminal_growth, params.years, params.wacc, near_term_growth,
                stage1_years=params.stage1_years, fade_years=params.fade_years,
                net_claims=plane.claims, share_count=plane.share_count,
                mid_year=params.assumptions.mid_year_convention, nopat_base=base.terminal_nopat,
                days_since_fye=plane.days_since_fye,
            )
        else:
            notes.append("⚠️ Sensitivity table not computed: share count unavailable.")
    return sensitivity, notes


def _compute_dcf_scenarios(financials: Optional[FinancialsReport], plane: _EnterprisePlane,
                           params: _ModelParams, base: _DcfBase, near_term_growth: float,
                           price: Optional[float]) -> list[DcfScenario]:
    """
    Paso 8a: escenarios del DCF (A3, ADR-043): rango con supuestos de la propia historia.

    Solo con base FCFF (no con el proxy NOPAT): los márgenes FCFF son la distribución que se resume.
    """
    share_count = plane.share_count
    if not (base.value is not None and base.source.startswith("FCFF") and share_count
            and financials is not None):
        return []
    margins, _ = _fcff_margin_history(financials, plane.tax_rate, cyclical=plane.is_cyclical)
    terminal_nopat = base.terminal_nopat

    def _scenario_value(base_fcf: float, g1: float, terminal_scale: float = 1.0
                        ) -> tuple[Optional[float], Optional[float]]:
        """Mismo camino que el titular: dcf_components → capitalización → bridge → por acción."""
        try:
            ev_s = dcf_components(base_fcf, g1, params.terminal_growth, params.wacc,
                                  params.stage1_years, params.fade_years,
                                  mid_year=params.assumptions.mid_year_convention,
                                  nopat_base=(terminal_nopat * terminal_scale if terminal_nopat is not None
                                              else None)).enterprise_value * plane.capitalization
        except ValuationInputError:
            return None, None
        eq = equity_bridge(ev_s, **plane.claims_kwargs,
                           lease_liabilities=_mv_val(financials.operating_lease_liabilities)).equity_value
        ps_s = round(per_share(eq, share_count), 2)
        return ps_s, _upside_pct(ps_s, price)

    return _dcf_scenarios(margins, financials.revenue, latest_revenue=_current_revenue(financials),
                          g_base=near_term_growth,
                          cyclical=plane.is_cyclical, value_fn=_scenario_value)


def _resolve_hurdle(market: Optional[MarketReport]) -> tuple[float, float, str]:
    """Paso 8a-bis (1/2): (Rf, listón del inversor, texto de su origen) — bloque B, ADR-044."""
    rf_mv = market.risk_free_rate if market is not None else None
    rf = (rf_mv.value if rf_mv is not None else RF_PCT) / 100
    hurdle = max(settings.hurdle_rate_pct / 100, rf + ERP_PCT / 100)
    hurdle_source = (f"max({settings.hurdle_rate_pct:.1f}% investor hurdle, Rf {rf:.2%} + ERP {ERP_PCT:.1f}%)"
                     f" = {hurdle:.1%}")
    return rf, hurdle, hurdle_source


def _compute_implied_returns(financials: Optional[FinancialsReport], plane: _EnterprisePlane,
                             params: _ModelParams, base: _DcfBase, near_term_growth: float,
                             scenarios: list[DcfScenario], price: Optional[float], hurdle: float,
                             rf: float) -> _Returns:
    """
    Paso 8a-bis (2/2): rentabilidad implícita frente al listón y precio de entrada (bloque B, ADR-044).

    Sin base de DCF o sin acciones devuelve un _Returns vacío que conserva los escenarios tal cual.
    """
    if base.value is not None and plane.share_count:
        return _implied_returns(
            base.value, near_term_growth, scenarios, terminal_growth=params.terminal_growth,
            stage1_years=params.stage1_years, fade_years=params.fade_years,
            mid_year=params.assumptions.mid_year_convention,
            terminal_nopat=base.terminal_nopat, ronic=params.wacc, wacc_breakdown=params.wacc_suggestion,
            days_since_fye=plane.days_since_fye, claims_kwargs=plane.claims_kwargs,
            share_count=plane.share_count,
            lease_liabilities=_mv_val(financials.operating_lease_liabilities) if financials is not None else None,
            price=price, hurdle=hurdle, rf=rf)
    return _Returns(None, None, None, None, scenarios)


def _compute_epv_step(financials: Optional[FinancialsReport], plane: _EnterprisePlane,
                      params: _ModelParams, price: Optional[float]) -> _EpvStep:
    """
    Paso 8b: EPV (Greenwald) — piso de valor sin crecimiento (ADR-029).

    Mismo bridge (claims) y misma capitalización a fecha de valoración que el DCF (ADR-033):
    antes el DCF no restaba deuda y el EPV sí → la convergencia comparaba planos distintos.
    """
    ebit_series = financials.operating_income if financials is not None else []
    epv_ent_mv, epv_ps_mv, epv_upside_pct, epv_source, epv_growth_premium = _compute_epv(
        ebit_series=ebit_series,
        wacc=params.wacc,
        net_claims=plane.claims,
        shares=plane.share_count,
        price_current=price,
        mid_year=params.assumptions.mid_year_convention,
        capitalization=plane.capitalization,
        normalized_ebit=((plane.normalized_ebit, plane.normalized_ebit_label)
                         if plane.normalized_ebit is not None else None),
    )
    notes: list[str] = []
    if epv_growth_premium is not None:
        # Lectura de Greenwald: el EPV no es "caro/barato" a secas; dice cuánto paga el precio
        # por crecimiento, que solo es valioso si hay moat (ROIC > WACC sostenido).
        notes.append(
            f"ℹ️ EPV growth premium: {epv_growth_premium:.0%} of the price pays for growth."
            if epv_growth_premium >= 0 else
            f"ℹ️ EPV growth premium: price is {-epv_growth_premium / (1 - epv_growth_premium):.0%} "
            f"below the no-growth value (EPV)."
        )
    return _EpvStep(epv_ent_mv, epv_ps_mv, epv_upside_pct, epv_source, epv_growth_premium, notes)


def _wacc_step(params: _ModelParams) -> _WaccStep:
    """
    Paso 8c: WACC sugerido (ADR-033) con su desglose y la nota si el usado difiere > 3 pp (EC-64).

    El sugerido usa β=1 sin company-specific risk — para empresas de alto riesgo
    (concentración de clientes, SEC investigation, restatements) la diferencia puede
    ser estructural. La sensitivity table (±2%) cubre el rango relevante.
    """
    wacc_suggestion, assumptions = params.wacc_suggestion, params.assumptions
    suggested_wacc: Optional[float] = round(wacc_suggestion.wacc * 100, 1) if wacc_suggestion else None
    wacc_breakdown_str: Optional[str] = describe_wacc(wacc_suggestion) if wacc_suggestion else None
    notes: list[str] = []
    if suggested_wacc is not None:
        wacc_delta_pp = round(assumptions.wacc_pct - suggested_wacc, 1)
        if abs(wacc_delta_pp) > 3.0:
            direction = "above" if wacc_delta_pp > 0 else "below"
            notes.append(
                f"WACC used ({assumptions.wacc_pct}%) is {abs(wacc_delta_pp):.1f}pp {direction} "
                f"suggested real WACC ({suggested_wacc}%). The suggestion uses β=1.0 (no company-specific "
                f"risk). For high-risk profiles (customer concentration >50%, active SEC investigation, "
                f"restatements), consider adding 2-5pp. Sensitivity table covers "
                f"{assumptions.wacc_pct - 2:.1f}%–{assumptions.wacc_pct + 2:.1f}%."
            )
    return _WaccStep(suggested_wacc, wacc_breakdown_str, notes)


def _peer_ev_ebit_median(peers: list[PeerValuation]) -> Optional[float]:
    """Mediana del EV/EBIT de los peers con dato de mercado y múltiplo positivo (None si no hay)."""
    values = [
        pv.ev_ebit for pv in peers
        if pv.ev_ebit is not None and not pv.no_market_data and pv.ev_ebit > 0
    ]
    if not values:
        return None
    sv = sorted(values)
    n = len(sv)
    return sv[n // 2] if n % 2 == 1 else (sv[n // 2 - 1] + sv[n // 2]) / 2


def _convergence_history(financials: Optional[FinancialsReport], is_cyclical: bool,
                         revenue_cagr: Optional[float],
                         revenue_cagr_years: Optional[int]) -> tuple[Optional[float], Optional[int]]:
    """
    Histórico de convergencia = CAGR de INGRESOS (ADR-033 §9, EC-75) y su ventana en años.

    Antes era near_term_growth, que ya es el input del DCF directo: comparar el reverse contra él era
    circular (el "histórico" salía del mismo FCF CAGR que alimentaba el modelo).
    """
    historical_cagr: Optional[float] = revenue_cagr
    historical_years: Optional[int] = revenue_cagr_years or (5 if revenue_cagr is not None else None)
    if is_cyclical and financials is not None:
        # EC-92: el CAGR de 5 años de una cíclica depende de los extremos (CALM 16,6 % por la gripe
        # aviar). Se compara con el de toda la ventana (hasta 10 años), menos sensible al pico.
        full = cagr_by_fiscal_years(financials.revenue, max_years=10)
        if full:
            historical_cagr, historical_years = full
    return historical_cagr, historical_years


def _run_valuation(state: AnalysisState) -> dict:
    """
    Cuerpo de valuation_agent. Puede lanzar ValuationInputError (lo captura el nodo).

    Orquestador: cada paso numerado es una función `_…` de arriba con entradas y salidas explícitas.
    Las notas de fiabilidad se acumulan aquí, en el orden histórico (el texto es contrato, EC-54).
    """
    ticker = state["ticker"]
    financials = state.get("financials")
    market = state.get("market")
    user_raw: dict = state.get("checkpoint2_user_input") or {}

    log.info("valuation_agent_start", ticker=ticker)

    # --- 1. Market cap y precio (antes que las assumptions: el WACC por defecto los necesita) ---
    mkt = _resolve_market_inputs(market)
    # --- 1b. Assumptions: checkpoint2_user_input + defaults únicos (CHECKPOINT2_DEFAULTS) ---
    params = _resolve_model_params(user_raw, financials, market, mkt.market_cap)
    # --- 2. Métricas del FinancialsReport y 2b. plano enterprise (ADR-033) ---
    fin = _extract_financial_inputs(financials)
    plane = _build_enterprise_plane(financials, fin, mkt, params)
    note_parts: list[str] = list(plane.notes)

    # --- 4. Near-term growth (ADR-043) y notas de fiabilidad que dependen de él (EC-54) ---
    growth = _resolve_near_term_growth(financials, params, state.get("historical_cagr_5y"),
                                      state.get("historical_cagr_years"))
    # La línea de growth va primero: es el parámetro más sensible y el lector debe verlo antes.
    note_parts.insert(0, _growth_context_line(growth))
    note_parts.extend(_growth_cap_notes(ticker, growth))
    growth_structural_break = _structural_break_note(growth)
    if growth_structural_break is not None:
        note_parts.append(growth_structural_break)
    fcf_quality_warning = _fcf_quality_note(ticker, fin)
    if fcf_quality_warning:
        note_parts.append(fcf_quality_warning)
    note_parts.extend(_cyclical_peak_notes(ticker, financials, params, plane.is_cyclical))
    near_term_growth = growth.growth

    log.info(
        "valuation_agent_assumptions",
        ticker=ticker,
        wacc_pct=params.assumptions.wacc_pct,
        near_term_growth_pct=round(near_term_growth * 100, 1),
        terminal_growth_pct=params.assumptions.terminal_growth_pct,
        years=params.years,
    )

    # --- 5. DCF sobre FCFF (fallback NOPAT, EC-13) → bridge → por acción, y notas de inputs ---
    base = _select_dcf_base(ticker, fin, plane)
    note_parts.extend(base.notes)
    dcf = _run_dcf(financials, fin, plane, params, base, near_term_growth, mkt.price)
    note_parts.extend(dcf.notes)
    note_parts.extend(_input_gap_notes(fin, plane, dcf.bridge))

    # --- 6. Reverse DCF (objetivo = MARKET EV, EC-74), nota de spread (EC-16) y de fallback NOPAT (EC-13) ---
    reverse_growth = _solve_reverse_growth(base, plane, params)
    note_parts.extend(_dcf_spread_notes(ticker, near_term_growth, reverse_growth, params))
    note_parts.extend(_nopat_fallback_notes(ticker, fin, plane, base))

    # --- 7. Múltiplos (requieren market cap) ---
    multiples = _compute_multiples(fin, plane, period_label=mkt.as_of_date)

    # --- 8. Sensibilidad, escenarios (A3), rentabilidad implícita (ADR-044), EPV (ADR-029), WACC (ADR-033) ---
    sensitivity, sensitivity_notes = _compute_sensitivity(plane, params, base, near_term_growth)
    note_parts.extend(sensitivity_notes)
    dcf_scenarios = _compute_dcf_scenarios(financials, plane, params, base, near_term_growth, mkt.price)
    rf, hurdle, hurdle_source = _resolve_hurdle(market)
    returns = _compute_implied_returns(financials, plane, params, base, near_term_growth,
                                       dcf_scenarios, mkt.price, hurdle, rf)
    epv = _compute_epv_step(financials, plane, params, mkt.price)
    note_parts.extend(epv.notes)
    wacc_step = _wacc_step(params)
    note_parts.extend(wacc_step.notes)
    dcf_reliability_note: Optional[str] = " ".join(note_parts) if note_parts else None

    # --- 9. Magic Formula rank (MCE-18): peer_valuations las rellena peers_node con mf_rank=None ---
    peer_valuations_raw: list[PeerValuation] = list(state.get("peer_valuations") or [])
    subject_roic_for_mf: Optional[float] = None
    if financials is not None and financials.roic_series:
        subject_roic_for_mf = financials.roic_series[0].value
    mf_rank, updated_peer_valuations = _compute_magic_formula_rank(
        subject_ticker=ticker,
        subject_earnings_yield=multiples.earnings_yield,
        subject_roic=subject_roic_for_mf,
        peer_valuations=peer_valuations_raw,
    )

    # --- 9b. Convergence table (ADR-030) ---
    historical_cagr, historical_years = _convergence_history(
        financials, plane.is_cyclical, growth.revenue_cagr, growth.revenue_cagr_years)
    # Reverse comparable (revisión M2): CAGR media a 10 años del camino implícito stage1 + fade.
    reverse_10y = (
        _ten_year_equivalent_cagr(reverse_growth, params.terminal_growth, params.stage1_years, params.fade_years)
        if reverse_growth is not None else None
    )
    methods_summary = _build_methods_summary(
        dcf_per_share=dcf.per_share,
        dcf_upside_pct=dcf.upside,
        epv_per_share=epv.per_share,
        epv_upside_pct=epv.upside_pct,
        reverse_growth=reverse_growth,
        historical_cagr=historical_cagr,
        ev_ebit=multiples.ev_ebit,
        peer_ev_ebit_median=_peer_ev_ebit_median(peer_valuations_raw),
        reverse_10y_equivalent=reverse_10y,
        historical_years=historical_years,
    )

    # --- 10. Construir el report ---
    report = ValuationReport(
        ticker=ticker,
        stub=False,
        dcf_intrinsic_value=dcf.value,
        dcf_intrinsic_per_share=dcf.per_share,
        price_current=mkt.price_current,
        dcf_upside_pct=dcf.upside,
        reverse_dcf_implied_growth=reverse_growth,
        reverse_dcf_10y_equivalent=reverse_10y,
        ev_ebit_multiple=multiples.ev_ebit,
        ev_fcf_multiple=multiples.ev_fcf,
        pe_multiple=multiples.pe,
        earnings_yield_pct=multiples.earnings_yield,
        magic_formula_rank=mf_rank,
        sensitivity_table=sensitivity,
        dcf_scenarios=returns.scenarios,
        hurdle_rate=hurdle,
        hurdle_source=hurdle_source,
        risk_free_rate=rf,
        implied_return=returns.base,
        implied_return_note=returns.base_note,
        entry_price=returns.entry,
        entry_basis=returns.entry_basis,
        growth_structural_break=growth_structural_break,
        assumptions=params.assumptions,
        dcf_reliability_note=dcf_reliability_note,
        near_term_growth_used_pct=near_term_growth,
        near_term_growth_source=growth.source,
        cyclicality=plane.cyclicality,
        stage1_years_used=params.stage1_years,
        fade_years_used=params.fade_years,
        epv_enterprise=epv.enterprise,
        epv_per_share=epv.per_share,
        epv_upside_pct=epv.upside_pct,
        epv_source=epv.source,
        epv_growth_premium=epv.growth_premium,
        suggested_wacc_pct=wacc_step.suggested_pct,
        suggested_wacc_breakdown=wacc_step.breakdown,
        wacc_breakdown=params.wacc_suggestion,
        valuation_methods_summary=methods_summary,
        fcf_quality_warning=fcf_quality_warning,
        # --- Plano enterprise (ADR-033) ---
        valuation_basis="FCFF discounted at WACC → EV → equity bridge → per share (ADR-033)",
        fcff_base=(MetricValue(value=round(plane.fcff_base_value), unit="USD", period=fin.fcf_period,
                               source=plane.fcff_source)
                   if plane.fcff_base_value is not None else None),
        fcff_breakdown=plane.fcff_bd,
        dcf_base_source=base.source or None,
        tax_rate_used=plane.tax_rate,
        tax_rate_source=plane.tax_rate_source,
        enterprise_value_dcf=dcf.ev,
        equity_bridge=dcf.bridge,
        market_enterprise_value=(MetricValue(value=round(plane.market_ev), unit="USD", period=mkt.as_of_date,
                                             source="price × shares + net claims")
                                 if plane.market_ev is not None else None),
        share_count_used=plane.share_count,
        share_count_source=plane.share_source,
        terminal_value_share=dcf.comps.terminal_value_share if dcf.comps is not None else None,
        mid_year_convention_used=params.assumptions.mid_year_convention,
        sensitivity_unit="USD/share" if sensitivity else None,
    )

    log.info(
        "valuation_agent_complete",
        ticker=ticker,
        dcf_upside_pct=dcf.upside,
        reverse_implied_growth=reverse_growth,
        ev_ebit=multiples.ev_ebit.value if multiples.ev_ebit else None,
        pe=multiples.pe.value if multiples.pe else None,
    )

    result: dict = {"valuation": report}
    if updated_peer_valuations:
        result["peer_valuations"] = updated_peer_valuations
    return result
