# Joint-solver native-dispatch bounds (14 October 2026)

Addresses KB proposition **R3 — joint economic-search performance**. Committed
as `4f29065`, deployed to HpeNas with release `72c1853` on 14 October. Runtime
source manifests matched; bootstrap planning reached a joint optimum in
2.887 seconds. See [release evidence](2026-10-14_RELIABILITY_RELEASE.md).
A sustained operational timeout-rate comparison remains follow-up work.

## Applied change

`ev_optimisation.native_case()` now returns the native charge/discharge energy
caps already calculated for each discrete EV case. `mode_optimiser.optimise_modes()`
adds two weighted upper bounds per interval:

- local charge ≤ sum of each case's charge cap × its selection;
- local discharge ≤ sum of each case's discharge cap × its selection.

EV off/full/final-remainder selections form a nonnegative partition summing to
one. With integer choices, these bounds follow from the existing selected-case
constraints; exceptional modes already force local charge/discharge to zero.
They therefore preserve integer feasibility while strengthening the fractional
relaxation, where separate conditional case constraints allow overly loose
battery dispatch. No new variables or integer choices are introduced.

The candidate set, energy accounting, objective, physical/reserve limits,
readiness-first solve, 60-second total budget and optimal-final-solve admission
are unchanged. Fixed-EV timeout recovery remains available.

## Matched-input offline evidence

The retained normalized `solver_replay` inputs were extracted on 14 October from
the existing SQLite database using `mode=ro` in a network-disabled container.
Only the private snapshot was saved for repeated offline solves; no service,
HA, MQTT or control path was started. All comparisons use that frozen snapshot.

- Source run: `8eff816b05b64795b9451ce089639842`.
- Input fingerprint:
  `1b5ccbc16e6ac9bd172d86255d81a49d059059272a0000aae882578708a7d736`.
- HiGHS **1.15.1**, one thread, production 60-second total budget.
- **72 intervals**, **38 EV candidates**, **1,265 variables / 333 integer variables**.
- Economic-stage constraints: **3,966 → 4,110** (+2 per interval).

| Three repeated solves | Before | After |
|---|---|---|
| Total time, seconds | 39.278 / 39.250 / 39.272 | 5.779 / 5.974 / 6.040 |
| Median, seconds | 39.272 | 5.974 |
| Economic stage | Time limit in all three | Optimal in all three |
| Fixed-EV recovery | 3/3 | 0/3 |
| Final scope | Battery with feasible EV fixed | Joint within existing EV candidates |
| Objective, PLN | −0.097442121 | −0.220766038 |
| Readiness objective | 0 | 0 |

This is approximately **84.8% lower median local elapsed time** on one retained
workload. The objective improves by **0.123324 modeled PLN** on that workload,
not realized billing savings. Before/after measurements used the same dev image
(`sha256:f20474de4487176edb6714d7f08cd304b23cdad4cb74dbddf77afbe24df64a80`)
and frozen inputs. The final after measurements ran after the test/build jobs
completed. Local host load can still affect timings; this is not a general
hardware-performance guarantee. An earlier after series overlapping focused
tests also reached joint optimality in 5.838–6.118 seconds. All runs retained
the same input fingerprint; the new joint solutions have zero reported gap.

An initial experiment tightening the generic import-headroom relaxation did
not improve this workload and was reverted. Only the measured native-case
weighted bounds are retained.

## Verification

Six new exhaustive EV/native-transition comparisons in
`tests/test_ev_integration.py::test_joint_native_bounds_preserve_exhaustive_ev_optimum`
pass. They check the integer objective against independent physical replay with
a remaining-duration first slot, negative import price, PV clipping, an
unavailable EV slot and initial battery states below/at/above reserve.

Existing focused EV, mode, handover, non-optimal-admission and export-margin
tests: **180 passed** before adding the six new cases. Full repository gate,
run in order on 14 October:

1. `make test`: **813 passed**.
2. `make lint`: passed.
3. `make typecheck`: passed, **39 source files**.
4. `make fe-build`: passed.

The frontend build reported its bundle-size warning and one high dependency
advisory; this solver change does not update frontend dependencies. The Python
suite emitted the existing HTTP-client deprecation warnings.

## Remaining evidence

One retained timeout is not a production workload distribution. Following the
verified ansible-nas deployment, compare joint-search timeouts, solve durations,
readiness and scope across ordinary planning windows before closing the
operational R3 issue. Preserve attribution to deployed source and do not
interpret quiet days or fixed-EV recovery as globally optimal EV scheduling.

The private snapshot and detailed timing captures are temporary scratch files
under `/tmp/opencode/pvopti-solver-*`; they may be pruned. Essential sanitized
dimensions, fingerprint and results are preserved here. No normalized price or
telemetry arrays are committed or exposed by the API.
