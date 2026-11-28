"""Checks the per-run breakdown arithmetic in coldstart.one_run with stubbed I/O."""
import types

import coldstart
import vfbench as vf


class FakeKube:
    def wait_for_zero(self, selector, timeout):
        return 0.0

    def events_for(self, pod):
        return [{"reason": "Pulled", "message": 'Successfully pulled image "img" in 1.5s (1.5s including waiting). '
                                                'Image size: 1000 bytes.'}]


class FakeWatcher:
    def __init__(self, kube, selector):
        pass

    def start(self):
        return self

    def stop(self):
        pass

    def get(self, name):
        # Mac clock: job queued at 100.0
        return {"created": 102.0, "scheduled": 102.1, "running": 105.0, "ready": 107.0}


def test_one_run_breakdown_adds_up(monkeypatch):
    vm = -50.0  # worker clock runs 50 s behind the Mac; must not matter
    cold_result = {
        "pod": "fn-detect-abc", "first_job_on_pod": True, "detections": [{}],
        "startup": {"process_start": 104.0 + vm, "imports_done": 104.6 + vm,
                    "model_loaded": 104.7 + vm, "ready": 104.75 + vm},
        "timings": {"dequeued": 104.8 + vm, "fetched": 104.85 + vm, "preprocessed": 104.9 + vm,
                    "inferred": 104.95 + vm, "done": 105.0 + vm},
    }
    warm_result = {"pod": "fn-detect-abc", "timings": {"preprocessed": 1.0, "inferred": 1.04}}
    calls = iter([
        {"enqueued": 100.0, "received": 105.005, "e2e_s": 5.005, "result": cold_result},
        {"enqueued": 105.1, "received": 105.2, "e2e_s": 0.1, "result": warm_result},
    ])
    monkeypatch.setattr(vf, "PodWatcher", FakeWatcher)
    monkeypatch.setattr(vf, "submit_and_wait", lambda *a, **k: next(calls))
    monkeypatch.setattr(coldstart.time, "sleep", lambda s: None)
    args = types.SimpleNamespace(timeout=10, cold_image=False, kind_node="n", queue="fn:detect",
                                 bucket="b", key="k", jitter=False, polling=5)
    row = coldstart.one_run(1, args, FakeKube(), None, "sel", "img")

    assert abs(row["clock_offset_s"] - 50.005) < 1e-9
    assert abs(row["activation_s"] - 2.0) < 1e-9
    assert abs(row["scheduling_s"] - 0.1) < 1e-9
    assert row["image_pull_s"] == 1.5
    # process start on the Mac clock = 104.005 -> 104.005 - 102.1 - 1.5
    assert abs(row["container_start_s"] - 0.405) < 1e-9
    assert abs(row["python_imports_s"] - 0.6) < 1e-9
    assert abs(row["model_load_s"] - 0.1) < 1e-9
    steps = ["activation_s", "scheduling_s", "image_pull_s", "container_start_s", "python_imports_s",
             "model_load_s", "fetch_image_s", "inference_s", "other_s"]
    assert abs(sum(row[s] for s in steps) - row["e2e_cold_s"]) < 1e-9
    assert 0 <= row["other_s"] < 0.25
    assert row["warm_same_pod"] is True and abs(row["warm_inference_s"] - 0.04) < 1e-9
    assert row["valid"] is True and row["arrival_jitter_s"] == 0.0


def test_cold_image_run_with_fast_pull_is_invalid(monkeypatch):
    """A cold-image run whose 'pull' only took a few ms did not really pull; flag it."""
    calls = []

    class FastPullKube(FakeKube):
        def events_for(self, pod):
            return [{"reason": "Pulled", "message": 'Successfully pulled image "img" in 19ms (19ms including waiting)'}]

    res = {"pod": "p", "first_job_on_pod": True, "detections": [],
           "startup": {"process_start": 1.0, "imports_done": 1.4, "model_loaded": 1.45, "ready": 1.5},
           "timings": {"dequeued": 1.5, "fetched": 1.51, "preprocessed": 1.52, "inferred": 1.6, "done": 1.62}}
    seq = iter([{"enqueued": 0.0, "received": 1.63, "e2e_s": 1.63, "result": res},
                {"enqueued": 1.7, "received": 1.8, "e2e_s": 0.1, "result": {"pod": "p", "timings": {"preprocessed": 0, "inferred": 0.07}}}])
    monkeypatch.setattr(vf, "PodWatcher", FakeWatcher)
    monkeypatch.setattr(vf, "submit_and_wait", lambda *a, **k: next(seq))
    monkeypatch.setattr(coldstart.time, "sleep", lambda s: calls.append(s))
    monkeypatch.setattr(coldstart, "evict_image", lambda node, image: True)
    args = types.SimpleNamespace(timeout=10, cold_image=True, kind_node="n", queue="q", bucket="b", key="k",
                                 jitter=True, polling=5)
    row = coldstart.one_run(1, args, FastPullKube(), None, "sel", "img")
    assert row["valid"] is False and "not really removed" in row["problem"]
    assert 0 <= row["arrival_jitter_s"] <= 5 and calls[0] == row["arrival_jitter_s"]
