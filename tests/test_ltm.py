"""
Tests de tools/ltm.py — la base de los últimos doce meses (LTM, ADR-047) con filas sintéticas.

Las cifras imitan las reales de la prueba T0 (companyfacts, 2026-12-11): CGNX cierra el 31-dic-2025 y su
último 10-Q acaba el 4-oct-2026 (9 meses de 277 días frente a 271 del año anterior: calendario de 52/53
semanas). LTM = ejercicio + lo que va de año − lo mismo del año anterior, todo del MISMO 10-Q.
"""
from datetime import date

import pytest

from due_diligence.tools.ltm import build_ltm, interim_rows

FY_END = date(2025, 12, 31)
ACC = "0000851205-26-000082"


def _row(concept, start, end, value, acc=ACC):
    return {"concept": concept, "start": start, "end": end, "value": value, "accession": acc,
            "filed": "2026-10-30"}


def _flows(concept, fy_cur, fy_prior):
    """YTD actual (ene–4 oct 2026) y anterior (ene–28 sep 2025) de un concepto."""
    return [_row(concept, "2026-01-01", "2026-10-04", fy_cur), _row(concept, "2025-01-01", "2025-09-28", fy_prior)]


def _cgnx_rows():
    return (_flows("RevenueFromContractWithCustomerExcludingAssessedTax", 873.1, 742.0)
            + _flows("OperatingIncomeLoss", 246.2, 127.3)
            + _flows("NetCashProvidedByUsedInOperatingActivities", 220.7, 170.6)
            + _flows("PaymentsToAcquirePropertyPlantAndEquipment", 6.9, 6.1)
            + _flows("NetIncomeLoss", 190.0, 100.0)
            + [_row("CashAndCashEquivalentsAtCarryingValue", None, "2026-10-04", 694.7),
               _row("ShortTermInvestments", None, "2026-10-04", 50.0),
               # Trimestre suelto (jul–oct): no es YTD y no debe usarse.
               _row("RevenueFromContractWithCustomerExcludingAssessedTax", "2026-07-06", "2026-10-04", 313.4)])


def _annual():
    def fy(concept, value):
        return [{"value": value, "period": "FY2025", "source": concept},
                {"value": value * 0.9, "period": "FY2024", "source": concept}]
    return {"revenue": fy("RevenueFromContractWithCustomerExcludingAssessedTax", 994.4),
            "operating_income": fy("OperatingIncomeLoss", 161.7),
            "operating_cash_flow": fy("NetCashProvidedByUsedInOperatingActivities", 251.0),
            "capex": fy("PaymentsToAcquirePropertyPlantAndEquipment", 14.0),
            "net_income": fy("NetIncomeLoss", 114.0)}


def test_ltm_flows_are_fiscal_year_plus_ytd_minus_prior_ytd():
    out = build_ltm(_cgnx_rows(), annual=_annual(), fy_label="FY2025", fy_end=FY_END)
    assert out["status"] == "built"
    flows = out["flows"]
    assert flows["revenue"]["value"] == pytest.approx(994.4 + 873.1 - 742.0)        # 1.125,5
    assert flows["operating_income"]["value"] == pytest.approx(161.7 + 246.2 - 127.3)
    assert flows["operating_cash_flow"]["value"] == pytest.approx(251.0 + 220.7 - 170.6)
    assert flows["capex"]["value"] == pytest.approx(14.0 + 6.9 - 6.1)
    assert flows["net_income"]["value"] == pytest.approx(114.0 + 190.0 - 100.0)
    assert flows["revenue"]["period"] == "LTM 2026-10-04"
    assert ACC in flows["revenue"]["source"]
    assert out["period_end"] == "2026-10-04"
    assert out["span_days"] == 365 + 276 - 270      # 52/53 semanas: dentro de [357, 378]


def test_ltm_balance_is_read_at_the_10q_date():
    out = build_ltm(_cgnx_rows(), annual=_annual(), fy_label="FY2025", fy_end=FY_END)
    bal = out["balance"]
    assert bal["cash_and_equivalents"]["value"] == 694.7
    assert bal["short_term_investments"]["value"] == 50.0
    assert bal["long_term_debt"]["value"] == 0.0          # sin conceptos de deuda: 0 "absent" (resolve_debt)
    assert bal["cash_and_equivalents"]["period"] == "2026-10-04"


