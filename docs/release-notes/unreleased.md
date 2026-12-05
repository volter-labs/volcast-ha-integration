# Unreleased

## What's new

- **Shorter device verification** — the verification trial now takes 1 hour instead of 24 hours.
- **Owner changes during the trial** — a change made by the owner during the trial becomes the new reference instead of stopping it. Repeated changes from another controller still stop the trial.
- **Running trials** — a trial that has already run for longer than 1 hour completes at the next step after the update.

## Fixes

- **Retry after a stop** — retrying a stopped verification no longer stops again because of inverter values seen before the stop.
