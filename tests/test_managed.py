"""Tools on a console whose release Flux owns and whose Secret comes from a vault."""

import base64
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import checkpoint  # noqa: E402
import directory  # noqa: E402
import network11  # noqa: E402
import postgres_upgrade  # noqa: E402
import renew_certs  # noqa: E402
import talos  # noqa: E402
import vault  # noqa: E402


def helm_release(suspend=None, ns="uos-lab", name="split"):
    spec = {"releaseName": name, "targetNamespace": ns}
    if suspend is not None:
        spec["suspend"] = suspend
    return {"metadata": {"name": "uos-console", "namespace": "flux-system"}, "spec": spec}


def b64(text):
    return base64.b64encode(text.encode()).decode()


class FluxTest(unittest.TestCase):
    def allowed(self, *releases, crd="crd"):
        with patch.object(talos, "kube", lambda *a, **k: crd), patch.object(
            talos, "get", lambda *a: {"items": list(releases)}
        ):
            talos.helm_allowed("uos-lab")

    def test_refuses_only_an_active_owner(self):
        for release in (helm_release(), helm_release(False)):
            with self.assertRaisesRegex(RuntimeError, "Suspend HelmRelease flux-system/uos-console"):
                self.allowed(release)
        self.allowed(helm_release(True))
        self.allowed(helm_release(ns="uos-restore"), helm_release(name="metallb"))
        self.allowed()

    def test_a_cluster_without_flux_is_not_queried(self):
        with patch.object(talos, "kube", lambda *a, **k: ""), patch.object(
            talos, "get", side_effect=AssertionError
        ):
            talos.helm_allowed("uos-lab")

    def test_every_helm_change_checks_before_it_touches_the_console(self):
        def refuse(ns):
            raise RuntimeError("owned")

        for call in (
            lambda: postgres_upgrade.upgrade("n", "i"),
            lambda: postgres_upgrade.rollback("n"),
            lambda: network11.upgrade("n", None, "i"),
            lambda: network11.rollback("n", None),
        ):
            with patch.object(talos, "target"), patch.object(
                talos, "helm_allowed", refuse
            ), patch.object(checkpoint, "scale", side_effect=AssertionError):
                with self.assertRaisesRegex(RuntimeError, "owned"):
                    call()

    def test_chart_version_ignores_the_source_revision(self):
        version = postgres_upgrade.chart_version()
        self.assertTrue(postgres_upgrade.same_version(f"uos-direct-{version}"))
        self.assertTrue(postgres_upgrade.same_version(f"uos-direct-{version}+a5527ef00f07"))
        self.assertFalse(postgres_upgrade.same_version("uos-direct-0.0.1+a5527ef00f07"))


class CheckpointTest(unittest.TestCase):
    def run_with(self, seen):
        events, seen = [], iter(seen)
        with patch.multiple(
            checkpoint,
            vendor=lambda ns: ("i", {}), identity=lambda ns: {}, release=lambda ns: {},
            stop=lambda ns: events.append("stop"), start=lambda ns: events.append("start"),
            claims=lambda ns: (), generations=lambda ns: next(seen),
        ), patch.object(talos, "target"):
            out = Path(self.id())
            with patch.object(Path, "mkdir"):
                try:
                    checkpoint.checkpoint("n", out)
                except (RuntimeError, KeyError) as error:
                    return events, error
        return events, None

    def test_a_change_during_the_copy_discards_it_and_still_restarts(self):
        events, error = self.run_with([{"db": (4, 0)}, {"db": (5, 1)}])
        self.assertIn("Discard this checkpoint", str(error))
        self.assertEqual(events, ["stop", "start"])

    def test_a_role_scaled_back_up_is_refused(self):
        events, error = self.run_with([{"db": (4, 1)}])
        self.assertIn("not stopped", str(error))
        self.assertEqual(events, ["stop", "start"])

    def test_an_untouched_console_passes_the_guard(self):
        # The empty identity above stops the run only after the guard.
        events, error = self.run_with([{"db": (4, 0)}, {"db": (4, 0)}])
        self.assertIsInstance(error, KeyError)


