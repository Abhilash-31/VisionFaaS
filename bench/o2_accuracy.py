#!/usr/bin/env python3
"""O2: detection accuracy (mAP@0.5) of the packaged YOLOX models on 500 COCO val2017 images.

Runs inside the python-onnx runtime image, i.e. with exactly the ONNX Runtime, pre/post-processing
code (yolox.py) and model files the detection functions use. scripts/o2-eval.sh starts it:

    bash scripts/o2-eval.sh

Steps:
  1. download the COCO 2017 val annotations (once, into .cache/coco/) and pick 500 val images
     with a fixed random seed, so every run and every model uses the same images
  2. download those 500 images (once, ~80 MB)
  3. local: run each model on them twice, with
       eval     score > 0.001, NMS IoU 0.65  (the setting YOLOX's own COCO numbers use)
       deployed score > 0.3,   NMS IoU 0.45  (what the functions return to users)
     platform: send the images to registered functions over the HTTP trigger (deployed setting)
  4. score every run with pycocotools (the official COCO evaluation): AP@0.5, AP@[.5:.95], ...

Results: bench/results/o2-accuracy-<time>/ (summary.json, table.txt, detections per run).
"""
from __future__ import annotations

import argparse
import io
import json
import os
import random
import statistics
import sys
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".cache" / "coco"
ANN_URL = "http://images.cocodataset.org/annotations/annotations_trainval2017.zip"
IMG_URL = "http://images.cocodataset.org/val2017/{file}"
MODELS = {"yolox_tiny": 416, "yolox_s": 640, "yolox_m": 640}
SETTINGS = {"eval": (0.001, 0.65), "deployed": (0.3, 0.45)}
# YOLOX's published COCO val2017 AP@[.5:.95] (all 5000 images), for comparison.
PUBLISHED = {"yolox_tiny": 32.8, "yolox_s": 40.5, "yolox_m": 46.9}
# COCO's 80 detection classes -> its original 91 category ids (the order YOLOX's outputs use).
COCO80_TO_91 = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 27, 28,
                31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55,
                56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 67, 70, 72, 73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 84,
                85, 86, 87, 88, 89, 90]
METRICS = ["AP@[.5:.95]", "AP@0.5", "AP@0.75", "AP small", "AP medium", "AP large"]


def yolox_module():
    try:
        import yolox  # in the runtime image: /app/lib/yolox.py
    except ImportError:
        sys.path.insert(0, str(ROOT / "functions" / "detect"))
        import yolox
    return yolox


def download(url: str, dest: Path) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url, timeout=120) as res, open(tmp, "wb") as fh:
        while chunk := res.read(1 << 20):
            fh.write(chunk)
    tmp.replace(dest)


def prepare(count: int, seed: int, annotations: Path | None, images: Path | None) -> tuple[Path, Path]:
    """Returns (annotation json of the selected images, image directory)."""
    CACHE.mkdir(parents=True, exist_ok=True)
    subset = CACHE / f"instances_val2017_{count}_seed{seed}.json"
    if annotations is None:
        annotations = CACHE / "instances_val2017.json"
        if not annotations.exists():
            zpath = CACHE / "annotations_trainval2017.zip"
            if not zpath.exists():
                print(f"downloading the COCO 2017 annotations (241 MB, once) from {ANN_URL} ...")
                download(ANN_URL, zpath)
            with zipfile.ZipFile(zpath) as z:
                annotations.write_bytes(z.read("annotations/instances_val2017.json"))
            zpath.unlink()  # only instances_val2017.json is needed
    if not subset.exists() or subset.stat().st_mtime < annotations.stat().st_mtime:
        full = json.loads(annotations.read_text())
        ids = sorted(img["id"] for img in full["images"])
        chosen = set(random.Random(seed).sample(ids, min(count, len(ids))))
        sub = {
            "info": full.get("info", {}), "licenses": full.get("licenses", []), "categories": full["categories"],
            "images": [i for i in full["images"] if i["id"] in chosen],
            "annotations": [a for a in full["annotations"] if a["image_id"] in chosen],
        }
        subset.write_text(json.dumps(sub))
    img_dir = images or CACHE / "val2017"
    img_dir.mkdir(parents=True, exist_ok=True)
    meta = json.loads(subset.read_text())
    missing = [i["file_name"] for i in meta["images"] if not (img_dir / i["file_name"]).exists()]
    if missing:
        print(f"downloading {len(missing)} COCO val2017 images ...")
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda f: download(IMG_URL.format(file=f), img_dir / f), missing))
    return subset, img_dir


