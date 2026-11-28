import calendar
import json
import math

import pytest

import vfbench as vf


def test_parse_k8s_time_variants():
    base = calendar.timegm((2026, 10, 26, 14, 30, 1))
    assert vf.parse_k8s_time("2026-10-26T14:30:01Z") == base
    assert math.isclose(vf.parse_k8s_time("2026-10-26T14:30:01.123456789Z"), base + 0.123456, abs_tol=1e-6)
    assert vf.parse_k8s_time("2026-10-26T16:30:01+02:00") == base
    assert vf.parse_k8s_time(None) is None
    with pytest.raises(ValueError):
        vf.parse_k8s_time("yesterday")


@pytest.mark.parametrize("text,sec", [("1.234s", 1.234), ("850ms", 0.85), ("1m2.5s", 62.5), ("120µs", 0.00012)])
def test_parse_go_duration(text, sec):
    assert math.isclose(vf.parse_go_duration(text), sec)


def test_parse_go_duration_rejects_garbage():
    with pytest.raises(ValueError):
        vf.parse_go_duration("1.2 s")


def test_pull_from_events_pulled():
    ev = [{"reason": "Scheduled"},
          {"reason": "Pulled", "message": 'Successfully pulled image "localhost:5001/visionfaas/fn-detect:0.1.0" '
                                          'in 2.517s (2.517s including waiting). Image size: 123456789 bytes.'}]
    info = vf.pull_seconds_from_events(ev)
    assert info == {"pulled": True, "pull_s": 2.517, "image_bytes": 123456789}


def test_pull_from_events_older_kubelet_format():
    ev = [{"reason": "Pulled", "message": 'Successfully pulled image "x:1" in 850ms'}]
    assert vf.pull_seconds_from_events(ev)["pull_s"] == 0.85


def test_pull_from_events_already_present():
    ev = [{"reason": "Pulled", "message": 'Container image "x:1" already present on machine'}]
    assert vf.pull_seconds_from_events(ev) == {"pulled": False, "pull_s": 0.0, "image_bytes": None}


def test_percentile_matches_numpy_linear():
    vals = [3, 1, 2, 10, 4]
    assert vf.percentile(vals, 50) == 3
    assert math.isclose(vf.percentile(vals, 95), 8.8)  # numpy.percentile(vals, 95)
    assert math.isnan(vf.percentile([], 50))


def test_summarize_skips_missing():
    s = vf.summarize([{"a": 1.0}, {"a": 3.0}, {"b": 2.0}], ["a", "b", "c"])
    assert s["a"]["median"] == 2.0 and s["b"]["n"] == 1 and "c" not in s


def test_json_stream_handles_split_pretty_objects():
    objs = [{"type": "ADDED", "object": {"metadata": {"name": "p1"}}},
            {"type": "MODIFIED", "object": {"metadata": {"name": "p1"}, "spec": {"nodeName": "n"}}}]
    text = "".join(json.dumps(o, indent=4) + "\n" for o in objs)
    stream, got = vf.JsonStream(), []
    for i in range(0, len(text), 7):  # feed in awkward chunks
        got += stream.feed(text[i:i + 7])
    assert got == objs


def test_pod_watcher_records_transitions_once():
    w = vf.PodWatcher(kube=None, selector="x")
    w.observe({"metadata": {"name": "p"}}, 1.0)
    w.observe({"metadata": {"name": "p"}, "spec": {"nodeName": "n"}}, 2.0)
    w.observe({"metadata": {"name": "p"}, "spec": {"nodeName": "n"},
               "status": {"containerStatuses": [{"state": {"running": {}}}]}}, 3.0)
    w.observe({"metadata": {"name": "p"}, "spec": {"nodeName": "n"},
               "status": {"containerStatuses": [{"state": {"running": {}}}],
                          "conditions": [{"type": "Ready", "status": "True"}]}}, 4.0)
    w.observe({"metadata": {"name": "p"}, "spec": {"nodeName": "n"}}, 9.0)
    assert w.get("p") == {"created": 1.0, "scheduled": 2.0, "running": 3.0, "ready": 4.0}
