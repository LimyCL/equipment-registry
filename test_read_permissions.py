import gc
from http.client import HTTPResponse
from io import BytesIO
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app


class ReadPermissionsTest(unittest.TestCase):
    def test_business_data_requires_a_live_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "manual.txt").write_bytes(b"sample")
            with patch.multiple(app, DATA_DIR=root, DB_PATH=root / "db.sqlite", UPLOAD_DIR=root,
                                BOOTSTRAP_ADMIN_USERNAME="admin", BOOTSTRAP_ADMIN_PASSWORD="example-for-test"):
                app.init_db()
                try:
                    self.check_responses()
                finally:
                    gc.collect()

    def check_responses(self):
        def request(method, path, headers=None, data=None):
            payload = json.dumps(data).encode() if data is not None else b""
            fields = {"Host": "localhost", "Content-Length": str(len(payload)), **(headers or {})}
            head = [f"{method} {path} HTTP/1.0", *(f"{k}: {v}" for k, v in fields.items()), "", ""]
            incoming = BytesIO("\r\n".join(head).encode() + payload)
            outgoing = BytesIO()
            transport = Mock()
            transport.makefile.return_value = incoming
            transport.sendall.side_effect = outgoing.write
            app.AppHandler(transport, ("127.0.0.1", 0), None)
            outgoing.seek(0)
            transport.makefile.return_value = outgoing
            response = HTTPResponse(transport)
            response.begin()
            return response.status, response.headers, response.read()

        routes = ["/api/stats", "/api/equipment", "/api/export", "/uploads/manual.txt"]
        self.assertEqual(request("GET", "/api/health")[0], 200)
        for path in routes:
            self.assertEqual(request("GET", path)[0], 401, path)
        status, headers, body = request("POST", "/api/session", data={
            "username": "admin", "password": "example-for-test"
        })
        self.assertEqual(status, 200)
        session = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        for path in routes:
            self.assertEqual(request("GET", path, session)[0], 200, path)
        self.assertEqual(request("DELETE", "/api/session", session)[0], 403)
        session["X-CSRF-Token"] = json.loads(body)["csrf_token"]
        self.assertEqual(request("DELETE", "/api/session", session)[0], 200)
        for path in routes:
            self.assertEqual(request("GET", path, session)[0], 401, path)


if __name__ == "__main__":
    unittest.main()
