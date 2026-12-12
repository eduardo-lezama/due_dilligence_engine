# ADR-047: Base de valoración de los últimos doce meses (LTM)

**Status**: Accepted (2026-12-12)
**Date**: 2026-12-12
**Deciders**: Eduardo (AI/Agentic Engineering Lead)
**Tags**: `valuation`, `data-normalization`, `edgar`
**Related**: [ADR-033](ADR-033-fcff-wacc-equity-bridge.md), [ADR-043](ADR-043-block-a-robust-valuation-and-quality-signals.md), [ADR-046](ADR-046-normalized-ebit-and-measurability.md), EC-118, plan `docs/superpowers/plans/2026-12-10-ltm-base-and-20f.md` §3

## Context

Toda la valoración salía del último 10-K. En diciembre, un ejercicio cerrado en diciembre tiene 11 meses: los informes decían "EV capitalized 344 days" y los tres 10-Q presentados desde entonces no entraban en ningún cálculo. El Value Expert los leía como texto y avisaba de que las cifras anuales estaban viejas, pero el DCF, los múltiplos y el precio de entrada las usaban igual:

- CGNX: EV/EBIT de 45× con el EBIT de FY2025, cuando el tercer trimestre de 2026 tuvo 101 M$ de beneficio operativo.
- ACMR: puente con los minoritarios y la caja del 10-K, antes de una ampliación de capital.
- CALM: valorada en plena caída del ciclo del huevo con el EBIT del año de pico.

## Decisions

1. **LTM = ejercicio + YTD − YTD del año anterior**, con los dos YTD del **mismo** 10-Q (su comparativo ya refleja reexpresiones) y el **mismo concepto XBRL** en los tres términos. Así lo verificaron los datos reales de la prueba T0 en 8 empresas.
   - **Alternativa descartada:** sumar 4 trimestres sueltos. El Q4 nunca se presenta y los flujos de caja solo vienen acumulados.
2. **Fuente: los companyfacts ya descargados** (`tools/ltm.interim_rows`): todos los facts us-gaap sin dimensiones del último 10-Q posterior al cierre, **incluido el comparativo del año anterior**, que acaba antes del cierre. Sin llamadas de red nuevas.
3. **Periodos por fechas, nunca por `fiscal_period`.**
   - **YTD actual:** empieza el día siguiente al cierre (±7 días).
   - **YTD anterior:** el mismo tramo un año antes (±10 días).
   - **Duración del LTM:** 365 + días(YTD) − días(YTD anterior) debe quedar entre 357 y 378 días. CGNX, con calendario de 52/53 semanas, da 371 y se acepta con aviso.
4. **Sin umbral de antigüedad:** se construye en cuanto existe un 10-Q posterior al cierre. Desde el primer 10-Q el LTM ya es exacto.
5. **Todo o nada.** Ventas, EBIT, flujo operativo y capex son obligatorios; el beneficio neto y los intereses son opcionales. Si falta un obligatorio, si los conceptos no coinciden o si el EBIT anual es **derivado** (BBW), no hay LTM y `ltm_status` dice por qué. Una base mixta (ventas LTM con EBIT anual) daría márgenes incoherentes.
   - **Excepción:** las fuentes anotadas por EC-105 (`facts:Revenues (total line; …)`, VICR) son conceptos reportados y sí se extienden.
6. **Deterioros (EC-114) también en el LTM:** el EBIT LTM se normaliza con la **misma** media anual de la ventana, usando la regla común `combine_impairments`. OC: 225 M$ reportados + 837 M$ de deterioro LTM − 274 M$ de media = 788 M$.
7. **Qué usa el LTM y qué no.** Un único acceso, `utils.periods.current`, para lo que depende del "ahora":
   - **Pasa a LTM:** la escala de la base del DCF y del EPV y de los escenarios; EBIT, beneficio y FCF actuales (EV/EBIT, PER, EV/FCFF); la cobertura de intereses del WACC; y los comparables.
   - **Sigue en ejercicios completos:** medianas de márgenes, ciclicidad, tendencias y crecimientos, tipo impositivo, ROIC y scores. En una cíclica la base sigue siendo el margen de ciclo medio; solo cambia la escala.
