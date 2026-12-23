#!/bin/sh
# Optional during a long run. Arguments are Compose container name and database.
set -eu
while docker exec -i "$1" psql -X -v ON_ERROR_STOP=1 -U postgres -d "$2" -At < testing/bench/progress.sql
do
  sleep 15
done
