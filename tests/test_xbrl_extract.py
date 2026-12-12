"""
Tests de xbrl_extract — la lógica pura de extracción XBRL (sin red).

Qué cubren: etiquetas FY (misma regla que edgartools), selección de periodo exacto
(EC-78), raw facts emparejados por period_end, invariante 10-K == última columna
(EC-87), resolución de deuda/caja/identidades (EC-80/81), huecos y trimestres
(EC-84/88), extracciones FCFF y tipo impositivo canónico.
Todo con DataFrames sintéticos que imitan MultiPeriodStatement.to_dataframe().
"""
import math
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from due_diligence.tools import xbrl_extract as xe

NaN = math.nan


def make_df(rows: dict[str, dict[str, float]]) -> pd.DataFrame:
    """DataFrame con la forma de MultiPeriodStatement.to_dataframe() (edgartools 5.30):
    índice = concepto sin prefijo, columnas metadata + 'FY YYYY'."""
    df = pd.DataFrame.from_dict(rows, orient="index")
    df.index.name = "concept"
    df.insert(0, "label", df.index)
    df.insert(1, "is_total", False)
    return df


class FakeFacts:
    """FactsLookup en memoria: {(concepto, 'FY2025'): valor}."""

    def __init__(self, data: dict[tuple[str, str], float] | None = None):
        self.data = data or {}
        self.calls: list[tuple[str, str]] = []

    def annual_value(self, concept: str, period: str) -> float | None:
        self.calls.append((concept, period))
        return self.data.get((concept, period))


# --------------------------------------------------------------------------- #
# Task 5 — etiquetas FY, periodo exacto, facts por period_end, build_raw
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("end,label", [
    (date(2025, 9, 27), "FY2025"),   # AAPL
    (date(2026, 1, 31), "FY2026"),   # BBW: cierre 31-ene (no 'early January')
    (date(2023, 1, 1), "FY2022"),    # 52/53 semanas: early-January → año anterior
])
def test_fy_label_from_period_end_mirrors_edgartools(end, label):
    assert xe.fy_label_from_period_end(end) == label


def test_fy_columns_numeric_desc_ignores_metadata():
    df = make_df({"Revenues": {"FY 2023": 1.0, "FY 2025": 3.0, "FY 2024": 2.0}})
    assert xe.fy_columns(df) == ["FY 2025", "FY 2024", "FY 2023"]


