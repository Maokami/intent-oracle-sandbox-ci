#!/usr/bin/env bash
# Run one revision of one prepared PR inside a disposable, unprivileged,
# network-less container.  Isolation flags mirror sandbox-acceptance.yml.
# Usage: run_isolated.sh <prep_dir> <base|head> <out_dir>
set -euo pipefail
prep=$(realpath "$1"); rev="$2"; out=$(realpath -m "$3")
wall="${REPLAY_WALL_SECONDS:-3000}"
image="${REPLAY_IMAGE:-oracle-replay}"
mkdir -p "$out" "$prep/$rev/witness" "$prep/wheelhouse" "$prep/reqs" "$prep/deps/$rev"
chmod -R a+rX "$prep/$rev" "$prep/reqs" "$prep/deps/$rev"
# wheels are written by the unprivileged fetch user; they only need to be world-readable
chmod a+rx "$prep/wheelhouse"
test -z "$(find "$prep/wheelhouse" -type f ! -perm -a+r)"
chmod a+r "$prep/plan.json"

cid=$(docker create \
  --network=none --read-only --user 65534:65534 \
  --cap-drop ALL --security-opt no-new-privileges \
  --pids-limit 128 --memory 4g --memory-swap 4g --cpus 2 --ulimit cpu=120:120 \
  --tmpfs /work:rw,exec,nosuid,nodev,size=2g,mode=1777 \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=1g,mode=1777 \
  --tmpfs /home/job:rw,nosuid,nodev,size=512m,mode=1777 \
  --mount "type=bind,src=$prep/plan.json,dst=/plan/plan.json,readonly" \
  --mount "type=bind,src=$prep/reqs,dst=/plan/reqs,readonly" \
  --mount "type=bind,src=$prep/$rev/src,dst=/src,readonly" \
  --mount "type=bind,src=$prep/$rev/witness,dst=/witness_tests,readonly" \
  --mount "type=bind,src=$prep/wheelhouse,dst=/wheelhouse,readonly" \
  --mount "type=bind,src=$prep/deps/$rev,dst=/deps,readonly" \
  --env HOME=/home/job \
  "$image" --revision "$rev")
trap 'docker rm -f "$cid" >/dev/null 2>&1 || true' EXIT

docker inspect "$cid" | jq '.[0] | {Image, HostConfig: (.HostConfig | {NetworkMode, ReadonlyRootfs, Privileged, CapDrop, CapAdd, SecurityOpt, PidsLimit, Memory, MemorySwap, NanoCpus, Tmpfs, Ulimits, Binds}), Mounts: [.Mounts[] | {Destination, RW}], Env: .Config.Env, User: .Config.User}' > "$out/inspect_$rev.json"

rc=0
t0=$(date +%s)
( ulimit -f 64; timeout --signal=KILL "$wall" docker start -a "$cid" > "$out/raw_$rev.json" 2> "$out/stderr_$rev.log" ) || rc=$?
t1=$(date +%s)
timed_out=false
if [ "$rc" = 137 ] || [ "$rc" = 124 ]; then
  timed_out=true
  docker kill "$cid" >/dev/null 2>&1 || true
fi
state=$(docker inspect -f '{{json .State}}' "$cid" 2>/dev/null || echo '{}')
bytes=$(wc -c < "$out/raw_$rev.json")
jq -n --arg rev "$rev" --argjson rc "$rc" --argjson secs "$((t1 - t0))" --argjson to "$timed_out" \
      --argjson bytes "$bytes" --argjson state "$state" --argjson wall "$wall" \
  '{revision: $rev, docker_start_rc: $rc, wall_seconds: $secs, wall_limit_seconds: $wall, wall_timeout: $to,
    output_bytes: $bytes, output_within_64KiB: ($bytes <= 65536),
    exit_code: ($state.ExitCode // null), oom_killed: ($state.OOMKilled // null)}' > "$out/run_$rev.json"
cat "$out/run_$rev.json"
