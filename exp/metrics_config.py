"""
metrics_config.py -- what collector.py polls.

Plain Python rather than YAML/JSON so it needs no parsing dependency and
can carry comments. Edit this on Monday AFTER running discover_metrics.py.

The PROM_QUERIES entries below are PLACEHOLDERS with plausible guesses.
sFlow-RT's Prometheus exporter names metrics after the sFlow-RT metric
definitions, which vary by version and by which apps are installed, so do
not trust these until discover_metrics.py confirms them.

kubectl top is enabled as insurance: K3s ships metrics-server, so
`kubectl top pods` gives reliable per-pod CPU/memory even if the sFlow-RT
pod-level path turns out not to expose what you need. If both work, keep
both -- cross-checking two independent sources once is worth the column
space, and you can drop one later.
"""

# --------------------------------------------------------------------------
# Basics
# --------------------------------------------------------------------------

PROM_URL = "http://192.168.56.106:9090"   # <-- onos VM IP. CHECK THIS.
INTERVAL_S = 5                            # 5s, not 15s. At 15s a 30s lead time
                                          # is two data points and ARIMA has
                                          # nothing to work with. Remember to
                                          # also change scrape_interval in
                                          # prometheus.yml.j2 and restart the
                                          # prometheus container.
QUERY_TIMEOUT_S = 4                       # must stay well under INTERVAL_S

# --------------------------------------------------------------------------
# Prometheus queries
#
# Each entry becomes one or more CSV columns:
#     name              -> column prefix
#     expr              -> PromQL instant query
#     label             -> which label distinguishes series; the label VALUE
#                          is appended to the column name.
#                          e.g. name="node_cpu", label="host" with series
#                          host="master" and host="worker1" produces columns
#                          node_cpu__master and node_cpu__worker1
#                          Use None if the query returns a single scalar.
# --------------------------------------------------------------------------

PROM_QUERIES = [
    # ---- PLACEHOLDERS: replace with real names from discover_metrics.py ----
    {
        "name": "node_cpu",
        "expr": 'sflow_host_cpu_utilization',
        "label": "host",
    },
    {
        "name": "node_mem_util",
        "expr": 'sflow_host_mem_utilization',
        "label": "host",
    },
    {
        "name": "link_in",
        "expr": 'sflow_ifinutilization',
        "label": "ifname",
    },
    {
        "name": "link_out",
        "expr": 'sflow_ifoututilization',
        "label": "ifname",
    },
]

# --------------------------------------------------------------------------
# Label aliases
#
# sFlow agents report themselves by IP address on the host-only network
# (the iContinuum demo shows agent "192.168.56.234"), not by hostname. Left
# alone, columns come out as node_cpu__192.168.56.234, which is correct but
# unreadable months later. Map them here.
#
# Fill in YOUR addresses -- these are the demo's, not necessarily yours.
# Confirm with:  curl -s http://<ONOS_IP>:8008/prometheus/metrics/ALL/ALL/txt | head -60
# --------------------------------------------------------------------------

LABEL_ALIASES = {
    "192.168.56.107": "master",
    "192.168.56.108": "worker1",
    "192.168.56.106": "onos",
    # tap0 addresses, in case some metrics key on those instead
    "10.0.0.100": "master",
    "10.0.0.101": "worker1",
}

# --------------------------------------------------------------------------
# kubectl sources (run collector.py on master for these to work)
# --------------------------------------------------------------------------

ENABLE_KUBECTL_TOP = True        # per-pod and per-node CPU/mem via metrics-server
ENABLE_KUBECTL_REPLICAS = True   # replica counts per deployment -- REQUIRED,
                                 # since you cannot attribute a recovery to a
                                 # scaling action without knowing when replicas
                                 # actually changed
KUBECTL_NAMESPACE = "default"

# Only pods whose name starts with one of these prefixes are logged.
# Empty list = log every pod in the namespace.
POD_PREFIXES = ["m1", "m2", "m3", "m4", "db"]

# Deployments to track replica counts for. Empty list = all in namespace.
DEPLOYMENTS = []
