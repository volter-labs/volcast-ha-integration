# Unreleased — Volcast 2.0 beta (draft, not released)

This is a **pre-release** for testers of the Volcast 2.0 app. It replaces all earlier 2.0.0 betas. The stable line
is unchanged; stay on it unless you were invited to the 2.0 beta.

## What's new

- **Write budget counted per register** — the daily write budget for the inverter's non-volatile memory is now counted per register, so a register written through two keys (for example the schedule switch and the restore word) uses one shared count. A schedule rewrite starts only when the whole sequence, plus a possible restore of the owner's programs, fits in the daily budget. Otherwise the schedule stays on with the previous programs, and the inverter is not left switched off.
- **Two new Repairs issues** — one warns when the time-of-use program sensors stop refreshing, so control cannot follow the plan. The other warns when the schedule has been off for more than 30 minutes after a protective switch-off or an unfinished restore of the owner's programs.
- **Write-budget Repairs issue covers the daily limit too** — the existing write-budget Repairs issue also explains when the integration is close to the daily limit, not only when the limit has been reached.
- **Diagnostics show write counts per register** — the direct-control section of the diagnostics now lists the frames written in the current window for each register, next to the existing per-key counts.

## Upgrade notes

- No configuration change is needed. The budget limits themselves are unchanged.