def check_categories(meta: dict, classes) -> None:
    names = {c["id"]: c["name"] for c in meta["categories"]}
    wrong = [(i, n, names.get(cid)) for i, (n, cid) in enumerate(zip(classes, COCO80_TO_91)) if names.get(cid) != n]
    if wrong:
        raise SystemExit(f"class mapping does not match the annotation file: {wrong[:5]}")


def to_coco(image_id: int, dets) -> list[dict]:
    out = []
    for d in dets:
        x1, y1, x2, y2 = d["box"]
        out.append({"image_id": image_id, "category_id": COCO80_TO_91[d["class_id"]],
                    "bbox": [round(x1, 2), round(y1, 2), round(x2 - x1, 2), round(y2 - y1, 2)],
                    "score": round(d["score"], 5)})
    return out


def score(gt_path: Path, dets: list[dict], image_ids: list[int]) -> dict:
    from pycocotools.coco import COCO
    from pycocotools.cocoeval import COCOeval

    with open(os.devnull, "w") as quiet:
        stdout, sys.stdout = sys.stdout, quiet
        try:
            gt = COCO(str(gt_path))
            if not dets:
                return {m: 0.0 for m in METRICS}
            ev = COCOeval(gt, gt.loadRes(dets), "bbox")
            ev.params.imgIds = image_ids
            ev.evaluate()
            ev.accumulate()
            ev.summarize()
        finally:
            sys.stdout = stdout
    return {m: round(100 * float(v), 1) for m, v in zip(METRICS, ev.stats[:6])}


def run_local(model: str, meta: dict, img_dir: Path, threads: int, yolox) -> tuple[dict, dict]:
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    path = Path(os.environ.get("MODEL_DIR", "/models")) / f"{model}.onnx"
    sess = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
    inp = sess.get_inputs()[0]
    size = int(inp.shape[2])
    per_setting = {s: [] for s in SETTINGS}
    times = []
    for n, img_meta in enumerate(meta["images"], 1):
        img = yolox.load_image((img_dir / img_meta["file_name"]).read_bytes())
        tensor, ratio = yolox.preprocess(img, size)
        t0 = time.perf_counter()
        raw = sess.run(None, {inp.name: tensor})[0]
        times.append(time.perf_counter() - t0)
        for s, (score_thr, nms_thr) in SETTINGS.items():
            dets = yolox.postprocess(raw, ratio, size, score_thr=score_thr, nms_thr=nms_thr)
            per_setting[s] += to_coco(img_meta["id"], [d.to_dict() for d in dets])
        if n % 100 == 0:
            print(f"  {model}: {n}/{len(meta['images'])} images")
    return per_setting, {"input_size": size, "inference_s_median": statistics.median(times), "threads": threads}


