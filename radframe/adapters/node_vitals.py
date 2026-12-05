"""Inference node vitals over SSH (read only): CPU, GPU, VRAM, RAM, NPU, llama.cpp slots.

One long SSH session per node runs a small shell loop that reads /proc and
sysfs and prints one line each 5 s. Nothing is installed or written on the
nodes. The GPU busy percent and the NPU power state are sampled each second
and averaged over the 5 s step, because one read of gpu_busy_percent is noisy.
The GPU sysfs path is found again at each step, so a GPU reset that changes
the card number does not give a constant 0. A failed GPU read gives gpu=-1
("unknown"), not 0.
The amdxdna NPU has no busy counter: "npu" is the part of the step that the
NPU was runtime-active (not suspended).
GPU processes: without root there is no busy time per process, so they are
ranked by VRAM. ROCm processes of all users come from /sys/class/kfd (world
readable); Vulkan processes of the SSH user come from DRM fdinfo.
llama.cpp: the servers listen on localhost ports that change, so each step
finds the llama-server sockets of the SSH user with ss and reads /slots and
/props through python3 on the node ("L" lines).
If the host process stops, ssh cannot write its stdout and exits.
"""

import collections
import csv
import datetime as dt
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

STEP_S = 5
HISTORY_S = 60 * 60
RETRY_S = 30
STALE_S = 3 * STEP_S
LOG_EVERY_S = 60
LOG_KEEP_DAYS = 30

# Python on the node: read addresses from stdin, print one "L <json>" line per llama-server.
LLAMA_PY = r"""
import sys, json, urllib.request
seen = set()
for a in sys.stdin.read().split():
    h, p = a.rsplit(":", 1)
    if p in seen:
        continue
    seen.add(p)
    h = h.strip("[]")
    if h in ("0.0.0.0", "*", "::"):
        h = "127.0.0.1"
    if ":" in h:
        h = "[" + h + "]"
    u = "http://" + h + ":" + p
    out = {"port": int(p)}
    try:
        s = json.load(urllib.request.urlopen(u + "/slots", timeout=2))
        r = json.load(urllib.request.urlopen(u + "/props", timeout=2))
        sl = []
        for x in s:
            nt = x.get("next_token")
            nt = nt[0] if isinstance(nt, list) and nt else (nt if isinstance(nt, dict) else {})
            sl.append([x.get("id"), x.get("id_task", -1), 1 if x.get("is_processing") else 0, nt.get("n_decoded", 0)])
        out.update(slots=sl, model=r.get("model_alias") or (r.get("model_path") or "").rsplit("/", 1)[-1],
                   ctx=(r.get("default_generation_settings") or {}).get("n_ctx"), sleeping=bool(r.get("is_sleeping")))
    except Exception as e:
        out["error"] = type(e).__name__
    print("L " + json.dumps(out, separators=(",", ":")))
"""

assert "'" not in LLAMA_PY  # it goes in a single-quoted sh string
REMOTE = r"""
LP='""" + LLAMA_PY + r"""'
N=$(ls -d /sys/class/accel/accel*/device/power 2>/dev/null | head -1)
while :; do
  D=$(for d in /sys/class/drm/card*/device; do [ -e $d/gpu_busy_percent ] && echo $d; done | head -1)
  H=$(ls -d $D/hwmon/hwmon* 2>/dev/null | head -1)
  g=0; a=0; k=0; bad=0
  [ -n "$D" ] || bad=1
  while [ $k -lt 5 ]; do
    b=$(cat $D/gpu_busy_percent 2>/dev/null) || b=
    case "$b" in ''|*[!0-9]*) bad=1; b=0;; esac
    g=$((g + b))
    [ "$(cat $N/runtime_status 2>/dev/null)" = active ] && a=$((a + 1))
    k=$((k + 1)); sleep 1
  done
  [ $bad = 1 ] && g=-5
  for d in /sys/class/kfd/kfd/proc/*; do
    [ -d "$d" ] || continue; p=${d##*/}; v=0
    for f in $d/vram_*; do v=$((v + $(cat $f 2>/dev/null || echo 0))); done
    echo "P $p $(stat -c %U /proc/$p 2>/dev/null || echo -) $v $(tr '\0' ' ' < /proc/$p/cmdline 2>/dev/null | cut -c1-200)"
  done
  for p in $(find /proc -maxdepth 1 -user $(id -u) -name '[0-9]*' -printf '%f\n' 2>/dev/null); do
    [ -d /sys/class/kfd/kfd/proc/$p ] && continue
    v=$(grep -h '^drm-total-vram' /proc/$p/fdinfo/* 2>/dev/null | awk '{s+=$2} END{printf "%d", s*1024}')
    [ "${v:-0}" -gt 0 ] && echo "P $p $(id -un) $v $(tr '\0' ' ' < /proc/$p/cmdline 2>/dev/null | cut -c1-200)"
  done
  ss -ltnpH 2>/dev/null | awk '/"llama-server"/{print $4}' | python3 -c "$LP" 2>/dev/null
  read -r _ u n s i w q sq st _ < /proc/stat
  m=$(awk '/^MemTotal:/{t=$2} /^MemAvailable:/{v=$2} END{print t "," v}' /proc/meminfo)
  echo "V cpu=$u,$n,$s,$i,$w,$q,$sq,$st mem=$m gpu=$((g / 5)) npu=$((a * 20)) vram=$(cat $D/mem_info_vram_used 2>/dev/null || echo 0),$(cat $D/mem_info_vram_total 2>/dev/null || echo 0) gtt=$(cat $D/mem_info_gtt_used 2>/dev/null || echo 0) temp=$(cat $H/temp1_input 2>/dev/null || echo 0) pw=$(cat $H/power1_average 2>/dev/null || echo 0)"
done
"""


