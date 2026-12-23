"""In-process counters and timings, rendered by `/internal/metrics`.

Per process and reset by a restart, which is what Prometheus expects. Label values
must come from a fixed set (a route template, a reason code), never from a user:
each new value is a new series held for the life of the process.
"""

from bisect import bisect_left
from collections import defaultdict

_BUCKETS_MS = (5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000)

type _Labels = tuple[tuple[str, str], ...]


class Counter:
    def __init__(self, name: str, help: str) -> None:
        self.name, self.help = name, help
        self.values: dict[_Labels, int] = defaultdict(int)

    def inc(self, n: int = 1, **labels: str) -> None:
        self.values[tuple(sorted(labels.items()))] += n

    def render(self) -> list[str]:
        out = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} counter"]
        return out + [f"{self.name}{_fmt(k)} {v}" for k, v in sorted(self.values.items())]


class Histogram:
    def __init__(self, name: str, help: str) -> None:
        self.name, self.help = name, help
        self.counts: dict[_Labels, list[int]] = {}
        self.sums: dict[_Labels, float] = defaultdict(float)

    def observe(self, ms: float, **labels: str) -> None:
        key = tuple(sorted(labels.items()))
        row = self.counts.setdefault(key, [0] * (len(_BUCKETS_MS) + 1))
        row[bisect_left(_BUCKETS_MS, ms)] += 1
        self.sums[key] += ms

    def render(self) -> list[str]:
        out = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} histogram"]
        for key, row in sorted(self.counts.items()):
            running = 0
            for bound, n in zip((*map(str, _BUCKETS_MS), "+Inf"), row, strict=True):
                running += n
                out.append(f"{self.name}_bucket{_fmt((*key, ('le', bound)))} {running}")
            out.append(f"{self.name}_sum{_fmt(key)} {self.sums[key]:.3f}")
            out.append(f"{self.name}_count{_fmt(key)} {running}")
        return out


def _fmt(labels: _Labels) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{k}="{v}"' for k, v in labels) + "}"


http_ms = Histogram("orange_http_request_ms", "Time to answer a request, by route")
push_ms = Histogram("orange_sync_push_ms", "Time spent in each stage of a push")
deliver_ms = Histogram("orange_sync_apply_ms", "Capture to applied on another device, as devices report it")
sync_results = Counter("orange_sync_actions_total", "Sync actions by action and result")
receipts = Counter("orange_sync_receipts_total", "Device confirmations by result and reason")
sockets_dropped = Counter("orange_realtime_sockets_dropped_total", "Sockets closed by the server, by cause")

ALL = (http_ms, push_ms, deliver_ms, sync_results, receipts, sockets_dropped)


def render() -> list[str]:
    return [line for m in ALL for line in m.render()]
