FROM ubuntu:24.04 AS native
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        g++ pkg-config python3-dev python3-libtorrent libtorrent-rasterbar-dev libboost-python-dev
COPY spectre_lt /src/spectre_lt
WORKDIR /src
RUN python3 -m spectre_lt.build_native

FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    SPECTRE_LT_STATE_DIR=/var/lib/spectre-lt \
    SPECTRE_LT_DATA_DIR=/data/downloads \
    SPECTRE_LT_STREAM_TMP_DIR=/data/stream-tmp \
    SPECTRE_LT_SOCK=/run/spectre-lt/ctl.sock \
    SPECTRE_LT_PORT=6881 \
    SPECTRE_LT_NETWORK_MODE=auto \
    SPECTRE_LT_ENABLE_DHT=true

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 \
        python3-pip \
        python3-setuptools \
        python3-libtorrent \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 spectre \
    && useradd --uid 10001 --gid 10001 --home-dir /var/lib/spectre-lt --shell /usr/sbin/nologin --no-create-home spectre

WORKDIR /app
COPY pyproject.toml LICENSE README.md ./
COPY spectre_lt ./spectre_lt
COPY tests ./tests
COPY benchmarks ./benchmarks

RUN pip3 install --no-cache-dir --no-build-isolation --no-deps --break-system-packages . \
    && mkdir -p /var/lib/spectre-lt /data/downloads /data/stream-tmp /run/spectre-lt \
    && chown -R spectre:spectre /var/lib/spectre-lt /data /run/spectre-lt \
    && chmod 0700 /var/lib/spectre-lt
COPY --from=native /src/spectre_lt/*.so ./spectre_lt/
RUN cp spectre_lt/*.so "$(cd / && python3 -c 'import os, spectre_lt; print(os.path.dirname(spectre_lt.__file__))')/" \
    && cd / && python3 -c 'import libtorrent; from spectre_lt import _swarm; \
        _swarm.attach(libtorrent.session({"listen_interfaces": "127.0.0.1:0", "enable_dht": False}))'

VOLUME ["/var/lib/spectre-lt", "/data", "/run/spectre-lt"]
EXPOSE 6881/tcp 6881/udp

USER 10001:10001
CMD ["spectre-lt"]
