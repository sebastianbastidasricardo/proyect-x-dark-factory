# Running Exposure (stage 1)

Requires only Docker. From this directory (`stage-1/`):

Build:

    docker build -t exposure-stage1 .

Run:

    docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage1

`GET http://localhost:8080/health` returns `200` once the service has replayed its
journal and is ready.

State (the journal under `$DATA_DIR`, default `/data`) survives a restart of the same
container, including `docker kill` followed by `docker start`. To keep state across a
container being removed and recreated, mount a named volume:

    docker volume create exposure-data
    docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-data:/data exposure-stage1

The image installs all dependencies at build time; the container makes no outbound
network connection at run time.
