"""Regression test: every repeating job must actually be scheduled (not paused)."""
from types import SimpleNamespace

from clipbot.main import build_scheduler


def test_all_jobs_scheduled_and_not_paused():
    noop = lambda: None
    eng = SimpleNamespace(run_campaign_scan=noop, run_stream_check=noop, run_clip_poll=noop,
                          run_moment_processing=noop, run_post_tracking=noop, run_youtube_discovery=noop,
                          run_daily_report=noop)
    cfg = SimpleNamespace(schedule={"campaign_scan_minutes": 120, "stream_check_minutes": 5},
                          raw={"moments": {"clips_poll_minutes": 15, "process_every_minutes": 2}})
    sched = build_scheduler(eng, cfg)
    sched.start(paused=True)        # paused scheduler: computes run times without running anything
    try:
        jobs = {j.id: j for j in sched.get_jobs()}
        assert set(jobs) == {"campaigns", "streams", "clips", "moments", "posts", "youtube", "report"}
        for j in jobs.values():
            assert j.next_run_time is not None, f"job {j.id} was added paused"
        assert jobs["streams"].trigger.interval.total_seconds() == 300
        assert str(jobs["report"].trigger.fields[5]) == "4" and str(jobs["report"].trigger.fields[6]) == "0"    # 4:00 AM
    finally:
        sched.shutdown(wait=False)

def test_keep_awake_modes():
    from clipbot.keepawake import should_stay_awake
    assert should_stay_awake("plugged_in", True) and not should_stay_awake("plugged_in", False)
    assert should_stay_awake("always", False) and not should_stay_awake("never", True)
