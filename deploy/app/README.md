# Application deployment

This Compose deployment runs Postgres 16 with pgvector, migrations, the FastAPI API, the durable worker, and the Next.js console. It binds public ports to localhost. For any shared environment, put an authenticating and authorizing TLS reverse proxy in front. Each user then logs in with their own API key; the frontend keeps that key only in an encrypted HTTP-only session and forwards it per request. Terminate untrusted traffic at the proxy, authenticate every user, and authorize every `/api/backend` request before it reaches Next.js.

## Start locally

1. Install Docker with Compose, then from this directory run `cp .env.example .env` and set a URL-safe `POSTGRES_PASSWORD`.
2. Run `docker compose up -d postgres migrate`.
3. Create the demo tenant and a commander credential (the key is printed once):

   ```sh
   docker compose run --rm --no-deps api uv run --no-sync sre-agent tenant create demo
   docker compose run --rm --no-deps api uv run --no-sync sre-agent key issue --tenant demo --actor commander --role commander
   ```

4. Set `SESSION_SECRET` in `.env` to a random value of at least 32 bytes. Keep the issued key private; each user enters their own key at `/login`. Register the OpenTelemetry Demo environment:

   ```sh
   docker compose run --rm --no-deps api uv run --no-sync sre-agent environment add \
     --tenant demo --name lab-shop-1 --adapter otel_demo \
     --config "$(cat ../otel-demo/compose.json)" \
     --inventory /config/otel-demo/inventory.json
   ```

   Start the demo telemetry stack first and adjust `deploy/otel-demo/compose.json` to addresses reachable from the worker container. The JSON is read on the host; the inventory is read from the container's read-only `/config/otel-demo` mount.
5. Start the application with `docker compose up -d api worker frontend`. Open `http://127.0.0.1:3000/login` and sign in with the issued key.

The frontend receives only same-origin `/api/backend` requests. Its server proxy decrypts the current user's session and adds that user's key; the key is never sent to browser code. Issue separate keys with distinct actor names for separate people so review ownership and audit attribution remain per-user.

## Model configuration

Leaving `SRE_MODEL_ID` unset preserves the deterministic investigation. To enable model planning/synthesis/review, set all of `SRE_MODEL_ID`, `SRE_MODEL_REVISION`, `SRE_MODEL_API_KEY`, `SRE_MODEL_INPUT_COST_PER_MILLION`, and `SRE_MODEL_OUTPUT_COST_PER_MILLION`. Set `SRE_MODEL_BASE_URL` as well when using an Anthropic-compatible gateway. `SRE_MODEL_REVISION` is the exact model string sent to the provider. Prices are USD per million tokens and must be positive. Credentials and prices are not stored in report rows; reports keep non-secret model/revision identifiers and computed usage cost.

## Trace-sample retention

Local samples expire logically after seven days and the worker deletes old files. For S3, set `SRE_SAMPLES=s3://bucket/trace-samples/`, attach the appropriate bucket policy, and apply `s3-lifecycle.json` after confirming its prefix matches the configured prefix:

```sh
aws s3api put-bucket-lifecycle-configuration --bucket BUCKET --lifecycle-configuration file://s3-lifecycle.json
```

Logical expiry keeps observation summaries readable; the lifecycle rule provides physical deletion.

## Evaluation boundary

Deployment does not export, run, or score the locked RE2-OB split. That one-shot gate requires a separately reviewed model/prompt/weight freeze and explicit authorization. Synthetic fixtures are used for harness tests.
