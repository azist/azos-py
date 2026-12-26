"""
Pure-function tests of the TID rule evaluator `evaluate_task` against memory.tasks.prd.md §4 (no DB needed):
the §4.4 truth table, each rule's time boundary, the §4.3 antecedent matrix and invariant properties (§11.2)

Copyright (C) 2020 - 2026 Azist, MIT License
"""

from datetime import datetime, timedelta
from itertools import product

import pytest

import azos.sky.constraints as sz
from azos.sky.pgsgamemory import TaskStamp, evaluate_task


NOW = datetime(2026, 6, 1, 12, 0, 0)
GRACE = timedelta(seconds=60)
HOUR = timedelta(hours=1)
USEC = timedelta(microseconds=1)

AUTOFAIL = sz.TASK_MODE_AUTOFAIL
MANUAL = sz.TASK_MODE_MANUAL

NON_TERMINAL = (sz.TASK_STATUS_CREATED, sz.TASK_STATUS_RUNNING, sz.TASK_STATUS_RETRYING)
TERMINAL = (sz.TASK_STATUS_SUCCEEDED, sz.TASK_STATUS_BAD_REQUEST, sz.TASK_STATUS_FAILED,
            sz.TASK_STATUS_KILLED, sz.TASK_STATUS_STALE)

# memory.tasks.prd.md §9 status_msg catalog
MSG_CATALOG = {"started", "retries/failures", "all slices ok", "slice failed", "expired before start",
               "expired while running", "antecedent missing", "antecedent outcome", "no slices"}

# memory.tasks.prd.md §3: allowed TID transitions
ALLOWED = {
    sz.TASK_STATUS_CREATED:  {sz.TASK_STATUS_RUNNING, sz.TASK_STATUS_BAD_REQUEST, sz.TASK_STATUS_STALE},
    sz.TASK_STATUS_RUNNING:  {sz.TASK_STATUS_RETRYING, sz.TASK_STATUS_SUCCEEDED, sz.TASK_STATUS_BAD_REQUEST,
                              sz.TASK_STATUS_FAILED, sz.TASK_STATUS_STALE},
    sz.TASK_STATUS_RETRYING: {sz.TASK_STATUS_SUCCEEDED, sz.TASK_STATUS_BAD_REQUEST, sz.TASK_STATUS_FAILED,
                              sz.TASK_STATUS_STALE},
}


def ev(*, status=sz.TASK_STATUS_CREATED, mode=AUTOFAIL, now=NOW, sd=NOW - HOUR, ed=NOW + HOUR,
       ant=None, has_ant=None, ant_inflight=False, ant_success=True, n=3, s=0, f=0, r=0, x=0, rc=0) -> TaskStamp | None:
    """Calls `evaluate_task` with defaults: created task in its window, 3 fresh slices, no antecedent"""
    return evaluate_task(status=status, mode=mode, now=now, sd_utc=sd, ed_utc=ed,
                         has_antecedent=(ant is not None) if has_ant is None else has_ant, ant_status=ant,
                         ant_inflight=ant_inflight,
                         antecedent_success=ant_success, n=n, s=s, f=f, r=r, x=x, rc=rc, grace=GRACE)


def st(stamp: TaskStamp | None) -> int | None:
    return None if stamp is None else stamp.status


#region §4.4 truth table

IN_WINDOW = dict(sd=NOW - HOUR, ed=NOW + HOUR)
BEFORE_SD = dict(sd=NOW + HOUR, ed=NOW + 2 * HOUR)
AFTER_ED = dict(sd=NOW - 2 * HOUR, ed=NOW - HOUR)            # now >= ed
AFTER_ED_GRACE = dict(sd=NOW - 2 * HOUR, ed=NOW - GRACE)     # now == ed + grace
WAY_AFTER_ED = dict(sd=NOW - 48 * HOUR, ed=NOW - 24 * HOUR)  # now >> ed

