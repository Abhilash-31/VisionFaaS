#!/usr/bin/env python3
"""O4 check: metrics, the cold-start breakdown and alerting, end to end on the local cluster.

  1. monitoring is up: Prometheus scrapes the API and the gateway, the 7 alert rules are
     loaded, Alertmanager and Grafana answer, Grafana has the VisionFaaS dashboard
  2. cold start: waits until the function has no pods, calls it once over the HTTP trigger,
     and checks that the cold start appears with its step breakdown in the API (dashboard
     view) and in Prometheus; prints the steps next to the time the client measured
  3. alerting: sends a mix of good and broken images so that more than 10% of the jobs fail,
     and checks that the FunctionErrors alert goes Prometheus -> Alertmanager -> platform API
     (where the dashboard shows it). With --wait-resolve it also waits for the resolution.

  .venv/bin/python bench/o4_check.py
  .venv/bin/python bench/o4_check.py --function yolo-tiny --skip-alert

Results: bench/results/o4-check-<time>/summary.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import vfbench as vf
from o1_uploads import make_jpeg

D = vf.DEFAULTS
PROM = os.environ.get("VF_PROMETHEUS_URL", "http://localhost:19090")
AM = os.environ.get("VF_ALERTMANAGER_URL", "http://localhost:19093")
GRAFANA = os.environ.get("VF_GRAFANA_URL", "http://localhost:13000")
STEPS = ["activation", "scheduling", "image_pull", "container_start", "model_load", "connect", "inference", "other"]
checks: dict[str, bool] = {}


def http(method: str, url: str, body: bytes | None = None, ctype: str | None = None, timeout: float = 30):
    req = urllib.request.Request(url, data=body, method=method, headers={"content-type": ctype} if ctype else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw, status = res.read(), res.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    try:
        return status, json.loads(raw or b"null")
    except ValueError:
        return status, raw.decode(errors="replace")


def prom_query(expr: str) -> list:
    status, body = http("GET", f"{PROM}/api/v1/query?query={urllib.parse.quote(expr)}")
    if status != 200 or body.get("status") != "success":
        raise RuntimeError(f"query failed ({status}): {body}")
    return body["data"]["result"]


def prom_value(expr: str) -> float:
    res = prom_query(expr)
    return float(res[0]["value"][1]) if res else 0.0


def check(name: str, ok: bool, detail: str = "") -> bool:
    checks[name] = bool(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{('  (' + detail + ')') if detail else ''}")
    return ok


def wait_until(cond, timeout: float, every: float = 1.0):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(every)
    return None


def part_monitoring() -> None:
    print("1) Monitoring is up")
    try:
        status, body = http("GET", f"{PROM}/api/v1/targets")
    except urllib.error.URLError as e:
        check("Prometheus reachable", False, f"{PROM}: {e.reason}")
        return
    targets = {t["labels"]["job"]: t["health"] for t in body["data"]["activeTargets"]}
    check("Prometheus scrapes api and gateway", targets.get("api") == "up" and targets.get("gateway") == "up", str(targets))
    status, body = http("GET", f"{PROM}/api/v1/rules")
    rules = [r["name"] for g in body["data"]["groups"] for r in g["rules"]]
    check("alert rules loaded", len(rules) == 7, ", ".join(rules))
    status, body = http("GET", f"{AM}/api/v2/status")
    check("Alertmanager reachable", status == 200, AM)
    try:
        status, body = http("GET", f"{GRAFANA}/api/search?query=VisionFaaS")
        titles = [d.get("title") for d in body] if isinstance(body, list) else []
        check("Grafana has the VisionFaaS dashboard", "VisionFaaS" in titles, f"{GRAFANA} -> {titles}")
    except urllib.error.URLError as e:
        check("Grafana has the VisionFaaS dashboard", False, f"{GRAFANA}: {e.reason}")
    expected = {"visionfaas_queue_length", "visionfaas_function_replicas", "visionfaas_function_info",
                "visionfaas_function_cooldown_seconds", "visionfaas_invocations_total", "visionfaas_coldstart_step_seconds_bucket"}

    def names():  # the next scrape (every 5 s) may be needed right after a restart
        got = {r["metric"]["__name__"] for r in prom_query('{__name__=~"visionfaas_.+"}')}
        return got if expected <= got else None

    got = wait_until(names, 30, 2)
    check("function metrics present", got is not None, f"{len(got or [])} visionfaas_* metric names")


def part_coldstart(fn: str, image: bytes) -> dict:
    print(f"2) Cold start of {fn}")
    status, info = http("GET", f"{D['api_url']}/api/functions/{fn}")
    if status != 200:
        check("function registered", False, f"{fn}: HTTP {status}; run  .venv/bin/python bench/seed_functions.py")
        return {}

    def at_zero():
        _, f = http("GET", f"{D['api_url']}/api/functions/{fn}")
        return f["replicas"]["desired"] == 0 and (f.get("pods") or {}).get("total", 0) == 0

    if not at_zero():
        print(f"  waiting for {fn} to scale to zero (cooldown {info['cooldownS']} s) ...")
    if not wait_until(at_zero, info["cooldownS"] + 180, 2):
        check("function scaled to zero first", False)
        return {}
    before = prom_value(f'sum(visionfaas_coldstart_seconds_count{{function="{fn}"}})')
    t0 = time.time()
    status, res = http("POST", f"{D['gateway_url']}/invoke/{fn}?wait=true", image, "image/jpeg", timeout=300)
    client_s = time.time() - t0
    if not check("cold request succeeded", status == 200 and res.get("status") == "ok", f"HTTP {status}"):
        return {}

    def recorded():
        _, rows = http("GET", f"{D['api_url']}/api/functions/{fn}/coldstarts?limit=5")
        return next((r for r in rows or [] if r["job_id"] == res["job_id"]), None)

    b = wait_until(recorded, 20)
    if not check("breakdown recorded by the API (dashboard view)", b is not None):
        return {}
    in_prom = wait_until(lambda: prom_value(f'sum(visionfaas_coldstart_seconds_count{{function="{fn}"}})') > before, 30)
    check("cold start counted in Prometheus", in_prom is not None)
    steps_sum = sum(b["steps"].values())
    print(f"  client: request -> response {client_s:.3f} s;  recorded cold start (queued -> done) {b['total']:.3f} s")
    for s in STEPS:
        print(f"    {s:<16} {b['steps'][s]:7.3f} s")
    print(f"    {'(sum)':<16} {steps_sum:7.3f} s   pull time {'from kubelet event' if b['pull_known'] else 'unknown'}")
    check("steps add up to the total", abs(steps_sum - b["total"]) < 0.01, f"{steps_sum:.3f} vs {b['total']:.3f}")
    # The client also pays the HTTP round trip and the gateway's wait loop, so it is a bit longer.
    check("recorded total close to what the client measured", 0 <= client_s - b["total"] < 1.0,
          f"client - recorded = {client_s - b['total']:.3f} s")
    return {"client_s": client_s, "breakdown": b}


def part_alert(fn: str, good: bytes, wait_resolve: bool) -> dict:
    print(f"3) Alerting: FunctionErrors for {fn}")
    start = time.time()
    sent = {"ok": 0, "error": 0}
    # ~25% failures for 45 s: the rule fires when more than 10% failed over 2 min, for 30 s.
    while time.time() - start < 45:
        for body, kind in ((good, "ok"), (good, "ok"), (good, "ok"), (b"this is not an image", "error")):
            http("POST", f"{D['gateway_url']}/invoke/{fn}?wait=true", body, "image/jpeg", timeout=120)
            sent[kind] += 1
        time.sleep(1)
    print(f"  sent {sent['ok']} good and {sent['error']} broken images in {time.time() - start:.0f} s; waiting for the alert ...")

    def firing_in_api():
        _, alerts = http("GET", f"{D['api_url']}/api/alerts")
        return next((a for a in alerts or [] if a["name"] == "FunctionErrors" and a.get("function") == fn
                     and a["status"] == "firing"), None)

    a = wait_until(firing_in_api, 240, 2)
    t_fire = time.time() - start
    if not check("alert reached the platform API (dashboard banner)", a is not None, f"after {t_fire:.0f} s"):
        return {"sent": sent}
    print(f"  firing: {a['summary']}")
    out = {"sent": sent, "alert": a, "seconds_to_dashboard": round(t_fire, 1)}
    if wait_resolve:
        print("  waiting for the alert to resolve (the 2-minute error rate has to drop; about 3-5 min) ...")

        def resolved():
            _, alerts = http("GET", f"{D['api_url']}/api/alerts")
            return next((x for x in alerts or [] if x["id"] == a["id"] and x["status"] == "resolved"), None)

        r = wait_until(resolved, 600, 5)
        check("alert resolved after the errors stopped", r is not None)
        out["seconds_to_resolved"] = round(time.time() - start, 1) if r else None
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--function", default="thumbnail", help="function for the cold-start and alert parts")
    ap.add_argument("--skip-coldstart", action="store_true")
    ap.add_argument("--skip-alert", action="store_true")
    ap.add_argument("--wait-resolve", action="store_true", help="also wait until the alert resolves")
    args = ap.parse_args()
    image = make_jpeg(0.5, 4)
    summary: dict = {"function": args.function}
    part_monitoring()
    if not args.skip_coldstart:
        summary["coldstart"] = part_coldstart(args.function, image)
    if not args.skip_alert:
        summary["alert"] = part_alert(args.function, image, args.wait_resolve)
    summary["checks"] = checks
    out = vf.results_dir("o4-check")
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    failed = [k for k, v in checks.items() if not v]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed" + (f"; FAILED: {', '.join(failed)}" if failed else ""))
    print(f"saved to {out}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