def run_platform(function: str, meta: dict, img_dir: Path, gateway: str, concurrency: int) -> tuple[list[dict], dict]:
    model = set()
    errors = []

    def one(img_meta):
        req = urllib.request.Request(f"{gateway}/invoke/{function}?wait=true", method="POST",
                                     data=(img_dir / img_meta["file_name"]).read_bytes(),
                                     headers={"content-type": "image/jpeg"})
        try:
            with urllib.request.urlopen(req, timeout=600) as res:
                body = json.load(res)
        except Exception as e:
            errors.append(f"{img_meta['file_name']}: {e}")
            return []
        if body.get("status") != "ok":
            errors.append(f"{img_meta['file_name']}: {body.get('error')}")
            return []
        model.add(body["value"]["model"])
        return to_coco(img_meta["id"], body["value"]["detections"])

    t0 = time.time()
    with ThreadPoolExecutor(concurrency) as pool:
        dets = [d for part in pool.map(one, meta["images"]) for d in part]
    return dets, {"model": sorted(model), "errors": len(errors), "first_errors": errors[:5],
                  "wall_s": round(time.time() - t0, 1)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--count", type=int, default=500)
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--models", nargs="+", default=list(MODELS), choices=list(MODELS))
    ap.add_argument("--threads", type=int, default=4, help="ONNX Runtime threads for the local runs")
    ap.add_argument("--platform", nargs="*", default=[], metavar="FUNCTION",
                    help="also score these registered functions through the HTTP trigger, e.g. yolo-tiny yolo-m")
    ap.add_argument("--gateway", default=os.environ.get("VF_GATEWAY_URL", "http://localhost:18081"))
    ap.add_argument("--concurrency", type=int, default=8, help="parallel HTTP requests for --platform")
    ap.add_argument("--annotations", type=Path, help="use this COCO annotation json instead of downloading")
    ap.add_argument("--images", type=Path, help="directory with the images named in the annotations")
    args = ap.parse_args()

    yolox = yolox_module()
    gt_path, img_dir = prepare(args.count, args.seed, args.annotations, args.images)
    meta = json.loads(gt_path.read_text())
    check_categories(meta, yolox.COCO_CLASSES)
    image_ids = [i["id"] for i in meta["images"]]
    n_boxes = sum(1 for a in meta["annotations"] if not a.get("iscrowd"))
    print(f"{len(image_ids)} COCO val2017 images (seed {args.seed}), {n_boxes} labelled objects")

    out = ROOT / "bench" / "results" / f"o2-accuracy-{time.strftime('%Y%m%d-%H%M%S')}"
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for model in args.models:
        print(f"{model}: running on {len(image_ids)} images ...")
        per_setting, info = run_local(model, meta, img_dir, args.threads, yolox)
        for setting, dets in per_setting.items():
            (out / f"detections_{model}_{setting}.json").write_text(json.dumps(dets))
            rows.append({"run": f"{model} ({setting})", "model": model, "how": "local", "setting": setting,
                         "detections": len(dets), **info, **score(gt_path, dets, image_ids)})
    for fn in args.platform:
        print(f"{fn}: sending {len(image_ids)} images to {args.gateway}/invoke/{fn} ...")
        dets, info = run_platform(fn, meta, img_dir, args.gateway, args.concurrency)
        (out / f"detections_platform_{fn}.json").write_text(json.dumps(dets))
        rows.append({"run": f"function {fn} (HTTP)", "model": ",".join(info["model"]), "how": "platform",
                     "setting": "deployed", "detections": len(dets), **info, **score(gt_path, dets, image_ids)})

    lines = [f"O2 accuracy: {len(image_ids)} COCO val2017 images (seed {args.seed}), {n_boxes} labelled objects",
             f"{'run':<34}{'AP@0.5':>8}{'AP@[.5:.95]':>13}{'AP@0.75':>9}{'small':>7}{'medium':>8}{'large':>7}"
             f"{'dets':>8}  published AP@[.5:.95] (5000 images)"]
    def f(v, w):  # pycocotools reports -1 when a size group has no labelled objects
        return f"{v:>{w}.1f}" if v >= 0 else f"{'-':>{w}}"

    for r in rows:
        pub = PUBLISHED.get(r["model"]) if r["setting"] == "eval" else None
        lines.append(f"{r['run']:<34}{f(r['AP@0.5'], 8)}{f(r['AP@[.5:.95]'], 13)}{f(r['AP@0.75'], 9)}"
                     f"{f(r['AP small'], 7)}{f(r['AP medium'], 8)}{f(r['AP large'], 7)}{r['detections']:>8}"
                     f"  {pub if pub is not None else ''}")
        if r.get("errors"):
            lines.append(f"    {r['errors']} request(s) failed, e.g. {r['first_errors'][0]}")
    lines.append("eval = score > 0.001, NMS 0.65 (how published COCO numbers are measured); "
                 "deployed = score > 0.3, NMS 0.45 (what the functions return)")
    table = "\n".join(lines)
    print("\n" + table)
    (out / "table.txt").write_text(table + "\n")
    (out / "summary.json").write_text(json.dumps({"count": len(image_ids), "seed": args.seed, "objects": n_boxes,
                                                  "image_ids": image_ids, "runs": rows,
                                                  "published_ap": PUBLISHED}, indent=2))
    print(f"saved to {out}")
    return 0 if all(not r.get("errors") for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