TRUTH_TABLE = [
    # (row, kwargs, expected status or None for "no change")
    (1,  dict(status=0, n=3, **BEFORE_SD), None),
    (2,  dict(status=0, n=3, **IN_WINDOW), 100),
    (3,  dict(status=0, n=3, **AFTER_ED), 600),
    (4,  dict(status=0, n=0, **IN_WINDOW), 400),
    (5,  dict(status=0, n=3, ant=100, **IN_WINDOW), None),
    (6,  dict(status=0, n=3, has_ant=True, ant=None, **IN_WINDOW), 600),
    (7,  dict(status=0, n=3, ant=500, ant_success=True, **IN_WINDOW), 600),
    (8,  dict(status=0, n=3, ant=500, ant_success=False, **IN_WINDOW), 100),
    ("8a", dict(status=0, n=3, ant=500, ant_inflight=True, ant_success=False, **IN_WINDOW), None),
    (9,  dict(status=100, mode=AUTOFAIL, n=3, s=1, x=1, rc=1, **IN_WINDOW), None),
    (10, dict(status=100, mode=AUTOFAIL, n=3, s=3, rc=1, **IN_WINDOW), 200),
    (11, dict(status=100, mode=AUTOFAIL, n=3, s=2, r=1, rc=2, **IN_WINDOW), 120),
    (12, dict(status=120, mode=AUTOFAIL, n=3, s=3, rc=2, **WAY_AFTER_ED), 200),
    (13, dict(status=120, mode=AUTOFAIL, n=3, s=1, f=1, x=1, rc=3, **IN_WINDOW), 500),
    (14, dict(status=100, mode=MANUAL, n=3, s=1, f=1, x=1, rc=3, **IN_WINDOW), 120),
    (15, dict(status=120, mode=MANUAL, n=3, s=2, f=1, rc=3, **WAY_AFTER_ED), None),
    (16, dict(status=100, mode=AUTOFAIL, n=3, s=1, rc=1, **AFTER_ED_GRACE), 600),     # C=2 pending, nothing in flight
    (16, dict(status=100, mode=MANUAL, n=3, s=1, rc=1, **AFTER_ED_GRACE), 600),
    (17, dict(status=100, mode=AUTOFAIL, n=3, s=1, x=1, rc=1, **AFTER_ED_GRACE), None),
    (18, dict(status=100, mode=AUTOFAIL, n=3, s=3, rc=1, **WAY_AFTER_ED), 200),
    (19, dict(status=550, n=3, s=1, **IN_WINDOW), None),
]


@pytest.mark.parametrize("row, kw, expected", TRUTH_TABLE, ids=[f"row{r[0]}-{i}" for i, r in enumerate(TRUTH_TABLE)])
def test_truth_table_01(row, kw, expected):
    """memory.tasks.prd.md §4.4 truth table"""
    assert st(ev(**kw)) == expected

#endregion


#region rule ids, messages and order

@pytest.mark.parametrize("kw, rule, msg", [
    (dict(status=0, n=0), "R-NEW-1", "no slices"),
    (dict(status=0, **AFTER_ED), "R-NEW-2", "expired before start"),
    (dict(status=0, has_ant=True, ant=None), "R-NEW-3", "antecedent missing"),
    (dict(status=0, ant=400), "R-NEW-4", "antecedent outcome"),
    (dict(status=0), "R-NEW-7", "started"),
    (dict(status=100, n=0), "R-RUN-1", "no slices"),
    (dict(status=100, s=3, rc=1), "R-RUN-2", "all slices ok"),
    (dict(status=100, f=1, rc=1), "R-RUN-3", "slice failed"),
    (dict(status=100, rc=1, **AFTER_ED_GRACE), "R-RUN-4", "expired while running"),
    (dict(status=100, r=1, rc=1), "R-RUN-5", "retries/failures"),
])
def test_rule_ids_01(kw, rule, msg):
    """Each rule reports its PRD id and the §9 catalog message"""
    v = ev(**kw)
    assert v is not None and v.rule == rule and v.msg == msg


def test_order_new_no_slices_beats_expiry_01():
    """R-NEW-1 (no slices) is evaluated before R-NEW-2 (expired)"""
    assert st(ev(status=0, n=0, **AFTER_ED)) == 400


def test_order_new_expiry_beats_antecedent_01():
    """R-NEW-2 beats antecedent rules: expired + running antecedent -> 600, not wait"""
    assert st(ev(status=0, ant=100, **AFTER_ED)) == 600


def test_order_new_antecedent_beats_start_date_01():
    """A rejecting antecedent stales the task even before its start date"""
    assert st(ev(status=0, ant=500, **BEFORE_SD)) == 600


