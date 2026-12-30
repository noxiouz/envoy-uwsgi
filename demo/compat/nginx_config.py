"""Add a CI-only listener for the requests from nginx-tests."""

from copy import deepcopy
from pathlib import Path

import yaml


config = yaml.safe_load(Path("demo/envoy.yaml").read_text())
resources = config["static_resources"]
listener = deepcopy(resources["listeners"][0])
resources["listeners"].append(listener)
listener["name"] = "nginx_tests"
listener["address"]["socket_address"]["port_value"] = 10001
http = listener["filter_chains"][0]["filters"][0]["typed_config"]
http["stat_prefix"] = "nginx_tests"
http["http_protocol_options"].update(
    accept_http_10=True, header_key_format={"proper_case_words": {}}
)

# nginx's /var selects either the literal backend address or its upstream
# group "u". Both refer to the same uWSGI socket.
upstream = deepcopy(resources["clusters"][0])
upstream["name"] = upstream["load_assignment"]["cluster_name"] = "u"
resources["clusters"].append(upstream)
host = http["route_config"]["virtual_hosts"][0]
host["response_headers_to_add"] = [
    {"header": {"key": "x-test-upstream", "value": "%UPSTREAM_CLUSTER_RAW%"}}
]
routes = []
for value, cluster in [("127.0.0.1:3031", "python"), ("u", "u")]:
    routes.append({
        "match": {
            "path": "/var",
            "query_parameters": [{"name": "b", "string_match": {"exact": value}}],
        },
        "route": {"cluster": cluster},
    })
# Equivalent to the fixed uwsgi_param HTTP_X_BLAH in location / only.
for route in host["routes"]:
    route["request_headers_to_add"] = [{
        "header": {"key": "x-blah", "value": "blah"},
        "append_action": "OVERWRITE_IF_EXISTS_OR_ADD",
    }]
host["routes"][:0] = routes
print(yaml.safe_dump(config))
