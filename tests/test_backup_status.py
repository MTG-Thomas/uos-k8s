import unittest

from tools import backup_status, talos


class BackupStatusTest(unittest.TestCase):
    def setUp(self):
        self.uid = talos.SYSTEM_UID
        self.online = False
        self.backed_up = False
        self.roles = list(talos.SIZES)

    def get(self, kind, *args):
        if kind == "namespace":
            return {"metadata": {"uid": self.uid}}
        if kind == "pvc":
            return {"items": [
                {"metadata": {"name": f"state-split-{role}-0"},
                 "status": {"phase": "Bound"},
                 "spec": {"volumeName": role, "storageClassName": talos.SC}}
                for role in self.roles
            ]}
        if kind == "backuptargets.longhorn.io":
            return {"items": [{"metadata": {"name": "default"}, "status": {"available": self.online}}]}
        self.assertEqual(kind, "volumes.longhorn.io")
        return {"spec": {}, "status": {
            "robustness": "healthy",
            "kubernetesStatus": {"namespace": talos.NS, "pvcName": f"state-split-{args[0]}-0"},
            "lastBackup": "recorded" if self.backed_up else "",
            "lastBackupAt": "2026-12-17T11:00:00Z" if self.backed_up else "",
        }}

    def test_health_does_not_imply_backup(self):
        rows = backup_status.collect(self.get)
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(r["health"] == "healthy" for r in rows))
        self.assertFalse(any(r["backupRecorded"] or r["targetAvailable"] for r in rows))

    def test_historical_record_is_separate_from_availability(self):
        self.backed_up = True
        rows = backup_status.collect(self.get)
        self.assertTrue(all(r["backupRecorded"] and not r["targetAvailable"] for r in rows))
        self.online = True
        self.assertTrue(all(r["targetAvailable"] for r in backup_status.collect(self.get)))

    def test_refuse_other_cluster_or_partial_set(self):
        self.uid = "other"
        with self.assertRaisesRegex(RuntimeError, "Wrong cluster"):
            backup_status.collect(self.get)
        self.uid = talos.SYSTEM_UID
        self.roles.pop()
        with self.assertRaisesRegex(RuntimeError, "claim set"):
            backup_status.collect(self.get)

    def test_network11_database_claim_is_optional(self):
        self.roles.append("netdb")
        self.assertEqual(len(backup_status.collect(self.get)), 7)
        self.roles.append("other")
        with self.assertRaisesRegex(RuntimeError, "claim set"):
            backup_status.collect(self.get)
