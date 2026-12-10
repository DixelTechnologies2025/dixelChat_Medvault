import base64
import hashlib
import hmac
import io
import json
import os
import re
import tempfile
import time
import unittest
import uuid


_temp_dir = tempfile.TemporaryDirectory(prefix="medvault-local-test-")
os.environ.pop("RENDER", None)
os.environ["DATABASE_URL"] = ""
os.environ["MEDVAULT_DB_PATH"] = os.path.join(_temp_dir.name, "medvault.db")
os.environ["MEDVAULT_STORAGE_PATH"] = os.path.join(_temp_dir.name, "files")
os.environ["SECRET_KEY"] = "local-test-session-secret"
os.environ["MEDVAULT_SSO_SECRET"] = "local-test-sso-secret"

from app import DB, LOCAL_MODE, app, redact_request_target

app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)


def create_sso_token(email, name):
    payload = {
        "email": email,
        "name": name,
        "exp": int(time.time()) + 60,
        "n": uuid.uuid4().hex,
    }
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    signature = hmac.new(
        os.environ["MEDVAULT_SSO_SECRET"].encode(),
        encoded.encode(),
        hashlib.sha256,
    ).digest()
    signed = base64.urlsafe_b64encode(signature).rstrip(b"=").decode()
    return f"{encoded}.{signed}"


class LocalMedVaultTest(unittest.TestCase):
    def test_https_upload_csrf_requires_a_same_origin_referrer(self):
        app.config["WTF_CSRF_ENABLED"] = True
        client = app.test_client()
        try:
            response = client.get(
                "/sso",
                query_string={"t": create_sso_token("csrf@example.test", "CSRF Test")},
                base_url="https://medvault.test",
                follow_redirects=True,
            )
            self.assertEqual(response.status_code, 200)

            upload_page = client.get("/upload", base_url="https://medvault.test")
            token = re.search(rb'name="csrf_token" value="([^"]+)"', upload_page.data)
            self.assertIsNotNone(token)
            form = {"csrf_token": token.group(1).decode(), "category": "lab"}

            missing_referrer = client.post(
                "/upload", data=form, base_url="https://medvault.test"
            )
            self.assertEqual(missing_referrer.status_code, 400)
            self.assertIn(b"The referrer header is missing.", missing_referrer.data)

            valid_referrer = client.post(
                "/upload",
                data=form,
                base_url="https://medvault.test",
                headers={"Referer": "https://medvault.test/"},
            )
            self.assertEqual(valid_referrer.status_code, 302)
            self.assertEqual(valid_referrer.headers["Location"], "/upload")
        finally:
            app.config["WTF_CSRF_ENABLED"] = False

    def test_sso_upload_read_share_revoke_and_delete(self):
        self.assertTrue(LOCAL_MODE)
        self.assertEqual(redact_request_target("/sso?t=secret-token"), "/sso?<redacted>")
        self.assertEqual(
            redact_request_target("/s/share-token/file/3"),
            "/s/[redacted]/file/3",
        )
        client = app.test_client()

        response = client.get(
            "/sso",
            query_string={"t": create_sso_token("patient@example.test", "Test Patient")},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Test Patient", response.data)

        csv_data = b"Test,Value\nGlucose,90\n"
        response = client.post(
            "/upload",
            data={
                "category": "lab",
                "title": "Local test report",
                "hospital": "Test Clinic",
                "rec_date": "2026-12-04",
                "files": (io.BytesIO(csv_data), "sample.csv", "text/csv"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"1 file(s) saved successfully.", response.data)
        self.assertIn(b"Local test report", response.data)

        db = DB()
        record = db.execute("SELECT id, patient_id, stored FROM records").fetchone()
        self.assertIsNotNone(record)
        record_id = record["id"]
        record_path = os.path.join(
            os.environ["MEDVAULT_STORAGE_PATH"],
            str(record["patient_id"]),
            record["stored"],
        )
        self.assertTrue(os.path.isfile(record_path))
        db.conn.close()

        response = client.get(f"/file/{record_id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, csv_data)

        response = client.post(
            "/share",
            data={"label": "Test doctor", "days": "7"},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Test doctor", response.data)

        db = DB()
        share = db.execute("SELECT id, token FROM shares").fetchone()
        db.conn.close()
        response = client.get(f"/s/{share['token']}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Local test report", response.data)
        response = client.get(f"/s/{share['token']}/file/{record_id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, csv_data)

        response = client.post(
            f"/share/stop/{share['id']}",
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.get(f"/s/{share['token']}").status_code, 410)

        response = client.post(f"/delete/{record_id}", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"Local test report", response.data)


if __name__ == "__main__":
    unittest.main()