INTERPRETERS = ("python", "node", "bun", "deno", "java", "uv", "ruby", "perl")


def proc_label(cmd: str) -> str:
    """A short name for a command line: the script for interpreters, the model alias for llama.cpp."""
    a = cmd.split()
    if not a:
        return "?"
    exe = a[0].rsplit("/", 1)[-1]
    if exe.startswith(INTERPRETERS):
        for i, x in enumerate(a[1:], 1):
            if x == "-m" and i + 1 < len(a):
                return a[i + 1]
            if not x.startswith("-"):
                return x.rsplit("/", 1)[-1]
        return exe
    for flag in ("--alias", "-a", "-m", "--model"):
        if flag in a[:-1]:
            m = a[a.index(flag) + 1].rsplit("/", 1)[-1].replace(".gguf", "")
            return f"{'llama' if exe.startswith('llama') else exe} {m}"
    return exe


def llama_server(d: dict) -> dict:
    """An "L" record from the node in the form that llm_cluster.Node.record takes."""
    if "error" in d:
        return {"port": d.get("port"), "error": d["error"]}
    return {"port": d.get("port"), "model": d.get("model") or "", "ctx": d.get("ctx"),
            "sleeping": bool(d.get("sleeping")),
            "slots": [{"id": s[0], "task": s[1], "proc": bool(s[2]), "n": s[3] or 0} for s in d.get("slots", [])]}


