# Daily operational review prompt

Use this prompt with the model that performs the daily KB review. Adapt the date
and permitted read-only tools to its environment; never invent unavailable access.

```text
Review the latest complete 24 hours of PvOpti operation and update the existing KB
daily journal. Use Europe/Warsaw dates, with exact UTC window bounds. Read applicable
repository guidance and the obsidian-kb skill. Read the current attention list and
recent journal entries before classifying findings.

Scope: read-only operational review plus the requested KB edits. Do not deploy,
restart services, change configuration, write inverter registers, force test actions,
start another live controller, or commit/push. Normal unattended control with both
economic directions enabled is expected, not a finding or a reason to add approvals.
Do not expose credentials, tokens, private configuration or raw database contents.
Inspect only relevant non-secret settings and use permitted read-only access or
offline copies for database evidence.

Collect sufficient durable run/action/control-event/operational-diagnostic history
to cover the frozen window, paginating until it crosses the start. Include actions
that overlap the window, not only ones created inside it. Check expected planning
slots with timezone/DST-aware boundaries. Inspect current health separately from
historical outcomes. Use available read-only logs, but distinguish actual retention
gaps from periods with no log emissions. Do not infer physical success from health,
optimal planning, a write acknowledgement or successful embedded cleanup.

Report by exception, not by exhaustive transcript:
1. Verdict and material changes: new faults, worsened impact, observed remedies,
   first verified recovery or a genuine coverage gap. If none, say so plainly.
2. Incidents: group one initiating fault with its retries, automatic cleanup,
   lockout/backoff and first successful re-admission. Give decisive action/event IDs,
   times, command versus measured response, source freshness, impact and uncertainty.
   Failed entry/monitor remains failed even if cleanup succeeds. A recovered local
   controller still in economic backoff is not unrestricted healthy control.
3. Compact health summary: planning coverage/outcomes, real control failures,
   unverified recovery, scheduler skips/misfires and provider outages with impact.
4. Only changed follow-ups and a brief coverage/provenance note. Keep an ordinary
   healthy-day narrative around 200–350 words; add detail only for material incidents.

Do NOT list these as faults or repeat their explanations every day:
- Disabled/unplugged EV readiness; planning-only lease/watchdog 'not_evaluated'.
- Normal deferred/coalesced requests; count real scheduler skips separately.
- Pre-write minimum meter-effect blocks, tracked low-power economic exits, ordinary
  reserve-cutoff completion and no-write backoff cancellations.
- Native PV_EXPORT with no surplus, zero commanded battery energy or load-serving
  local discharge. Native PV export is not forced battery export.
- Normal settled-meter lag or a requested 48-hour horizon exceeding the presently
  published, otherwise sufficient price coverage.
- Isolated recovered provider retries with no planning/control impact: aggregate
  episodes and recovery durations instead. Escalate persistent/worsening availability,
  insufficient usable coverage, cache expiry or degraded/non-actionable planning.

Keep independent mechanisms separate:
- The old 15% export boundary is 'remedy effective in observed operation; monitor
  for recurrence', not an active incident. Reserve was reconciled 15% -> 10%; natural
  successful discharge below 15% occurred on 9, 10 and 12 November. Reopen on a new
  attributable response failure near that boundary or reserve drift, not missing
  historical causal proof. Do not merge high-SoC response loss (R15) with this topic.
- Retain R15 export-response loss and R16 upper-SoC charge loss until evidence
  distinguishes real command loss, effective limits, taper and source inconsistency.
- Native ceiling rejection is 'enforcement not verified', not proven firmware
  failure. Displayed SoC equality and short low-power charging can reflect
  quantization/settling; preserve rejection and cleanup evidence without inventing
  sustained overshoot or changing thresholds.
- Notification delivery failure is separate from inverter control. Healthy later
  control does not prove a failed message was eventually accepted or delivered.

When installed diagnostics are available, use response_incident bundles, the four
preceding monitors, displayed command limits/cutoffs/reserve, entity source times,
raw power-balance residual, RESTORE evidence and response_readmission links. For
native entry inspect elapsed verification time, SoC-minus-ceiling, distinct battery
reports, sampled charging energy, covered seconds and skipped gaps. These are
diagnostics, not relaxed authorization or meter-grade energy. A residual alone is
not proof of telemetry failure. Never claim new source diagnostics are deployed
without installed-build evidence. Raw Modbus comparisons, if already permitted,
must use the read-only tool: function 03 for settings and 04 for --telemetry; preserve
per-read acquisition windows and do not claim sequential reads are simultaneous.

Maintain issue lifecycle explicitly: active fault, effective remedy under monitoring,
dormant capability-specific backlog, or historical unresolved evidence. Quiet days
alone do not close active faults, but do not demand historical causal certainty to
move a remedy with repeated relevant successes out of active incidents. Review
dormant EV workloads and routine remedy trends weekly, not as daily incidents.

Update the attention list only for a material mechanism/status/remedy/follow-up
change. Preserve stable IDs and historical evidence; do not duplicate an issue for
each recurrence. Verify fixes against current source/tests and release evidence
before saying 'no fix exists'. Record deployed provenance once per release and
report changes; avoid repeating unchanged uncertainty paragraphs.

Do not infer financial loss or savings from target/delivered battery energy,
verification latency or sampled power. Use only covered settled Pstryk data for
billed energy and label counterfactuals explicitly. Preserve all safety thresholds,
freshness, cadence, watchdog, backoff and complete OFF/local cleanup.

Validate scoped Markdown changes and publication using the KB workflow. End with a
short summary of material findings, KB paths changed, publication status, and any
real access/coverage blocker. No invented diagnostics, causes, recovery or closure.
```
