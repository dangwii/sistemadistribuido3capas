#!/usr/bin/env python3
"""
Kubernetes Chaos Monkey for Mini-IMDb on K3s (Multi-Node Cluster)
Runs continuous concurrent HTTP traffic against the Traefik Ingress while
injecting controlled pod failures via `kubectl delete pod` to verify
Kubernetes self-healing, PodDisruptionBudgets, availability, p95 latency, and MTTR.
"""

import argparse
import json
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

K8S_STAGES = [
    {
        "name": "Ronda 1 - Eliminar 1 pod Web (Nginx)",
        "namespace": "mini-imdb",
        "selector": "app=web",
        "count": 1,
        "deployment": "web",
    },
    {
        "name": "Ronda 2 - Eliminar 1 pod API (Node.js)",
        "namespace": "mini-imdb",
        "selector": "app=api",
        "count": 1,
        "deployment": "api",
    },
    {
        "name": "Ronda 3 - Eliminar 1 pod Worker (RabbitMQ consumer)",
        "namespace": "mini-imdb",
        "selector": "app=worker",
        "count": 1,
        "deployment": "worker",
    },
    {
        "name": "Ronda 4 - Fallo simultaneo Web + API",
        "namespace": "mini-imdb",
        "selector": "tier in (presentation,application)",
        "count": 2,
        "deployment": "api",
    },
]


class TrafficRunner:
    def __init__(self, host, concurrency=15, delay=0.05):
        self.host = host.rstrip("/")
        self.concurrency = concurrency
        self.delay = delay
        self.endpoints = ["/api/movies/top", "/api/movies/MOV-001/reviews", "/"]
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._samples = []
        self._exec = None

    def _worker(self, idx):
        i = idx
        while not self._stop.is_set():
            ep = self.endpoints[i % len(self.endpoints)]
            i += 1
            t0 = time.perf_counter()
            ok = False
            try:
                req = urllib.request.Request(
                    f"{self.host}{ep}",
                    headers={"User-Agent": "MiniIMDb-K8sChaos/1.0", "Connection": "close"},
                )
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    resp.read()
                    ok = resp.getcode() == 200
            except Exception:
                ok = False
            lat = (time.perf_counter() - t0) * 1000.0
            with self._lock:
                self._samples.append((ok, lat))
            self._stop.wait(self.delay)

    def start(self):
        self._stop.clear()
        self._exec = ThreadPoolExecutor(max_workers=self.concurrency)
        for i in range(self.concurrency):
            self._exec.submit(self._worker, i)

    def stop(self):
        self._stop.set()
        if self._exec:
            self._exec.shutdown(wait=True)

    def snapshot(self):
        with self._lock:
            data = list(self._samples)
            self._samples.clear()
        total = len(data)
        ok = sum(1 for o, _ in data if o)
        lats = sorted(l for _, l in data)
        p95 = lats[int(len(lats) * 0.95)] if lats else 0.0
        avail = (ok / total) * 100.0 if total else 0.0
        return {"total": total, "ok": ok, "failed": total - ok, "availability": avail, "p95_ms": p95}


def run_kubectl(args):
    res = subprocess.run(["kubectl"] + args, capture_output=True, text=True)
    return res.stdout.strip()


def get_running_pods(ns, selector):
    out = run_kubectl(
        ["-n", ns, "get", "pods", "-l", selector, "--field-selector=status.phase=Running", "-o", "jsonpath={.items[*].metadata.name}"]
    )
    return [p for p in out.split() if p]


def main():
    parser = argparse.ArgumentParser(description="Chaos Monkey para Mini-IMDb en Kubernetes (K3s)")
    parser.add_argument("--host", default="http://10.97.0.6", help="URL del Ingress K3s")
    parser.add_argument("--concurrency", type=int, default=15, help="Hilos de trafico concurrente")
    parser.add_argument("--attack-duration", type=int, default=8, help="Segundos de medicion por ronda")
    args = parser.parse_args()

    print("===========================================================================")
    print("        CHAOS MONKEY EN KUBERNETES (K3s MULTI-NODO) - MINI-IMDb            ")
    print(f"        Host: {args.host} | Concurrencia: {args.concurrency} hilos")
    print("===========================================================================")

    traffic = TrafficRunner(args.host, concurrency=args.concurrency)
    traffic.start()
    results = []
    try:
        time.sleep(3)
        base = traffic.snapshot()
        print(f"\n[Linea Base] {base['ok']}/{base['total']} OK ({base['availability']:.1f}%) | p95: {base['p95_ms']:.1f} ms")

        for idx, stage in enumerate(K8S_STAGES, start=1):
            print(f"\n--- [{idx}/{len(K8S_STAGES)}] {stage['name']} ---")
            pods = get_running_pods(stage["namespace"], stage["selector"])[: stage["count"]]
            if not pods:
                print("  [WARN] No se encontraron pods Running para este selector.")
                continue

            traffic.snapshot()
            t_start = time.perf_counter()
            print(f"  [ATAQUE] Eliminando pod(s): {', '.join(pods)}")
            for p in pods:
                run_kubectl(["-n", stage["namespace"], "delete", "pod", p, "--wait=false"])

            time.sleep(args.attack_duration)
            m = traffic.snapshot()

            run_kubectl(["-n", stage["namespace"], "rollout", "status", f"deployment/{stage['deployment']}", "--timeout=60s"])
            mttr = time.perf_counter() - t_start
            verdict = "RESISTIO" if m["availability"] >= 95.0 else ("DEGRADADO" if m["availability"] >= 50.0 else "CAIDA")
            results.append({"round": idx, "pods": ", ".join(pods), "mttr": mttr, "verdict": verdict, **m})
            print(f"  Resultado [{verdict}]: {m['ok']}/{m['total']} OK ({m['availability']:.1f}%) | p95: {m['p95_ms']:.1f} ms | Auto-recuperacion: {mttr:.1f}s")
            time.sleep(3)
    finally:
        traffic.stop()

    total_ok = sum(r["ok"] for r in results)
    total_req = sum(r["total"] for r in results)
    overall = (total_ok / total_req) * 100.0 if total_req else 0.0

    print("\n===========================================================================")
    print("       REPORTE FINAL CHAOS ENGINEERING EN KUBERNETES (K3s)                 ")
    print("===========================================================================")
    print(f"Solicitudes totales:     {total_req}")
    print(f"Exitosas (HTTP 200):     {total_ok}")
    print(f"Disponibilidad global:   {overall:.2f}%")
    print(f"\n{'Rnd':<4} | {'Pod(s) Eliminados':<34} | {'Reqs':<6} | {'Disp.':<7} | {'p95(ms)':<8} | {'Estado'}")
    print("-" * 86)
    for r in results:
        print(f"{r['round']:<4} | {r['pods'][:34]:<34} | {r['total']:<6} | {r['availability']:>5.1f}%  | {r['p95_ms']:>7.1f}  | {r['verdict']}")
    print("===========================================================================")


if __name__ == "__main__":
    main()