class NodeVitals:
    def __init__(self, name: str, target: str, on_llama: Callable[[str, list[dict]], None] | None = None):
        self.name, self.target, self.on_llama = name, target, on_llama
        n = HISTORY_S // STEP_S
        self.hist = {k: collections.deque(maxlen=n) for k in ("cpu", "gpu", "npu")}
        self.last: dict = {}
        self.prev_cpu: list[int] | None = None
        self.pending: list[dict] = []
        self.pending_llama: list[dict] = []
        self.seen_at = 0.0
        self.error: str | None = None
        threading.Thread(target=self._run, name=f"vitals-{name}", daemon=True).start()

    def _run(self) -> None:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        while True:
            self.prev_cpu = None
            try:
                p = subprocess.Popen(
                    ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                     "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2", self.target, "sh", "-s"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    creationflags=flags)
                p.stdin.write(REMOTE.encode())  # bytes: text mode on Windows would send CRLF to sh
                p.stdin.close()
                for raw in p.stdout:
                    line = raw.decode(errors="replace")
                    if line.startswith("P "):
                        self._proc(line)
                    elif line.startswith("L "):
                        self._llama(line)
                    elif line.startswith("V "):
                        self._take(line)
                err = p.stderr.read().decode(errors="replace").strip().splitlines()
                p.wait()
                self.error = (err[-1] if err else f"ssh exit {p.returncode}")[:80]
            except Exception as e:
                self.error = type(e).__name__
            time.sleep(RETRY_S)

    def _proc(self, line: str) -> None:
        f = line.rstrip().split(" ", 4)
        if len(f) >= 4 and f[3].isdigit():
            self.pending.append({"pid": int(f[1]), "user": f[2], "vram": int(f[3]),
                                 "name": proc_label(f[4] if len(f) > 4 else "")})

    def _llama(self, line: str) -> None:
        try:
            self.pending_llama.append(llama_server(json.loads(line[2:])))
        except ValueError:
            pass

    def _take(self, line: str) -> None:
        f = dict(kv.split("=", 1) for kv in line.split()[1:] if "=" in kv)
        cpu = [int(x) for x in f["cpu"].split(",")]
        busy_pct = None
        if self.prev_cpu:
            d = [a - b for a, b in zip(cpu, self.prev_cpu)]
            total = sum(d)
            idle = d[3] + d[4]
            busy_pct = 100.0 * (total - idle) / total if total > 0 else 0.0
        self.prev_cpu = cpu
        mt, ma = (int(x) for x in f["mem"].split(","))
        vu, vt = (int(x) for x in f["vram"].split(","))
        g = int(f["gpu"])
        gpu = g if g >= 0 else None  # None: the node could not read the GPU counter
        v = {
            "cpu": busy_pct, "gpu": gpu, "npu": int(f["npu"]),
            "ram": 100.0 * (mt - ma) / mt if mt else 0.0, "ram_used": (mt - ma) * 1024, "ram_total": mt * 1024,
            "vram": 100.0 * vu / vt if vt else 0.0, "vram_used": vu, "vram_total": vt, "gtt_used": int(f["gtt"]),
            "temp": int(f["temp"]) / 1000, "power_w": int(f["pw"]) / 1e6,
            "procs": sorted(self.pending, key=lambda x: -x["vram"]),
        }
        llama, self.pending, self.pending_llama = self.pending_llama, [], []
        self.last, self.seen_at, self.error = v, time.time(), None
        if busy_pct is not None:
            self.hist["cpu"].append(busy_pct)
        self.hist["gpu"].append(gpu)
        self.hist["npu"].append(v["npu"])
        if self.on_llama:
            self.on_llama(self.name, llama)

    def snapshot(self) -> dict:
        if not self.last or time.time() - self.seen_at > STALE_S:
            return {"ok": False, "error": self.error or "no data"}
        npu_min = list(self.hist["npu"])[-12:]
        return {
            "ok": True, **self.last,
            "cpu": self.last["cpu"] or 0.0,
            "npu_min": sum(npu_min) / len(npu_min) if npu_min else 0.0,
            "gpu_hist": [x or 0 for x in list(self.hist["gpu"])[-120:]], "cpu_hist": list(self.hist["cpu"])[-120:],
        }

    def minute(self) -> dict:
        """GPU over the last minute for the log: mean, max, and the count of steps with no reading."""
        g = list(self.hist["gpu"])[-LOG_EVERY_S // STEP_S:]
        ok = [x for x in g if x is not None]
        return {"gpu_avg": sum(ok) / len(ok) if ok else None, "gpu_max": max(ok) if ok else None,
                "gpu_unread": len(g) - len(ok)}


class VitalsReader:
    def __init__(self, nodes: list[tuple[str, str]], on_llama: Callable[[str, list[dict]], None] | None = None):
        self.nodes = [NodeVitals(n, t, on_llama) for n, t in nodes]

    def snapshot(self) -> dict:
        return {n.name: n.snapshot() for n in self.nodes}


LOG_FIELDS = ["time", "node", "vitals_ok", "error", "cpu", "gpu_now", "gpu_avg_1m", "gpu_max_1m", "gpu_unread_1m",
              "npu_1m", "vram_gib", "ram_pct", "temp_c", "power_w", "gpu_procs", "llama_ok", "llama_busy",
              "llama_slots", "llama_model", "tok_s", "req_min"]


class VitalsLog:
    """One CSV line per node each minute in the host log folder, so that a wrong reading can be checked later."""

    def __init__(self, vitals: VitalsReader, cluster_snapshot: Callable[[], dict], folder: Path):
        self.vitals, self.cluster_snapshot, self.folder = vitals, cluster_snapshot, folder
        if vitals.nodes:
            threading.Thread(target=self._run, name="vitals-log", daemon=True).start()

    def _run(self) -> None:
        while True:
            time.sleep(LOG_EVERY_S)
            try:
                self.write()
            except Exception:
                pass  # the log must not stop the dashboard

    def rows(self) -> list[dict]:
        now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        cl = {n["name"]: n for n in self.cluster_snapshot().get("nodes", [])}
        out = []
        for node in self.vitals.nodes:
            v, m, c = node.snapshot(), node.minute(), cl.get(node.name, {})
            r = {"time": now, "node": node.name, "vitals_ok": int(v["ok"]), "error": v.get("error") or ""}
            if v["ok"]:
                r.update(cpu=f"{v['cpu']:.0f}", gpu_now="" if v["gpu"] is None else v["gpu"],
                         gpu_avg_1m="" if m["gpu_avg"] is None else f"{m['gpu_avg']:.0f}",
                         gpu_max_1m="" if m["gpu_max"] is None else m["gpu_max"], gpu_unread_1m=m["gpu_unread"],
                         npu_1m=f"{v['npu_min']:.0f}", vram_gib=f"{v['vram_used'] / 2**30:.1f}",
                         ram_pct=f"{v['ram']:.0f}", temp_c=f"{v['temp']:.0f}", power_w=f"{v['power_w']:.0f}",
                         gpu_procs=" | ".join(f"{p['name']} ({p['user']}) {p['vram'] / 2**30:.1f}G" for p in v["procs"]))
            if c:
                r.update(llama_ok=int(bool(c.get("ok"))), llama_busy=c.get("busy", ""), llama_slots=c.get("slots", ""),
                         llama_model=c.get("model", ""), tok_s=f"{c.get('tok_s', 0):.0f}", req_min=c.get("req_min", ""))
            out.append(r)
        return out

    def write(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f"vitals-{dt.date.today():%Y-%m-%d}.csv"
        new = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=LOG_FIELDS)
            if new:
                w.writeheader()
            w.writerows(self.rows())
        if new:
            cut = time.time() - LOG_KEEP_DAYS * 86400
            for old in self.folder.glob("vitals-*.csv"):
                if old.stat().st_mtime < cut:
                    old.unlink()
