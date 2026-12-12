# ADR-046: EBIT normalizado sin deterioros, ROIC no medible visible y tipo sin riesgo con segunda fuente

**Status**: Accepted (2026-12-11)
**Date**: 2026-12-11
**Deciders**: Eduardo (AI/Agentic Engineering Lead)
**Tags**: `valuation`, `data-normalization`, `quality`, `risk-free-rate`
**Related**: [ADR-023](ADR-023-roic-methodology-and-capital-returns.md), [ADR-033](ADR-033-fcff-wacc-equity-bridge.md), [ADR-042](ADR-042-data-normalization-at-edgar-boundary.md), [ADR-043](ADR-043-block-a-robust-valuation-and-quality-signals.md), EC-113…EC-117

## Context

Los análisis reales del 2026-12-10 (CGNX, ACMR, VICR, OC, NTAP, QLYS) mostraron cuatro fallos sistémicos que ningún test cubría, porque el código hacía lo que decía pero los datos de verdad no cumplían sus supuestos:

- **Un deterioro contable se leía como pérdida de rentabilidad operativa.** OC, FY2025: 1.174 M$ de deterioro de fondo de comercio e intangibles (Masonite) sobre 360 M$ de EBIT. Salía ROIC 1,9 %, ROIC incremental −69 %, EV/EBIT 42×, tipo efectivo 37 % (el fondo de comercio no desgrava) y cobertura de intereses 1,4×, que da un rating sintético B− y una Kd del 11,4 %. El Value Expert concluyó "colapso de la productividad del capital" sobre cifras deformadas.
- **Los negocios que operan con el dinero de clientes y proveedores perdían el ROIC en silencio.** NTAP en todos los años, QLYS en 8 de 10 y AAPL de FY2018 a FY2024: capital invertido ≤ 5 % de los activos, ROIC "n/m" y el año desaparecía. El informe no tenía fila de ROIC, y la "mediana de 5 años" de AAPL mezclaba FY2017.
- **El aviso de "base en pico cíclico" saltaba en cualquier empresa que crece.** Comparaba las ventas con la mediana de 5 años; con un crecimiento de más de un 7 % anual eso supera 1,15× sin ningún pico (QLYS, +13 %/año).
- **Un único proveedor del tipo sin riesgo.** FRED dejó de responder el 2026-12-11 y el sistema cayó al 4,2 % fijado en mayo, frente al 4,93 % real: todos los WACC bajaron unos 0,8 pp.

## Decisions

1. **EBIT normalizado por deterioros, en la frontera de EDGAR** (`xbrl_extract.resolve_impairments` + `normalize_impairments`, llamados en `build_raw`).
   - **Qué se normaliza:** deterioros de fondo de comercio, intangibles y activos tangibles. Las reestructuraciones no.
   - **Cómo:** cada deterioro sale de su año y la **media** de la ventana (los años de la serie de EBIT, ≤ 10) se carga en todos los años. La suma del EBIT de la ventana se conserva. Es la normalización de Damodaran para cargos "extraordinarios".
   - **Por qué la media y no sumar de vuelta sin más:** la primera versión sumaba el deterioro de vuelta entero (Koller: partida no operativa) y relanzó OC como BUY con un EPV de $163. OC registró deterioros en 4 de 6 años: un cargo que se repite es un coste del modelo de negocio (adquirir y amortizar), no un accidente. Con la media, un deterioro único apenas pesa (1/10 por año) y un adquirente en serie paga un coste permanente. KHC, con deterioros 5 años seguidos, queda con ROIC del 1,2 %.
   - **Sin doble conteo:** el importe del año es el máximo entre la suma de componentes disjuntos (fondo de comercio + intangibles, o sus partes de vida indefinida y definida, + tangibles) y cada agregado (`GoodwillAndIntangibleAssetImpairment`, `AssetImpairmentCharges`). Verificado con companyfacts reales: KHC publica agregados y componentes a la vez; OC solo componentes.
   - **Dónde se aplica:** en `operating_income` mismo, para que todos los consumidores vean el mismo EBIT (ROIC, EV/EBIT, cobertura, EPV, ciclicidad, comparables y Magic Formula). `source` lo marca y un flag de calidad de datos lista importes y media.
   - **Tipo efectivo:** se mide sobre pretax + deterioro del año (el cargo no define el tipo), tanto en el tipo canónico como en el ROIC anual.
   - **El FCFF no cambia:** parte del flujo operativo, donde el cargo ya se suma de vuelta.

