# V5 guided store setup — implementation checkpoint

Baseline: `2cd4e2e`, September 13 architecture unchanged.

## Implemented
- Nine ordered setup steps: Store Information, Team Setup, DPO, Technician Schedules, Monthly Forecast, Route Sheet, Technician Hours, MTD Metrics, Setup Review.
- Month selector and server-derived readiness checks, next incomplete step, completion counts, checkmarks and clear review/pending states. The active roster is the current non-retired roster; historical readiness is not a reconstruction of employment history.
- Back to Store Setup and previous/next controls on setup-related pages; guided save/continue paths. The guided roster import only imports roster identities; older standalone import remains unchanged.
- DPO template prefilled with current active technician numbers and planning values. Strict CSV validation, preview, review confirmation, downloadable traceable JSON proposal (source hash, store/member identity, effective date, values and reasons). No legacy DPO mutation and no canonical authorization. A verified, exact-scope effective-dated record covering the selected month is required for the green DPO check.
- Schedule template prefilled with prospective existing work shifts or blank rows for current active technicians. Explicit dated work rows, preview with stale-data check, explicit approval, atomic application, and protection of PTO, training, holidays and other non-WORK exceptions. No inferred deletes or changes to omitted dates; existing duplicate entries are rejected. This is prospective only.
- Forecast is a separate step after schedules, with the existing forecast inputs shown directly. Saved forecast and shared inputs are used for readiness; the current month's planned hours are compared with the saved forecast.
- Route Sheet and Tech Hours retain the existing CDK preview/apply workflows. Readiness distinguishes dated audited orders and imported booking provenance from unrelated or manual rows. MTD is last before review.
- No schema migration, formula change, or authority change.

## Boundaries and remaining work
- DPO proposal export is **not** executable authorization. Existing canonical approval is explicitly a non-executable preview. Integrate the canonical Employee, Assignment, Role/capability, effective-date review and authorization application before enabling governed writes or calling DPO complete on the basis of an import. The reviewed JSON includes proposed approvals but requires the canonical scope and authority review; it is not a complete canonical review request.
- The existing financial forecast and MTD edit screens are current-period tools. Historical months can be inspected on setup and saved forecast history, but they cannot be overwritten through the guided links. The MTD step follows the existing prior-workday reporting date.
- Schedule readiness checks valid single entries for each active technician and presence of WORK shifts, not planned coverage for every possible workday. Managers still need to confirm complete expected shifts and reconciliations; setup readiness does not certify operational or governed MI evidence. Forecast refresh is checked by expected hours, not an immutable input dependency version.
- A local walkthrough against Honda pilot data is still required. No production database is accessed by implementation tests.

## Verification
Run `python -m pytest -q tests` against the repository. The new route tests use disposable SQLite fixtures and cover ordering, return links, scope isolation, preview/approval, effective-dated DPO readiness, protected schedule exceptions, stale previews, CSRF, and month-scoped evidence.
