# Throughput: manuscript and local V5 pilot

Author clarification: day-over-day gross and RO count, together with open RO count and gross. Governing architecture remains the frozen September 13, 2026 design.

## Manuscript

Added Chapter 7, Throughput (1,939 words), after the advisor chapter. Former chapters 7-10 are now 8-11. Existing manuscript prose, including author edits, is preserved. Native Word refreshed contents and fields; 72 pages rendered and visually inspected. Text preservation, comment anchors and unchanged-page bodies verified in `manuscript-throughput/verification.json`.

Current dated master: Personal OneDrive/2026/book files/The_Durable_Dealership_Current_Master_2026-11-28.docx. Prior November 26 master retained. New chapter remains an author-review draft, with explicitly hypothetical examples.

## Implemented local pilot

`local-v5-app` now includes Teams > Throughput (`/throughput`). Reviewed source snapshots capture posted gross, posted RO count, full-WIP open RO count and actual-cost or estimated-margin open gross. Sources, population, period basis, valuation reference and cutoff are retained. The comparison requires consecutive dates and matched bases/populations; MTD changes are labeled separately and never bridged across months. Revisions are retained in a separate local `.throughput.sqlite` sidecar.

Saved route-sheet queues identify the next handoff. Optional paired, complete RO snapshots support a stock bridge with explicit closure evidence. A disappearance does not establish closure. Ready-to-post statuses identify closure review rather than verified physical completion. RO delays do not establish technician lost time. No unsupported throughput rates, repair ages or cycle times are invented.

Financial and RO follow-up drafts enter existing local Management Intelligence, Action & Follow-Up and MI Recap. A manager chooses the action, owner, due date and expected result. Stale source evidence is rejected on review/save. This remains local pilot persistence, not canonical governed production persistence or a deployment claim.

## Source method reviewed

Daily Report DL/report_work/build_report.mjs: Openttl.xlsx is full WIP; Open RO.xlsx is a completed-work subset and is not additive. Open gross is estimated using pay-type revenue and current store margins. Changes to those margins can change valuation without RO movement. MTD DOC changes can include prior-date revisions. No real daily financial figures were imported during this implementation.

## Verification

- 29 focused tests passed, including throughput and Team Performance.
- Full suite: 140 passed, 7 pre-existing Windows SQLite URI/file-open failures, 68 subtests passed.
- Browser: reviewed source entry, save/reload, comparison, human decision, observed result and Recap verified using disposable QA data. Actual pilot correctly shows financial comparison unavailable until reviewed sources exist.
- Desktop and mobile inspected; tables scroll within their containers on narrow screens.
- Evidence: local-pilot/results/throughput-browser-verification.json and screenshots. Working Honda beta data was not populated with QA records.

## Pending implementation

Automatic Washington report import; reconciled real daily financial source history; canonical evidence/decision persistence; deployment and operational acceptance. Real arrival/completion timing and rates require validated event history. These are implementation backlog items, not reasons to reopen architecture.

## Companion resources proposal

Add a four-measure daily throughput worksheet, source/cutoff checklist and open-work reconciliation example to the proposed reader resources. Hosting, price and access remain undecided; no URL, checkout or public offering exists.