def test_annual_series_skips_nan_and_carries_true_labels_and_source():
    df = make_df({"Revenues": {"FY 2025": 10.0, "FY 2024": NaN, "FY 2023": 8.0}})
    out = xe.annual_series(df, ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues"))
    assert out == [
        {"value": 10.0, "period": "FY2025", "source": "Revenues"},
        {"value": 8.0, "period": "FY2023", "source": "Revenues"},
    ]


def test_point_value_respects_period_instead_of_returning_stale_year():
    # Bug viejo: _get_point devolvía 5.0 (FY2024) etiquetado como FY2025.
    df = make_df({"Assets": {"FY 2025": NaN, "FY 2024": 5.0}})
    assert xe.point_value(df, ("Assets",), "FY2025") is None


def test_point_value_falls_back_to_raw_facts_with_provenance():
    df = make_df({"Assets": {"FY 2025": NaN}})
    facts = FakeFacts({("Assets", "FY2025"): 7.0})
    assert xe.point_value(df, ("Assets",), "FY2025", facts) == {
        "value": 7.0, "period": "FY2025", "source": "facts:Assets"}


def test_edgar_facts_lookup_matches_by_period_end_not_fiscal_year():
    f = lambda **kw: SimpleNamespace(**{"dimensions": None, "fiscal_period": "FY",  # noqa: E731
                                         "form_type": "10-K", "period_start": None, **kw})
    raw = SimpleNamespace(get_all_facts=lambda: [
        f(concept="us-gaap:Assets", numeric_value=1.0, period_end=date(2024, 9, 28),
          fiscal_year=2025, filing_date=date(2025, 10, 31)),
        f(concept="us-gaap:Assets", numeric_value=2.0, period_end=date(2025, 9, 27),
          fiscal_year=2025, filing_date=date(2025, 10, 31)),
        f(concept="us-gaap:Revenues", numeric_value=9.0, period_end=date(2025, 9, 27),
          period_start=date(2025, 6, 29), fiscal_year=2025, filing_date=date(2025, 10, 31)),
    ])
    lk = xe.EdgarFactsLookup(raw)
    assert lk.annual_value("Assets", "FY2024") == 1.0
    assert lk.annual_value("Assets", "FY2025") == 2.0
    assert lk.annual_value("Revenues", "FY2025") is None   # duración 90d ≠ anual


# --------------------------------------------------------------------------- #
# F0 — minoristas con cierre ene/feb: edgartools pierde el último ejercicio (EC-100)
# --------------------------------------------------------------------------- #

def _hd_like_facts(overrides=None):
    """Facts por period_end de un minorista HD-like: el FY2026 existe en raw facts."""
    data = {("Revenues", "FY2026"): 164.0, ("OperatingIncomeLoss", "FY2026"): 21.0,
            ("NetIncomeLoss", "FY2026"): 14.0, ("Assets", "FY2026"): 520.0,
            ("LiabilitiesAndStockholdersEquity", "FY2026"): 520.0,
            ("CashAndCashEquivalentsAtCarryingValue", "FY2026"): 55.0,
            ("StockholdersEquity", "FY2026"): 210.0,
            ("NetCashProvidedByUsedInOperatingActivities", "FY2026"): 33.0,
            ("Revenues", "FY2025"): 100.0}
    data.update(overrides or {})
    return FakeFacts(data)


def test_build_raw_restores_latest_fy_column_lost_by_edgartools():
    """HD real: 10-K con cierre 2026-02-01 pero los estados acaban en FY2025 (colisión de
    etiquetas en edgartools). La columna FY2026 se reconstruye desde raw facts por period_end."""
    inc, bs, cf = _min_frames()   # columnas FY2025, FY2024
    raw = xe.build_raw(ticker="hd", cik="1", period_end=date(2026, 2, 1), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=_hd_like_facts(), shares_outstanding=10.0)
    assert raw["source_filing"] == "10-K FY2026"
    assert [(i["period"], i["value"]) for i in raw["annual"]["revenue"]][:2] == [
        ("FY2026", 164.0), ("FY2025", 100.0)]
    assert raw["annual"]["operating_income"][0] == {"value": 21.0, "period": "FY2026",
                                                    "source": "OperatingIncomeLoss"}
    assert raw["balance_sheet"]["total_assets"]["value"] == 520.0
    # Procedencia: queda constancia de que la columna no vino de la vista curada.
    assert any("FY2026" in f and "raw facts" in f for f in raw["data_quality_flags"])


def test_build_raw_restore_requires_previous_column_to_match_facts():
    """Si la columna FY2025 de los estados no coincide con el FY2025 de raw facts, la colisión
    pudo dejar datos de otro año bajo esa etiqueta → no se adivina, se falla."""
    inc, bs, cf = _min_frames()
    with pytest.raises(xe.DataUnavailableError, match="misalignment"):
        xe.build_raw(ticker="hd", cik="1", period_end=date(2026, 2, 1), inc_df=inc, bs_df=bs,
                     cf_df=cf, facts=_hd_like_facts({("Revenues", "FY2025"): 164.0}),
                     shares_outstanding=10.0)


def test_build_raw_does_not_restore_when_more_than_one_year_missing():
    inc, bs, cf = _min_frames(("FY 2024", "FY 2023"))
    with pytest.raises(xe.DataUnavailableError, match="misalignment"):
        xe.build_raw(ticker="hd", cik="1", period_end=date(2026, 2, 1), inc_df=inc, bs_df=bs,
                     cf_df=cf, facts=_hd_like_facts(), shares_outstanding=10.0)


def test_build_raw_does_not_restore_without_latest_revenue_in_facts():
    inc, bs, cf = _min_frames()
    with pytest.raises(xe.DataUnavailableError, match="misalignment"):
        xe.build_raw(ticker="hd", cik="1", period_end=date(2026, 2, 1), inc_df=inc, bs_df=bs,
                     cf_df=cf, facts=_hd_like_facts({("Revenues", "FY2026"): None}),
                     shares_outstanding=10.0)


def _min_frames(label_cols=("FY 2025", "FY 2024")):
    inc = make_df({"Revenues": {c: 100.0 for c in label_cols},
                   "OperatingIncomeLoss": {c: 20.0 for c in label_cols},
                   "NetIncomeLoss": {c: 15.0 for c in label_cols}})
    bs = make_df({"Assets": {c: 500.0 for c in label_cols},
                  "LiabilitiesAndStockholdersEquity": {c: 500.0 for c in label_cols},
                  "CashAndCashEquivalentsAtCarryingValue": {c: 50.0 for c in label_cols},
                  "StockholdersEquity": {c: 200.0 for c in label_cols}})
    cf = make_df({"NetCashProvidedByUsedInOperatingActivities": {c: 30.0 for c in label_cols}})
    return inc, bs, cf


def test_build_raw_labels_from_10k_period_end():
    inc, bs, cf = _min_frames()
    raw = xe.build_raw(ticker="x", cik="0000000001", period_end=date(2025, 9, 27),
                       inc_df=inc, bs_df=bs, cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    assert raw["source_filing"] == "10-K FY2025"
    assert raw["balance_sheet"]["total_assets"]["period"] == "FY2025"
    assert raw["annual"]["revenue"][0]["period"] == "FY2025"


def test_build_raw_fails_loud_when_statements_latest_column_differs_from_10k():
    inc, bs, cf = _min_frames(("FY 2024", "FY 2023"))
    with pytest.raises(xe.DataUnavailableError, match="FY2025"):
        xe.build_raw(ticker="x", cik="1", period_end=date(2025, 9, 27), inc_df=inc,
                     bs_df=bs, cf_df=cf, facts=FakeFacts(), shares_outstanding=None)


# --------------------------------------------------------------------------- #
# Tipo impositivo canónico (ruling R1: nace en T5; tests de T9/T10)
# --------------------------------------------------------------------------- #

def test_effective_tax_rate_per_year_rules():
    assert xe.effective_tax_rate(21.0, 100.0) == 0.21
    assert xe.effective_tax_rate(80.0, 100.0) == 0.5        # clamp
    assert xe.effective_tax_rate(5.0, -10.0) == 0.25        # pretax <= 0 → default
    assert xe.effective_tax_rate(None, 100.0) == 0.25
    assert xe.effective_tax_rate(-24.0, 94.6) == 0.25    # EC-113: beneficio fiscal (VICR FY2025) → default, no 0 %


def test_effective_tax_rate_multi_aggregates_three_years():
    # Σtax/Σpretax = (40+15+30)/(200+150+100) = 85/450 = 0.1889 — suaviza un año con crédito fiscal
    assert xe.effective_tax_rate_multi([40.0, 15.0, 30.0], [200.0, 150.0, 100.0]) == pytest.approx(85 / 450)


def test_effective_tax_rate_multi_prdo_like_interest_income_not_a_tax():
    # EBIT 120, intereses cobrados 31.5 → pretax 151.5, tax 37.875: t = 0.25 (la fórmula NI/EBIT daría 5 %)
    assert xe.effective_tax_rate_multi([37.875], [151.5]) == pytest.approx(0.25)


def test_effective_tax_rate_multi_defaults_and_clamp():
    assert xe.effective_tax_rate_multi([], []) == pytest.approx(0.25)
    assert xe.effective_tax_rate_multi([10.0], [-5.0]) == pytest.approx(0.25)     # pretax ≤ 0 → default
    assert xe.effective_tax_rate_multi([80.0], [100.0]) == pytest.approx(0.5)     # clamp


# --------------------------------------------------------------------------- #
# Task 6 — deuda sin doble conteo, caja con fallback, identidades contables
# --------------------------------------------------------------------------- #

def _lookup(values: dict[str, float]):
    """Simula point_value: primer concepto de la tupla presente en `values`."""
    def get(concepts):
        for c in concepts:
            if c in values:
                return {"value": values[c], "period": "FY2025", "source": c}
        return None
    return get


def test_debt_aapl_like_no_double_count_and_commercial_paper_counted():
    d = xe.resolve_debt(_lookup({"LongTermDebt": 90.0, "LongTermDebtNoncurrent": 78.0,
                                 "LongTermDebtCurrent": 12.0, "CommercialPaper": 8.0}), "FY2025")
    assert d["long_term_debt"]["value"] == 78.0
    assert d["short_term_debt"]["value"] == 20.0          # 12 current LTD + 8 CP
    assert d["flags"] == []                                 # 90 == 78 + 12


def test_debt_total_including_current_is_split_not_added():
    d = xe.resolve_debt(_lookup({"LongTermDebt": 100.0, "LongTermDebtCurrent": 10.0}), "FY2025")
    assert d["long_term_debt"] == {"value": 90.0, "period": "FY2025",
                                   "source": "derived:LongTermDebt-LongTermDebtCurrent"}
    assert d["short_term_debt"]["value"] == 10.0


def test_debt_current_total_wins_over_components():
    d = xe.resolve_debt(_lookup({"DebtCurrent": 15.0, "LongTermDebtCurrent": 10.0,
                                 "ShortTermBorrowings": 5.0}), "FY2025")
    assert d["short_term_debt"] == {"value": 15.0, "period": "FY2025", "source": "DebtCurrent"}


def test_debt_inconsistent_components_flagged():
    d = xe.resolve_debt(_lookup({"LongTermDebt": 120.0, "LongTermDebtNoncurrent": 78.0,
                                 "LongTermDebtCurrent": 12.0}), "FY2025")
    assert any("LongTermDebt" in f for f in d["flags"])


def test_debt_longtermdebt_plus_debtcurrent_without_current_ltd_not_double_counted():
    # LTD 100 (incluye 10 corriente), DebtCurrent 15 (= 10 corriente + 5 CP): total debe ser 105, no 115
    d = xe.resolve_debt(_lookup({"LongTermDebt": 100.0, "DebtCurrent": 15.0, "CommercialPaper": 5.0}), "FY2025")
    assert d["long_term_debt"]["value"] == 90.0 and d["short_term_debt"]["value"] == 15.0
    assert any("inferred from DebtCurrent" in f for f in d["flags"])


def test_finance_leases_added_only_when_debt_concept_excludes_them():
    plain = xe.resolve_debt(_lookup({"LongTermDebtNoncurrent": 50.0, "FinanceLeaseLiability": 4.0}), "FY2025")
    assert plain["finance_leases"]["value"] == 4.0
    bundled = xe.resolve_debt(_lookup({"LongTermDebtAndCapitalLeaseObligations": 50.0,
                                       "FinanceLeaseLiability": 4.0}), "FY2025")
    assert bundled["finance_leases"]["value"] == 0.0       # already inside the debt concept


def test_cash_falls_back_to_restricted_and_flags_it():
    c = xe.resolve_cash(_lookup({"CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": 9.0}),
                        "FY2025", "X")
    assert c["value"] == 9.0 and "Restricted" in c["source"]


def test_cash_missing_fails_loud():
    with pytest.raises(xe.DataUnavailableError, match="cash"):
        xe.resolve_cash(_lookup({}), "FY2025", "X")


def test_balance_identity_raises_on_assets_vs_l_and_e_mismatch():
    with pytest.raises(xe.DataUnavailableError, match="identity"):
        xe.balance_identity_flags(_lookup({"Assets": 100.0, "LiabilitiesAndStockholdersEquity": 80.0}),
                                  "FY2025", "X")


def test_balance_identity_flags_liabilities_plus_equity_gap():
    flags = xe.balance_identity_flags(_lookup({"Assets": 100.0, "LiabilitiesAndStockholdersEquity": 100.0,
                                               "Liabilities": 60.0, "StockholdersEquity": 30.0}), "FY2025", "X")
    assert flags and "Liabilities+Equity" in flags[0]


def test_build_raw_emits_resolved_debt_sti_and_flags():
    """Integración build_raw ← resolve_debt/resolve_cash: STI propio, deuda sin doble conteo."""
    inc, bs, cf = _min_frames()
    bs.loc["LongTermDebt"] = ["d", False, 90.0, 80.0]
    bs.loc["LongTermDebtNoncurrent"] = ["d", False, 78.0, 70.0]
    bs.loc["LongTermDebtCurrent"] = ["d", False, 12.0, 10.0]
    bs.loc["ShortTermInvestments"] = ["s", False, 40.0, 30.0]
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 9, 27), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    b = raw["balance_sheet"]
    assert b["long_term_debt"]["value"] == 78.0 and b["short_term_debt"]["value"] == 12.0
    assert b["cash_and_equivalents"]["value"] == 50.0
    assert b["short_term_investments"] == {"value": 40.0, "period": "FY2025", "source": "ShortTermInvestments"}
    assert raw["data_quality_flags"] == []


def test_build_raw_missing_cash_fails_loud():
    inc, bs, cf = _min_frames()
    bs = bs.drop(index="CashAndCashEquivalentsAtCarryingValue")
    with pytest.raises(xe.DataUnavailableError, match="cash"):
        xe.build_raw(ticker="x", cik="1", period_end=date(2025, 9, 27), inc_df=inc, bs_df=bs,
                     cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)


# --------------------------------------------------------------------------- #
# Task 7 — huecos de años y snapshot trimestral real
# --------------------------------------------------------------------------- #

def test_backfill_gaps_fills_interior_year_from_facts_with_provenance():
    s = [{"value": 529.8, "period": "FY2026", "source": "Revenues"},
         {"value": 467.9, "period": "FY2024", "source": "Revenues"}]
    out = xe.backfill_gaps(s, FakeFacts({("Revenues", "FY2025"): 496.0}))
    assert [i["period"] for i in out] == ["FY2026", "FY2025", "FY2024"]
    assert out[1]["source"] == "facts:Revenues"


def test_backfill_gaps_never_extrapolates_or_touches_derived_series():
    facts = FakeFacts({("Revenues", "FY2027"): 1.0, ("Revenues", "FY2023"): 1.0})
    s = [{"value": 2.0, "period": "FY2026", "source": "Revenues"},
         {"value": 1.5, "period": "FY2024", "source": "Revenues"}]
    assert [i["period"] for i in xe.backfill_gaps(s, facts)] == ["FY2026", "FY2024"]
    derived = [{"value": 2.0, "period": "FY2026", "source": "derived:GrossProfit-SGA"},
               {"value": 1.5, "period": "FY2024", "source": "derived:GrossProfit-SGA"}]
    assert xe.backfill_gaps(derived, facts) == derived


def test_latest_quarter_column_parses_xbrl_and_facts_formats():
    cols = ["concept", "label", "2025-03-29 (Q2)", "2025-06-28 (Q3)", "2025-06-28 (YTD)"]
    assert xe.latest_quarter_column(cols) == "2025-06-28 (Q3)"
    assert xe.latest_quarter_column(["Q4 2025", "Q1 2026"]) == "Q1 2026"  # bug string-sort


def test_quarter_value_reads_concept_column_with_prefix():
    df = pd.DataFrame({"concept": ["us-gaap_Revenues", "us-gaap_OperatingIncomeLoss"],
                       "label": ["Revenue", "OpInc"], "2025-06-28 (Q3)": [94.0, 28.0]})
    assert xe.quarter_value(df, ("Revenues",), "2025-06-28 (Q3)") == 94.0


def test_build_raw_backfills_interior_gap_in_annual_series():
    """BBW-like: la vista curada omite FY2024; build_raw lo rellena desde raw facts (EC-88)."""
    cols = ("FY 2025", "FY 2024", "FY 2023")
    inc, bs, cf = _min_frames(cols)
    inc.loc["Revenues", "FY 2024"] = NaN
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts({("Revenues", "FY2024"): 95.0}), shares_outstanding=1.0)
    assert [(i["period"], i["source"]) for i in raw["annual"]["revenue"]] == [
        ("FY2025", "Revenues"), ("FY2024", "facts:Revenues"), ("FY2023", "Revenues")]


