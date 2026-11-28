#!/usr/bin/env python3
"""Check that a busy function stays warm, and that it scales to zero `cooldown` seconds after
the LAST request (O1 results, finding 3).

Sends one HTTP-trigger request every --interval seconds for --duration seconds (longer than
the cooldown), counts cold starts (expected: only the first one), then measures how long after
the last request the function is scaled to zero.

Expected idle time: cooldownPeriod, plus up to the activity window (pollingInterval + 1 s) and
one more polling interval, because KEDA only looks every pollingInterval seconds.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

import vfbench as vf
from o1_uploads import make_jpeg

D = vf.DEFAULTS


def invoke(fn: str, body: bytes, timeout: float) -> dict:
    req = urllib.request.Request(f"{D['gateway_url']}/invoke/{fn}?wait=true", data=body,
                                 headers={"content-type": "image/jpeg"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.load(res)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--function", default="thumbnail")
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--duration", type=float, default=0, help="default: cooldown + 40 s")
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--no-wait-for-zero", action="store_true", help="don't wait for zero pods first")
    args = ap.parse_args()

    kube = vf.Kube(D["context"], D["namespace"])
    name = f"fn-{args.function}"
    so = kube.scaledobject(name)
    cooldown = so["spec"].get("cooldownPeriod", 300)
    polling = so["spec"].get("pollingInterval", 30)
    triggers = [t.get("type") for t in so["spec"].get("triggers", [])]
    duration = args.duration or cooldown + 40
    print(f"{name}: cooldown {cooldown}s, pollingInterval {polling}s, triggers {triggers}")
    if "metrics-api" not in triggers:
        print("  note: no 'recent requests' trigger yet; redeploy the function to get it")

    if not args.no_wait_for_zero:
        print("waiting for the function to be at zero pods ...")
        kube.wait_for_zero(f"visionfaas.io/function={args.function}", timeout=cooldown + 300)

    body = make_jpeg(0.3, 7)
    rows, start = [], time.time()
    last = start
    print(f"sending a request every {args.interval:.0f}s for {duration:.0f}s ...")
    while time.time() - start < duration:
        t0 = time.time()
        try:
            res = invoke(args.function, body, args.timeout)
            last = time.time()  # idle time is measured from the end of the last request
            rows.append({"t": t0 - start, "cold": res.get("cold"), "pod": res.get("pod"), "e2e": time.time() - t0})
            print(f"  t={t0 - start:5.1f}s  {'COLD' if res.get('cold') else 'warm'}  {time.time() - t0:.2f}s  pod {res.get('pod')}")
        except urllib.error.URLError as e:
            print(f"  t={t0 - start:5.1f}s  request failed: {e}")
        if time.time() - start + args.interval >= duration:
            break  # no sleep after the final request
        time.sleep(max(0, args.interval - (time.time() - t0)))

    print("last request sent; waiting for scale to zero ...")
    end = last + cooldown + 300
    while time.time() < end and kube.deployment_replicas(name) != 0:
        time.sleep(0.5)
    idle = time.time() - last
    window = polling + 1
    lo, hi = cooldown - 1, cooldown + window + polling + 3
    colds = sum(1 for r in rows if r["cold"])
    pods = sorted({r["pod"] for r in rows})
    ok_warm = colds <= 1
    ok_idle = lo <= idle <= hi
    print(f"\nrequests: {len(rows)}, cold starts: {colds} (expected 1, the first), pods used: {len(pods)}  "
          f"{'PASS' if ok_warm else 'FAIL'}")
    print(f"scaled to zero {idle:.1f}s after the last request (expected {lo:.0f}-{hi:.0f}s)  "
          f"{'PASS' if ok_idle else 'FAIL'}")
    out = vf.results_dir(f"keepalive-{args.function}")
    (out / "results.json").write_text(json.dumps({
        "cooldown": cooldown, "pollingInterval": polling, "triggers": triggers, "interval": args.interval,
        "requests": rows, "cold_starts": colds, "idle_to_zero_s": idle, "expected_idle": [lo, hi],
        "pass": ok_warm and ok_idle}, indent=2))
    print(f"saved to {out}")
    return 0 if ok_warm and ok_idle else 1


if __name__ == "__main__":
    sys.exit(main())
