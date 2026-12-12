"""
Adaptador del Tesoro de EE. UU.: rentabilidad diaria del bono a 10 años (curva "Daily Treasury Par Yield").

Por qué existe (EC-117): FRED (DGS10) es la fuente principal del tipo sin riesgo, pero el 2026-12-11 dejó de
responder (timeouts de 20 s, persistentes) y el sistema cayó al 4,2 % fijado en mayo frente al 4,93 % real:
el WACC de TODAS las empresas bajó ~0,8 pp y con él los precios de entrada. El Tesoro es la fuente ORIGINAL
de esa serie (FRED la republica desde el H.15), su CSV no necesita clave y respondió en 0,4 s. Segunda fuente
primaria, no un dato inventado ni cacheado.

Patrón de tools/: `fetch_raw` hace la red; `parse_latest_10y` es pura y testeable con el CSV real.
"""
import urllib.request
from datetime import date, datetime

import structlog

from due_diligence.tools.xbrl_extract import DataUnavailableError

log = structlog.get_logger()

# CSV del año natural, filas de la más reciente a la más antigua (verificado en vivo el 2026-12-11).
_TREASURY_CSV_URL = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
                     "daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
                     "&field_tdr_date_value={year}&page&_format=csv")
_TIMEOUT_S = 20
_TEN_YEAR_COLUMN = "10 Yr"


class TreasuryAdapter:
    """Curva de tipos diaria del Tesoro (CSV sin clave de API)."""

    @staticmethod
    def fetch_raw() -> dict:
        """CSV del año en curso; si aún no tiene filas (primeros días de enero), el del año anterior.

        Red: los tests lo bloquean por defecto (conftest, `no_live_risk_free`).
        """
        for year in (date.today().year, date.today().year - 1):
            req = urllib.request.Request(_TREASURY_CSV_URL.format(year=year),
                                         headers={"User-Agent": "due-diligence-system"})
            with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
                csv = resp.read().decode("utf-8")
            if len(csv.strip().splitlines()) > 1:      # cabecera + al menos una fila
                return {"csv": csv}
        return {"csv": ""}

    @staticmethod
    def parse_latest_10y(raw: dict) -> dict:
        """Última observación del 10 años → {"value_pct", "date" (ISO), "series_id"}.

        Busca la columna por NOMBRE (el Tesoro ha añadido plazos como "1.5 Month" y su posición cambia).
        Sin columna o sin ninguna fila numérica → DataUnavailableError (fail loud: el llamador decide).
        """
        lines = [ln.strip() for ln in raw.get("csv", "").strip().splitlines() if ln.strip()]
        if not lines:
            raise DataUnavailableError("US Treasury daily yields: empty CSV")
        header = [h.strip().strip('"') for h in lines[0].split(",")]
        if _TEN_YEAR_COLUMN not in header:
            raise DataUnavailableError(f"US Treasury daily yields: no '{_TEN_YEAR_COLUMN}' column in {header}")
        col = header.index(_TEN_YEAR_COLUMN)
        rows = [ln.split(",") for ln in lines[1:]]
        # Orden por fecha, no por posición en el archivo: no se da por hecho que la primera fila sea la última.
        for cells in sorted(rows, key=lambda c: datetime.strptime(c[0], "%m/%d/%Y"), reverse=True):
            try:
                value = float(cells[col])
            except (ValueError, IndexError):
                continue          # celda vacía (festivo o plazo sin cotizar ese día)
            day = datetime.strptime(cells[0], "%m/%d/%Y").date().isoformat()
            return {"value_pct": value, "date": day, "series_id": "10y par yield"}
        raise DataUnavailableError("US Treasury daily yields: no numeric 10-year observation")