# --------------------------------------------------------------------------- #
# Task 8 — extracciones nuevas para FCFF (consumidas por el Bloque C)
# --------------------------------------------------------------------------- #

def test_extract_annual_prefers_curated_then_facts_on_revenue_labels():
    inc = make_df({"Revenues": {"FY 2025": 100.0, "FY 2024": 90.0}})
    cf = make_df({"ShareBasedCompensation": {"FY 2025": 5.0, "FY 2024": 4.0}})
    facts = FakeFacts({("InterestExpense", "FY2025"): 2.0, ("InterestExpense", "FY2024"): 1.5})
    labels = ["FY2025", "FY2024"]
    assert xe.extract_annual(xe.SBC, (inc, cf), facts, labels)[0] == {
        "value": 5.0, "period": "FY2025", "source": "ShareBasedCompensation"}
    ie = xe.extract_annual(xe.INTEREST_EXPENSE, (inc, cf), facts, labels)
    assert [(i["period"], i["source"]) for i in ie] == [("FY2025", "facts:InterestExpense"),
                                                         ("FY2024", "facts:InterestExpense")]


def test_build_raw_emits_fcff_inputs_and_memo_items():
    inc, bs, cf = _min_frames()
    inc.loc["WeightedAverageNumberOfDilutedSharesOutstanding"] = ["w", False, 10.4, 10.6]
    inc.loc["WeightedAverageNumberOfSharesOutstandingBasic"] = ["w", False, 10.0, 10.2]
    bs.loc["OperatingLeaseLiability"] = ["l", False, 30.0, 28.0]
    raw = xe.build_raw(ticker="abc", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts({("InvestmentIncomeInterest", "FY2025"): 1.2}),
                       shares_outstanding=10.0)
    assert raw["annual"]["diluted_shares"][0]["value"] == 10.4
    assert raw["annual"]["basic_shares_weighted"][0]["value"] == 10.0
    assert raw["annual"]["interest_income"][0]["source"] == "facts:InvestmentIncomeInterest"
    assert raw["balance_sheet"]["operating_lease_liabilities"]["value"] == 30.0