def test_no_10q_after_the_fiscal_year_end_means_the_annual_base_is_current():
    out = build_ltm([], annual=_annual(), fy_label="FY2025", fy_end=FY_END)
    assert out["status"].startswith("annual is current")


@pytest.mark.parametrize("drop", ["OperatingIncomeLoss", "NetCashProvidedByUsedInOperatingActivities"])
def test_a_missing_required_flow_falls_back_to_annual_with_the_reason(drop):
    """Todo o nada (D6): ventas LTM con EBIT anual darían márgenes incoherentes."""
    rows = [r for r in _cgnx_rows() if r["concept"] != drop]
    out = build_ltm(rows, annual=_annual(), fy_label="FY2025", fy_end=FY_END)
    assert out["status"].startswith("unavailable") and drop in out["status"]
    assert "flows" not in out


def test_concept_mismatch_between_10k_and_10q_is_not_mixed():
    """El 10-K etiqueta Revenues y el 10-Q RevenueFromContract…: mismo concepto en los tres términos o nada."""
    annual = _annual()
    annual["revenue"] = [{"value": 994.4, "period": "FY2025", "source": "facts:Revenues"}]
    out = build_ltm(_cgnx_rows(), annual=annual, fy_label="FY2025", fy_end=FY_END)
    assert out["status"].startswith("unavailable") and "revenue" in out["status"]


def test_derived_annual_ebit_is_not_extended_with_reported_quarters():
    """BBW-like: EBIT anual derivado (sin OperatingIncomeLoss) → no se mezcla con un 10-Q (D7)."""
    annual = _annual()
    annual["operating_income"] = [{"value": 50.0, "period": "FY2025", "source": "derived: pretax income + ..."}]
    out = build_ltm(_cgnx_rows(), annual=annual, fy_label="FY2025", fy_end=FY_END)
    assert out["status"].startswith("unavailable") and "operating_income" in out["status"]


def test_span_outside_a_year_falls_back():
    """Un YTD anterior que no es el comparable (empieza en abril) → la suma no son 12 meses."""
    rows = [r for r in _cgnx_rows() if not (r["start"] == "2025-01-01")]
    rows += [_row(c, "2025-04-01", "2025-09-28", v) for c, v in (
        ("RevenueFromContractWithCustomerExcludingAssessedTax", 500.0), ("OperatingIncomeLoss", 90.0),
        ("NetCashProvidedByUsedInOperatingActivities", 120.0), ("PaymentsToAcquirePropertyPlantAndEquipment", 4.0))]
    out = build_ltm(rows, annual=_annual(), fy_label="FY2025", fy_end=FY_END)
    assert out["status"].startswith("unavailable")


def test_cash_missing_in_the_10q_makes_the_ltm_unavailable():
    rows = [r for r in _cgnx_rows() if r["concept"] != "CashAndCashEquivalentsAtCarryingValue"]
    out = build_ltm(rows, annual=_annual(), fy_label="FY2025", fy_end=FY_END)
    assert out["status"].startswith("unavailable") and "cash" in out["status"]


def test_ltm_ebit_is_normalized_with_the_annual_impairment_average():
    """EC-114 en LTM: el deterioro del periodo sale y entra la media anual de la ventana."""
    rows = _cgnx_rows() + _flows("GoodwillImpairmentLoss", 476.0, 0.0)
    out = build_ltm(rows, annual=_annual(), fy_label="FY2025", fy_end=FY_END,
                    impairments=[{"value": 100.0, "period": "FY2025", "source": "GoodwillImpairmentLoss"}],
                    impairment_average=50.0)
    # reportado LTM = 161,7 + 246,2 − 127,3 = 280,6; deterioro LTM = 100 + 476 − 0 = 576; − media 50
    assert out["flows"]["operating_income"]["value"] == pytest.approx(280.6 + 576.0 - 50.0)
    assert "impairments normalized" in out["flows"]["operating_income"]["source"]