def test_order_success_beats_expiry_01():
    """R-RUN-2 beats R-RUN-4: finished work is success even when completed long after ed"""
    assert st(ev(status=100, s=3, rc=1, **WAY_AFTER_ED)) == 200


def test_order_failure_beats_expiry_01():
    """R-RUN-3 (autofail) beats R-RUN-4 (expiry)"""
    assert st(ev(status=100, mode=AUTOFAIL, s=2, f=1, rc=1, **WAY_AFTER_ED)) == 500


def test_order_expiry_beats_partial_01():
    """R-RUN-4 beats R-RUN-5: retrying slices past ed+grace with nothing in flight -> 600"""
    assert st(ev(status=100, s=1, r=2, rc=2, **AFTER_ED_GRACE)) == 600


def test_manual_failed_never_stale_01():
    """Manual mode with a failed slice never goes stale, even long after ed (admin must stop it)"""
    assert st(ev(status=120, mode=MANUAL, s=1, f=1, r=1, rc=4, **WAY_AFTER_ED)) is None


def test_partial_by_run_count_only_01():
    """R-RUN-5 fires on RC > 1 alone (a slice was re-executed and then succeeded)"""
    assert st(ev(status=100, s=2, x=1, rc=2)) == 120
    assert st(ev(status=100, s=2, x=1, rc=1)) is None

#endregion


#region time boundaries

def test_boundary_start_date_01():
    """R-NEW-6 is `now < sd`: one microsecond before sd waits, exactly sd starts"""
    assert st(ev(status=0, sd=NOW + USEC, ed=NOW + HOUR)) is None
    assert st(ev(status=0, sd=NOW, ed=NOW + HOUR)) == 100


def test_boundary_end_date_created_01():
    """R-NEW-2 is `now >= ed`: exactly ed stales, one microsecond before starts"""
    assert st(ev(status=0, sd=NOW - HOUR, ed=NOW)) == 600
    assert st(ev(status=0, sd=NOW - HOUR, ed=NOW + USEC)) == 100


def test_boundary_end_date_grace_running_01():
    """R-RUN-4 is `now >= ed + grace`: exactly ed+grace stales, one microsecond before does not"""
    assert st(ev(status=100, rc=1, sd=NOW - HOUR, ed=NOW - GRACE)) == 600
    assert st(ev(status=100, rc=1, sd=NOW - HOUR, ed=NOW - GRACE + USEC)) is None


def test_boundary_running_within_grace_01():
    """A running task past ed but within grace is not stale yet"""
    assert st(ev(status=100, rc=1, sd=NOW - HOUR, ed=NOW - timedelta(seconds=1))) is None

#endregion


#region §4.3 antecedent acceptance matrix

@pytest.mark.parametrize("ant", NON_TERMINAL)
@pytest.mark.parametrize("ant_success", [True, False])
def test_antecedent_wait_01(ant, ant_success):
    """Non-terminal antecedent -> wait (stay 0)"""
    assert ev(status=0, ant=ant, ant_success=ant_success) is None


@pytest.mark.parametrize("ant_success", [True, False])
def test_antecedent_success_accept_01(ant_success):
    """Antecedent 200 is accepted either way"""
    assert st(ev(status=0, ant=200, ant_success=ant_success)) == 100


@pytest.mark.parametrize("ant", [400, 500, 550, 600])
def test_antecedent_failure_01(ant):
    """Terminal non-200 antecedent: rejected (600) when success is required, accepted otherwise"""
    assert st(ev(status=0, ant=ant, ant_success=True)) == 600
    assert st(ev(status=0, ant=ant, ant_success=False)) == 100


@pytest.mark.parametrize("ant", [400, 500, 550, 600])
def test_antecedent_terminal_in_flight_01(ant):
    """Terminal antecedent with slices still in flight: wait when acceptable, reject at once when not, expire at ed"""
    assert ev(status=0, ant=ant, ant_inflight=True, ant_success=False) is None
    assert st(ev(status=0, ant=ant, ant_inflight=True, ant_success=True)) == 600
    assert st(ev(status=0, ant=ant, ant_inflight=True, ant_success=False, **AFTER_ED)) == 600


