"""Signing in with Cloudflare Access is opt-in and touches only Core."""

import json
from pathlib import Path
import shutil
import subprocess
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
AUDIENCE = "a" * 64
ON = ("--set", "accessLogin.enabled=true", "--set-string",
      f"accessLogin.team=example,accessLogin.audience={AUDIENCE}")


def helm(*options, layout="split"):
    return subprocess.run(
        ["helm", "template", "test", str(ROOT / "lab"), "--kube-version", "1.35.0", "--set-string",
         f"repository=example.test/vendor/uos,credentials=test-auth,layout={layout}", *options],
        capture_output=True, text=True, encoding="utf-8")


def objects(*options):
    out = helm(*options)
    if out.returncode:
        raise RuntimeError(out.stderr)
    return {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(out.stdout)}


class ChartTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.off, cls.on = objects(), objects(*ON)

    def test_off_by_default(self):
        data = self.off["ConfigMap", "test-scripts"]["data"]
        self.assertFalse([k for k in data if k.startswith("access")])

    def test_only_core_changes(self):
        self.assertEqual(set(self.off), set(self.on))
        self.assertEqual({k for k in self.on if self.on[k] != self.off[k]},
                         {("ConfigMap", "test-scripts"), ("StatefulSet", "test-core")})

    def test_core_gets_the_hook_and_its_settings(self):
        settings = json.loads(self.on["ConfigMap", "test-scripts"]["data"]["access.json"])
        self.assertEqual(settings, {
            "issuer": "https://example.cloudflareaccess.com", "audience": AUDIENCE,
            "certs": "https://example.cloudflareaccess.com/cdn-cgi/access/certs"})
        spec = self.on["StatefulSet", "test-core"]["spec"]["template"]["spec"]
        (scripts,) = [v for v in spec["volumes"] if v["name"] == "scripts-core"]
        paths = {i["path"] for i in scripts["configMap"]["items"]}
        self.assertLessEqual({"access.cjs", "access.conf", "access.html", "access.json"}, paths)

    def test_a_new_audience_restarts_core(self):
        other = objects(*ON[:-1], ON[-1].replace(AUDIENCE, "b" * 64))
        note = lambda o: o["StatefulSet", "test-core"]["spec"]["template"]["metadata"]["annotations"]
        self.assertNotEqual(note(self.on), note(other))

    def test_incomplete_settings_are_refused(self):
        for options in (ON[:2], (*ON[:3], "accessLogin.team=example.com,accessLogin.audience=" + AUDIENCE),
                        (*ON[:3], "accessLogin.team=example,accessLogin.audience=short")):
            self.assertNotEqual(helm(*options).returncode, 0)
        self.assertNotEqual(helm(*ON, layout="grouped").returncode, 0)


@unittest.skipUnless(shutil.which("node"), "Node.js runs the hook's own tests")
class HookTest(unittest.TestCase):
    def test_hook(self):
        out = subprocess.run(["node", "--test", str(ROOT / "tests" / "test_access_login.mjs")],
                             capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)


if __name__ == "__main__":
    unittest.main()
