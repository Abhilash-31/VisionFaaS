#!/usr/bin/env python3
"""Generates dashboards/visionfaas.json (the Grafana dashboard). Edit this file, then run it:

    python3 deploy/monitoring/grafana/make_dashboard.py

and re-run scripts/setup-local.sh to load the new dashboard.
"""
import json
from pathlib import Path

DS = {"type": "prometheus", "uid": "prometheus"}
F = 'function=~"$function"'
STEPS = ["activation", "scheduling", "image_pull", "container_start", "model_load", "connect", "inference", "other"]
panels = []


def panel(type_, title, x, y, w, h, targets, desc="", field=None, options=None, **extra):
    p = {
        "id": len(panels) + 1, "type": type_, "title": title, "description": desc, "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": [{"refId": chr(65 + i), "datasource": DS, **t} for i, t in enumerate(targets)],
        "fieldConfig": field or {"defaults": {}, "overrides": []}, "options": options or {},
    }
    p.update(extra)
    panels.append(p)


def row(title, y):
    panels.append({"id": len(panels) + 1, "type": "row", "title": title, "collapsed": False,
                   "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []})


def ts(unit="short", stack=False, step=False, decimals=None):
    d = {"unit": unit, "min": 0, "custom": {
        "drawStyle": "line", "lineWidth": 2, "fillOpacity": 60 if stack else 10, "showPoints": "never",
        "lineInterpolation": "stepAfter" if step else "linear",
        "stacking": {"mode": "normal" if stack else "none", "group": "A"}}}
    if decimals is not None:
        d["decimals"] = decimals
    return {"defaults": d, "overrides": []}


LEGEND = {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi", "sort": "desc"}}
STAT = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}, "colorMode": "none",
        "graphMode": "area", "textMode": "value", "justifyMode": "center"}
STAT_FLAT = {**STAT, "graphMode": "none"}

row("Overview", 0)
panel("stat", "Jobs per second", 0, 1, 4, 4, [{"expr": f'sum(rate(visionfaas_invocations_total{{{F}}}[1m]))'}],
      "Finished jobs per second, selected functions.", {"defaults": {"unit": "reqps", "decimals": 2}, "overrides": []}, STAT)
panel("stat", "Failed jobs (last 5 min)", 4, 1, 4, 4,
      [{"expr": f'sum(rate(visionfaas_invocations_total{{{F},status="error"}}[5m])) / (sum(rate(visionfaas_invocations_total{{{F}}}[5m])) > 0) or vector(0)'}],
      "Share of jobs that raised an exception.", {"defaults": {"unit": "percentunit", "decimals": 1, "noValue": "0%"}, "overrides": []}, STAT)
panel("stat", "Cold starts (time range)", 8, 1, 4, 4,
      [{"expr": f'sum(increase(visionfaas_invocations_total{{{F},start="cold"}}[$__range]))', "instant": True}],
      "Jobs that waited for a scale from zero.", {"defaults": {"unit": "short", "decimals": 0, "noValue": "0"}, "overrides": []}, STAT_FLAT)
panel("stat", "Median cold start (time range)", 12, 1, 4, 4,
      [{"expr": f'histogram_quantile(0.5, sum by (le) (increase(visionfaas_coldstart_seconds_bucket{{{F}}}[$__range])))', "instant": True}],
      "Queued until done, scale from zero. Estimated from histogram buckets.",
      {"defaults": {"unit": "s", "decimals": 2, "noValue": "-"}, "overrides": []}, STAT_FLAT)
panel("stat", "Pods ready", 16, 1, 4, 4, [{"expr": f'sum(visionfaas_function_replicas{{{F},state="ready"}})'}],
      "Ready pods of the selected functions.", {"defaults": {"unit": "short", "decimals": 0}, "overrides": []}, STAT)
panel("stat", "Alerts firing", 20, 1, 4, 4, [{"expr": 'count(ALERTS{alertstate="firing"}) or vector(0)'}],
      "Alerts from rules.yml firing now.",
      {"defaults": {"unit": "short", "decimals": 0, "thresholds": {"mode": "absolute", "steps": [
          {"color": "green", "value": None}, {"color": "red", "value": 1}]}}, "overrides": []},
      {**STAT, "colorMode": "background"})

row("Traffic and scaling", 5)
panel("timeseries", "Jobs per second by function", 0, 6, 12, 8,
      [{"expr": f'sum by (function) (rate(visionfaas_invocations_total{{{F}}}[1m]))', "legendFormat": "{{function}}"}],
      "", ts("reqps"), LEGEND)
panel("timeseries", "Cold / new pod / warm starts", 12, 6, 12, 8,
      [{"expr": f'sum by (start) (rate(visionfaas_invocations_total{{{F}}}[1m]))', "legendFormat": "{{start}}"}],
      "cold = waited for a scale from zero; new_pod = first job on a pod added during scale-out; warm = an already running pod.",
      ts("reqps", stack=True), LEGEND)
panel("timeseries", "Pods per function", 0, 14, 12, 8,
      [{"expr": f'visionfaas_function_replicas{{{F},state="ready"}}', "legendFormat": "{{function}} ready"},
       {"expr": f'visionfaas_function_replicas{{{F},state="desired"}}', "legendFormat": "{{function}} desired"}],
      "desired = what KEDA / the HPA asked for; ready = pods that can take jobs.", ts(step=True, decimals=0), LEGEND)
panel("timeseries", "Jobs waiting in the queue", 12, 14, 12, 8,
      [{"expr": f'visionfaas_queue_length{{{F}}}', "legendFormat": "{{function}}"}],
      "KEDA asks for one pod per 5 waiting jobs.", ts(step=True, decimals=0), LEGEND)

row("Cold starts", 22)
panel("bargauge", "Cold-start breakdown: mean seconds per step (time range)", 0, 23, 12, 10,
      [{"expr": f'sum(increase(visionfaas_coldstart_step_seconds_sum{{{F},step="{s}"}}[$__range]))'
                f' / sum(increase(visionfaas_coldstart_step_seconds_count{{{F},step="{s}"}}[$__range]))',
        "legendFormat": s, "instant": True} for s in STEPS],
      "The proposal's five steps (scheduling, image pull, container start, model load, inference), plus activation "
      "(KEDA noticing the queue), connect (object-store and Redis clients) and other. Means, so they add up to the "
      "mean cold start. Each cold start is listed on the function's page in the platform dashboard.",
      {"defaults": {"unit": "s", "min": 0, "color": {"mode": "fixed", "fixedColor": "#2a78d6"}}, "overrides": []},
      {"orientation": "horizontal", "displayMode": "basic", "valueMode": "text", "showUnfilled": True,
       "namePlacement": "left", "sizing": "auto", "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}})
panel("timeseries", "Cold start, queued until done (p50 / p90 over 15 min)", 12, 23, 12, 10,
      [{"expr": f'histogram_quantile(0.5, sum by (le, function) (rate(visionfaas_coldstart_seconds_bucket{{{F}}}[15m])))', "legendFormat": "{{function}} p50"},
       {"expr": f'histogram_quantile(0.9, sum by (le, function) (rate(visionfaas_coldstart_seconds_bucket{{{F}}}[15m])))', "legendFormat": "{{function}} p90"}],
      "Estimated from histogram buckets; cold starts are rare, so the window is long.", ts("s"), LEGEND)

row("Latency", 33)
panel("timeseries", "Time in the pod, warm (p50 / p95)", 0, 34, 12, 8,
      [{"expr": f'histogram_quantile(0.5, sum by (le, function) (rate(visionfaas_invocation_duration_seconds_bucket{{{F},start="warm"}}[2m])))', "legendFormat": "{{function}} p50"},
       {"expr": f'histogram_quantile(0.95, sum by (le, function) (rate(visionfaas_invocation_duration_seconds_bucket{{{F},start="warm"}}[2m])))', "legendFormat": "{{function}} p95"}],
      "Fetch input, run handle(), store output.", ts("s"), LEGEND)
panel("timeseries", "Time waiting in the queue (p95)", 12, 34, 12, 8,
      [{"expr": f'histogram_quantile(0.95, sum by (le, function) (rate(visionfaas_queue_wait_seconds_bucket{{{F}}}[2m])))', "legendFormat": "{{function}}"}],
      "Includes waiting for a cold start.", ts("s"), LEGEND)

row("Keep-alive policies (O5)", 42)
panel("timeseries", "Idle time before scale to zero (KEDA cooldown)", 0, 43, 12, 8,
      [{"expr": f'visionfaas_function_cooldown_seconds{{{F}}} * on (function) group_left (policy) visionfaas_function_info{{{F}}}',
        "legendFormat": "{{function}} ({{policy}})"}],
      "Policy A: fixed. Policy C: set by the controller from the traffic (1.5 x the expected gap, 10 to 300 s). Policy B never scales to zero.",
      ts("s", step=True), LEGEND)
panel("timeseries", "Policy C: expected gap between requests", 12, 43, 12, 8,
      [{"expr": f'visionfaas_policy_expected_gap_seconds{{{F}}}', "legendFormat": "{{function}}"}],
      "EWMA of the gaps between requests in the last hour (alpha 0.3).", ts("s", step=True), LEGEND)

row("Alerts and triggers", 51)
panel("table", "Alerts firing now", 0, 52, 12, 7, [{"expr": 'ALERTS{alertstate="firing"}', "instant": True, "format": "table"}],
      "From Prometheus. Alertmanager also sends them to the platform dashboard.", None, {"showHeader": True},
      transformations=[{"id": "organize", "options": {"excludeByName": {"Time": True, "Value": True, "__name__": True, "alertstate": True}}}])
panel("timeseries", "Trigger traffic at the gateway", 12, 52, 12, 7,
      [{"expr": 'sum by (outcome) (rate(visionfaas_gateway_storage_events_total[1m]))', "legendFormat": "storage {{outcome}}"},
       {"expr": 'sum by (code) (rate(visionfaas_gateway_invoke_requests_total[1m]))', "legendFormat": "HTTP {{code}}"}],
      "Object-store notifications by outcome, HTTP trigger requests by response code.", ts("reqps"), LEGEND)

dashboard = {
    "uid": "visionfaas", "title": "VisionFaaS", "tags": ["visionfaas"], "timezone": "browser", "schemaVersion": 39,
    "version": 1, "refresh": "5s", "time": {"from": "now-30m", "to": "now"}, "editable": True, "graphTooltip": 1,
    "templating": {"list": [{
        "name": "function", "label": "Function", "type": "query", "datasource": DS,
        "query": {"query": "label_values(visionfaas_function_info, function)", "refId": "vars"},
        "definition": "label_values(visionfaas_function_info, function)", "refresh": 2, "multi": True,
        "includeAll": True, "allValue": ".*", "current": {"selected": True, "text": ["All"], "value": ["$__all"]}, "sort": 1}]},
    "annotations": {"list": []}, "panels": panels,
}
out = Path(__file__).resolve().parent / "dashboards" / "visionfaas.json"
out.write_text(json.dumps(dashboard, indent=1) + "\n")
print(f"wrote {out} ({len(panels)} panels)")