2. **ROIC no medible, visible** (`FinancialsReport.roic_not_meaningful`, fila "ROIC not meaningful" en `report_facts.quality_section`, que también ve el Expert).
   - Un año con datos pero con capital invertido ≤ 5 % de los activos se registra y se explica: es señal de calidad (el negocio está financiado por clientes y proveedores, o tiene más caja que capital), no un hueco.
   - La mediana del ROIC usa los ejercicios dentro de la ventana de 5 años que acaba en el último, no las 5 primeras entradas.
   - **Descartado:** recurrir al IC operativo cuando el de financiación sale negativo. En estos casos también sale ≤ 0 (pasivos sin coste grandes), y mezclar métodos entre años crea saltos espurios (revisión adversarial A4).

3. **Aviso de pico contra la tendencia propia** (`utils.periods.latest_vs_trend`).
   - Las ventas del último año se comparan con su recta log-lineal de ≤ 10 años, la misma que da el g1 del DCF. Umbral `_PEAK_ABOVE_TREND = 15 %`.
   - El ajuste de mínimos cuadrados está en una sola función (`_log_linear_fit`), compartida con `least_squares_growth`.

4. **Tipo sin riesgo con segunda fuente primaria** (`tools/treasury.py`).
   - Si FRED falla se lee el CSV diario del Tesoro de EE. UU., la fuente original de DGS10, sin clave. La columna "10 Yr" se busca por nombre y la fecha se ordena, no se da por hecha.
   - `source` dice qué fuente se usó. El 4,2 % estático queda solo para cuando fallan las dos, y se dice en el desglose del WACC.

5. **Comparables: solo la capitalización** (`PolygonAdapter.fetch_market_cap`). Una llamada por comparable en vez de tres. El precio y el rango de 52 semanas de un comparable no se usaban, y las 15 llamadas seguidas provocaban errores 429.

## Consecuencias

- OC: ROIC FY2025 del 1,9 % al 10,5 %, tipo efectivo del 37 % al 22,7 %, EV/EBIT del 42× al 11,5×, EPV $119 (por debajo del precio). KHC: ROIC 1,2 %. Las empresas sin deterioros no cambian (AAPL, CGNX, ACMR); AZO (un deterioro en 2018) apenas se mueve.
- Las cifras de EBIT que ven el informe y el Expert dejan de ser las reportadas en los años con deterioro; el flag lo dice siempre. Un deterioro **sí** es información sobre la asignación de capital. La sigue viendo el Expert, ahora como hecho separado y no mezclada en la rentabilidad operativa.
- Los fixtures antiguos sin `impairment_charges` no cambian (casos congelados de evals idénticos).
- **Pendiente de la puerta de evals:** el contexto del Value Expert cambia (EBIT ajustado, fila de ROIC no medible). Va con la deuda ya registrada en `tests/evals/baselines/pending_gate.json`.
- **Límites conocidos:**
  - Un deterioro de operaciones discontinuadas etiquetado a nivel de empresa se sumaría a un EBIT de operaciones continuadas. El flag con importes lo hace visible.
  - La cobertura de intereses con EBIT normalizado puede dar ratings sintéticos mejores que los de las agencias (OC: rating sintético alto frente a BBB real). El efecto en el WACC es pequeño (peso de la deuda × diferencial).
- **Comparables automáticos (no resuelto aquí):** de 5 empresas, solo QLYS nombra competidores cotizados en su 10-K (CGNX y NTAP describen categorías, OC no menciona ninguno). Extraer nombres del 10-K ayudaría a una minoría y exige un cambio en el prompt del agente Competitive. Queda en `docs/mce-evolution.md` con su trigger.
