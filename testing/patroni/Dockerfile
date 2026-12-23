# One host of a Patroni cluster, for local failover tests only (see README.md).
FROM postgres:17-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/patroni \
    && /opt/patroni/bin/pip install --no-cache-dir "patroni[etcd3,psycopg3]==4.1.6"
COPY patroni.yml /etc/patroni.yml
RUN install -d -o postgres -g postgres -m 0700 /var/lib/patroni
USER postgres
ENTRYPOINT ["/opt/patroni/bin/patroni", "/etc/patroni.yml"]
