# Kubernetes-style probes: called every few seconds, so left out of traces and the access log.
PROBE_PATHS = frozenset({"/livez", "/readyz"})
