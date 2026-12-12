"""
Captura fixtures reales de la base LTM (ADR-047): los argumentos con los que `fetch_raw` llama a `build_ltm`.

Por qué: los tests de tools/ltm.py usan filas sintéticas; este script guarda las filas REALES del último 10-Q
y los valores anuales de los que parte el LTM, para que `tests/test_ltm.py` fije el resultado sin red. No
regenera los fixtures de arquetipos (otros tests fijan valores exactos sobre ellos).

Uso (red: SEC EDGAR):  PYTHONUTF8=1 uv run python scripts/fetch_ltm_fixtures.py CGNX ACMR OC CALM
Salida: tests/fixtures/<ticker>_ltm_inputs.json
"""
import json
import sys
from datetime import date
from pathlib import Path
from unittest import mock

from due_diligence.tools import ltm as ltm_module
from due_diligence.tools.edgar import EdgarAdapter

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures"


def capture(ticker: str) -> dict:
    """Ejecuta fetch_raw interceptando build_ltm y devuelve sus argumentos (serializables) y su resultado."""
    captured: dict = {}
    real = ltm_module.build_ltm

    def spy(rows, **kwargs):
        captured.update(rows=rows, **kwargs)
        return real(rows, **kwargs)

    with mock.patch.object(ltm_module, "build_ltm", side_effect=spy):
        raw = EdgarAdapter.fetch_raw(ticker)
    fy_end = captured["fy_end"]
    return {"ticker": ticker, "fy_label": captured["fy_label"],
            "fy_end": fy_end.isoformat() if isinstance(fy_end, date) else fy_end,
            "annual": captured["annual"], "impairments": captured["impairments"],
            "impairment_average": captured["impairment_average"], "rows": captured["rows"],
            "expected_status": raw.get("ltm", {}).get("status")}


if __name__ == "__main__":
    for t in sys.argv[1:]:
        out = FIXTURES_DIR / f"{t.lower()}_ltm_inputs.json"
        data = capture(t.upper())
        out.write_text(json.dumps(data, indent=1), encoding="utf-8")
        print(f"{t}: {len(data['rows'])} rows, status {data['expected_status']} → {out.name}")