def test_build_raw_operating_lease_sums_components_and_new_memo_items():
    """Sin OperatingLeaseLiability total: noncurrent + current; ROU, participaciones, leasing principal."""
    inc, bs, cf = _min_frames()
    bs.loc["OperatingLeaseLiabilityNoncurrent"] = ["l", False, 25.0, 20.0]
    bs.loc["OperatingLeaseLiabilityCurrent"] = ["l", False, 5.0, 4.0]
    bs.loc["OperatingLeaseRightOfUseAsset"] = ["r", False, 29.0, 23.0]
    bs.loc["EquityMethodInvestments"] = ["e", False, 7.0, 6.0]
    cf.loc["FinanceLeasePrincipalPayments"] = ["f", False, 3.0, 2.0]
    raw = xe.build_raw(ticker="abc", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    b = raw["balance_sheet"]
    assert b["operating_lease_liabilities"]["value"] == 30.0
    assert b["operating_lease_liabilities"]["source"].startswith("derived:")
    assert b["operating_rou_asset"]["value"] == 29.0
    assert b["equity_method_investments"]["value"] == 7.0
    assert b["minority_interest"] is None and b["preferred_stock"] is None
    assert raw["annual"]["finance_lease_principal_payments"][0]["value"] == 3.0


# --------------------------------------------------------------------------- #
# Task 9 — balance_history por año (base del IC por año y de suggest_wacc)
# --------------------------------------------------------------------------- #

def test_build_raw_emits_balance_history_per_fy_column():
    inc, bs, cf = _min_frames()
    bs.loc["LongTermDebtNoncurrent"] = ["d", False, 78.0, 70.0]
    bs.loc["ShortTermInvestments"] = ["s", False, 40.0, 30.0]
    bs.loc["LiabilitiesCurrent"] = ["c", False, 60.0, 55.0]
    bs.loc["OperatingLeaseRightOfUseAsset"] = ["r", False, 9.0, 8.0]
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 9, 27), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    h = raw["balance_history"]
    assert [y["period"] for y in h] == ["FY2025", "FY2024"]
    assert h[1] == {"period": "FY2024", "total_assets": 500.0, "stockholders_equity": 200.0,
                    "total_debt": 70.0, "short_term_debt": 0.0, "cash": 50.0,
                    "short_term_investments": 30.0, "current_liabilities": 55.0,
                    "operating_rou_asset": 8.0, "long_term_investments": None,
                    # A2 (ADR-043): insumos de los scores; ausentes en este balance mínimo → None
                    "current_assets": None, "retained_earnings": None, "ppe_net": None, "receivables": None}



# ── H1 integración (verificación en vivo, PRDO): concepto antiguo no puede "ganar" a años recientes ──
def test_merge_annual_takes_first_concept_with_data_per_year_not_first_concept_overall():
    """PRDO real: PaymentsToAcquirePropertyPlantAndEquipment solo tiene FY2016 en la vista curada y
    el capex reciente está en PaymentsForCapitalImprovements (solo en facts). Antes ganaba el concepto
    viejo y el FCF quedaba anclado a FY2016 (EC-90)."""
    cf = make_df({"PaymentsToAcquirePropertyPlantAndEquipment": {"FY 2025": NaN, "FY 2024": NaN, "FY 2016": 4.1}})
    facts = FakeFacts({("PaymentsForCapitalImprovements", "FY2025"): 8.6,
                       ("PaymentsForCapitalImprovements", "FY2024"): 4.6})
    out = xe.merge_annual(xe.CAPEX_CONCEPTS, (cf,), facts, ["FY2025", "FY2024", "FY2016"])
    assert out == [
        {"value": 8.6, "period": "FY2025", "source": "facts:PaymentsForCapitalImprovements"},
        {"value": 4.6, "period": "FY2024", "source": "facts:PaymentsForCapitalImprovements"},
        {"value": 4.1, "period": "FY2016", "source": "PaymentsToAcquirePropertyPlantAndEquipment"},
    ]


def test_merge_annual_prefers_curated_then_chain_order_then_facts():
    inc = make_df({"Revenues": {"FY 2025": 100.0, "FY 2024": NaN},
                   "RevenueFromContractWithCustomerExcludingAssessedTax": {"FY 2025": 99.0, "FY 2024": 90.0}})
    out = xe.merge_annual(("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues"), (inc,),
                          FakeFacts(), ["FY2025", "FY2024"])
    assert [(i["period"], i["value"], i["source"]) for i in out] == [
        ("FY2025", 99.0, "RevenueFromContractWithCustomerExcludingAssessedTax"),
        ("FY2024", 90.0, "RevenueFromContractWithCustomerExcludingAssessedTax")]


def test_build_raw_capex_uses_recent_concept_from_facts():
    inc, bs, cf = _min_frames()
    cf.loc["PaymentsToAcquirePropertyPlantAndEquipment"] = ["capex", False] + [float("nan")] * (len(cf.columns) - 2)
    facts = FakeFacts({("PaymentsForCapitalImprovements", "FY2025"): 3.0,
                       ("PaymentsForCapitalImprovements", "FY2024"): 2.0})
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 9, 27), inc_df=inc, bs_df=bs, cf_df=cf,
                       facts=facts, shares_outstanding=10.0)
    assert raw["annual"]["capex"][0] == {"value": 3.0, "period": "FY2025", "source": "facts:PaymentsForCapitalImprovements"}



def test_build_raw_cash_flow_series_include_backfilled_revenue_years():
    """BBW real: FY2025 falta en la vista curada pero existe en facts. El revenue se rellenaba
    (backfill) pero la rejilla de etiquetas de OCF/capex se tomaba ANTES del relleno, así que
    OCF/capex/FCF seguían sin FY2025 (EC-88 incompleto)."""
    inc, bs, cf = _min_frames(("FY 2026", "FY 2024", "FY 2023"))
    facts = FakeFacts({("Revenues", "FY2025"): 95.0,
                       ("NetCashProvidedByUsedInOperatingActivities", "FY2025"): 28.0})
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2026, 1, 31), inc_df=inc, bs_df=bs, cf_df=cf,
                       facts=facts, shares_outstanding=10.0)
    assert [i["period"] for i in raw["annual"]["revenue"]] == ["FY2026", "FY2025", "FY2024", "FY2023"]
    ocf = {i["period"]: i for i in raw["annual"]["operating_cash_flow"]}
    assert ocf["FY2025"] == {"value": 28.0, "period": "FY2025",
                             "source": "facts:NetCashProvidedByUsedInOperatingActivities"}



def test_balance_history_covers_backfilled_years_from_facts():
    """BBW real: balance_history no tenía FY2025 (solo recorría columnas curadas). Debe usar la
    misma rejilla de años que las series de resultados, con fallback a facts (EC-88)."""
    inc, bs, cf = _min_frames(("FY 2026", "FY 2024"))
    facts = FakeFacts({("Revenues", "FY2025"): 95.0, ("Assets", "FY2025"): 480.0,
                       ("StockholdersEquity", "FY2025"): 190.0,
                       ("CashAndCashEquivalentsAtCarryingValue", "FY2025"): 40.0})
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2026, 1, 31), inc_df=inc, bs_df=bs, cf_df=cf,
                       facts=facts, shares_outstanding=10.0)
    hist = {h["period"]: h for h in raw["balance_history"]}
    assert list(hist) == ["FY2026", "FY2025", "FY2024"]
    assert hist["FY2025"]["total_assets"] == 480.0 and hist["FY2025"]["cash"] == 40.0


# --------------------------------------------------------------------------- #
# F0 — acciones desde el último 10-K, multiclase incluidas (EC-101)
# --------------------------------------------------------------------------- #

A, B, C = "us-gaap:CommonClassAMember", "us-gaap:CommonClassBMember", "us-gaap:CommonClassCMember"


def test_filing_shares_single_class_uses_cover():
    out = xe.resolve_filing_shares(cover=[(15.0e9, None)], diluted=[(15.2e9, None)])
    assert out == {"shares_outstanding": 15.0e9, "as_converted_diluted": None, "flag": None}


def test_filing_shares_visa_like_uses_as_converted_class_a_diluted():
    """V real (10-K FY2025): portada por clase (A 1.688 M, B1 4,8 M, B2 120 M, C 8,9 M) y diluidas
    solo por clase; la de la clase A (1.966 M) es la 'as-converted' (incluye B y C convertidas)."""
    out = xe.resolve_filing_shares(
        cover=[(1_687.6e6, A), (4.8e6, "v:CommonClassB1Member"), (120.3e6, "v:CommonClassB2Member"),
               (8.9e6, C)],
        diluted=[(1_966e6, A), (5e6, "v:CommonClassB1Member"), (120e6, "v:CommonClassB2Member"),
                 (9e6, C)])
    assert out["shares_outstanding"] is None
    assert out["as_converted_diluted"] == 1_966e6
    assert "4 classes" in out["flag"] and "as-converted" in out["flag"]


