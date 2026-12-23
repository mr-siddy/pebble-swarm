#!/usr/bin/env bash
# The database of the Docker tests, for a Linux machine. Usage: postgres.sh [PORT]
#
# The gateway containers in the tests look for the database at host.docker.internal, which on Linux
# is the address of Docker's bridge. A port published on 127.0.0.1 does not answer there, and one
# published on every address would also be open to the agents' closed network, which a test forbids.
# So Postgres listens on exactly two addresses of this machine: loopback and the bridge.
set -euo pipefail

port=${1:-5435}
name=postgres-for-tests
bridge=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')

docker run --detach --name "$name" --network host \
  --env POSTGRES_USER=swarm --env POSTGRES_PASSWORD=swarm \
  postgres:16 -c "port=$port" -c "listen_addresses=127.0.0.1,$bridge" \
  -c fsync=off -c full_page_writes=off > /dev/null      # faster; this data need not survive a power cut

for _ in $(seq 60); do
  # over TCP: while it sets itself up, Postgres answers only on its socket
  if docker exec "$name" pg_isready --quiet --host "$bridge" --port "$port" --username swarm; then
    echo "Postgres listens on 127.0.0.1:$port and $bridge:$port"
    exit 0
  fi
  sleep 1
done
docker logs "$name"
echo "::error::Postgres did not start"
exit 1