@pytest.mark.parametrize("ant_success", [True, False])
def test_antecedent_missing_01(ant_success):
    """Missing antecedent row is rejected either way"""
    v = ev(status=0, has_ant=True, ant=None, ant_success=ant_success)
    assert v is not None and v.status == 600 and v.rule == "R-NEW-3"


def test_antecedent_ignored_once_running_01():
    """The antecedent is consulted only while the task is 0"""
    assert ev(status=100, has_ant=True, ant=None, rc=1) is None
    assert ev(status=100, ant=500, ant_success=True, rc=1) is None


def test_antecedent_accepted_but_before_start_01():
    """An accepted antecedent still waits for sd"""
    assert ev(status=0, ant=200, **BEFORE_SD) is None

#endregion


#region properties over an exhaustive small grid (§11.2)

def _slice_mixes(n_max: int = 3):
    """All (n, s, f, r, x, c) with s+f+r+x+c = n for n in 0..n_max"""
    for n in range(n_max + 1):
        for s, f, r, x in product(range(n + 1), repeat=4):
            c = n - s - f - r - x
            if c >= 0:
                yield n, s, f, r, x, c


WINDOWS = [BEFORE_SD, IN_WINDOW, AFTER_ED, AFTER_ED_GRACE, WAY_AFTER_ED,
           dict(sd=NOW - HOUR, ed=NOW - timedelta(seconds=1))]  # past ed, within grace


def _cases():
    """Realistic inputs: a created task has only fresh slices; a running task's RC is >= 1 once anything ran"""
    for win in WINDOWS:
        for ant, has_ant, ant_success in [(None, False, True), (None, True, True)] + \
                [(a, True, ok) for a in NON_TERMINAL + TERMINAL for ok in (True, False)]:
            for n in range(4):
                yield dict(status=0, n=n, rc=0, ant=ant, has_ant=has_ant, ant_success=ant_success, **win)
        for status, mode in product((100, 120), (AUTOFAIL, MANUAL)):
            for n, s, f, r, x, c in _slice_mixes():
                for rc in (0, 1, 2, 5):
                    if rc == 0 and (s or f or r or x):
                        continue  # something ran => rc >= 1
                    yield dict(status=status, mode=mode, n=n, s=s, f=f, r=r, x=x, rc=rc, **win)


CASES = list(_cases())


def test_grid_size_01():
    assert len(CASES) > 1000


def test_property_transitions_allowed_01():
    """Every stamp is an allowed §3 transition to a DIFFERENT status, with a catalog message of <= 64 chars"""
    for kw in CASES:
        v = ev(**kw)
        if v is None:
            continue
        assert v.status != kw["status"], kw
        assert v.status in ALLOWED[kw["status"]], (kw, v)
        assert v.msg in MSG_CATALOG and len(v.msg) <= sz.TASK_STATUS_MSG_MAX_LEN, (kw, v)


def test_property_retrying_never_back_to_running_01():
    """120 is sticky: never returns to 100"""
    for kw in CASES:
        if kw["status"] == 120:
            assert st(ev(**kw)) != 100, kw


def test_property_created_never_jumps_to_outcome_01():
    """A created task never jumps directly to 200/500 (it must pass through 100)"""
    for kw in CASES:
        if kw["status"] == 0:
            assert st(ev(**kw)) not in (200, 500), kw


def test_property_idempotent_01():
    """Re-evaluating the stamped status with the same inputs yields no further change (one stamp per change)"""
    for kw in CASES:
        v = ev(**kw)
        if v is None or v.status not in (100, 120):
            continue
        if kw["status"] == 0:
            continue  # 0 -> 100 changes the rule set (a fresh running task), covered by the next test
        again = ev(**{**kw, "status": v.status})
        assert again is None, (kw, v, again)


def test_property_fresh_running_is_stable_01():
    """A task just started (all slices fresh) is not stamped again on the next cycle while in its window"""
    for n in range(1, 4):
        assert ev(status=100, n=n, rc=0, **IN_WINDOW) is None


@pytest.mark.parametrize("status", TERMINAL)
def test_property_terminal_untouched_01(status):
    """Terminal statuses are never changed, whatever the inputs (R-G1)"""
    for kw in CASES[:2000]:
        assert ev(**{**kw, "status": status}) is None

#endregion
