# Warder

Restarts what breaks in Docker, and writes to you only when that did not help.

![Open faults and latest repairs](docs/page.png)

- Watches containers itself, or takes alerts from Alertmanager, Uptime Kuma and Gatus
- Checks every fault again before it touches anything
- Restarts a container or a Compose service, calls a URL or runs your script, in the order you give
- Tries three times with growing waits, six repairs an hour at most
- Leaves alone what you list, and does nothing while half of your containers are unhealthy
- One message when it gives up, one when the fault is gone
- Starts in trial mode and shows what it would do

## Install

Put `compose.yaml` and `proxy.cfg` from this repository into a folder, with this `config.yml`:

```yaml
trial: true
docker: http://proxy:2375
never: [database, gateway, proxy, repairs]
faults:
  WorkerStopped:
    check: {container: index-worker}
    steps:
      - restart: index-worker
```

```sh
echo "HOOK_TOKEN=$(openssl rand -hex 32)" > .env
echo "SOCKET_GROUP=$(stat -c %g /var/run/docker.sock)" >> .env
docker compose up -d
```

Open `http://127.0.0.1:8282`. When the plans look right, set `trial: false` and run
`docker compose up -d --force-recreate repairs`.

A container is broken when it has exited, keeps restarting or is unhealthy in two checks in a row.
That includes one you stopped yourself: add it to `never` first.

## Alerts from your monitoring

Send them as JSON to `/hook` with the header `Authorization: Bearer <HOOK_TOKEN>`. An alert only
starts a check. Warder repairs when the check fails too.

```yaml
faults:
  StoreDown:
    match: {kuma: Store}                 # name of the monitor
    check: {http: http://store:8000/ready}
    steps:
      - compose: shop/api                # project/service
      - compose: shop/frontend
  QueueStuck:
    match:
      alertmanager: {alertname: QueueStuck, job: jobs}
    check:
      prometheus: http://prometheus:9090
      query: ALERTS{alertname="QueueStuck",job="jobs",alertstate="firing"}
    steps:
      - post: http://jobs:8000/reload
```

- **Uptime Kuma**: webhook, preset "application/json", the header under "Additional Headers".
- **Alertmanager**: a webhook receiver with `http_config.authorization`.
- **Gatus**: `match: {gatus: Store}` and a custom alert with the body
  `{"endpoint":"[ENDPOINT_NAME]","status":"[ALERT_TRIGGERED_OR_RESOLVED]"}`.

## Settings

| Setting | Default | |
|---|---|---|
| `trial` | `true` | Show plans, change nothing |
| `interval` | `30` | Seconds between checks |
| `waits` | `[30, 120, 600]` | One try for each entry, and the seconds until the next |
| `hourly` | `6` | Repairs in an hour, all faults together |
| `never` | `[]` | Containers, Compose services, commands and hosts it must not touch |
| `notify` | | Address that takes `{"message": "…"}`, such as a Home Assistant webhook or Gotify |
| `commands` | `{}` | Your scripts: `refresh: [/usr/bin/python3, /jobs/refresh.py]`, used as `command: refresh` |

## Good to know

- Warder has no access to Docker's socket. The small proxy beside it lets two calls through: list
  containers and restart one.
- The first step that fails ends a try, and the next try starts at the first step again.
- `/health` answers 503 when Docker or the history cannot be reached. `/metrics` is for Prometheus.
- The page has no sign-in and listens on this machine only. Forward nothing but `/hook`.

## License

MIT
