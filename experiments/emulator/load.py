"""Run many emulated devices from one process and summarize inform latency.

Each device runs in its own thread with its own state file. MACs are
locally administered (02:4d:54:4c:xx:xx). Prints one JSON summary every
`--report` seconds: device states, inform count, error count and latency
percentiles. Never prints keys or replies.
"""

import argparse
import json
import random
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import unifi_device as emu  # noqa: E402

PREFIX = "02:4d:54:4c"


def mac(i: int) -> str:
    return f"{PREFIX}:{i >> 8 & 0xFF:02x}:{i & 0xFF:02x}"


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.latency: list[float] = []
        self.events: dict[str, int] = {}
        self.state: dict[str, str] = {}

    def record(self, device: str, event: dict, seconds: float):
        with self.lock:
            name = event.get("event", "none")
            self.events[name] = self.events.get(name, 0) + 1
            self.latency.append(seconds)
            self.state[device] = name

    def report(self) -> dict:
        with self.lock:
            lat = sorted(self.latency)
            self.latency = []
            events, self.events = self.events, {}
            states: dict[str, int] = {}
            for s in self.state.values():
                states[s] = states.get(s, 0) + 1

        def pct(p):
            return round(lat[min(len(lat) - 1, int(p * len(lat)))], 3) if lat else None

        return {
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "informs": len(lat),
            "events": events,
            "last_state": states,
            "p50": pct(0.5),
            "p95": pct(0.95),
            "p99": pct(0.99),
            "max": lat[-1] if lat else None,
        }


def worker(i, kind, url, folder, stats, stop):
    path = str(folder / f"{mac(i).replace(':', '')}.json")
    state = emu.State.load(path)
    last = {}
    device = emu.Device(emu.PROFILES[kind], mac(i), url, f"10.200.{i >> 8}.{i & 0xFF}",
                        state, path, emit=lambda line: last.update(json.loads(line)))
    stop.wait(random.uniform(0, device.interval))
    while not stop.is_set():
        last.clear()
        started = time.monotonic()
        try:
            device.inform()
        except Exception as error:  # keep the fleet running; count the failure
            last.update(event=f"exception:{type(error).__name__}")
        stats.record(device.mac, last, time.monotonic() - started)
        stop.wait(device.interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--aps", type=int, default=0)
    parser.add_argument("--switches", type=int, default=0)
    parser.add_argument("--first", type=int, default=1, help="Index of the first MAC")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--report", type=int, default=60)
    parser.add_argument("--duration", type=int, default=600)
    args = parser.parse_args()
    args.state_dir.mkdir(parents=True, exist_ok=True)
    stats, stop = Stats(), threading.Event()
    kinds = ["ap"] * args.aps + ["switch"] * args.switches
    threads = [
        threading.Thread(target=worker, args=(i, k, args.url, args.state_dir, stats, stop), daemon=True)
        for i, k in enumerate(kinds, start=args.first)
    ]
    for t in threads:
        t.start()
    end = time.monotonic() + args.duration
    while time.monotonic() < end:
        time.sleep(min(args.report, max(0, end - time.monotonic())))
        print(json.dumps(stats.report()), flush=True)
    stop.set()


if __name__ == "__main__":
    main()