def test_filing_shares_googl_like_prefers_total_diluted_over_per_class():
    """GOOGL: diluidas totales sin dimensión + por clase (cada una solo su clase, < suma)."""
    out = xe.resolve_filing_shares(
        cover=[(5_822e6, A), (837e6, B), (5_438e6, "goog:CapitalClassCMember")],
        diluted=[(12_230e6, None), (6_671e6, A), (849e6, B), (5_559e6, "goog:CapitalClassCMember")])
    assert out["as_converted_diluted"] == 12_230e6 and out["shares_outstanding"] is None


def test_filing_shares_multiclass_without_as_converted_sums_cover_with_flag():
    out = xe.resolve_filing_shares(cover=[(80e6, A), (20e6, B)], diluted=[(50e6, A)])
    assert out["shares_outstanding"] == 100e6 and out["as_converted_diluted"] is None
    assert "conversion ratios not applied" in out["flag"]


def test_filing_shares_nothing_reported():
    assert xe.resolve_filing_shares(cover=[], diluted=[]) == {
        "shares_outstanding": None, "as_converted_diluted": None, "flag": None}


def _xbrl_facts_df(rows):
    """Forma de XBRL.facts.to_dataframe() (edgartools 5.59.1, verificada en vivo con V y MA)."""
    cols = ["concept", "value", "period_start", "period_end", "period_instant",
            "dim_us-gaap_StatementClassOfStockAxis", "dim_dei_LegalEntityAxis"]
    return pd.DataFrame([dict(zip(cols, r)) for r in rows])


def test_share_facts_from_xbrl_df_filters_current_year_and_class_axis_only():
    cls = "dim_us-gaap_StatementClassOfStockAxis"
    df = _xbrl_facts_df([
        ("dei:EntityCommonStockSharesOutstanding", "885216386", NaN, NaN, "2026-02-06", A, NaN),
        ("dei:EntityCommonStockSharesOutstanding", "6595925", NaN, NaN, "2026-02-06", B, NaN),
        ("us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding", "906000000",
         "2025-01-01", "2025-12-31", NaN, NaN, NaN),
        # año anterior: fuera
        ("us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding", "927000000",
         "2024-01-01", "2024-12-31", NaN, NaN, NaN),
        # trimestre del año corriente: fuera (no es anual)
        ("us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding", "900000000",
         "2025-10-01", "2025-12-31", NaN, NaN, NaN),
        # otra dimensión (co-registrante): fuera
        ("dei:EntityCommonStockSharesOutstanding", "1", NaN, NaN, "2026-02-06", NaN, "x:SubMember"),
    ])
    cover, diluted = xe.share_facts_from_xbrl_df(df, date(2025, 12, 31))
    assert sorted(cover) == sorted([(885216386.0, A), (6595925.0, B)])
    assert diluted == [(906000000.0, None)]
    assert cls in df.columns


def test_build_raw_injects_as_converted_diluted_when_series_lacks_current_year():
    """V: companyfacts no trae diluidas (solo por clase) → la del 10-K entra en la serie."""
    inc, bs, cf = _min_frames()
    raw = xe.build_raw(ticker="v", cik="1", period_end=date(2025, 9, 30), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=None,
                       as_converted_diluted=1_966e6, share_flags=["multi-class flag"])
    assert raw["annual"]["diluted_shares"][0] == {
        "value": 1_966e6, "period": "FY2025",
        "source": "10-K:WeightedAverageNumberOfDilutedSharesOutstanding (as-converted)"}
    assert "multi-class flag" in raw["data_quality_flags"]
    assert raw["shares"]["shares_outstanding"]["value"] is None


def test_build_raw_keeps_companyfacts_diluted_when_current_year_present():
    inc, bs, cf = _min_frames()
    inc.loc["WeightedAverageNumberOfDilutedSharesOutstanding"] = ["d", False, 906e6, 927e6]
    raw = xe.build_raw(ticker="ma", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=None,
                       as_converted_diluted=906e6)
    assert raw["annual"]["diluted_shares"][0]["source"] == "WeightedAverageNumberOfDilutedSharesOutstanding"


# --------------------------------------------------------------------------- #
# F0 — caja presentada junto con inversiones a corto en una sola línea (EC-102)
# --------------------------------------------------------------------------- #

COMBINED = "CashCashEquivalentsAndShortTermInvestments"


def _combined_frames():
    """TGT-like: el balance presenta 'Cash and cash equivalents' con el concepto combinado."""
    inc, bs, cf = _min_frames()
    bs = bs.drop(index="CashAndCashEquivalentsAtCarryingValue")
    bs.loc[COMBINED] = ["c", False, 5_488.0, 4_762.0]
    return inc, bs, cf


def test_build_raw_uses_combined_cash_line_before_narrow_cash_fact():
    """TGT real: sin el concepto combinado en la cadena, caía a facts:Cash (0,25 B frente a 5,49 B)."""
    inc, bs, cf = _combined_frames()
    facts = FakeFacts({("Cash", "FY2025"): 250.0, ("Cash", "FY2024"): 276.0})
    raw = xe.build_raw(ticker="tgt", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=facts, shares_outstanding=10.0)
    assert raw["balance_sheet"]["cash_and_equivalents"] == {
        "value": 5_488.0, "period": "FY2025", "source": COMBINED}
    assert [(h["period"], h["cash"]) for h in raw["balance_history"]] == [
        ("FY2025", 5_488.0), ("FY2024", 4_762.0)]


def test_combined_cash_line_marks_sti_as_included_to_avoid_double_count():
    """Si la caja ya incluye las inversiones a corto, un STI de las notas no se suma otra vez (EC-81)."""
    inc, bs, cf = _combined_frames()
    facts = FakeFacts({("ShortTermInvestments", "FY2025"): 300.0,
                       ("ShortTermInvestments", "FY2024"): 200.0})
    raw = xe.build_raw(ticker="tgt", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=facts, shares_outstanding=10.0)
    assert raw["balance_sheet"]["short_term_investments"] == {
        "value": 0.0, "period": "FY2025", "source": f"included in {COMBINED}"}
    assert [h["short_term_investments"] for h in raw["balance_history"]] == [0.0, 0.0]


def test_pure_cash_line_wins_over_combined_subtotal_and_keeps_sti():
    inc, bs, cf = _min_frames()
    bs.loc[COMBINED] = ["c", False, 90.0, 80.0]
    bs.loc["ShortTermInvestments"] = ["s", False, 40.0, 30.0]
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    assert raw["balance_sheet"]["cash_and_equivalents"]["source"] == "CashAndCashEquivalentsAtCarryingValue"
    assert raw["balance_sheet"]["short_term_investments"]["value"] == 40.0


# --------------------------------------------------------------------------- #
# F0 — beneficio neto cuando la empresa solo publica ProfitLoss (EC-103)
# --------------------------------------------------------------------------- #

NCI = "NetIncomeLossAttributableToNoncontrollingInterest"


def _profitloss_frames():
    """MA/CAT-like: sin NetIncomeLoss; ProfitLoss (incluye minoritarios) + parte de minoritarios."""
    inc, bs, cf = _min_frames()
    inc = inc.drop(index="NetIncomeLoss")
    inc.loc["ProfitLoss"] = ["p", False, 14_968.0, 12_874.0]
    inc.loc[NCI] = ["n", False, 21.0, 16.0]
    return inc, bs, cf


