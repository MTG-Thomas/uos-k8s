import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from tools import office_edge_check as edge

SOURCE = "10.20.30.128"
STUN = "uos-office-stun"


def sample(name):
    web = name == edge.WEB
    ns, _, ip, protocol, port = edge.PILOT[name]
    selector = {"app.kubernetes.io/name": edge.WEB} if web else edge.NETWORK.copy()
    service = {
        "spec": {
            "type": "LoadBalancer",
            "loadBalancerClass": edge.CLASS,
            "externalTrafficPolicy": "Local",
            "allocateLoadBalancerNodePorts": False,
            "loadBalancerSourceRanges": [SOURCE + "/32"],
            "selector": selector,
            "ports": [{"protocol": protocol, "port": port, "targetPort": port}],
        },
        "status": {"loadBalancer": {"ingress": [{"ip": ip}]}},
    }
    policy = {
        "spec": {
            "podSelector": {"matchLabels": selector},
            "policyTypes": ["Ingress"],
            "ingress": [
                {
                    "from": [{"ipBlock": {"cidr": SOURCE + "/32"}}],
                    "ports": [{"protocol": protocol, "port": port}],
                }
            ],
        }
    }
    if not web:
        policy["spec"]["ingress"].append(
            {
                "ports": [{"protocol": "TCP", "port": 8080}],
                "from": [
                    {
                        "namespaceSelector": {
                            "matchLabels": {"kubernetes.io/metadata.name": "uos-lab-inform"}
                        },
                        "podSelector": {
                            "matchLabels": {"app.kubernetes.io/name": "uos-office-inform"}
                        },
                    }
                ],
            }
        )
    eps = [
        {
            "conditions": {"ready": True},
            "nodeName": node,
            "targetRef": {
                "kind": "Pod",
                "name": edge.WEB + "-" + node if web else "split-network-0",
            },
        }
        for node in (["one", "two"] if web else ["one"])
    ]
    owners = [{"status": {"serviceNamespace": ns, "serviceName": name, "node": "one"}}]
    return service, policy, [{"endpoints": eps}], owners


class EdgeTests(unittest.TestCase):
    def test_coherent_services_and_no_source_in_report(self):
        for name in edge.PILOT:
            report = edge.assess(name, SOURCE, *sample(name))
            self.assertTrue(all(report["checks"].values()))
            self.assertNotIn(SOURCE, json.dumps(report))

    def test_both_peer_checks_independent(self):
        for name in edge.PILOT:
            data = sample(name)
            data[0]["spec"]["loadBalancerSourceRanges"].append("0.0.0.0/0")
            checks = edge.assess(name, SOURCE, *data)["checks"]
            self.assertFalse(checks["source"])
            self.assertTrue(checks["ingress"])
            data = sample(name)
            data[1]["spec"]["ingress"].append({})
            checks = edge.assess(name, SOURCE, *data)["checks"]
            self.assertTrue(checks["source"])
            self.assertFalse(checks["ingress"])

    def test_no_local_ready_pod_on_announcer(self):
        data = sample(edge.WEB)
        data[2][0]["endpoints"][0]["conditions"]["terminating"] = True
        checks = edge.assess(edge.WEB, SOURCE, *data)["checks"]
        self.assertFalse(checks["local_owner"])
        self.assertFalse(checks["backends"])
        data[3][0]["status"]["node"] = "two"
        self.assertTrue(edge.assess(edge.WEB, SOURCE, *data)["checks"]["local_owner"])

    def test_wrong_service_namespace_duplicate_owner_and_unexpected_backend(self):
        data = sample(STUN)
        data[2][0]["endpoints"][0]["targetRef"]["name"] = "split-core-0"
        self.assertFalse(edge.assess(STUN, SOURCE, *data)["checks"]["backends"])
        data[3].extend(deepcopy(data[3]))
        self.assertFalse(edge.assess(STUN, SOURCE, *data)["checks"]["local_owner"])
        data[3].pop()
        data[3][0]["status"]["serviceNamespace"] = "other"
        self.assertFalse(edge.assess(STUN, SOURCE, *data)["checks"]["local_owner"])

    def test_cluster_routing_node_port_and_wrong_address(self):
        for edit in (
            {"externalTrafficPolicy": "Cluster"},
            {"allocateLoadBalancerNodePorts": True},
            {"ports": [{"protocol": "UDP", "port": 3478, "targetPort": 3478, "nodePort": 31000}]},
        ):
            data = sample(STUN)
            data[0]["spec"].update(edit)
            data[0]["status"]["loadBalancer"]["ingress"][0]["ip"] = "10.20.30.240"
            checks = edge.assess(STUN, SOURCE, *data)["checks"]
            self.assertFalse(checks["service"])
            self.assertFalse(checks["assignment"])

    @patch.object(edge.talos, "get", return_value={"metadata": {"uid": "wrong"}})
    def test_wrong_cluster_stops_before_reads(self, get):
        with self.assertRaises(RuntimeError):
            edge.collect(SOURCE)
        get.assert_called_once_with("namespace", "kube-system")