def test_interim_rows_keeps_only_the_latest_10q_after_the_fiscal_year_end():
    from types import SimpleNamespace as NS
    old = "0000851205-26-000050"

    def fact(concept, start, end, form, acc, filed, value=1.0, dims=None, ns="us-gaap"):
        return NS(concept=f"{ns}:{concept}", period_start=start, period_end=end, form_type=form,
                  accession=acc, filing_date=filed, numeric_value=value, dimensions=dims)
    facts = [fact("Revenues", date(2026, 1, 1), date(2026, 10, 4), "10-Q", ACC, date(2026, 10, 30)),
             fact("Revenues", date(2026, 1, 1), date(2026, 7, 5), "10-Q", old, date(2026, 8, 1)),   # 10-Q anterior
             fact("Revenues", date(2025, 1, 1), date(2025, 12, 31), "10-K", "k", date(2026, 2, 10)),
             fact("Revenues", date(2026, 1, 1), date(2026, 10, 4), "10-Q", ACC, date(2026, 10, 30),
                  dims={"Segment": "A"}),                                                            # dimensional
             fact("EntityCommonStockSharesOutstanding", None, date(2026, 10, 28), "10-Q", ACC, date(2026, 10, 30),
                  ns="dei")]                                                                          # no us-gaap
    # El comparativo del año anterior del MISMO 10-Q acaba ANTES del cierre del ejercicio y debe quedarse:
    # sin él no hay LTM (fallo real visto en las 8 empresas de la verificación T7).
    facts.append(fact("Revenues", date(2025, 1, 1), date(2025, 9, 28), "10-Q", ACC, date(2026, 10, 30)))
    rows = interim_rows(facts, FY_END)
    assert [(r["concept"], r["end"]) for r in rows] == [("Revenues", "2026-10-04"), ("Revenues", "2025-09-28")]


def test_combined_cash_line_in_the_10q_does_not_double_count_short_term_investments():
    """EC-102 en el 10-Q: si la caja sale de la línea combinada, las STI ya están dentro (0 "incluidas")."""
    from due_diligence.tools.xbrl_extract import CASH_COMBINED
    rows = [r for r in _cgnx_rows() if r["concept"] != "CashAndCashEquivalentsAtCarryingValue"]
    rows.append(_row(CASH_COMBINED, None, "2026-10-04", 744.7))
    bal = build_ltm(rows, annual=_annual(), fy_label="FY2025", fy_end=FY_END)["balance"]
    assert bal["cash_and_equivalents"]["value"] == 744.7
    assert bal["short_term_investments"]["value"] == 0.0


# --------------------------------------------------------------------------- #
# Integración: parse_financials, current(), valoración e informe (ADR-047)
# --------------------------------------------------------------------------- #

def _ltm_raw():
    """raw["ltm"] construido, con las cifras de los tests de arriba (CGNX-like)."""
    return build_ltm(_cgnx_rows() + [_row("LongTermDebt", None, "2026-10-04", 250.0)],
                     annual=_annual(), fy_label="FY2025", fy_end=FY_END)


def test_parse_financials_carries_the_ltm_and_bridges_with_the_10q_balance():
    from tests.test_edgar import _raw_with_history
    from due_diligence.tools.edgar import EdgarAdapter
    raw = _raw_with_history()
    plain = EdgarAdapter.parse_financials(raw)
    raw["ltm"] = _ltm_raw()
    r = EdgarAdapter.parse_financials(raw)
    assert r.ltm_status == "built" and r.ltm.period_end == date(2026, 10, 4)
    assert r.ltm.free_cash_flow.value == pytest.approx(r.ltm.operating_cash_flow.value - r.ltm.capex.value)
    # Puente: caja y deuda del 10-Q, con su fecha. ROIC / IC siguen en el balance anual (sin cambios).
    assert r.cash_and_equivalents.value == 694.7 and r.cash_and_equivalents.period == "2026-10-04"
    assert r.total_debt.value == 250.0 and r.total_debt.source == "10-Q"     # anual: 300 (distinto a propósito)
    assert r.roic_series == plain.roic_series and r.invested_capital == plain.invested_capital


def test_current_prefers_the_ltm_and_falls_back_to_the_latest_fiscal_year():
    from tests.test_edgar import _raw_with_history
    from due_diligence.tools.edgar import EdgarAdapter
    from due_diligence.utils.periods import current
    raw = _raw_with_history()
    assert current(EdgarAdapter.parse_financials(raw), "revenue").period == "FY2025"
    raw["ltm"] = _ltm_raw()
    fin = EdgarAdapter.parse_financials(raw)
    assert current(fin, "revenue").period == "LTM 2026-10-04"
    assert current(fin, "gross_profit") is None or current(fin, "gross_profit").period.startswith("FY")


