# Dev latency reproduction

This utility starts a real FastAPI API and durable worker against embedded Postgres, with one replay environment for each of the 30 blind dev cases. It uses the backend development dependencies and never reads the locked export or a sealed key.

From `backend/`, start the harness and leave it running:

```sh
uv run python ../deploy/dev/latency_harness.py --port 8001 --key-file /tmp/sre-dev-key
```

In another shell, measure the real accepted-to-report path:

```sh
cd backend
SRE_API_KEY="$(cat /tmp/sre-dev-key)" uv run sre-agent eval latency \
  --data ../.data --split dev --environment '{case}' \
  --base-url http://127.0.0.1:8001 --concurrency 5 \
  --out /tmp/sre-dev-latency.json
```

Stop the harness with Ctrl-C and remove `/tmp/sre-dev-key`. The key is written with mode 0600 and is never printed by the harness. `{case}` selects the environment named after each blind case folder; a plain environment name can be used instead when every alert shares one environment.

The resulting JSON contains actual POST/acceptance counts, per-case accepted-to-report durations, p95 over successful reports, and gate status. Any failed or unattempted case forces gate failure. Benchmark diagnosis time is not real-world MTTR.
