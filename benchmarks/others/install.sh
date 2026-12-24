#!/bin/bash
# install.sh [TOOL...]: the programs of tools.py, each in the newest release of 2026-12-24, into $TOOLS. All of them without a name.
set -euo pipefail
T=${TOOLS:-$HOME/tools}; mkdir -p "$T"; cd "$T"
ONLY="$*"
get() { curl -fsSL --retry 3 -o "$2" "$1"; echo "$2 $(sha256sum "$2" | cut -c1-16)" >> versions.txt; }
one() {
  case $1 in
    torrserver) get https://github.com/YouROK/TorrServer/releases/download/MatriX.152/TorrServer-linux-amd64 torrserver; chmod +x torrserver ;;
    stremio) mkdir -p stremio node14; get https://dl.strem.io/server/v4.24.0/desktop/server.js stremio/server.js  # what the Docker image v4.24.0 holds, and the Node.js it runs with
      get https://nodejs.org/dist/v14.21.3/node-v14.21.3-linux-x64.tar.xz node14.tar.xz; tar -xJf node14.tar.xz -C node14 --strip-components=1 ;;
    stream-server) get https://github.com/stremio-native/stream-server/releases/download/v0.1.8/stream-server-linux-amd64 stream-server; chmod +x stream-server ;;
    rivulet) get https://github.com/rivulet-kodi/rivulet-engine/releases/download/v0.37.0/rivulet-engine_Linux_x86_64.tar.gz rivulet.tar.gz; mkdir -p rivulet; tar -xzf rivulet.tar.gz -C rivulet ;;
    seedpipe) get https://github.com/lieranderl/seedpipe/releases/download/v1.5.1/seedpipe-1.5.1-linux-x86_64.tar.gz seedpipe.tar.gz; mkdir -p seedpipe; tar -xzf seedpipe.tar.gz -C seedpipe
      [ -f seedpipe/seedpipe ] || cp "$(find seedpipe -type f -name seedpipe | head -1)" seedpipe/seedpipe ;;
    webtorrent) npm install --silent --no-fund --no-audit --prefix webtorrent webtorrent-cli@6.0.1; echo "webtorrent $(node -p "require('./webtorrent/node_modules/webtorrent/package.json').version")" >> versions.txt ;;
    peerflix) npm install --silent --no-fund --no-audit --prefix peerflix peerflix@0.39.0; echo "torrent-stream $(node -p "require('./peerflix/node_modules/torrent-stream/package.json').version")" >> versions.txt ;;
    rqbit) get https://github.com/ikatson/rqbit/releases/download/v9.1.0/rqbit-linux-amd64 rqbit; chmod +x rqbit ;;
    confluence) GOBIN=$T/go/bin GOFLAGS=-modcacherw go install github.com/anacrolix/confluence@v1.18.0 ;;
    distribyted) get https://github.com/distribyted/distribyted/releases/download/v0.15.0/distribyted-v0.15.0-linux-amd64 distribyted; chmod +x distribyted ;;
    bitplay) git clone -q --depth 1 --branch v1.1.0 https://github.com/aculix/bitplay bitplay; (cd bitplay && go build -o bitplay .) ;;
    torrest) get https://github.com/i96751414/torrest-cpp/releases/download/v0.0.8/torrest.0.0.8.linux_x64.zip torrest.zip; mkdir -p torrest; unzip -qo torrest.zip -d torrest; chmod +x torrest/torrest ;;
    elementum) get https://github.com/elgatito/plugin.video.elementum/releases/download/v0.1.121/plugin.video.elementum-0.1.121.linux_x64.zip elementum.zip
      unzip -qo elementum.zip -d elementum-addon; cp "$(find elementum-addon -type f -name elementum | head -1)" elementum; chmod +x elementum ;;
    tribler) git clone -q --depth 1 --branch v8.4.3 --recurse-submodules --shallow-submodules https://github.com/Tribler/tribler tribler
      python=$(ls -d /opt/hostedtoolcache/Python/3.1[23].*/x64/bin/python3 | tail -1)  # Its libtorrent has no wheel for Python 3.14.
      "$python" -m venv tribler/venv; sed -i 's/^ipv8-rust-tunnels$/ipv8-rust-tunnels==0.1.51/' tribler/requirements.txt  # The newest when this Tribler came out. Later ones lack a name it imports.
      tribler/venv/bin/pip install -q -r tribler/requirements.txt ;;
    webtor) sudo podman pull -q ghcr.io/webtor-io/self-hosted:2.2.4; sudo podman tag ghcr.io/webtor-io/self-hosted:2.2.4 webtor  # The name that tools.py starts.
      echo "webtor $(sudo podman image inspect -f '{{.Digest}}' ghcr.io/webtor-io/self-hosted:2.2.4)" >> versions.txt ;;
    *) echo "unknown: $1" >&2; return 1 ;;
  esac
}
for t in ${ONLY:-torrserver stremio stream-server rivulet seedpipe webtorrent peerflix rqbit confluence distribyted bitplay torrest elementum tribler webtor}; do
  set +e; (set -e; one "$t") > "install-$t.log" 2>&1; code=$?; set -e  # Within an if, bash would go on after an error.
  if [ $code = 0 ]; then echo "installed $t"; else echo "FAILED $t"; tail -15 "install-$t.log"; missing=1; fi
done
{ echo "node $(node --version)"; echo "go $(go version | cut -d' ' -f3)"; } >> versions.txt
cat versions.txt
exit ${missing:-0}
