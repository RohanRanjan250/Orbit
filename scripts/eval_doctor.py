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
CASES_DIR = os.environ.get("ORBIT_EVAL_DIR", "/eval-cases")          # compose: /eval-cases, k8s: /app/eval/cases
RESULTS = pathlib.Path(os.environ.get("ORBIT_RESULTS_DIR", "results"))
ONLY = [c for c in os.environ.get("ORBIT_EVAL_ONLY", "").split(",") if c]
RUNTIME = os.environ.get("ORBIT_EVAL_RUNTIME", "docker")                # some cases only fail under k8s policy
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
        "name": pname, "repo_url": f"dir:{CASES_DIR}/{name}",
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
    # The rule row lands immediately; the LLM row a few seconds later (or never, if the call fails).
    need = 2 if WAIT_LLM else 1
    for i in range(int(os.environ.get("ORBIT_LLM_WAIT_S", "90"))):
        rows = c.get(f"/deployments/{dep['id']}/diagnosis").json()
        if len(rows) >= need or (rows and i >= 5 and not WAIT_LLM):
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
    cases = {k: v for k, v in LABELS.items()
             if (not ONLY or k in ONLY) and (RUNTIME == "k8s" or not v.get("k8s_only"))}
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda kv: run_case(*kv), cases.items()))
    for r in results:
        rules = r.get("rules", {}).get("category", "-")
        llm = r.get("llm", {}).get("category", "-")
        print(f"{r['case']:28} label={r['label']:24} rules={rules:24} llm={llm}")
    report = {"runtime": RUNTIME, "cases": len(results), "deploys_that_did_not_fail": [r["case"] for r in results if r["status"] != "failed"],
              "rules": summarize(results, "rules"), "llm": summarize(results, "llm"), "results": results}
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / os.environ.get("ORBIT_RESULTS_FILE", "eval.json")).write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: report[k] for k in ("cases", "rules", "llm", "deploys_that_did_not_fail")}, indent=2))


if __name__ == "__main__":
    main()