def test_valuation_scales_with_ltm_revenue_and_capitalizes_from_the_10q_date():
    from due_diligence.agents.valuation import valuation_agent
    from due_diligence.schemas.reports import MarketReport
    from due_diligence.schemas.base import MetricValue
    from tests.test_series_windows import _ten_year_financials
    from due_diligence.tools.edgar import _parse_ltm
    fin = _ten_year_financials()
    raw = _ltm_raw()
    fin = fin.model_copy(update={"ltm": _parse_ltm(raw), "ltm_status": "built"})
    market = MarketReport(ticker="TEN", stub=False,
                          price_current=MetricValue(value=10.0, period="2026-12-11", source="Polygon"),
                          market_cap=MetricValue(value=400e6, period="2026-12-11", source="Polygon"))
    rep = valuation_agent({"ticker": "TEN", "financials": fin, "market": market,
                           "checkpoint2_user_input": {"valuation_date": "2026-12-11"}})["valuation"]
    note = rep.dcf_reliability_note or ""
    assert "from the LTM period end (2026-10-04)" in note        # 68 días, no desde el cierre del ejercicio
    assert "LTM revenue (to 2026-10-04)" in (rep.dcf_base_source or "")
    # La base es mediana de márgenes (anual) × ventas LTM: escala exactamente con las ventas.
    plain = valuation_agent({"ticker": "TEN", "financials": _ten_year_financials(), "market": market,
                             "checkpoint2_user_input": {"valuation_date": "2026-12-11"}})["valuation"]
    ratio = fin.ltm.revenue.value / fin.revenue[0].value
    assert rep.fcff_base.value == pytest.approx(plain.fcff_base.value * ratio, rel=1e-3)


def test_stale_annual_base_is_flagged_when_no_ltm_could_be_built():
    from due_diligence.agents.valuation import valuation_agent
    from due_diligence.schemas.reports import MarketReport
    from due_diligence.schemas.base import MetricValue
    from tests.test_series_windows import _ten_year_financials
    fin = _ten_year_financials().model_copy(update={"ltm_status": "unavailable: operating_income: x"})
    market = MarketReport(ticker="TEN", stub=False,
                          price_current=MetricValue(value=10.0, period="2026-12-11", source="Polygon"),
                          market_cap=MetricValue(value=400e6, period="2026-12-11", source="Polygon"))
    rep = valuation_agent({"ticker": "TEN", "financials": fin, "market": market,
                           "checkpoint2_user_input": {"valuation_date": "2026-12-11"}})["valuation"]
    assert "Stale annual base" in (rep.dcf_reliability_note or "")
    assert "operating_income" in rep.dcf_reliability_note


def test_valuation_base_row_says_which_period_scales_the_valuation():
    from due_diligence.agents.report_facts import valuation_base_row
    from due_diligence.tools.edgar import _parse_ltm
    from types import SimpleNamespace as NS
    assert valuation_base_row(NS(ltm=None, ltm_status="")) is None                 # raw anterior al LTM
    row = valuation_base_row(NS(ltm=_parse_ltm(_ltm_raw()), ltm_status="built"))
    assert row[0] == "Valuation base" and row[1].startswith("LTM to 2026-10-04")
    row = valuation_base_row(NS(ltm=None, ltm_status="unavailable: no prior-year comparative"))
    assert "no LTM: unavailable: no prior-year comparative" in row[1]


def test_an_annotated_reported_concept_is_still_extended():
    """VICR (EC-105): la fuente anual de ventas es "facts:Revenues (total line; …)", un concepto REPORTADO
    con una nota. Se extiende con el MISMO concepto del 10-Q; solo se rechazan valores derivados."""
    annual = _annual()
    annual["revenue"] = [{"value": 994.4, "period": "FY2025",
                          "source": "facts:Revenues (total line; RevenueFromContractWithCustomerExcludingAssessedTax "
                                    "differed -10%)"}]
    rows = _cgnx_rows() + _flows("Revenues", 900.0, 760.0)
    out = build_ltm(rows, annual=annual, fy_label="FY2025", fy_end=FY_END)
    assert out["status"] == "built"
    assert out["flows"]["revenue"]["value"] == pytest.approx(994.4 + 900.0 - 760.0)
    assert out["flows"]["revenue"]["source"].startswith("Revenues:")


