# V5 guided store setup — single initial roster import

Baseline: `2cd4e2e`, first guided setup revision `77cdfe3`, September 13 architecture unchanged.

## Implemented

- Nine ordered steps: Store Information & Initial CSV, Team Setup Review, DPO Review, Technician Schedules Review, Monthly Forecast, Route Sheet, Technician Hours, MTD Metrics, Setup Review.
- The initial CSV accepts the legacy roster header (Type, Name, Number, Team, Level, 10_Wk_FRH, 10_Wk_Days_Off, Work_Days, Start_Time, End_Time, Lunch_Start, Lunch_End) plus optional Retired_On and DPO. It uses store-scoped DMS identities. A positive explicit planning DPO is supported; otherwise the existing ten-week FRH / (50 − days off), rounded to one decimal, initializes planning input. No default hours or DPO are invented for missing data.
- The review preview shows proposed personnel, planning DPO, prospective shift additions, protected exceptions and discrepancies. Explicit confirmation applies initialization in one database transaction with a stale-preview and store/user/month scope check. The source hash is retained in a local receipt and new schedule entries' notes. Existing identities, nonblank DPO inputs including existing governed record sources, and existing shifts are preserved rather than overwritten; omissions never delete records. Historical dates are not modified. A recurring pattern is materialized only for the current/future portion of the selected month, with holiday protection. Advisor patterns are not stored as technician shifts.
- Steps 2–4 show saved data, latest CSV source values where applicable, individual corrections, and explicit Validate & Continue after initial import. Validation receipts are local, store/month/step-scoped, bound to exact current data and the source receipt. Changes invalidate an affected review. Older already populated stores without a receipt still have structural readiness checks.
- Operational planning readiness and canonical DPO authority are separately presented. DPO setup checks complete for positive planning inputs and, after combined import, explicit manager review. The verified-authority count remains separate; no canonical DPO record or delegation is created. The original dedicated DPO CSV proposal export remains optional and non-executable.
- Schedule readiness checks valid entries for all active technicians, presence of WORK shifts, no duplicates, and manager validation after initial import. Managers see stored shift pattern and exceptions. Optional existing bulk schedule preview/apply and one-off corrections remain available.
- Month selector, dynamic readiness, checkmarks and Back to Store Setup / previous / next navigation. Current-month forecast inputs shown directly; existing formula and save logic remains unchanged. Route Sheet, Technician Hours and MTD retain their independent operating download/entry sources.
- No schema changes or production data access.

## Boundaries

- A reviewed operational setup does not certify governed True Potential or DPO authorization. Existing canonical approval is explicitly a non-executable preview. Canonical Employee/Assignment/Role/capability and effective-date authorization application remain pending.
- Shop identity, access, bay counts and financial inputs are separate from the roster CSV. The existing financial forecast and MTD edit screens are current-period tools; historical months are inspectable but not overwritten by guided CSV initialization. The active roster reflects current non-retired technicians, not a reconstructed historical employment timeline.
- Local import/validation receipts live under Flask's instance directory. They are not canonical source authorization records. If receipt storage fails after a successful DB transaction, the interface reports that the data was saved without a receipt. No cross-resource atomicity is claimed. Multiple users may review; any subsequent input change invalidates the relevant validation.
- The initial import deliberately does not replace established DPO values or existing shifts: managers see discrepancies and can correct them individually or use the optional schedule correction workflow. Existing standalone legacy team upload remains available outside the guided flow for compatibility.
- Honda pilot walkthrough with the actual CSV remains to be performed.

## Verification
Run `python -m pytest -q tests`. Full suite: 174 tests and 68 subtests passed using disposable fixtures. New tests verify combined initialization, original header compatibility, exact store scoping, no defaults, exception preservation, idempotent repeat import, malformed input rejection, stale preview, CSRF, validation and invalidation after one-off changes.

Clock parsing accepts both H:MM and HH:MM (including Excel-exported 7:00), while rejecting malformed, out-of-range and non-24-hour values.

Technician Level is part of the initial CSV preview and the Team Setup Review. Reviewed levels populate new technicians and update matching active existing technicians without changing their DMS identity, prior DPO or existing shifts. Missing levels are flagged and block Team Setup validation. Labels are preserved as entered (trimmed), not translated into a canonical skill taxonomy.
