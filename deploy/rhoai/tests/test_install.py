"""Offline preflight checks for the OpenShift installer. No cluster access."""

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

RHOAI = Path(__file__).resolve().parents[1]
BAD_SANDBOX = (
    "quay.io/opendatahub/odh-openshell-sandbox@"
    "sha256:365d321345ea142a10d442f91bebeaf6d67dac4384b6dc29b4e72ada01a9b959"
)
GOOD_SANDBOX = "registry.example.test/sandbox@" + "sha256:" + ("c" * 64)

OC_STUB = """#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
nodes = {"items": [
    {"metadata": {"name": "node-a", "labels": {"kubernetes.io/arch": "amd64"}},
     "status": {"conditions": [{"type": "Ready", "status": "True"}],
                "nodeInfo": {"architecture": "amd64"}}},
    {"metadata": {"name": "node-b", "labels": {"kubernetes.io/arch": "amd64"}},
     "status": {"conditions": [{"type": "Ready", "status": "True"}],
                "nodeInfo": {"architecture": "amd64"}}},
]}
if args[:1] == ["whoami"]:
    if "--show-server" in args:
        print("https://api.example.test:6443")
    else:
        print("cluster-admin")
elif args[:2] == ["auth", "can-i"] and "namespaces" in args:
    print("yes")
elif "nodes" in args:
    print(json.dumps(nodes))
elif "clusterversion" in args:
    print("4.22.5")
elif "storageclass" in args:
    raise SystemExit(0)
elif "networkpolicies.networking.k8s.io" in args:
    raise SystemExit(0)
elif "ingresses.config.openshift.io" in args:
    print("apps.example.test")
elif "network.config.openshift.io" in args:
    print("10.128.0.0/14")
elif "imagestreamtag" in args:
    raise SystemExit(1)
else:
    raise SystemExit("unexpected oc call: " + " ".join(args))
"""

HELM3 = """#!/bin/sh
if [ "$1" = "version" ]; then
  printf 'v3.19.2+gtest\\n'
  exit 0
fi
exit 1
"""

HELM4 = """#!/bin/sh
if [ "$1" = "version" ]; then
  printf 'v4.0.0+gtest\\n'
  exit 0
fi
exit 1
"""


class InstallPreflightTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        commands = self.directory / "commands"
        commands.mkdir()
        self.write_executable(commands / "oc", OC_STUB)
        self.write_executable(commands / "helm3", HELM3)
        self.write_executable(commands / "helm4", HELM4)
        self.environment = dict(
            os.environ,
            PATH=str(commands) + os.pathsep + os.environ["PATH"],
            OCC_INPUT_DIRECTORY=str(self.directory / "inputs"),
            CONTROL_NODE="node-a",
            AGENT_NODE="node-b",
            OCE_SANDBOX_IMAGE=GOOD_SANDBOX,
            OCE_PREFLIGHT_SKIP_IMAGES="1",
            HELM=str(commands / "helm3"),
        )

    def write_executable(self, path, contents):
        path.write_text(contents)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def preflight(self, *args, **overrides):
        environment = dict(self.environment)
        environment.update(overrides)
        return subprocess.run(
            [str(RHOAI / "scripts/install"), *args, "--preflight"],
            env=environment,
            text=True,
            capture_output=True,
        )

    def write_config(self, name, body):
        path = self.directory / name
        path.write_text(json.dumps(body))
        return path

    def test_preflight_passes_for_a_ready_pair_of_nodes(self):
        result = self.preflight()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Preflight passed.", result.stdout)
        self.assertIn("sandbox image sha256:" + "c" * 64, result.stdout)
        self.assertIn(
            "https://api.example.test:6443 (from kubeconfig)", result.stdout
        )

    def test_helm_4_is_rejected(self):
        result = self.preflight(HELM=str(self.directory / "commands" / "helm4"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Helm 4", result.stderr)
        self.assertNotIn("Preflight passed.", result.stdout)

    def test_known_bad_sandbox_image_is_rejected(self):
        result = self.preflight(OCE_SANDBOX_IMAGE=BAD_SANDBOX)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("use-libc-auxv", result.stderr)

    def test_stock_sandbox_image_is_rejected_when_no_replacement_is_set(self):
        environment = dict(self.environment)
        environment.pop("OCE_SANDBOX_IMAGE")
        result = subprocess.run(
            [str(RHOAI / "scripts/install"), "--preflight"],
            env=environment,
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("use-libc-auxv", result.stderr)

    def test_the_same_node_cannot_host_both_roles(self):
        result = self.preflight(AGENT_NODE="node-a")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("two different ready amd64 nodes", result.stderr)

    def test_api_server_must_match_the_kubeconfig_server(self):
        config = self.write_config(
            "config.dev.json",
            {"profile": "dev", "apiServer": "https://api.other.test:6443"},
        )
        result = self.preflight("--config", str(config))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("https://api.other.test:6443", result.stderr)
        self.assertIn("https://api.example.test:6443", result.stderr)
        self.assertNotIn("Preflight passed.", result.stdout)

    def test_matching_api_server_ignores_a_trailing_slash(self):
        config = self.write_config(
            "config.match.json",
            {"profile": "dev", "apiServer": "https://api.example.test:6443/"},
        )
        result = self.preflight("--config", str(config))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OpenShift API https://api.example.test:6443", result.stdout)
        self.assertNotIn("from kubeconfig", result.stdout)

    def test_a_profile_other_than_dev_is_rejected(self):
        config = self.write_config(
            "config.rhoai.json",
            {"profile": "rhoai", "apiServer": "https://api.example.test:6443"},
        )
        result = self.preflight("--config", str(config))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('only profile "dev" is implemented', result.stderr)

    def test_an_unknown_config_field_is_rejected(self):
        config = self.write_config(
            "config.bad.json",
            {"profile": "dev", "url": "https://api.example.test:6443"},
        )
        result = self.preflight("--config", str(config))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown config fields: url", result.stderr)

    def test_help_does_not_touch_the_cluster(self):
        result = subprocess.run(
            [str(RHOAI / "scripts/install"), "--help"],
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OCE_SANDBOX_IMAGE", result.stdout)
        self.assertIn("--config", result.stdout)


if __name__ == "__main__":
    unittest.main()