# --------------------------------------------------------------------------- #
# Fixtures REALES (scripts/fetch_ltm_fixtures.py, 2026-12-12): las filas del último 10-Q y los valores anuales
# con los que fetch_raw llama a build_ltm. Valores fijados a mano desde las filas impresas en la verificación.
# --------------------------------------------------------------------------- #

def _replay(ticker: str) -> tuple[dict, dict]:
    import json
    from pathlib import Path
    data = json.loads((Path(__file__).parent / "fixtures" / f"{ticker}_ltm_inputs.json").read_text(encoding="utf-8"))
    out = build_ltm(data["rows"], annual=data["annual"], fy_label=data["fy_label"],
                    fy_end=date.fromisoformat(data["fy_end"]), impairments=data["impairments"],
                    impairment_average=data["impairment_average"])
    return data, out


def _fy(data: dict, key: str) -> float:
    return next(i["value"] for i in data["annual"][key] if i["period"] == data["fy_label"])


def test_real_cgnx_ltm_revenue_and_cash():
    data, out = _replay("cgnx")
    assert out["status"] == "built" and out["period_end"] == "2026-10-04" and out["span_days"] == 371
    assert out["flows"]["revenue"]["value"] == pytest.approx(_fy(data, "revenue") + 873.1e6 - 742.0e6, rel=1e-3)
    assert out["balance"]["cash_and_equivalents"]["value"] == pytest.approx(694.7e6, rel=1e-3)


def test_real_oc_ltm_ebit_is_normalized_for_the_2026_impairments():
    """Reportado 360 + 450 − 585 = 225 M$; deterioro LTM 1.174 + (366 + 77) − 780 = 837 M$; media 274 → 788 M$."""
    _, out = _replay("oc")
    assert out["flows"]["operating_income"]["value"] == pytest.approx(788e6, rel=2e-3)


def test_real_calm_ltm_after_a_single_quarter_captures_the_downturn():
    """CALM, primer trimestre del ejercicio: EBIT 350 + (−82,2) − 249,2 ≈ 19 M$ (caída del precio del huevo),
    con la normalización de deterioros (EC-114): + 0,05 M$ de deterioro LTM − 0,31 M$ de media anual = 18,53 M$."""
    _, out = _replay("calm")
    assert out["flows"]["operating_income"]["value"] == pytest.approx(18.53e6, rel=1e-3)
    assert out["period_end"] == "2026-08-29"


def test_real_acmr_ltm_bridge_reads_the_10q_minority_interest():
    _, out = _replay("acmr")
    assert out["status"] == "built"
    assert out["balance"]["minority_interest"]["value"] > 500e6     # 572 M$ en el 10-Q frente a 466 M$ del 10-K


# --------------------------------------------------------------------------- #
# Revisión final (fix pass)
# --------------------------------------------------------------------------- #

def test_magnitude_flows_take_the_magnitude_of_each_term_not_of_the_result():
    """I5: edgartools devuelve flujos con signo en el estado curado (capex −14) y en positivo en el 10-Q.
    |−14 + 6,9 − 6,1| = 13,2 es falso; lo correcto es 14 + 6,9 − 6,1 = 14,8."""
    annual = _annual()
    annual["capex"] = [{"value": -14.0, "period": "FY2025", "source": "PaymentsToAcquirePropertyPlantAndEquipment"}]
    out = build_ltm(_cgnx_rows(), annual=annual, fy_label="FY2025", fy_end=FY_END)
    assert out["flows"]["capex"]["value"] == pytest.approx(14.8)


def test_first_time_impairment_in_ltm_is_charged_like_the_annual_rule():
    """I7: sin deterioros en la ventana anual (media None), un deterioro de 100 en el YTD no se suma entero:
    se reparte como haría la regla anual (100 / N años de la ventana) y queda un flag con importes."""
    rows = _cgnx_rows() + _flows("GoodwillImpairmentLoss", 100.0, 0.0)
    out = build_ltm(rows, annual=_annual(), fy_label="FY2025", fy_end=FY_END,
                    impairments=[], impairment_average=None, window_years=4)
    # reportado 280,6 + 100 − 100/4 = 355,6 (no 380,6)
    assert out["flows"]["operating_income"]["value"] == pytest.approx(355.6)
    assert any("impairment" in f and "LTM" in f for f in out["flags"])