8. **Balance del 10-Q para el puente.** Los campos puntuales de `FinancialsReport` (deuda, caja, inversiones, minoritarios, preferentes), ya documentados como "el más reciente", toman los valores del 10-Q con `period` y `source` que lo dicen. Se aplican las mismas reglas que al 10-K (`resolve_debt`, `resolve_cash`, `resolve_sti`). El IC y el ROIC siguen sobre el balance anual (`balance_history`). El peso de la deuda en el WACC usa ese mismo balance.
9. **Capitalización desde el fin del LTM** (344 → ~70 días), con la fecha en la nota.
10. **Aviso de base vieja (D3):** sin LTM y con un 10-K de más de 150 días (trimestre + plazo del 10-Q + margen), una nota "Stale annual base" con el motivo. La cabecera del informe dice siempre qué base escala la valoración ("Valuation base").
11. **El número de acciones no cambia:** `_filing_shares` ya prefería la portada más reciente (puede ser la de un 10-Q) en empresas de una sola clase.

## Consecuencias

| Empresa | Antes (10-K) | Con LTM |
|---|---|---|
| CGNX | EV/EBIT 45×, capitalizado 346 días | LTM a 2026-10-04: EBIT 279 M$, EV/EBIT 25× |
| ACMR | rentabilidad 10,6 % | 12,1 %; minoritarios y caja del 10-Q |
| CALM | EBIT 350 M$ | EBIT LTM 19 M$ (primer trimestre del ejercicio, caída del ciclo) |
| OC | EBIT normalizado 1.260 M$ | 788 M$; rentabilidad 15,0 % → 13,2 % |
| VICR | ventas 453 M$ | 561 M$ |
| BBW | — | sin LTM (EBIT anual derivado), con aviso |
| AAPL | — | el anual está al día (no hay 10-Q tras el cierre) |

- Los raws sin clave `ltm` (fixtures anteriores y casos congelados de evals) no cambian: sin estado no se afirma nada.
- **Pendiente de la puerta de evals:** el contexto del Value Expert cambia (múltiplos LTM, nota de capitalización y aviso de base vieja). Se suma a `pending_gate.json`.
- **Límites conocidos:**
  - Lo que pasa **después** del último 10-Q (CGNX cerró la compra de RealSense el 2 de diciembre) sigue fuera del puente. Lo cubren los 8-K y la regla del Expert.
  - Los emisores extranjeros (20-F) no tienen LTM: los 6-K casi nunca llevan XBRL (ADR-048, pendiente).
  - Un EBIT derivado en el 10-K (BBW) deja la empresa en la base anual. Extender la derivación a los trimestres queda para cuando haga falta.
- Fixtures reales de la base LTM: `scripts/fetch_ltm_fixtures.py` → `tests/fixtures/<ticker>_ltm_inputs.json` (CGNX, ACMR, OC y CALM, con valores fijados a mano en `tests/test_ltm.py`).

## Revisión final (independiente, 2026-12-12)

Hallazgos aplicados, cada uno con un test que falló antes del arreglo:
- **Saldo ausente en el 10-Q (I1):** un saldo que el 10-K tiene y el 10-Q no etiqueta ya no pasa a 0. Se mantiene el del 10-K con el aviso "bridge items not in the 10-Q" (CALM: participación por el método de la participación). Los avisos de `resolve_debt` del 10-Q se propagan (OC).
- **FCF del sujeto (I2):** el rendimiento FCF del sujeto usa la misma base que el de los comparables (`current`), en `report_facts` y en el archiver.
- **Control de calidad del FCF (I3):** usa bruto, ventas y FCF del mismo periodo. `gross_profit` pasa a ser un flujo LTM opcional; sin él, el control no usa el bruto del ejercicio.
- **Contexto del Expert y del Critic (I4):** líneas LTM explícitas (ventas, EBIT, beneficio, FCF), balance con fecha y, con LTM, una línea "Valuation base" en lugar del aviso de datos viejos. Registrado en `pending_gate.json`.
- **Signos (I5):** capex e intereses en magnitud término a término (el estado curado de edgartools trae signo).
- **Historia corta (I6):** con menos de 3 ejercicios, la base es el margen FCFF del último ejercicio × ventas LTM, no un flujo del ejercicio con etiqueta LTM.
- **Deterioros en el LTM (I7):** el término de deterioro se acota a ≥ 0 (FY, YTD y YTD anterior pueden venir de conceptos distintos). Sin media anual, el deterioro LTM se reparte entre los años de la ventana, como hará la regla anual. Hay un aviso con importes.
- **Tests de consumidores:** comparables, cobertura del WACC, EPV, escenarios y entradas escalares. Una prueba de mutación (desactivar el LTM en `current()`) ahora hace fallar 8 tests; antes, 1.
