import os
import tempfile
import time
import unittest
from pathlib import Path

TMP = tempfile.mkdtemp()
Path(TMP, "key.pub").write_text("ssh-ed25519 AAAATEST test@test\n")
os.environ.update({
    "DATA_DIR": TMP + "/data",
    "TERRAFORM_BIN": str(Path(__file__).parent / "fake_terraform.sh"),
    "PM_ENDPOINT": "https://10.0.0.1:8006/",
    "PM_API_TOKEN": "root@pam!t=SECRET-TOKEN-123",
    "SSH_PUBLIC_KEY_PATH": TMP + "/key.pub",
    "IP_POOL_START": "192.168.0.200",
    "IP_POOL_END": "192.168.0.202",
})
import app as paas  # noqa: E402

GOOD = {"name": "mon-app", "machine_type": "lxc", "framework": "flask",
        "repo_url": "https://github.com/test/demo", "branch": "main", "size": "small"}


def wait_status(client, dep_id, wanted, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        r = client.get(f"/api/deployments/{dep_id}")
        if r.status_code == 404 and wanted == "gone":
            return "gone"
        if r.status_code == 200 and r.json["status"] == wanted:
            return wanted
        time.sleep(0.1)
    return None


class Validation(unittest.TestCase):
    def check(self, **over):
        return paas.validate({**GOOD, **over})

    def test_ok(self):
        data, err = self.check()
        self.assertEqual(err, [])

    def test_bad_inputs(self):
        for over in [
            {"repo_url": "https://gitlab.com/a/b"},
            {"repo_url": "http://github.com/a/b"},
            {"repo_url": "https://github.com/a/b;rm -rf /"},
            {"repo_url": "https://github.com/a/b c"},
            {"repo_url": "https://github.com/a/..", },
            {"repo_url": "https://github.com/a/b/extra"},
            {"repo_url": "https://github.com.evil.com/a/b"},
            {"name": "Mon App"}, {"name": "a"}, {"name": "-x-"}, {"name": "x;ls"},
            {"framework": "rails"}, {"machine_type": "docker"}, {"size": "huge"},
            {"branch": "--upload-pack=x"}, {"branch": "a b"}, {"branch": "a..b"},
            {"branch": "$(id)"},
        ]:
            _, err = self.check(**over)
            self.assertTrue(err, over)

    def test_non_dict(self):
        self.assertTrue(paas.validate([1])[1])


class Api(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        paas.load_state()
        cls.c = paas.app.test_client()

    def test_1_full_cycle(self):
        r = self.c.post("/api/deploy", json=GOOD)
        self.assertEqual(r.status_code, 202, r.json)
        dep = r.json
        self.assertEqual(dep["ip"], "192.168.0.200")
        self.assertEqual(wait_status(self.c, dep["id"], "online"), "online")
        done = self.c.get(f"/api/deployments/{dep['id']}").json
        self.assertEqual(done["url"], "http://192.168.0.200")
        self.assertIsInstance(done["duration"], int)      # chronometre fige a la fin
        self.assertGreaterEqual(done["duration"], 0)
        logs = self.c.get(f"/api/deployments/{dep['id']}/logs").json["logs"]
        self.assertIn("terraform apply", logs)
        # le jeton n'apparait ni dans le fichier de variables ni dans les journaux
        tfvars = Path(paas.work_dir(dep["id"]), "terraform.tfvars.json").read_text()
        self.assertNotIn("SECRET-TOKEN", tfvars)
        self.assertNotIn("SECRET-TOKEN", Path(paas.CONFIG["data_dir"], "deployments.json").read_text())
        # doublon refuse
        self.assertEqual(self.c.post("/api/deploy", json=GOOD).status_code, 409)
        # suppression
        self.assertEqual(self.c.delete(f"/api/deployments/{dep['id']}").status_code, 202)
        self.assertEqual(wait_status(self.c, dep["id"], "gone"), "gone")
        self.assertFalse(paas.work_dir(dep["id"]).exists())
        # l'IP est liberee
        r2 = self.c.post("/api/deploy", json={**GOOD, "name": "autre"})
        self.assertEqual(r2.json["ip"], "192.168.0.200")
        wait_status(self.c, r2.json["id"], "online")
        self.c.delete(f"/api/deployments/{r2.json['id']}")
        wait_status(self.c, r2.json["id"], "gone")

    def test_2_failure_visible_in_log(self):
        r = self.c.post("/api/deploy", json={**GOOD, "name": "casse", "repo_url": "https://github.com/test/broken"})
        dep = r.json
        self.assertEqual(wait_status(self.c, dep["id"], "failed"), "failed")
        logs = self.c.get(f"/api/deployments/{dep['id']}/logs").json["logs"]
        self.assertIn("depot introuvable", logs)
        self.assertIsInstance(self.c.get(f"/api/deployments/{dep['id']}").json["duration"], int)
        self.c.delete(f"/api/deployments/{dep['id']}")
        self.assertEqual(wait_status(self.c, dep["id"], "gone"), "gone")

    def test_3_parallel_distinct_ips(self):
        ids = [self.c.post("/api/deploy", json={**GOOD, "name": f"app-{i}"}).json for i in range(3)]
        self.assertEqual(len({d["ip"] for d in ids}), 3)
        self.assertEqual(self.c.post("/api/deploy", json={**GOOD, "name": "app-9"}).status_code, 409)  # pool plein
        for d in ids:
            self.assertEqual(wait_status(self.c, d["id"], "online"), "online")
        for d in ids:
            self.c.delete(f"/api/deployments/{d['id']}")
        for d in ids:
            self.assertEqual(wait_status(self.c, d["id"], "gone"), "gone")

    def test_4_http_errors(self):
        self.assertEqual(self.c.post("/api/deploy", json={**GOOD, "framework": "x"}).status_code, 400)
        self.assertEqual(self.c.post("/api/deploy", data="a=b").status_code, 415)
        self.assertEqual(self.c.get("/api/deployments/../../etc/passwd").status_code, 404)
        self.assertEqual(self.c.get("/api/deployments/nope/logs").status_code, 404)
        self.assertEqual(self.c.delete("/api/deployments/nope").status_code, 404)
        self.assertEqual(self.c.get("/").status_code, 200)

    def test_4b_size_order(self):
        # "small" doit rester la premiere taille proposee par l'interface
        self.assertEqual(list(self.c.get("/api/config").json["sizes"])[0], "small")

    def test_5_basic_auth(self):
        paas.CONFIG["auth_user"], paas.CONFIG["auth_password"] = "admin", "pw"
        try:
            self.assertEqual(self.c.get("/api/deployments").status_code, 401)
            import base64
            h = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}
            self.assertEqual(self.c.get("/api/deployments", headers=h).status_code, 200)
            bad = {"Authorization": "Basic " + base64.b64encode(b"admin:no").decode()}
            self.assertEqual(self.c.get("/api/deployments", headers=bad).status_code, 401)
        finally:
            paas.CONFIG["auth_user"] = paas.CONFIG["auth_password"] = ""


if __name__ == "__main__":
    unittest.main(verbosity=2)
