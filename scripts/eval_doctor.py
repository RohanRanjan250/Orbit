"""Deploy every labelled broken app through Orbit and score the Deploy Doctor.

    docker compose run --rm -v "$PWD:/app" -e ORBIT_API=http://api:8000/api/v1 api python scripts/eval_doctor.py

Scores the rule baseline always, and the LLM when ANTHROPIC_API_KEY is set in the worker.
Writes results/eval.json.
"""
import json
import os
import pathlib
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

API = os.environ.get("ORBIT_API", "http://localhost:8000/api/v1")
H = {"Authorization": f"Bearer {os.environ['ORBIT_API_TOKEN']}"}
LABELS = json.loads(pathlib.Path("eval/labels.json").read_text())
WAIT_LLM = bool(os.environ.get("ANTHROPIC_API_KEY"))
PRICES = {"claude-opus-5-5": (4.0, 20.0)}


def run_case(name: str, spec: dict) -> dict:
    c = httpx.Client(base_url=API, headers=H, timeout=30)
    pname = f"ev-{name}"[:32].rstrip("-")
    for p in c.get("/projects").json():
        if p["name"] == pname:
            c.delete(f"/projects/{p['id']}")
            time.sleep(1)
    p = c.post("/projects", json={
        "name": pname, "repo_url": f"dir:/eval-cases/{name}",
        "health_path": spec.get("health_path", "/"), "mem_limit_mb": spec.get("mem_limit_mb", 256),
        "rollout_timeout_s": 20,
    }).raise_for_status().json()
    dep = c.post(f"/projects/{p['id']}/deployments", json={}).json()
    deadline = time.time() + 600
    while time.time() < deadline:
        d = c.get(f"/deployments/{dep['id']}").json()
        if d["status"] in ("live", "failed"):
            break
        time.sleep(1)
    out = {"case": name, "label": spec["category"], "status": d["status"], "failure_phase": d.get("failure_phase")}
    if d["status"] != "failed":
        return out
    need = 2 if WAIT_LLM else 1
    for _ in range(120):
        rows = c.get(f"/deployments/{dep['id']}/diagnosis").json()
        if len(rows) >= need:
            break
        time.sleep(1)
    for r in rows:
        out[r["source"]] = {"category": r["category"], "correct": r["category"] == spec["category"],
                            "latency_ms": r["latency_ms"], "summary": r["summary"],
                            "input_tokens": r["input_tokens"], "output_tokens": r["output_tokens"],
                            "model": r["model"]}
    c.delete(f"/projects/{p['id']}")
    return out


def summarize(results: list[dict], source: str) -> dict | None:
    scored = [r[source] for r in results if source in r]
    if not scored:
        return None
    s = {"cases": len(scored), "correct": sum(x["correct"] for x in scored)}
    s["top1_accuracy"] = round(s["correct"] / len(results), 3)
    lat = [x["latency_ms"] for x in scored if x["latency_ms"] is not None]
    s["median_latency_ms"] = int(statistics.median(lat)) if lat else None
    if source == "llm":
        costs = []
        for x in scored:
            pin, pout = PRICES.get(x["model"], PRICES["claude-opus-5-5"])
            costs.append(x["input_tokens"] / 1e6 * pin + x["output_tokens"] / 1e6 * pout)
        s["avg_cost_usd"] = round(sum(costs) / len(costs), 5)
        s["model"] = scored[0]["model"]
    return s


def main():
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda kv: run_case(*kv), LABELS.items()))
    for r in results:
        rules = r.get("rules", {}).get("category", "-")
        llm = r.get("llm", {}).get("category", "-")
        print(f"{r['case']:28} label={r['label']:24} rules={rules:24} llm={llm}")
    report = {"cases": len(results), "deploys_that_did_not_fail": [r["case"] for r in results if r["status"] != "failed"],
              "rules": summarize(results, "rules"), "llm": summarize(results, "llm"), "results": results}
    out = pathlib.Path("results"); out.mkdir(exist_ok=True)
    (out / "eval.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: report[k] for k in ("cases", "rules", "llm", "deploys_that_did_not_fail")}, indent=2))


if __name__ == "__main__":
    main()
