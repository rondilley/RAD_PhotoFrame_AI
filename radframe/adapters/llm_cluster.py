"""Local inference cluster: llama.cpp servers with an OpenAI API (read only).

Two sources for the slot data of a node:
- SSH (default): the node vitals session finds the llama-server sockets of the
  SSH user each 5 s and reads /slots and /props on the node (node_vitals.py).
  The servers listen on localhost ports that change, so this is the normal path.
- HTTP: when the config gives a "url" for the node, it is polled each 5 s:
  /health, /slots, and /props each 60 s.
A node can run more than one llama-server; the slots of all are added.
/metrics is off on these servers, so the token rate is an estimate from the
slot counters: a short task that starts and ends between two polls is not seen.
"""

import collections
import threading
import time

import httpx

STEP_S = 5
HISTORY_S = 60 * 60
PROPS_EVERY_S = 60
STALE_S = 3 * STEP_S


def norm_slots(raw: list[dict]) -> list[dict]:
    """llama.cpp /slots entries in the short form that Node.record takes."""
    out = []
    for s in raw:
        nt = s.get("next_token")
        nt = nt[0] if isinstance(nt, list) and nt else (nt if isinstance(nt, dict) else {})
        out.append({"id": s.get("id"), "task": s.get("id_task", -1), "proc": bool(s.get("is_processing")),
                    "n": nt.get("n_decoded", 0) or 0})
    return out


class Node:
    def __init__(self, name: str, url: str | None):
        self.name, self.url = name, url.rstrip("/") if url else None
        n = HISTORY_S // STEP_S
        self.busy = collections.deque(maxlen=n)      # busy slots per poll
        self.tasks = collections.deque(maxlen=n)     # (time, tasks finished since the last poll)
        self.tokens = collections.deque(maxlen=n)    # (time, decoded tokens since the last poll)
        self.last_task: dict = {}                    # port -> highest task id
        self.slot_seen: dict = {}                    # (port, slot id) -> (task id, n_decoded)
        self.props: dict = {}
        self.props_at = 0.0
        self.model = ""
        self.ctx = None
        self.sleeping = False
        self.ok = False
        self.latency_ms: float | None = None
        self.error: str | None = "no data"
        self.slots_total = 0
        self.busy_now = 0
        self.seen_at = 0.0

    def poll(self, client: httpx.Client) -> None:
        now = time.time()
        try:
            t0 = time.perf_counter()
            h = client.get(self.url + "/health", timeout=3)
            self.latency_ms = (time.perf_counter() - t0) * 1000
            slots = client.get(self.url + "/slots", timeout=3).json()
            if now - self.props_at > PROPS_EVERY_S:
                self.props = client.get(self.url + "/props", timeout=3).json()
                self.props_at = now
        except Exception as e:
            self.fail(type(e).__name__)
            return
        if h.status_code != 200:
            self.fail(f"health {h.status_code}")
            return
        p = self.props
        self.record([{"port": 0, "slots": norm_slots(slots),
                      "model": p.get("model_alias") or (p.get("model_path") or "").rsplit("/", 1)[-1],
                      "ctx": (p.get("default_generation_settings") or {}).get("n_ctx"),
                      "sleeping": bool(p.get("is_sleeping"))}])

    def fail(self, error: str) -> None:
        now = time.time()
        self.ok, self.error = False, error
        self.busy_now = self.slots_total = 0
        self.busy.append(0)
        self.tasks.append((now, 0))
        self.tokens.append((now, 0))

    def record(self, servers: list[dict]) -> None:
        """One poll result: a list of servers, each {port, slots, model, ctx, sleeping} or {port, error}."""
        good = [s for s in servers if "error" not in s]
        if not good:
            self.fail(servers[0]["error"] if servers else "no llama-server")
            return
        now = time.time()
        done = decoded = 0
        for srv in good:
            port, slots = srv["port"], srv["slots"]
            top = max((s["task"] for s in slots), default=-1)
            last = self.last_task.get(port)
            done += 0 if last is None or top < last else top - last
            self.last_task[port] = top
            for s in slots:
                key = (port, s["id"])
                prev = self.slot_seen.get(key)
                if prev is None:
                    pass
                elif prev[0] == s["task"]:
                    decoded += max(0, s["n"] - prev[1])
                else:
                    decoded += s["n"]
                self.slot_seen[key] = (s["task"], s["n"])
        self.ok, self.error, self.seen_at = True, None, now
        self.slots_total = sum(len(s["slots"]) for s in good)
        self.busy_now = sum(1 for srv in good for s in srv["slots"] if s["proc"])
        self.model = ", ".join(dict.fromkeys(s["model"] for s in good if s["model"]))
        self.ctx = next((s["ctx"] for s in good if s["ctx"]), None)
        self.sleeping = all(s["sleeping"] for s in good)
        self.busy.append(self.busy_now)
        self.tasks.append((now, done))
        self.tokens.append((now, decoded))

    def snapshot(self) -> dict:
        now = time.time()
        ok = self.ok and now - self.seen_at <= STALE_S
        short = self.model.replace("-GGUF", "").replace(".gguf", "")

        def window(series, secs):
            return sum(v for t, v in series if now - t <= secs)

        per5 = []
        for k in range(12, 0, -1):  # tasks per 5 minutes, last hour
            per5.append(sum(v for t, v in self.tasks if now - k * 300 < t <= now - (k - 1) * 300))
        return {
            "name": self.name, "ok": ok, "error": None if ok else (self.error or "stale"),
            "model": short, "slots": self.slots_total if ok else 0, "busy": self.busy_now if ok else 0,
            "sleeping": self.sleeping, "latency_ms": self.latency_ms, "busy_hist": list(self.busy)[-360:],
            "req_min": window(self.tasks, 60), "req_hour": window(self.tasks, 3600),
            "tok_s": window(self.tokens, 60) / 60, "tok_hour": window(self.tokens, 3600), "per5": per5,
            "ctx": self.ctx,
        }


class ClusterReader:
    def __init__(self, nodes: list[tuple[str, str | None]]):
        self.nodes = [Node(n, u) for n, u in nodes]
        self.by_name = {n.name: n for n in self.nodes}
        self.lock = threading.Lock()
        if any(n.url for n in self.nodes):
            threading.Thread(target=self._run, name="llm-cluster", daemon=True).start()

    def _run(self) -> None:
        with httpx.Client() as client:
            while True:
                t0 = time.time()
                for n in self.nodes:
                    if n.url:
                        with self.lock:
                            n.poll(client)
                time.sleep(max(0.5, STEP_S - (time.time() - t0)))

    def ingest(self, name: str, servers: list[dict]) -> None:
        """Slot data from the SSH vitals session of a node. Ignored for a node with an HTTP url."""
        n = self.by_name.get(name)
        if n is None or n.url:
            return
        with self.lock:
            n.record(servers)

    def snapshot(self) -> dict:
        with self.lock:
            nodes = [n.snapshot() for n in self.nodes]
        up = [n for n in nodes if n["ok"]]
        per5 = [sum(n["per5"][i] for n in nodes) for i in range(12)]
        return {
            "nodes": nodes, "up": len(up), "total": len(nodes),
            "busy": sum(n["busy"] for n in up), "slots": sum(n["slots"] for n in up),
            "req_hour": sum(n["req_hour"] for n in nodes), "req_min": sum(n["req_min"] for n in nodes),
            "tok_s": sum(n["tok_s"] for n in nodes), "tok_hour": sum(n["tok_hour"] for n in nodes), "per5": per5,
        }