def test_ltm_impairment_term_is_never_negative():
    """I7: FY por componentes (50) y YTD anterior solo como agregado (80) → 50 + 0 − 80 < 0: se acota a 0."""
    rows = _cgnx_rows() + [_row("AssetImpairmentCharges", "2025-01-01", "2025-09-28", 80.0)]
    out = build_ltm(rows, annual=_annual(), fy_label="FY2025", fy_end=FY_END,
                    impairments=[{"value": 50.0, "period": "FY2025", "source": "GoodwillImpairmentLoss"}],
                    impairment_average=None, window_years=4)
    assert out["flows"]["operating_income"]["value"] >= 280.6 - 1e-9


def _fin_with_ltm(**ltm_update):
    from tests.test_series_windows import _ten_year_financials
    from due_diligence.tools.edgar import _parse_ltm
    ltm = _parse_ltm(_ltm_raw())
    if ltm_update:
        ltm = ltm.model_copy(update=ltm_update)
    return _ten_year_financials().model_copy(update={"ltm": ltm, "ltm_status": "built"})


def test_fcf_quality_check_never_mixes_fiscal_year_gross_profit_with_ltm_revenue():
    """I3: margen bruto = bruto / ventas del MISMO periodo. Sin bruto LTM, el control no usa el del ejercicio."""
    from due_diligence.agents.valuation import _extract_financial_inputs
    fin = _extract_financial_inputs(_fin_with_ltm(gross_profit=None))
    assert fin.revenue_latest == pytest.approx(fin_rev := _fin_with_ltm().ltm.revenue.value) and fin_rev > 0
    assert fin.gross_profit_latest is None


def test_scalar_inputs_use_the_ltm_ebit_net_income_and_fcf():
    """Huecos de test: EV/EBIT, P/E y EV/FCFF deben leer el LTM (si vuelven a series[0], esto falla)."""
    from due_diligence.agents.valuation import _extract_financial_inputs
    f = _fin_with_ltm()
    fin = _extract_financial_inputs(f)
    assert fin.ebit == f.ltm.operating_income.value
    assert fin.net_income == f.ltm.net_income.value
    assert fin.base_fcf == f.ltm.free_cash_flow.value


def test_short_history_base_is_scaled_to_ltm_revenue_not_labelled_ltm_on_fiscal_flows():
    """I6: con < 3 ejercicios la base es el FCFF del último año; con LTM se escala por sus ventas (margen del
    ejercicio × ventas LTM), coherente con la etiqueta y la capitalización desde el 10-Q."""
    from due_diligence.agents.valuation import _build_fcff
    f = _fin_with_ltm()
    two = f.model_copy(update={k: getattr(f, k)[:2] for k in (
        "revenue", "operating_cash_flow", "capex", "free_cash_flow", "interest_expense", "sbc",
        "interest_income", "operating_income", "net_income", "gross_profit")})
    latest, base, _, _, source = _build_fcff(two, 0.25)
    assert base == pytest.approx(latest.fcff / two.revenue[0].value * two.ltm.revenue.value)
    assert "LTM revenue" in source


def test_a_bridge_item_missing_in_the_10q_keeps_the_10k_value_with_a_flag():
    """I1: el 10-K tiene deuda (300) y el 10-Q no la etiqueta sin dimensiones → antes 0 en silencio (patrimonio
    sobrevalorado). Ahora el valor del 10-K, con aviso que lo dice."""
    from tests.test_edgar import _raw_with_history
    from due_diligence.tools.edgar import EdgarAdapter
    raw = _raw_with_history()
    raw["ltm"] = build_ltm(_cgnx_rows(), annual=_annual(), fy_label="FY2025", fy_end=FY_END)   # sin deuda
    r = EdgarAdapter.parse_financials(raw)
    assert r.total_debt.value == 300.0
    assert r.cash_and_equivalents.value == 694.7                                # la caja sí es la del 10-Q
    assert any("not in the 10-Q" in f and "long_term_debt" in f for f in r.data_quality_flags)