class VaultTest(unittest.TestCase):
    SECRET = {
        "metadata": {"name": "uos-auth", "ownerReferences": [{"kind": "ExternalSecret", "name": "uos-auth"}]},
        "data": {"core": b64("pw"), "ca.crt": b64("old\n")},
    }

    def setUp(self):
        self.documents = {"passwords": {"core": "pw"}, "certificates": {"ca.crt": "old\n"}}
        self.puts = []

    def call(self, url, bearer, body=None):
        self.assertTrue(url.startswith("https://example.vault.azure.net/secrets/"))
        name = url.split("/secrets/")[1].split("?")[0]
        if body:
            self.puts.append(name)
            self.documents[name] = json.loads(body["value"])
        return {"value": json.dumps(self.documents[name])}

    def get(self, kind, *_):
        if kind == "externalsecret":
            return {"spec": {"secretStoreRef": {"name": "s"}, "dataFrom": [
                {"extract": {"key": k}} for k in ("passwords", "certificates")]}}
        if kind == "secretstore":
            return {"spec": {"provider": {"azurekv": {"vaultUrl": "https://example.vault.azure.net/"}}}}
        merged = {k: v for d in self.documents.values() for k, v in d.items()}
        return {"data": {k: b64(v) for k, v in merged.items()}}

    def save(self, changes):
        with patch.object(vault, "call", self.call), patch.object(vault, "token", lambda: "t"), \
                patch.object(talos, "get", self.get), patch.object(talos, "kube") as kube:
            vault.save("n", self.SECRET, changes)
        return kube

    def test_writes_only_the_document_that_changed(self):
        kube = self.save({"ca.crt": b64("new\n"), "core": b64("pw")})
        self.assertEqual(self.puts, ["certificates"])
        self.assertEqual(self.documents["certificates"], {"ca.crt": "new\n"})
        self.assertIn("annotate", kube.call_args.args)

    def test_refuses_an_unknown_key_or_an_oversized_document(self):
        for changes in ({"other": b64("x")}, {"ca.crt": b64("x" * vault.LIMIT)}):
            with self.assertRaises(RuntimeError):
                self.save(changes)
        self.assertEqual(self.puts, [])

    def test_only_external_secrets_ownership_counts(self):
        self.assertEqual(vault.owner(self.SECRET), "uos-auth")
        self.assertIsNone(vault.owner({"metadata": {}}))

    def test_password_tools_refuse_a_managed_secret(self):
        with patch.object(talos, "target"), patch.object(talos, "get", lambda *a: self.SECRET), \
                patch.object(network11, "PACKAGES", {}):
            for prepare in (lambda: directory.prepare("n"), lambda: network11.prepare("n", None)):
                with self.assertRaisesRegex(RuntimeError, "to the vault instead"):
                    prepare()


class RenewTest(unittest.TestCase):
    def renew(self, owned):
        keys = [*renew_certs.CERTS, *renew_certs.PASSWORDS, *renew_certs.OPTIONAL]
        current = {"type": "Opaque", "data": {k: b64("old " + k) for k in keys},
                   "metadata": {"resourceVersion": "7"}}
        if owned:
            current["metadata"]["ownerReferences"] = [{"kind": "ExternalSecret", "name": "uos-auth"}]
        new = {k: b64("new " + k) for k in renew_certs.CERTS}
        with patch.object(sys, "argv", ["x", "--namespace", "n"]), \
                patch.object(talos, "target"), patch.object(talos, "get", lambda *a: current), \
                patch.multiple(checkpoint, identity=lambda ns: {}, stop=lambda ns: None, start=lambda ns: None), \
                patch.multiple(renew_certs, issue=lambda ns, days: new, expiry=lambda ns: {}), \
                patch.object(talos, "kube") as kube, patch.object(vault, "save") as save:
            renew_certs.main()
        return kube, save, new, current

    def test_a_vault_owned_secret_is_renewed_in_the_vault(self):
        kube, save, new, current = self.renew(True)
        save.assert_called_once_with("n", current, new)
        kube.assert_not_called()

    def test_a_plain_secret_keeps_all_four_passwords(self):
        kube, save, new, current = self.renew(False)
        save.assert_not_called()
        data = kube.call_args.kwargs["obj"]["data"]
        for key in ("core", "ulp", "directory", "network"):
            self.assertEqual(data[key], current["data"][key])
        self.assertEqual(data["ca.crt"], new["ca.crt"])


if __name__ == "__main__":
    unittest.main()
