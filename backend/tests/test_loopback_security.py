"""Desktop auth also protects bodyless mutations and browser media requests."""

import unittest

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.testclient import TestClient

from app.security import LoopbackAuthMiddleware


def make_client(token="test-secret"):
    app = FastAPI()
    app.state.mutations = 0

    @app.get("/")
    def health():
        return {"status": "running"}

    @app.post("/api/control")
    def mutate():
        app.state.mutations += 1
        return {"ok": True}

    @app.get("/api/data")
    def data():
        return {"value": "private"}

    @app.get("/api/capture/clips/{path:path}")
    def media(path: str):
        return Response(path.encode(), media_type="video/mp4")

    @app.get("/api/runs/{run_id}/evidence/{field}")
    def image(run_id: int, field: str):
        return Response(b"image", media_type="image/jpeg")

    app.add_middleware(LoopbackAuthMiddleware, token=token, allowed_origins=["file://", "http://localhost:5173"])
    app.add_middleware(CORSMiddleware, allow_origins=["file://", "http://localhost:5173"],
                       allow_methods=["GET", "POST"], allow_headers=["Content-Type", "X-Runlog-Token"])
    return TestClient(app)


class LoopbackSecurityTests(unittest.TestCase):
    def test_health_and_preflight_work_before_authentication(self):
        client = make_client()
        self.assertEqual(client.get("/").status_code, 200)
        result = client.options("/api/control", headers={
            "Origin": "file://", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "X-Runlog-Token,Content-Type",
        })
        self.assertEqual(result.status_code, 200)

    def test_missing_wrong_and_non_ascii_tokens_cannot_mutate(self):
        client = make_client()
        for headers in ({}, {"X-Runlog-Token": "wrong"}, [(b"X-Runlog-Token", b"\xff")]):
            self.assertEqual(client.post("/api/control", headers=headers).status_code, 401)
        self.assertEqual(client.app.state.mutations, 0)
        self.assertEqual(client.post("/api/control", headers={"X-Runlog-Token": "test-secret"}).status_code, 200)
        self.assertEqual(client.app.state.mutations, 1)

    def test_query_tokens_are_limited_to_readonly_media(self):
        client = make_client()
        self.assertEqual(client.get("/api/capture/clips/run/clip.mp4?token=test-secret").status_code, 200)
        self.assertEqual(client.get("/api/runs/1/evidence/runner_eliminations?token=test-secret").status_code, 200)
        self.assertEqual(client.get("/api/data?token=test-secret").status_code, 401)
        self.assertEqual(client.post("/api/control?token=test-secret").status_code, 401)

    def test_valid_renderer_receives_cors_headers_on_auth_failures(self):
        result = make_client().get("/api/data", headers={"Origin": "file://"})
        self.assertEqual(result.status_code, 401)
        self.assertEqual(result.headers["access-control-allow-origin"], "file://")

    def test_direct_development_server_rejects_cross_site_form_requests(self):
        client = make_client(token="")
        self.assertEqual(client.post("/api/control", headers={"Origin": "https://untrusted.example"}).status_code, 403)
        self.assertEqual(client.get("/api/data", headers={"Origin": "null"}).status_code, 403)
        self.assertEqual(client.get("/api/data", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(client.post("/api/control", headers={"Origin": "http://localhost:5173"}).status_code, 200)
        self.assertEqual(client.get("/api/data").status_code, 200)


if __name__ == "__main__":
    unittest.main()
