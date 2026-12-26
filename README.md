# Warder

Checks a fault again before it restarts a container or calls a repair.
It follows the steps in one YAML file. A later healthy reading closes the fault.
You get a message if the last attempt fails and another when the service recovers.

![Open faults and recent repairs for sample services](docs/page.png)

## Changes in 0.1.1

- The app can initialize a new history volume as its non-root user.
- A failed history write stops the current check. The worker retries on the next poll.
- Clock adjustments during a run leave retry waits and the hourly limit intact.
- The health check allows for long polling intervals and tracks progress during repairs.
- Stopped jobs and a single failure no longer pause all repairs.
- Polled containers must fail two checks before a repair.
- The page uses UTC unless you set `TZ`.

## Install

Use a Linux Docker host with Engine 27.2 or newer and Docker Compose. Run these commands from the checkout. Compose builds the app and starts a socket proxy.

1. Copy the example below into `config.yml`. Set the container names and addresses for your services. Leave `trial: true` for the first run.
2. Set `HOOK_TOKEN` to a random secret of at least 24 printable ASCII characters without spaces. Keep it in your secret store and use the same value in your alert senders.
3. Start the service.

```sh
export SOCKET_GROUP="$(stat -c %g /var/run/docker.sock)"
docker compose up -d --build
```

Open [the page](http://127.0.0.1:8282/). Check the proposed repairs and protected names. To enable repairs set `trial: false` and run `docker compose restart repairs`. Keep one instance per history volume.

For local times, export `TZ` with a zone name such as `Europe/Paris` before starting Compose. If `/health` returns 503, check that the worker can read the engine through the proxy. On hosts with user namespaces, use the socket group number as seen inside the proxy.

## Three faults

The index worker can exit while processing a job. The shop can return errors while both its containers still run. A queue can stop draining while its HTTP check stays green.

```yaml
trial: true
docker: http://proxy:2375
never: [database, gateway, proxy, repairs]
interval: 15
waits: [30, 120, 600]
hourly: 6
notify: https://example.org/incidents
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

Give the app a route to the check and repair URLs. For other Compose projects, join the app to their network or use reachable addresses. Keep the proxy on the private engine network.

### Checks

- Without `match`, the same container ID must fail two consecutive checks at least `interval` seconds apart. Exited, restarting, dead and unhealthy count as failures. A missing, paused or starting container resets the check.
- A manual stop counts as a failure. Before maintenance, add the exact container name to `never` and restart the app to load the change.
- A matching hook opens a fault for checking. A fresh reading can dismiss it before the first attempt. Open faults stay under observation across restarts, including after the last attempt.
- HTTP checks use GET. A 2xx response is healthy. A refusal or another HTTP status is a fault. A timeout or a failed TLS check leaves the state unknown.
- Use a Prometheus instant vector with one sample of value 1 per firing alert. An empty vector clears the fault. An error, warning or unexpected value suspends the decision.

### Send alerts

POST JSON to `/hook` with `Authorization: Bearer <secret>`. Use HTTPS across hosts. The listener accepts up to 128 KiB. A 202 means the body was accepted for matching.

| Sender | Settings | Rule |
|---|---|---|
| Alertmanager | Webhook receiver with `http_config.authorization.credentials_file` | `match: {alertmanager: {alertname: QueueStuck, job: jobs}}` compares every listed label on one firing alert. |
| Uptime Kuma | Webhook, default JSON and the Authorization header in Additional Headers | `match: {kuma: Store}` matches the monitor name and heartbeat status 0. |
| Gatus | Custom alert, method POST, Authorization and JSON content type headers, body `{"endpoint":"[ENDPOINT_NAME]","status":"[ALERT_TRIGGERED_OR_RESOLVED]"}` | `match: {gatus: Store}` matches the endpoint name and `TRIGGERED`. |

Recovery comes from the check. Repeated alerts share the open fault and its retry clock.

### Steps

| Step | Action |
|---|---|
| `restart: index-worker` | Restart the container by its full Docker ID. |
| `compose: shop/api` | Restart all replicas with that Compose project and service, in container name order. Use several steps for service order. |
| `post: https://example.org/reload` | Send an empty POST to the configured URL. |
| `command: refresh` | Run the argument list named `refresh` inside the app container. |

For a command, add a top-level entry such as `commands: {refresh: [/usr/bin/python3, /jobs/refresh.py]}` and mount your script read-only at that path. A command gets a clean environment, a 30 second timeout and no shell. An error stops the current list. Use operations that tolerate a retry after an interrupted attempt.

Set `notify` to a webhook accepting a JSON object with a `message` string. Each unresolved fault queues the names of the steps tried. Recovery queues one follow-up. Failed deliveries retry in order. A lost acknowledgement can cause a duplicate. Omit `notify` for local history alone.

## Protections

- Trial mode is the default. It records what would run and sends no messages.
- `never` protects exact container names, Compose service names, command names and POST hostnames. One protected or missing target blocks the whole plan. Use lowercase hostnames. Check which services your own commands and HTTP handlers can change.
- Only configured values select commands, arguments, targets and URLs. Alert labels are compared literally. HTTP redirects are disabled.
- One worker runs plans in order. Every attempt reserves a slot in SQLite before it begins. `hourly` limits attempts across all faults over the previous 60 minutes. A complete ordered list costs one slot.
- Each value in `waits` permits one attempt and sets the seconds to wait before trying again or asking for help. Checks can confirm recovery during the wait.
- Docker must answer before each step. Repairs pause when at least two containers are unhealthy or restarting and they account for at least half of all running and restarting containers.
- The page, [health check](http://127.0.0.1:8282/health) and [metrics](http://127.0.0.1:8282/metrics) are read-only. The page shows public fault names and step names. Keep secrets in private settings and URLs. Compose publishes to loopback. Change the host binding or forward only `/hook` through a TLS proxy to accept remote alerts.
- The app runs without root privileges on a read-only filesystem. Only the proxy mounts the socket. Keep its port private. [The policy](proxy.cfg) permits Docker API 1.47 inventory and restart by full ID. Inventory includes labels and other container metadata. A client with direct access to the proxy can restart any container.

## Tests

With Python 3.13, install `requirements.txt` and run `python -m unittest discover -s tests`. The [workflow](.github/workflows/build.yml) also stops a disposable container and verifies recovery through the proxy. It starts the read-only image on both amd64 and arm64. Version tags publish both builds together.
