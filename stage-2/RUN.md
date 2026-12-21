# Running Exposure (stage 1)

Requires only Docker. From this directory (`stage-1/`):

Build:

    docker build -t exposure-stage1 .

Run:

    docker run -e PORT=8080 -p 8080:8080 --name exposure-stage1 exposure-stage1

`GET http://localhost:8080/health` returns `200` once the service has replayed its
journal and is ready.

Do not add `--rm`: it auto-removes the container the moment it exits, including an exit
caused by `docker kill`, so a later `docker start exposure-stage1` would find no container
to start. State (the journal under `$DATA_DIR`, default `/data`, inside the container's own
writable layer) survives a restart of this same, not-removed container:

    docker kill exposure-stage1
    docker start exposure-stage1

To also keep state across the container itself being removed and recreated (stronger than
the spec requires, but harmless), mount a named volume instead:

    docker volume create exposure-data
    docker run -e PORT=8080 -p 8080:8080 -v exposure-data:/data --name exposure-stage1 exposure-stage1

The image installs all dependencies at build time; the container makes no outbound
network connection at run time.