def test_subject_fcf_yield_uses_the_same_base_as_the_peers():
    """I2: los comparables usan FCF LTM (`current`); el sujeto también, en la fila de rendimiento FCF."""
    from due_diligence.agents.report_facts import relative_section
    from due_diligence.schemas.base import MetricValue
    from due_diligence.schemas.reports import MarketReport, PeerValuation
    f = _fin_with_ltm()
    market = MarketReport(ticker="TEN", stub=False,
                          market_cap=MetricValue(value=1000.0, period="2026-12-11", source="Polygon"))
    state = {"financials": f, "market": market,
             "peer_valuations": [PeerValuation(ticker="P", roic=0.1, period="FY2025", fcf_yield_pct=5.0)]}
    rows = dict(relative_section(state).rows)
    assert rows["FCF yield vs peer median"].startswith(f"{f.ltm.free_cash_flow.value / 1000.0 * 100:.1f}%")


def test_expert_context_shows_the_ltm_lines_and_dates_the_balance():
    """I4: con múltiplos LTM, el Expert debe ver el EBIT LTM (no solo el del ejercicio), la fecha del balance
    y no un aviso de "datos de hace N días" que ya no describe la base de valoración."""
    from due_diligence.agents.value_expert import _format_context
    f = _fin_with_ltm().model_copy(update={"as_of_date": date(2025, 1, 1)})   # 10-K "viejo"
    ctx = _format_context({"ticker": "TEN", "financials": f})
    assert "LTM to 2026-10-04" in ctx and "Operating Income (EBIT), LTM" in ctx
    assert "Total Debt: " in ctx and f"({f.total_debt.period})" in ctx
    assert "DATA STALENESS WARNING" not in ctx


def test_critic_dates_the_net_claims():
    from due_diligence.agents.critic import _build_critic_prompt
    f = _fin_with_ltm()
    ctx = _build_critic_prompt({"ticker": "TEN", "financials": f})
    assert f"as of {f.cash_and_equivalents.period}" in ctx


def test_peer_multiples_use_the_peer_ltm():
    """Hueco de test: un comparable con LTM se mide con su EBIT LTM (como el sujeto)."""
    from unittest.mock import MagicMock, patch
    from due_diligence.agents.peers import _build_peer_valuations
    f = _fin_with_ltm()
    rep = MagicMock(ltm=f.ltm, ticker="PEER", stub=False, roic_series=f.roic_series[:1] or [MagicMock(value=0.1, period="FY2025")],
                    operating_income=f.operating_income, free_cash_flow=f.free_cash_flow,
                    total_debt=f.total_debt, cash_and_equivalents=f.cash_and_equivalents,
                    short_term_investments=None, long_term_investments=None, minority_interest=None,
                    preferred_stock=None, equity_method_investments=None)
    with patch("due_diligence.agents.peers.PolygonAdapter.fetch_market_cap", return_value=10_000.0):
        pv = _build_peer_valuations([rep])[0]
    ev = 10_000.0 + f.total_debt.value - f.cash_and_equivalents.value
    assert pv.ev_ebit == pytest.approx(ev / f.ltm.operating_income.value, rel=1e-2)


def test_wacc_coverage_uses_ltm_ebit_and_interest():
    from due_diligence.agents.valuation import suggest_wacc
    from due_diligence.schemas.base import MetricValue
    f = _fin_with_ltm(interest_expense=MetricValue(value=1.0, unit="USD", period="LTM 2026-10-04", source="x"))
    w = suggest_wacc(f, 1e4)
    cov = f.ltm.operating_income.value / 1.0
    assert f"coverage {cov:.1f}x" in w.cost_of_debt_source


def test_epv_and_scenarios_scale_with_ltm_revenue():
    from due_diligence.agents.valuation import _normalized_ebit, _dcf_scenarios
    from tests.test_series_windows import _ten_year_financials
    plain, f = _ten_year_financials(), _fin_with_ltm()
    ratio = f.ltm.revenue.value / f.revenue[0].value
    assert _normalized_ebit(f, None)[0] == pytest.approx(_normalized_ebit(plain, None)[0] * ratio)
    seen = []
    _dcf_scenarios([0.1, 0.12, 0.14], f.revenue, latest_revenue=f.ltm.revenue.value, g_base=0.05,
                   cyclical=False, value_fn=lambda fcf, g, scale: (seen.append(fcf), (1.0, 0.0))[1])
    assert seen[1] == pytest.approx(0.12 * f.ltm.revenue.value)
