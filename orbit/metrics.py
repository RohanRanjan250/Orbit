from prometheus_client import Counter, Gauge, Histogram, start_http_server

DEPLOYS = Counter("orbit_deploys_total", "Deployments by final status", ["status"])
PHASE = Histogram("orbit_deploy_phase_seconds", "Time per deploy phase", ["phase"],
                  buckets=(0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300, 600))
PUSH_TO_LIVE = Histogram("orbit_push_to_live_seconds", "Queue to live", ["trigger"],
                         buckets=(1, 2, 5, 10, 20, 30, 60, 120, 300, 600))
QUEUE_WAIT = Histogram("orbit_queue_wait_seconds", "Time a deploy waited in the queue")
QUEUE_DEPTH = Gauge("orbit_queue_depth", "Queued jobs")
DIAGNOSES = Counter("orbit_diagnoses_total", "Diagnoses by source and category", ["source", "category"])
DIAGNOSIS_SECONDS = Histogram("orbit_diagnosis_seconds", "Doctor latency", ["source"])
WEBHOOKS = Counter("orbit_webhooks_total", "Webhook deliveries", ["result"])

CLEANUP = Counter("orbit_cleanup_total", "Things the cleanup job removed", ["kind"])


def serve_worker_metrics(port: int = 9100) -> None:
    start_http_server(port)
