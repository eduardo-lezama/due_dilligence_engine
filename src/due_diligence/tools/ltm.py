"""
Base de los últimos doce meses (LTM, ADR-047): flujos y balance a la fecha del último 10-Q.

Por qué existe: toda la valoración salía del último 10-K. En diciembre, un ejercicio que cierra en diciembre
tiene 11 meses ("EV capitalized 344 days") y los tres 10-Q presentados desde entonces no entraban en ningún
cálculo (CGNX: 3er trimestre con margen operativo del 32 %; ACMR: ampliación de capital; CGNX: compra en
efectivo). Este módulo construye, solo con datos de la SEC ya descargados (companyfacts):

    LTM = ejercicio + lo que va de año (YTD) − lo mismo del año anterior

con los dos YTD del MISMO 10-Q (su comparativo ya refleja reexpresiones) y el MISMO concepto XBRL en los tres
términos. El balance (caja, deuda, inversiones, minoritarios) se lee a la fecha del 10-Q.

Qué NO hace: no sustituye la historia. Medianas, ciclicidad, tendencias y scores siguen en ejercicios
completos; el LTM solo cambia la escala actual, los múltiplos y el puente (lo decide `utils.periods.current`).

Todo o nada (fail loud): si falta un flujo obligatorio, los conceptos no coinciden o los periodos no suman
~12 meses, no hay LTM y `status` dice por qué; el llamador sigue con el anual y lo hace visible.
Puro: `interim_rows` filtra objetos fact ya descargados; `build_ltm` trabaja sobre dicts (fixtures JSON).
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, TypedDict

from due_diligence.utils.formatting import fmt_usd
from due_diligence.tools.xbrl_extract import (
    EQUITY_METHOD, LTI, MINORITY, PREFERRED, DataUnavailableError, combine_impairments,
    IMPAIRMENT_CONCEPTS, resolve_cash, resolve_debt, resolve_sti,
)


class InterimFact(TypedDict):
    """Un fact us-gaap del último 10-Q, sin dimensiones. Fechas ISO; `start` None en saldos (instantes)."""
    concept: str          # sin prefijo "us-gaap:"
    start: str | None
    end: str
    value: float
    accession: str
    filed: str


# Flujos que fijan la escala y los múltiplos: sin ellos, ventas LTM con EBIT anual darían márgenes incoherentes.
REQUIRED_FLOWS = ("revenue", "operating_income", "operating_cash_flow", "capex")
# Opcionales: P/E, cobertura de intereses y margen bruto (control de calidad del FCF, EC-65). Si faltan, esos
# usos siguen con el anual.
OPTIONAL_FLOWS = ("net_income", "interest_expense", "gross_profit")
# Flujos que el sistema guarda en magnitud (≥ 0): la magnitud se toma término a término (I5).
MAGNITUDE_FLOWS = ("capex", "interest_expense")

# Tolerancias de fechas (días): calendarios de 52/53 semanas mueven los cierres unos días.
_START_TOL = 7        # el YTD empieza el día siguiente al cierre del ejercicio
_PRIOR_TOL = 10       # el YTD anterior es el mismo tramo un año antes
_SPAN = (357, 378)    # LTM = 365 + días(YTD) − días(YTD anterior) debe ser ~un año


def interim_rows(facts: Any, fy_end: date) -> list[InterimFact]:
    """TODOS los facts us-gaap del último 10-Q posterior al cierre del ejercicio (lo que usa build_ltm).

    El cierre solo sirve para ELEGIR el 10-Q; de ese filing se conserva todo, también el comparativo del
    año anterior, que acaba ANTES del cierre (sin él no hay LTM). `facts`: iterable de objetos fact de
    edgartools (`get_all_facts()`), o equivalentes en tests. Sin dimensiones ni valores vacíos.
    Lista vacía si no hay 10-Q tras el cierre (el anual está al día).
    """
    usable = [f for f in facts
              if str(f.form_type).startswith("10-Q") and str(f.concept).startswith("us-gaap:")
              and not f.dimensions and f.numeric_value is not None and f.period_end is not None]
    after_close = [f for f in usable if f.period_end > fy_end]
    if not after_close:
        return []
    latest = max(after_close, key=lambda f: (f.filing_date or date.min, f.period_end)).accession
    return [InterimFact(concept=str(f.concept).removeprefix("us-gaap:"),
                        start=f.period_start.isoformat() if f.period_start else None,
                        end=f.period_end.isoformat(), value=float(f.numeric_value),
                        accession=str(f.accession), filed=str(f.filing_date))
            for f in usable if f.accession == latest]


def build_ltm(rows: list[InterimFact], *, annual: dict[str, list[dict]], fy_label: str, fy_end: date,
              impairments: list[dict] | None = None, impairment_average: float | None = None,
              window_years: int | None = None) -> dict:
    """LTM desde el último 10-Q → dict para el raw de parse_financials.

    `annual`: series anuales con el EBIT REPORTADO (antes de normalizar deterioros); cada punto lleva su
    `source` = concepto, que fija el concepto del 10-Q. `impairments` / `impairment_average` / `window_years`:
    la serie anual de deterioros, su media y el nº de años de la ventana (EC-114), para normalizar también el
    EBIT LTM con la MISMA regla que la serie anual.

    Returns: {"status": "built", "period_end", "span_days", "accession", "flows", "balance", "flags"} o
    {"status": "annual is current…" | "unavailable: <motivo>"}.
    """
    if not rows:
        return {"status": "annual is current (no 10-Q filed after the fiscal year end)"}
    try:
        cur, prior = _windows(rows, fy_end)
    except DataUnavailableError as e:
        return {"status": f"unavailable: {e}"}
    accession = rows[0]["accession"]
    label = f"LTM {cur[1].isoformat()}"
    span = 365 + (cur[1] - cur[0]).days - (prior[1] - prior[0]).days
    if not _SPAN[0] <= span <= _SPAN[1]:
        return {"status": f"unavailable: periods add up to {span} days, not a year"}

    flags: list[str] = []
    flows: dict[str, dict] = {}
    for key in REQUIRED_FLOWS + OPTIONAL_FLOWS:
        try:
            flows[key] = _flow(key, rows, annual.get(key, []), fy_label, cur, prior, label, accession)
        except DataUnavailableError as e:
            if key in REQUIRED_FLOWS:
                return {"status": f"unavailable: {key}: {e}"}
    ltm_imp, charge = _impairment_terms(rows, impairments or [], fy_label, cur, prior, impairment_average,
                                        window_years)
    if ltm_imp or charge:
        ebit = flows["operating_income"]
        flows["operating_income"] = {**ebit, "value": ebit["value"] + ltm_imp - charge,
                                     "source": f"{ebit['source']} (impairments normalized)"}
        flags.append(f"LTM operating income (EBIT) normalized for impairment charges: {fmt_usd(ltm_imp)} "
                     f"removed from the LTM period, {fmt_usd(charge)} average charged (EC-114)")
    try:
        balance, balance_flags = _balance(rows, cur[1])
    except DataUnavailableError as e:
        return {"status": f"unavailable: balance sheet: {e}"}
    flags += balance_flags
    if span != 365:
        flags.append(f"LTM to {cur[1].isoformat()} spans {span} days (52/53-week fiscal calendar)")
    return {"status": "built", "period_end": cur[1].isoformat(), "span_days": span, "accession": accession,
            "flows": flows, "balance": balance, "flags": flags}


def _d(iso: str) -> date:
    return date.fromisoformat(iso)


def _windows(rows: list[InterimFact], fy_end: date) -> tuple[tuple[date, date], tuple[date, date]]:
    """(inicio, fin) del YTD actual y del anterior, por FECHAS (nunca por fiscal_period: EC-87, #408)."""
    first_day = fy_end + timedelta(days=1)
    ytd = [(_d(r["start"]), _d(r["end"])) for r in rows
           if r["start"] and abs((_d(r["start"]) - first_day).days) <= _START_TOL]
    if not ytd:
        raise DataUnavailableError("no year-to-date period starting after the fiscal year end")
    cur = max(ytd, key=lambda w: w[1])
    target_start, target_end = cur[0] - timedelta(days=365), cur[1] - timedelta(days=365)
    prior = [(_d(r["start"]), _d(r["end"])) for r in rows if r["start"]
             and abs((_d(r["start"]) - target_start).days) <= _PRIOR_TOL
             and abs((_d(r["end"]) - target_end).days) <= _PRIOR_TOL]
    if not prior:
        raise DataUnavailableError("no prior-year comparative for the year-to-date period")
    return cur, max(prior, key=lambda w: w[1])


def _value(rows: list[InterimFact], concept: str, window: tuple[date, date]) -> float | None:
    for r in rows:
        if r["concept"] == concept and r["start"] and (_d(r["start"]), _d(r["end"])) == window:
            return r["value"]
    return None


def _flow(key: str, rows: list[InterimFact], series: list[dict], fy_label: str, cur: tuple[date, date],
          prior: tuple[date, date], label: str, accession: str) -> dict:
    """Un flujo LTM con el MISMO concepto que el ejercicio. Lanza DataUnavailableError con el motivo."""
    fy = next((i for i in series if i["period"] == fy_label), None)
    if fy is None:
        raise DataUnavailableError(f"no {fy_label} value")
    # "facts:Revenues (total line; …)": concepto reportado con una nota (EC-105) → el concepto es "Revenues".
    concept = fy["source"].removeprefix("facts:").split(" (", 1)[0]
    if not concept.isidentifier():
        # "derived: …", "A + B": el anual no es un concepto reportado y no se extiende con trimestres (D7).
        raise DataUnavailableError(f"{fy_label} value is not a reported concept ({fy['source']})")
    ytd, ytd_prior = _value(rows, concept, cur), _value(rows, concept, prior)
    if ytd is None or ytd_prior is None:
        raise DataUnavailableError(f"{concept} not in the 10-Q for both year-to-date periods")
    if key in MAGNITUDE_FLOWS:
        # I5: el estado curado de edgartools trae flujos de caja CON signo y el 10-Q en positivo: la
        # magnitud se toma en CADA término (|−14| + 6,9 − 6,1), nunca solo del resultado.
        fy_value, ytd, ytd_prior = abs(fy["value"]), abs(ytd), abs(ytd_prior)
    else:
        fy_value = fy["value"]
    return {"value": fy_value + ytd - ytd_prior, "period": label,
            "source": f"{concept}: {fy_label} + YTD − prior YTD (10-Q {accession})"}


def _impairment_terms(rows: list[InterimFact], impairments: list[dict], fy_label: str,
                      cur: tuple[date, date], prior: tuple[date, date], average: float | None,
                      window_years: int | None) -> tuple[float, float]:
    """(deterioro LTM que sale del EBIT, coste medio que entra), con la regla anual de EC-114.

    - El deterioro LTM se acota a ≥ 0: FY, YTD y YTD anterior pueden venir de conceptos distintos (componentes
      frente a agregado, `combine_impairments` es un máximo por periodo) y la resta podría salir negativa.
    - Coste: la media anual de la ventana. Si la ventana no tenía deterioros (media None), el del LTM se
      reparte como lo hará la regla anual cuando entre en la ventana (/ nº de años); sumarlo entero haría
      parecer mejor a quien amortiza por primera vez.
    """
    def period_total(window: tuple[date, date]) -> float:
        hit = combine_impairments({c: v for c in IMPAIRMENT_CONCEPTS if (v := _value(rows, c, window)) is not None})
        return hit[0] if hit else 0.0
    fy = next((i["value"] for i in impairments if i["period"] == fy_label), 0.0)
    ltm = max(fy + period_total(cur) - period_total(prior), 0.0)
    if average is not None:
        return ltm, average
    return ltm, (ltm / window_years if ltm and window_years else ltm)


def _balance(rows: list[InterimFact], end: date) -> tuple[dict, list[str]]:
    """Saldos a la fecha del 10-Q con las MISMAS reglas que el 10-K (resolve_debt / cash / STI), y sus avisos."""
    iso = end.isoformat()

    def get(concepts: tuple[str, ...]) -> dict | None:
        for c in concepts:
            for r in rows:
                if r["concept"] == c and r["start"] is None and r["end"] == iso:
                    return {"value": r["value"], "period": iso, "source": f"10-Q:{c}"}
        return None

    debt = resolve_debt(get, iso)
    cash = resolve_cash(get, iso, "10-Q")
    return {"long_term_debt": debt["long_term_debt"], "short_term_debt": debt["short_term_debt"],
            "finance_leases": debt["finance_leases"], "cash_and_equivalents": cash,
            "short_term_investments": resolve_sti(get, iso, cash), "long_term_investments": get(LTI),
            "equity_method_investments": get(EQUITY_METHOD), "minority_interest": get(MINORITY),
            "preferred_stock": get(PREFERRED)}, [f"10-Q balance: {f}" for f in debt["flags"]]
