# Live demo guide

Everything happens in the browser, on the dashboard's **Live demo** page
(http://localhost:18080/#/demo). No terminal is needed during the demo.

## Before the demo (15 minutes before)

1. Start Docker Desktop and wait for "Engine running".
2. Run the setup once (this also builds the Live demo page):

   ```bash
   bash scripts/setup-local.sh
   ```

3. Open http://localhost:18080/#/demo/race and press **1. Prepare race**. It creates three copies
   of the thumbnail function (demo-a, demo-b, demo-c). Then open **1 · Detect objects** and send the
   sample photo once, so the images are already loaded on the node. Wait about a minute: the page
   shows "no pods" again for yolo-tiny, and the race banner says **Ready**.
4. Optional: open Grafana (http://localhost:13000, dashboard "VisionFaaS") in a second tab.
5. Make the browser full screen and zoom to about 125% (Cmd and +) so the room can read it.

## The demo (about 8 minutes)

| Step | Show | Click | Say |
|---|---|---|---|
| 1. Cold start | **1 · Detect objects**, yolo-tiny at "no pods" | **Use sample photo** (or **Use camera** and take a photo of the audience) | "No pod is running, so the platform has to start one. Watch the timer: this is a cold start, about 2 seconds." |
| 2. Warm request | the result with boxes and the red COLD badge | **Use sample photo** again | "Now the pod is running: the same request takes about 0.2 s, ten times faster. The bars below compare the two." |
| 3. Scale out and back | **2 · Scale out and back**, yolo-m | **Send 150 requests** | "150 requests at once. The queue fills up and KEDA adds pods (the green lights): 1, then 5, then 10. When the queue is empty, the extra pods go, and the last one is removed after the idle time (the countdown)." |
| 4. Policy race | **3 · Policy race**, banner says Ready | **2. Start race** (one request every 5 s, 10 requests) | "The same requests go to three policies. B never has a cold start but always keeps a pod. A and C start a pod once. Watch C's idle time drop from 30 s to 10 s: it learned the traffic. After the last request, C frees its pod first, A 30 s later, and B never." |
| 5. Results | the O6 charts (docs/img/o6-tradeoff.png) | | "On AWS with 2,232 requests: B never waits but uses the most machine time, C uses the least but has the most cold starts, and C2 was the best balance." |

## If something goes wrong

* The race button stays grey: A or C still has a pod from an earlier request. Wait for its idle
  time (the race card shows "no pods" when it is ready).
* A request takes very long the first time: the image was not on the node yet. Send it again.
* The page does not load: run `bash scripts/setup-local.sh` again.