def test_net_income_derived_from_profit_loss_minus_noncontrolling_interest():
    inc, bs, cf = _profitloss_frames()
    raw = xe.build_raw(ticker="ma", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    src = f"derived:ProfitLoss-{NCI}"
    assert raw["annual"]["net_income"] == [
        {"value": 14_947.0, "period": "FY2025", "source": src},
        {"value": 12_858.0, "period": "FY2024", "source": src}]


def test_net_income_profit_loss_without_nci_is_used_and_labelled():
    inc, bs, cf = _profitloss_frames()
    inc = inc.drop(index=NCI)
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    assert raw["annual"]["net_income"][0] == {
        "value": 14_968.0, "period": "FY2025", "source": "ProfitLoss (no noncontrolling interest reported)"}


def test_net_income_resolved_year_by_year():
    """FY2025 con NetIncomeLoss, FY2024 solo con ProfitLoss (raw facts): cada año su fuente."""
    inc, bs, cf = _min_frames()
    inc.loc["NetIncomeLoss", "FY 2024"] = NaN
    facts = FakeFacts({("ProfitLoss", "FY2024"): 13.0, (NCI, "FY2024"): 1.0})
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=facts, shares_outstanding=10.0)
    assert [(i["period"], i["value"], i["source"]) for i in raw["annual"]["net_income"]] == [
        ("FY2025", 15.0, "NetIncomeLoss"), ("FY2024", 12.0, f"derived:ProfitLoss-{NCI}")]


