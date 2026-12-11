# Duckling Playground container.
#   docker build -f deploy/Dockerfile -t duckling-playground .
#   docker run -p 8080:8080 --cap-add SYS_ADMIN -v dpg-data:/data duckling-playground
#
# --cap-add SYS_ADMIN lets the sandbox give each student program its own empty network namespace
# (unshare -n). Without it the playground still works, but programs keep the container's network.
# The official Duckling binaries need glibc >= 2.38 and link with the system gcc.
FROM ubuntu:24.04

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      python3 gcc libc6-dev util-linux ca-certificates git \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY playground ./playground
COPY static ./static
COPY examples ./examples
COPY scripts ./scripts
COPY toolchains.json ./

# Download and verify (sha256) every compiler version listed in toolchains.json.
RUN python3 scripts/toolchains.py install --all \
 && python3 scripts/check_examples.py --work-dir /tmp/dpg-check \
 && rm -rf /tmp/dpg-check

ENV DPG_HOST=0.0.0.0 DPG_PORT=8080 DPG_STATE_DIR=/data DPG_WORK_DIR=/var/tmp/duckling-playground
VOLUME /data
EXPOSE 8080
HEALTHCHECK CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=5)"
CMD ["python3", "-m", "playground.server"]
