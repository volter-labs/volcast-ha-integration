"""Przejęcie z zerowaniem nastaw przed włączeniem przełącznika: zero, którego ramka nie wyszła (`NOT_SENT`, np.
nieudany świeży odczyt przed zapisem), nie jest odmową urządzenia — raport sekwencji przekazuje je do `commit`
jako `not_sent` (nie odmowa, nie wynik niepewny)."""
from __future__ import annotations

import pytest

from custom_components.volcast.control import executor as ex_mod
from custom_components.volcast.core.write_sequence import NOT_SENT
from tests.control.test_executor import plan
from tests.control.test_executor_direct import issues  # noqa: F401 — fixture
from tests.control.test_executor_direct_handback import rig  # noqa: F401 — fixture

ZERO_KEYS = ("charge_power_w", "discharge_power_w")


@pytest.mark.asyncio
async def test_takeover_zero_write_not_sent_reaches_commit_as_not_sent(rig, issues, monkeypatch):
    h, plant = await rig()
    await h.start(raw=plan(2000))
    writer = h.io.writer
    real = writer.async_write
    seen: list[str] = []

    async def first_zero_not_sent(w):
        if w.key in ZERO_KEYS and not seen:
            seen.append(w.key)
            return NOT_SENT                         # bez ramki: rejestr nietknięty
        return await real(w)
    writer.async_write = first_zero_not_sent
    reports = []
    real_commit = ex_mod.commit

    def spy(decision, report, memory, *a, **kw):
        reports.append(report)
        return real_commit(decision, report, memory, *a, **kw)
    monkeypatch.setattr(ex_mod, "commit", spy)
    await h.cycle()
    assert seen, "no takeover zero write"
    key = seen[0]
    assert reports and key in reports[-1].not_sent and key not in reports[-1].ambiguous
    assert key not in h.ex._memory.denied
    assert key not in h.ex._memory.uncertain
    assert h.ex.last_decision.status == "write"
