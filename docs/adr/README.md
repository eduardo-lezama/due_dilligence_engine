# Architecture Decision Records

Decisiones arquitectónicas del sistema, numeradas e inmutables. Cambiar una decisión requiere un ADR nuevo que **supersede** al anterior, no editar el original.

## Formato
Cada ADR sigue: Status · Context · Decision · Consequences · Alternatives.

## Estados posibles
- **Proposed**: en discusión
- **Accepted**: vigente
- **Superseded by ADR-NNN**: reemplazada
- **Deprecated**: ya no aplica pero no reemplazada

## Índice

| # | Título | Status | Fase afectada |
|---|---|---|---|
| [001](ADR-001-analyst-first.md) | Analyst-first, screener deferred | Accepted | 1–4 |
| [002](ADR-002-markets-order.md) | Mercados por orden US → CAD → EU | Accepted | 1, 3 |
| [003](ADR-003-supervisor-parallel-specialists.md) | Supervisor + especialistas paralelos (Opción B) | Accepted | 1+ |
| [004](ADR-004-provider-abstraction.md) | Provider abstraction Claude primary + OpenAI fallback | Accepted | 0+ |
| [005](ADR-005-hallucination-control-by-architecture.md) | Control de alucinaciones por arquitectura, no por crítica | Accepted | 0+ |
| [006](ADR-006-socratic-hitl.md) | Socratic HITL en 2 checkpoints | Accepted | 1 |
| [007](ADR-007-sqlite-markdown-storage.md) | SQLite + markdown para storage Fase 1 | Accepted | 1 |
| [008](ADR-008-vector-rag-deferred.md) | Vector RAG diferido a Fase 2 | Superseded by ADR-013 | 1, 2 |
| [009](ADR-009-verdict-plus-analysis.md) | Value Expert: análisis estructurado + veredicto | Accepted | 1 |
| [010](ADR-010-nas-deploy-target.md) | Deploy target NAS QNAP TS264 | Accepted | 5 |
| [011](ADR-011-us-data-sources.md) | Fuentes de datos US Fase 1 | Accepted | 1, 3 |
| [012](ADR-012-management-agent-data-sources.md) | Fuentes de datos Management Agent (EDGAR trifecta + Tavily) | Accepted | 1b+ |
| [013](ADR-013-rag-trigger-same-ticker.md) | RAG trigger redefinido a re-análisis mismo ticker | Accepted | 2.5, 3 |
| [014](ADR-014-citations-news-attribution.md) | Citation visibility y news attribution en reports | Accepted | 2 |
| [015](ADR-015-peer-comparison-user-supplied.md) | Peer comparison user-supplied en Checkpoint 1 | Accepted | 2 |
| [016](ADR-016-earnings-transcripts-primary-source.md) | Earnings call transcripts como primary source | Accepted | 2 |
| [017](ADR-017-8k-event-tracking.md) | 8-K event tracking desde EDGAR | Accepted | 2 |
| [018](ADR-018-socratic-checkpoints-v2.md) | Socratic Checkpoints v2 — preguntas ancladas en datos | Accepted | 2 |
| [019](ADR-019-value-expert-prompt-v2.md) | Value Expert prompt v2 — síntesis sobre rúbrica | Accepted | 2 |
| [020](ADR-020-checkpointer-deferred-to-phase-5.md) | SqliteSaver checkpointer diferido a Phase 5 | Accepted | 2, 5 |
| [021](ADR-021-performance-metadata-tracking.md) | Performance metadata tracking — latencia y coste | Accepted | 2.5 |
| [022](ADR-022-small-cap-display-and-dcf-growth-methodology.md) | Small-cap display formatter + DCF growth methodology | Accepted | 2+ |
| [023](ADR-023-roic-methodology-and-capital-returns.md) | ROIC robusto (fallback Greenblatt-light) + capital returns en schema | Accepted | 2+ |
| [024](ADR-024-moat-calibration-rubric.md) | Moat calibration rubric — criterios estrictos para wide moat | Accepted | 2+ |
| [025](ADR-025-quarterly-data-integration.md) | Quarterly data integration — 8-K Item 2.02 + 10-Q XBRL snapshot | Accepted | 2+ |
| [026](ADR-026-thesis-break-validation.md) | Thesis-break self-consistency validation framework | Accepted | 2+ |
| [027](ADR-027-near-term-growth-transparency.md) | Near-term growth transparency — 5-layer pattern para parámetros DCF críticos | Accepted | 2+ |
| [028](ADR-028-external-api-preflight-quota-check.md) | External API pre-flight quota check (Tavily) | Accepted | 2+ |
| [029](ADR-029-three-stage-dcf-and-epv.md) | 3-Stage DCF con Damodaran Fade + EPV Anchor + WACC Advisory | Accepted (superseded in part by 033) | 2+ |
| [030](ADR-030-valuation-convergence-signaling.md) | Valuation Methods Convergence Signaling (4-method tabla + Rule #21) | Accepted (thresholds amended by 033) | 2+ |
| [031](ADR-031-llm-in-loop-validation.md) | LLM-in-the-Loop Validation para thesis-break self-check | Accepted | 2+ |
| [032](ADR-032-structured-outputs-fail-loud.md) | Structured outputs nativos y fail-loud en la capa LLM | Accepted | H1 |
| [033](ADR-033-fcff-wacc-equity-bridge.md) | FCFF a WACC real + equity bridge común a DCF, EPV y reverse DCF | Accepted | H1 |
| [034](ADR-034-cyclical-normalization.md) | Normalización cíclica: las cíclicas se valoran en su nivel mid-cycle | Accepted | Post-H1 |
| [035](ADR-035-document-tables-deterministic.md) | Datos de tablas de documentos primarios: por estructura, no por el LLM | Accepted | Post-H1 |
| [036](ADR-036-evidence-gate.md) | Control de evidencia: especialista sin citas verificadas = hueco de datos | Accepted | Post-H1 |
| [037](ADR-037-strict-checkpoint-deserialization.md) | Deserialización estricta del checkpointer con allowlist calculada | Accepted | Post-H1 |
| [038](ADR-038-value-expert-eval-harness.md) | Harness de evaluación del Value Expert y puerta de cambios | Accepted | H2-1 |
| [039](ADR-039-specialist-model-gpt-6-luna.md) | Modelo de los especialistas: gpt-6-luna (sustituye a gpt-4o-mini) | Accepted | H2-6 |
| [040](ADR-040-expert-model-gpt-6-1-sol.md) | Modelo del Value Expert y del Critic: gpt-6.1-sol (sustituye a gpt-5.4-mini) | Accepted | H2-6 |
| [041](ADR-041-verdict-taxonomy.md) | Taxonomía de veredicto BUY/WATCHLIST/PASS/SELL con decisión numérica en código | Accepted — parcialmente sustituido por ADR-044 | H2-2 |
| [042](ADR-042-data-normalization-at-edgar-boundary.md) | Normalización de datos de EDGAR en la frontera: periodo fiscal, acciones multiclase, caja combinada, beneficio neto | Accepted | F0 |
| [043](ADR-043-block-a-robust-valuation-and-quality-signals.md) | Bloque A: base de 5 años, crecimiento por tendencia de ventas, tipo sin riesgo vivo, escenarios, scores contables, seguimiento de aciertos | Accepted | Bloque A |
| [044](ADR-044-decision-by-expected-return-vs-hurdle.md) | Decisión por rentabilidad esperada frente a un listón explícito (sustituye en parte a ADR-041) | Accepted | Bloque B |
| [045](ADR-045-one-page-report-and-shared-facts.md) | Informe de una página, hechos deterministas compartidos y comparables sugeridos | Accepted | Bloque B |
| [046](ADR-046-normalized-ebit-and-measurability.md) | EBIT normalizado sin deterioros, ROIC no medible visible, aviso de pico contra la tendencia y tipo sin riesgo con segunda fuente | Accepted | Análisis reales 2026-12 |
| [047](ADR-047-ltm-valuation-base.md) | Base de valoración de los últimos doce meses (LTM): ejercicio + YTD − YTD anterior del último 10-Q, balance del 10-Q en el puente | Accepted | Bloque LTM |

## Cómo añadir un ADR
1. Crear `ADR-NNN-slug.md` incrementando N.
2. Usar el formato estándar (ver ADRs existentes).
3. Añadir fila a la tabla arriba.
4. Si supersede otro, actualizar el status del anterior a "Superseded by ADR-NNN".
