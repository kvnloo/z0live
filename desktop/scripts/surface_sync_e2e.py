"""Live local integration for Cast / Follow Me: Elements -> z0live -> Ripple over real HTTP + SSE.

Starts a throwaway z0live broker (temp data dir, loopback, random port: never the live :8791 service),
pairs two device tokens, then runs
  1. ripple's surfaceSync e2e (subscribes to /v1/surface/stream, waits for the cast),
  2. elements' surface-sync e2e (publishes the phone's focus, castToRipple()),
and reports what the broker saw. Tokens only travel in child env; nothing is printed or written.

  python3 desktop/scripts/surface_sync_e2e.py --ripple <ripple checkout> --elements <elements checkout>
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from z0live_desktop.core import Store  # noqa: E402
from z0live_desktop.server import Handler, Server  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ripple", required=True, type=Path)
    parser.add_argument("--elements", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="z0live-surface-e2e-") as data:
        store = Store(data)
        received = []

        class Timed(Handler):
            # Stamp the instant the cast request reaches z0live (loopback from the Elements client).
            def do_POST(self):
                if self.path.startswith("/v1/surface/cast"):
                    received.append(time.time() * 1000)
                return super().do_POST()

        server = Server(("127.0.0.1", 0), Timed)
        server.store = store
        server.stop = threading.Event()
        server.origins = set()
        server.sse_lock = threading.Lock()
        server.sse_clients = 0
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_port}"
        env = {**os.environ, "Z0LIVE_E2E_ORIGIN": origin, "Z0LIVE_E2E_WAIT": "1",
               "Z0LIVE_E2E_DESK_TOKEN": store.pair("e2e ripple desk"),
               "Z0LIVE_E2E_PHONE_TOKEN": store.pair("e2e elements phone")}
        print(f"broker {origin} (throwaway, temp data dir)", flush=True)
        try:
            ripple = subprocess.Popen(
                ["npx", "vitest", "run", "tests/surfaceSync.test.ts", "-t", "live z0live", "--silent=false"],
                cwd=args.ripple / "canvas", env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            deadline = time.monotonic() + 60
            while server.sse_clients == 0:
                if time.monotonic() > deadline or ripple.poll() is not None:
                    print(ripple.communicate()[0])
                    raise SystemExit("ripple never subscribed")
                time.sleep(0.02)
            time.sleep(0.2)  # let the snapshot frame land
            print("ripple subscribed to /v1/surface/stream", flush=True)
            elements = subprocess.run(
                ["pnpm", "exec", "vp", "test", "run", "--project", "unit", "src/z0/surface-sync.test.ts", "-t", "live", "--silent=false"],
                cwd=args.elements / "apps" / "mobile", env=env, capture_output=True, text=True, timeout=180)
            ripple_out = ripple.communicate(timeout=60)[0]
        finally:
            server.stop.set()
            server.shutdown()
            server.server_close()
        for name, out in (("elements", elements.stdout + elements.stderr), ("ripple", ripple_out)):
            lines = [line for line in out.splitlines() if "[surface-e2e]" in line or "Tests" in line or "FAIL" in line]
            print(f"--- {name}\n" + "\n".join(lines))
        events, version, _ = store.surfaces.wait(0, 0)
        print("--- broker events")
        for event in events:
            state = event["state"]
            print(json.dumps({"id": event["id"], "kind": event["kind"], "target": event["target"],
                              "from": event.get("from"), "fields": sorted(k for k in state if k not in ("actor",))}))
        landed = re.search(r"landed_wall_ms=([\d.]+)", ripple_out)
        ok = elements.returncode == 0 and ripple.returncode == 0 and bool(received and landed)
        if received and landed:
            ms = float(landed.group(1)) - received[0]
            print(f"Elements cast received by z0live -> Ripple stage dispatch: {ms:.1f} ms (budget 150)")
            ok = ok and ms < 150
        print("E2E", "PASS" if ok else "FAIL")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
