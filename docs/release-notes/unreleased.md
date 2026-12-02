# Unreleased — Volcast 2.0 beta (draft, not released)

This is a **pre-release** for testers of the Volcast 2.0 app. It replaces all earlier 2.0.0 betas. The stable line
is unchanged; stay on it unless you were invited to the 2.0 beta.

## What's new

- **Two new Repairs issues** — one warns when the time-of-use program sensors stop refreshing, so control cannot follow the plan. The other warns when, for more than 30 minutes, the schedule has stayed off after a protective switch-off or the return to the owner's programs has not finished — also after Volcast control was turned off, and the 30 minutes keep counting across a Home Assistant restart. It clears once the schedule is back on or the owner's programs are restored.
- **Write-budget Repairs issue covers the daily limit too** — the existing write-budget Repairs issue also explains when the integration is close to the daily limit, not only when the limit has been reached.
- **Diagnostics show write counts per register** — the direct-control section of the diagnostics now lists the frames written in the current window for each register, next to the existing per-key counts.

## Fixes

- **Write budget counted per register** — the daily write budget for the inverter's non-volatile memory is now counted per register, so a register written through two keys (for example the schedule switch and the restore word) uses one shared count. A schedule rewrite starts only when the whole sequence, plus a possible restore of the owner's programs, fits in the daily budget. If it does not fit, the schedule stays on with the previous programs. The exception is a change toward a safer setting (for example, removing grid charging): its switch-off is still written when the budget is short, is limited per day, and the schedule stays off (self-consumption) until a full rewrite succeeds. The Repairs issue above reports it if this lasts more than 30 minutes.

## Upgrade notes

- No configuration change is needed. The budget limits themselves are unchanged.
