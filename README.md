# Warder

Warder checks a fault again before it restarts a container or calls a repair.
A healthy reading closes the fault. The [local page](http://127.0.0.1:8282/) shows open faults and the last 12 attempts.

![Open faults and recent repairs for sample services](docs/page.png)

## Start in trial mode

On Linux, use Docker Engine 27.2 or newer, Docker Compose and OpenSSL.
Extract the source archive into an empty folder. Beside `compose.yaml`, save this example as `config.yml`.
Replace `index-worker` with a container name from `docker ps -a` in both places. Adjust or omit the other rules.

```yaml
trial: true
docker: http://proxy:2375
never: [database, gateway, proxy, repairs]
interval: 15
waits: [30, 120, 600]
hourly: 6
faults:
  IndexStopped:
    check: {container: index-worker}
    steps:
      - restart: index-worker
  StoreUnavailable:
    match: {kuma: Store}
    check: {http: http://store:8000/ready}
    steps:
      - compose: shop/api
      - compose: shop/frontend
  QueueStuck:
    match:
      alertmanager: {alertname: QueueStuck, job: jobs}
    check:
      prometheus: http://metrics:9090
      query: 'ALERTS{alertname="QueueStuck",job="jobs",alertstate="firing"}'
    steps:
      - post: http://jobs:8000/reload
```

Run these commands in the same folder. Keep the generated token in your secret store and reuse it for subsequent starts.
For local times, export `TZ` with a zone such as `Europe/Paris` first. The default is UTC.

```sh
export HOOK_TOKEN="$(openssl rand -hex 32)"
export SOCKET_GROUP="$(stat -c %g /var/run/docker.sock)"
docker compose up -d --build
```

Check [health](http://127.0.0.1:8282/health) and review the proposed steps on [the page](http://127.0.0.1:8282/). Trial mode records plans without running them or sending messages.
To enable repairs, set `trial: false`. Apply config changes with `docker compose up -d --no-deps --force-recreate repairs` in the same shell. Run one instance per history volume.

## When repairs run

- Without `match`, the same container ID must fail two consecutive checks at least `interval` seconds apart. Exited, dead, restarting and unhealthy count as failures. A missing, paused or starting container breaks the sequence.
- **A manual stop counts as a failure.** Warder will restart the watched worker in this example. Before maintenance, add its exact name to `never` and apply the change, or stop `repairs`.
- Docker must answer before each step. Repairs pause when at least two containers are unhealthy or restarting and together account for at least half of all running and restarting containers.
- Each `waits` entry allows one attempt and gives the seconds before retry or escalation. One ordered list uses one of the `hourly` slots shared by all faults over the past hour. SQLite reserves it before the first step.
- The first failed step ends the attempt. An interrupted plan can run again from the beginning after its wait. Use steps that tolerate retries. A healthy check can close a fault even during a wait or after the final attempt.

## Send alerts

POST JSON to `/hook` with `Authorization: Bearer <secret>` using the same `HOOK_TOKEN`. Keep the body below 128 KiB.
Compose publishes to loopback. Forward only `/hook` over HTTPS for remote senders. A 202 means the body was accepted for matching.
A match triggers a fresh check. Repeated alerts share the open fault and its retry clock.

- **Alertmanager** uses a webhook receiver with `http_config.authorization.credentials_file`. All configured labels must match one firing alert.
- **Uptime Kuma** uses the default webhook JSON and Authorization in Additional Headers. Match the monitor name and heartbeat status 0.
- **Gatus** uses a custom POST with Authorization, JSON content type and body `{"endpoint":"[ENDPOINT_NAME]","status":"[ALERT_TRIGGERED_OR_RESOLVED]"}`. Use `match: {gatus: Store}` for the Store endpoint.

Make check and repair URLs reachable from `repairs`. HTTP GET treats 2xx as healthy and refusal or another status as faulty. A timeout or TLS error leaves the fault undecided.
For Prometheus, use an instant vector of firing alerts with value 1. An empty vector clears the fault. Errors, warnings and unexpected values suspend the decision.

## Repair steps and history

- `restart` resolves an exact name to a full Docker ID. `compose` restarts every replica of `project/service` in container name order. `post` sends an empty POST. HTTP redirects are disabled.
- For `command: refresh`, add `commands: {refresh: [/usr/bin/python3, /jobs/refresh.py]}` at the top level and mount the script read-only. Commands run inside the app without a shell and time out after 30 seconds.
- `never` blocks the whole plan on an exact container, Compose service, command name or lowercase POST hostname. Check what your own commands and HTTP handlers can change.
- Set `notify` to your webhook URL to receive a JSON `message` after the last failed attempt and on recovery. Delivery retries in order and may repeat a message.
- Keep secrets out of fault and step names. The page and [metrics](http://127.0.0.1:8282/metrics) are read-only. If health returns 503, check the Docker connection and history storage.
- Keep the [socket proxy](proxy.cfg) private. It can list container metadata and restart any container by ID. With user namespaces, use the socket group number seen inside the proxy.

## Changes in 0.1.1

The non-root worker can initialize a fresh history volume. Switching to live mode rechecks trial plans and updates their status.
Polled faults need a second reading. Stopped jobs and a single failure no longer pause repairs. The page defaults to UTC.
The health check allows for long intervals. Retry waits and hourly limits tolerate clock changes during a run. The worker retries after a failed history write.