def test_net_income_keeps_years_outside_revenue_grid():
    """PFE real: el revenue cubre 8 años y el beneficio neto 10; no se recorta a la rejilla del revenue."""
    cols = ("FY 2025", "FY 2024", "FY 2023")
    inc, bs, cf = _min_frames(cols)
    inc.loc["Revenues", "FY 2023"] = NaN
    raw = xe.build_raw(ticker="pfe", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    assert [i["period"] for i in raw["annual"]["revenue"]] == ["FY2025", "FY2024"]
    assert [i["period"] for i in raw["annual"]["net_income"]] == ["FY2025", "FY2024", "FY2023"]


# --------------------------------------------------------------------------- #
# Bloque A, A2 — insumos de los scores contables en balance_history y annual (ADR-043)
# --------------------------------------------------------------------------- #

def test_build_raw_emits_accounting_score_inputs_per_year():
    inc, bs, cf = _min_frames()
    bs.loc["AssetsCurrent"] = ["ca", False, 150.0, 140.0]
    bs.loc["RetainedEarningsAccumulatedDeficit"] = ["re", False, 90.0, 80.0]
    bs.loc["PropertyPlantAndEquipmentNet"] = ["ppe", False, 120.0, 110.0]
    bs.loc["AccountsReceivableNetCurrent"] = ["ar", False, 30.0, 25.0]
    inc.loc["SellingGeneralAndAdministrativeExpense"] = ["sga", False, 12.0, 11.0]
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    h = {r["period"]: r for r in raw["balance_history"]}
    assert (h["FY2025"]["current_assets"], h["FY2024"]["retained_earnings"]) == (150.0, 80.0)
    assert (h["FY2025"]["ppe_net"], h["FY2024"]["receivables"]) == (120.0, 25.0)
    assert [i["value"] for i in raw["annual"]["sga"]] == [12.0, 11.0]


def test_build_raw_accounting_inputs_absent_are_none_not_zero():
    inc, bs, cf = _min_frames()
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    h = raw["balance_history"][0]
    assert (h["current_assets"], h["retained_earnings"], h["ppe_net"], h["receivables"]) == (None,) * 4
    assert raw["annual"]["sga"] == []


def test_gross_profit_is_not_derived_from_cost_of_revenue():
    """EC-104: CAT trae un CostOfGoodsAndServicesSold de 49 M$ (partida distinta) → no se deriva el bruto."""
    inc, bs, cf = _min_frames()
    inc.loc["CostOfGoodsAndServicesSold"] = ["c", False, 0.049, 0.033]
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    assert raw["annual"]["gross_profit"] == []


def test_sga_derived_from_selling_plus_general_when_not_reported():
    """MSFT-like: S&M y G&A por separado → SG&A = suma (solo si están los dos ese año)."""
    inc, bs, cf = _min_frames()
    inc.loc["SellingAndMarketingExpense"] = ["s", False, 20.0, 19.0]
    inc.loc["GeneralAndAdministrativeExpense"] = ["g", False, 7.0, NaN]
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    assert raw["annual"]["sga"] == [{"value": 27.0, "period": "FY2025",
                                     "source": "derived:SellingAndMarketingExpense+GeneralAndAdministrativeExpense"}]


def test_revenue_merges_concept_chain_year_by_year():
    """A6 (ADR-043): PFE real — RevenueFromContract… desde 2018, Revenues antes. Antes se elegía el
    primer concepto con algún dato y FY2016–FY2017 se perdían; ahora se fusiona año a año (EC-90)."""
    cols = ("FY 2025", "FY 2024", "FY 2023")
    inc, bs, cf = _min_frames(cols)
    inc = inc.drop(index="Revenues")
    inc.loc["RevenueFromContractWithCustomerExcludingAssessedTax"] = ["r", False, 100.0, 95.0, NaN]
    inc.loc["Revenues"] = ["r", False, NaN, NaN, 90.0]
    raw = xe.build_raw(ticker="pfe", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    assert [(i["period"], i["value"], i["source"]) for i in raw["annual"]["revenue"]] == [
        ("FY2025", 100.0, "RevenueFromContractWithCustomerExcludingAssessedTax"),
        ("FY2024", 95.0, "RevenueFromContractWithCustomerExcludingAssessedTax"),
        ("FY2023", 90.0, "Revenues")]


def test_total_revenues_line_replaces_concept_measuring_something_else():
    """EC-105: MA 2018–2021 — RevenueFromContract… = ingresos BRUTOS (29,8) y Revenues = netos (18,9).
    Diferencia > 10 % → el concepto elegido mide otra cosa → la línea total Revenues manda."""
    cols = ("FY 2022", "FY 2021")
    inc, bs, cf = _min_frames(cols)
    inc = inc.drop(index="Revenues")
    inc.loc["RevenueFromContractWithCustomerExcludingAssessedTax"] = ["r", False, 22.2, 29.8]
    facts = FakeFacts({("Revenues", "FY2022"): 22.2, ("Revenues", "FY2021"): 18.9})
    raw = xe.build_raw(ticker="ma", cik="1", period_end=date(2022, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=facts, shares_outstanding=10.0)
    rev = raw["annual"]["revenue"]
    assert rev[0] == {"value": 22.2, "period": "FY2022", "source": "RevenueFromContractWithCustomerExcludingAssessedTax"}
    assert rev[1]["value"] == 18.9 and rev[1]["source"].startswith("facts:Revenues (total line")


def test_small_scope_differences_keep_the_chosen_concept():
    """CVX/KO: Revenues incluye otros ingresos (≈3 %) → diferencia de alcance, no se toca."""
    inc, bs, cf = _min_frames()
    inc = inc.rename(index={"Revenues": "RevenueFromContractWithCustomerExcludingAssessedTax"})
    raw = xe.build_raw(ticker="cvx", cik="1", period_end=date(2025, 12, 31), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts({("Revenues", "FY2025"): 103.0}), shares_outstanding=10.0)
    assert raw["annual"]["revenue"][0] == {
        "value": 100.0, "period": "FY2025", "source": "RevenueFromContractWithCustomerExcludingAssessedTax"}


def test_backfill_uses_first_plain_concept_when_latest_point_comes_from_facts():
    """#3 (revisión, regresión de EC-88): el último punto con fuente 'facts:…' no debe impedir
    rellenar un año interior ausente con el concepto de la serie."""
    series = [{"value": 120.0, "period": "FY2025", "source": "facts:Revenues (total line; X differed +20%)"},
              {"value": 100.0, "period": "FY2023", "source": "Revenues"}]
    out = xe.backfill_gaps(series, FakeFacts({("Revenues", "FY2024"): 110.0}))
    assert [(i["period"], i["value"]) for i in out] == [("FY2025", 120.0), ("FY2024", 110.0), ("FY2023", 100.0)]


# --- EC-112: series de acciones reexpresadas por splits ---
def _shares(values, start=2025):
    return [{"value": v, "period": f"FY{start - i}", "source": "WeightedAverageNumberOfDilutedSharesOutstanding"}
            for i, v in enumerate(values)]


def test_split_adjustment_restates_years_before_the_split():
    from due_diligence.tools.xbrl_extract import adjust_for_splits
    # ACMR: 3:1 en 2022 (21,8 M → 65,3 M); AAPL: 4:1 en 2020 con ~6 % de recompras ese año (×3,77).
    out, flags = adjust_for_splits(_shares([67.3e6, 65.3e6, 21.8e6, 21.2e6]), "diluted")
    assert [round(i["value"] / 1e6, 1) for i in out] == [67.3, 65.3, 65.4, 63.6]
    assert len(flags) == 1 and "3:1" in flags[0] and "FY2023" in flags[0] and "split-adjusted ×3" in out[3]["source"]
    out, flags = adjust_for_splits(_shares([17_528e6, 4_649e6]), "diluted")
    assert "4:1" in flags[0] and out[1]["value"] == pytest.approx(4_649e6 * 4)


def test_split_adjustment_leaves_normal_series_and_handles_reverse_splits():
    from due_diligence.tools.xbrl_extract import adjust_for_splits
    normal = _shares([4_313e6, 4_320e6, 4_339e6, 4_350e6])            # KO: recompras normales
    assert adjust_for_splits(normal, "diluted") == (normal, [])
    out, flags = adjust_for_splits(_shares([10e6, 100e6]), "diluted")  # contrasplit 1:10
    assert "1:10" in flags[0] and out[1]["value"] == pytest.approx(10e6)


# --------------------------------------------------------------------------- #
# EC-107 — EBIT derivado año a año cuando el filer no etiqueta OperatingIncomeLoss
# --------------------------------------------------------------------------- #

_PRETAX_1 = xe.PRETAX_CONCEPTS[0]   # variante que INCLUYE la puesta en equivalencia
_PRETAX_2 = xe.PRETAX_CONCEPTS[1]   # variante que ya la excluye


def test_operating_income_derived_from_pretax_for_filer_without_tag():
    """CVX-like: ningún año con OperatingIncomeLoss → EBIT = pretax + interest expense − interest income."""
    inc = make_df({"Revenues": {"FY 2025": 1000.0, "FY 2024": 900.0},
                   _PRETAX_1: {"FY 2025": 100.0, "FY 2024": 80.0},
                   "InterestExpense": {"FY 2025": 10.0, "FY 2024": 12.0},
                   "InvestmentIncomeInterest": {"FY 2025": 4.0, "FY 2024": 2.0}})
    series, flags = xe.resolve_operating_income(inc, FakeFacts(), ["FY2025", "FY2024"])
    assert [(i["period"], i["value"]) for i in series] == [("FY2025", 106.0), ("FY2024", 90.0)]
    assert all(i["source"].startswith("derived: pretax income + interest expense - interest income")
               for i in series)
    assert len(flags) == 1 and "FY2025, FY2024" in flags[0] and "EC-107" in flags[0]


def test_operating_income_never_overrides_reported_year_and_fills_only_gaps():
    """JNJ-like: un año reportado se conserva intacto; los demás se derivan con inputs de SU año."""
    inc = make_df({"Revenues": {"FY 2025": 1000.0, "FY 2024": 900.0},
                   "OperatingIncomeLoss": {"FY 2025": 150.0, "FY 2024": NaN},
                   _PRETAX_1: {"FY 2025": 100.0, "FY 2024": 80.0},
                   "InterestExpense": {"FY 2025": 10.0, "FY 2024": 12.0},
                   "InvestmentIncomeInterest": {"FY 2025": 4.0, "FY 2024": 2.0}})
    series, flags = xe.resolve_operating_income(inc, FakeFacts(), ["FY2025", "FY2024"])
    by = {i["period"]: i for i in series}
    assert by["FY2025"] == {"value": 150.0, "period": "FY2025", "source": "OperatingIncomeLoss"}  # no se pisa
    assert by["FY2024"]["value"] == 90.0 and by["FY2024"]["source"].startswith("derived:")
    assert "FY2024" in flags[0] and "FY2025" not in flags[0]


def test_operating_income_does_not_mix_years():
    """Si falta el interest expense de un año, ese año se queda sin EBIT (no se usa el de otro año)."""
    inc = make_df({"Revenues": {"FY 2025": 1000.0, "FY 2024": 900.0},
                   _PRETAX_1: {"FY 2025": 100.0, "FY 2024": 80.0},
                   "InterestExpense": {"FY 2025": 10.0, "FY 2024": NaN},
                   "InvestmentIncomeInterest": {"FY 2025": 4.0, "FY 2024": 2.0}})
    series, flags = xe.resolve_operating_income(inc, FakeFacts(), ["FY2025", "FY2024"])
    by = {i["period"]: i for i in series}
    # FY2024 no se deriva con el interés de FY2025 (80 + 10): sale de la cadena histórica con SU pretax.
    assert by["FY2024"]["value"] == 80.0 and not by["FY2024"]["source"].startswith("derived:")
    assert any("fallback chain" in f and "FY2024" in f for f in flags)


def test_derived_years_do_not_switch_off_the_fallback_for_other_years():
    """Revisión del bloque C: sin OperatingIncomeLoss, con GP y SG&A todos los años e intereses solo en el
    último, antes se perdían los años anteriores (la cadena histórica solo corría si no salía ningún año)."""
    years = ("FY 2025", "FY 2024", "FY 2023", "FY 2022", "FY 2021")
    inc = make_df({"Revenues": {y: 2000.0 for y in years},
                   "GrossProfit": {y: 1000.0 for y in years},
                   "SellingGeneralAndAdministrativeExpense": {y: 400.0 for y in years},
                   _PRETAX_1: {y: 300.0 for y in years},
                   "InterestExpense": {"FY 2025": 5.0, **{y: NaN for y in years[1:]}}})
    series, _ = xe.resolve_operating_income(inc, FakeFacts(), [y.replace(" ", "") for y in years])
    assert len(series) == 5 and series[0]["source"].startswith("derived:")


def test_operating_income_missing_interest_income_is_allowed_but_flagged():
    inc = make_df({"Revenues": {"FY 2025": 1000.0},
                   _PRETAX_1: {"FY 2025": 100.0},
                   "InterestExpense": {"FY 2025": 10.0}})
    series, flags = xe.resolve_operating_income(inc, FakeFacts(), ["FY2025"])
    assert series[0]["value"] == 110.0
    assert "interest income unavailable" in series[0]["source"]
    assert any("interest income unavailable" in f and "FY2025" in f for f in flags)


def test_operating_income_removes_equity_method_and_other_nonoperating_income():
    """KO-like: la puesta en equivalencia va DENTRO del pretax variante 1 → se resta (sin ello, +20–38 %)."""
    inc = make_df({"Revenues": {"FY 2025": 1000.0},
                   _PRETAX_1: {"FY 2025": 200.0},
                   "InterestExpense": {"FY 2025": 10.0},
                   "InvestmentIncomeInterest": {"FY 2025": 5.0},
                   "IncomeLossFromEquityMethodInvestments": {"FY 2025": 30.0},
                   "OtherNonoperatingIncomeExpense": {"FY 2025": 7.0}})
    series, _ = xe.resolve_operating_income(inc, FakeFacts(), ["FY2025"])
    assert series[0]["value"] == 200.0 + 10.0 - 5.0 - 30.0 - 7.0


def test_operating_income_keeps_equity_method_when_pretax_variant_already_excludes_it():
    inc = make_df({"Revenues": {"FY 2025": 1000.0},
                   _PRETAX_2: {"FY 2025": 200.0},
                   "InterestExpense": {"FY 2025": 10.0},
                   "InvestmentIncomeInterest": {"FY 2025": 5.0},
                   "IncomeLossFromEquityMethodInvestments": {"FY 2025": 30.0}})
    series, _ = xe.resolve_operating_income(inc, FakeFacts(), ["FY2025"])
    assert series[0]["value"] == 205.0   # no se resta dos veces


def test_operating_income_unchanged_when_all_years_reported():
    inc = make_df({"Revenues": {"FY 2025": 1000.0, "FY 2024": 900.0},
                   "OperatingIncomeLoss": {"FY 2025": 150.0, "FY 2024": 120.0},
                   _PRETAX_1: {"FY 2025": 100.0, "FY 2024": 80.0},
                   "InterestExpense": {"FY 2025": 10.0, "FY 2024": 12.0}})
    series, flags = xe.resolve_operating_income(inc, FakeFacts(), ["FY2025", "FY2024"])
    assert [(i["value"], i["source"]) for i in series] == [(150.0, "OperatingIncomeLoss"),
                                                           (120.0, "OperatingIncomeLoss")]
    assert flags == []


def test_operating_income_falls_back_to_legacy_chain_without_interest_tags():
    """BBW-like: sin interest expense no hay derivación por pretax → cadena histórica GP − SG&A (EC-21)."""
    inc = make_df({"Revenues": {"FY 2025": 1000.0},
                   "GrossProfit": {"FY 2025": 400.0},
                   "SellingGeneralAndAdministrativeExpense": {"FY 2025": 300.0}})
    series, flags = xe.resolve_operating_income(inc, FakeFacts(), ["FY2025"])
    assert series[0]["value"] == 100.0 and series[0]["source"].startswith("derived:")
    assert flags == []


def test_build_raw_surfaces_derived_ebit_flag():
    inc, bs, cf = _min_frames()
    inc = inc.drop(index="OperatingIncomeLoss")
    inc.loc[_PRETAX_1] = ["pretax", False, 90.0, 80.0]
    inc.loc["InterestExpense"] = ["int", False, 10.0, 10.0]
    raw = xe.build_raw(ticker="x", cik="1", period_end=date(2025, 9, 27), inc_df=inc, bs_df=bs,
                       cf_df=cf, facts=FakeFacts(), shares_outstanding=10.0)
    assert [i["value"] for i in raw["annual"]["operating_income"]] == [100.0, 90.0]
    assert any("EC-107" in f for f in raw["data_quality_flags"])


# --------------------------------------------------------------------------- #
# EC-114 — deterioros (impairments) sumados de vuelta al EBIT
# Patrones reales de companyfacts (2026-12-11): KHC publica los agregados Y los componentes
# (AssetImpairmentCharges = GoodwillAndIntangibleAssetImpairment = fondo de comercio + intangibles);
# OC publica solo componentes (fondo de comercio 1.135 + intangibles 39 en FY2025; tangibles 483 en FY2024).
# --------------------------------------------------------------------------- #

def test_impairments_khc_like_aggregates_are_not_double_counted():
    facts = FakeFacts({("GoodwillImpairmentLoss", "FY2025"): 6734.0,
                       ("ImpairmentOfIntangibleAssetsExcludingGoodwill", "FY2025"): 2572.0,
                       ("ImpairmentOfIntangibleAssetsIndefinitelivedExcludingGoodwill", "FY2025"): 2561.0,
                       ("GoodwillAndIntangibleAssetImpairment", "FY2025"): 9306.0,
                       ("AssetImpairmentCharges", "FY2025"): 9306.0})
    series = xe.resolve_impairments((), facts, ["FY2025"])
    # max(componentes disjuntos 6734 + 2572 = 9306, agregados 9306) = 9306: nunca 18.612 ni 21.173.
    assert [(i["period"], i["value"]) for i in series] == [("FY2025", 9306.0)]


def test_impairments_oc_like_components_are_summed_and_zero_years_dropped():
    facts = FakeFacts({("GoodwillImpairmentLoss", "FY2025"): 1135.0,
                       ("ImpairmentOfIntangibleAssetsExcludingGoodwill", "FY2025"): 39.0,
                       ("TangibleAssetImpairmentCharges", "FY2024"): 483.0,
                       ("GoodwillImpairmentLoss", "FY2023"): 0.0})
    series = xe.resolve_impairments((), facts, ["FY2025", "FY2024", "FY2023"])
    assert [(i["period"], i["value"]) for i in series] == [("FY2025", 1174.0), ("FY2024", 483.0)]
    assert "GoodwillImpairmentLoss" in series[0]["source"]


def test_impairments_intangible_subcomponents_only_when_total_is_absent():
    # Sin el total de intangibles: indefinidos + definidos (son disjuntos). Con el total, solo el total.
    facts = FakeFacts({("ImpairmentOfIntangibleAssetsIndefinitelivedExcludingGoodwill", "FY2025"): 10.0,
                       ("ImpairmentOfIntangibleAssetsFinitelived", "FY2025"): 5.0})
    assert xe.resolve_impairments((), facts, ["FY2025"])[0]["value"] == 15.0


def test_normalize_impairments_spreads_a_one_off_charge_over_the_window():
    """Un deterioro se quita del año en que cae y su MEDIA de la ventana se carga en todos los años:
    la suma del EBIT de la ventana no cambia (Damodaran: cargos "extraordinarios" normalizados)."""
    ebit = [{"value": 360e6, "period": "FY2025", "source": "OperatingIncomeLoss"},
            {"value": 900e6, "period": "FY2024", "source": "OperatingIncomeLoss"},
            {"value": 900e6, "period": "FY2023", "source": "OperatingIncomeLoss"},
            {"value": 900e6, "period": "FY2022", "source": "OperatingIncomeLoss"}]
    imps = [{"value": 1174e6, "period": "FY2025", "source": "GoodwillImpairmentLoss"},
            {"value": 50e6, "period": "FY2015", "source": "AssetImpairmentCharges"}]   # fuera de la ventana
    out, flags = xe.normalize_impairments(ebit, imps)
    # media = 1.174 / 4 años = 293,5 → FY2025: 360 + 1.174 − 293,5 = 1.240,5; resto: 900 − 293,5 = 606,5
    assert [(i["period"], round(i["value"] / 1e6, 1)) for i in out] == [
        ("FY2025", 1240.5), ("FY2024", 606.5), ("FY2023", 606.5), ("FY2022", 606.5)]
    assert sum(i["value"] for i in out) == pytest.approx(sum(i["value"] for i in ebit))
    assert all("impairments normalized" in i["source"] for i in out)
    # Importes con el formateador único del proyecto (EC-14): nunca un /1e9 a mano.
    assert len(flags) == 1 and "FY2025 $1.2B" in flags[0] and "$294M a year" in flags[0]
    assert "FY2015" not in flags[0]


def test_normalize_impairments_makes_a_serial_impairer_pay_a_recurring_cost():
    """OC-like: deterioros en 3 de 4 años → la media (≈ 437 M$) es un coste operativo de todos los años."""
    ebit = [{"value": v, "period": f"FY{y}", "source": "OperatingIncomeLoss"}
            for y, v in ((2025, 360e6), (2024, 1127e6), (2023, 1812e6), (2022, 1714e6))]
    imps = [{"value": v, "period": f"FY{y}", "source": "x"} for y, v in ((2025, 1174e6), (2024, 483e6), (2022, 96e6))]
    out, _ = xe.normalize_impairments(ebit, imps)
    avg = (1174e6 + 483e6 + 96e6) / 4
    assert out[2]["value"] == pytest.approx(1812e6 - avg)      # el año sin deterioro también lo paga
    assert out[0]["value"] == pytest.approx(360e6 + 1174e6 - avg)


def test_normalize_impairments_without_impairments_in_the_window_is_identity():
    ebit = [{"value": 100.0, "period": "FY2025", "source": "OperatingIncomeLoss"}]
    assert xe.normalize_impairments(ebit, []) == (ebit, [])
    assert xe.normalize_impairments(ebit, [{"value": 5.0, "period": "FY2010", "source": "x"}]) == (ebit, [])
