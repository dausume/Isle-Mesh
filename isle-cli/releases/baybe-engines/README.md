# baybe-engines: the BayBE worker as a store app

The engine behind `experiment_optimization`'s `exo-recommend`: BayBE on a pinned CPU PyTorch behind one JSON API
(`GET /capability`, `GET /system-info`, `POST /recommend`). The backend image is Alpine and PyTorch publishes no musl
wheel, so on the isle this worker is the only way a campaign gets a recommendation. It keeps nothing: the rows stay in
the Polari instance that asks.

## Build, publish, install

The image is built from the suite's tracked `polari-rf-node/prf-baybe-engines/Dockerfile` as
`prf-baybe-engines:bookworm` (that build downloads the pinned PyTorch CPU wheel and BayBE). Then `isle store build`
pins it; it pulls nothing, so the image must be on the machine that builds:

    isle store build <this folder> <output folder>
    sudo isle store publish <output folder>/release.json

A device gets it with `isle release build ... --store-app <device>:<output folder>`. After install the engine is
registered as `baybe`; a Polari instance that runs `islemesh` and `experiment_optimization` binds it on its boot, or
at once with `pol engines sync`.

## Limits

2000 MiB of memory, 2 CPUs and 256 processes. A recommendation is one request held open until it is computed; the
worker caps the problem size by `WORKER_MAX_CANDIDATES`, `WORKER_MAX_MEASUREMENTS` and `WORKER_MAX_BATCH`.

## Long requests

The agent drops a proxied request that sends no byte for 60 s. The worker keeps a long recommendation alive by
writing one space every `WORKER_KEEPALIVE_S` seconds (20), then the JSON; a refusal that comes late is in the body
(`ok` false). Measured on the built image with 2 CPUs (2026-12-18, a 315-point space, batch of 3): no measurements
0.1 s, 20 measurements 4 s, 200 measurements 15 s, 1000 measurements 38 s; with the interval set to 5 s a 34 s request
sent 5 spaces before its answer. Memory held after those calls: 490 MiB.

## Not checked

A request longer than 60 s through the isle name itself (the agent in the path).
