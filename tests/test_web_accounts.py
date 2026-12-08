import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient

from web_app import storage
from web_app.main import app


class AccountFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_logout_revokes_only_the_selected_session(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(storage, "DB_PATH", Path(directory) / "sessions.sqlite"))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        cookie_client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver",
        ))
        bearer_client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver",
        ))
        path = "/api/v3/trips"
        self.assertEqual((await bearer_client.get(path)).status_code, 401)
        password = "test-password"
        storage.register("session-owner", password)
        storage.register("another-user", password)
        login = await cookie_client.post(
            "/api/auth/login", json={"username": "session-owner", "password": password},
        )
        self.assertEqual(login.status_code, 200)
        cookie = login.json()["token"]
        self.assertEqual((await cookie_client.get(path)).status_code, 200)
        token = storage.login("session-owner", password)
        bearer = {"Authorization": f"Bearer {token}"}
        self.assertEqual((await bearer_client.get(path, headers=bearer)).status_code, 200)
        self.assertEqual((await bearer_client.post("/api/auth/logout", headers=bearer)).status_code, 200)
        self.assertEqual((await bearer_client.get(path, headers=bearer)).status_code, 401)
        self.assertEqual((await bearer_client.post("/api/auth/logout", headers=bearer)).status_code, 200)
        separate = storage.login("session-owner", password)
        self.assertEqual((await cookie_client.post(
            "/api/auth/logout", headers={"Authorization": f"Bearer {separate}"},
        )).status_code, 200)
        self.assertIsNone(storage.user_for_token(separate))
        self.assertEqual((await cookie_client.get(path)).status_code, 200)
        other = storage.login("another-user", password)
        self.assertEqual((await cookie_client.post("/api/auth/logout")).status_code, 200)
        self.assertEqual((await bearer_client.get(
            path, headers={"Cookie": f"campusgo_session={cookie}"},
        )).status_code, 401)
        self.assertEqual((await bearer_client.get(
            path, headers={"Authorization": f"Bearer {other}"},
        )).status_code, 200)
        expired = storage.login("session-owner", password)
        with storage.connection() as db:
            past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            db.execute("UPDATE sessions SET expires_at = ? WHERE token = ?", (past, expired))
        for value in (expired, "unused-test-token"):
            headers = {"Authorization": f"Bearer {value}"}
            self.assertEqual((await bearer_client.post("/api/auth/logout", headers=headers)).status_code, 200)
            self.assertEqual((await bearer_client.get(path, headers=headers)).status_code, 401)

    async def test_registration_login_and_plan_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(storage, "DB_PATH", Path(directory) / "test.sqlite"):
                async with app.router.lifespan_context(app):
                    async with AsyncClient(
                        transport=ASGITransport(app=app), base_url="http://testserver",
                    ) as client:
                        short = await client.post("/api/auth/register", json={
                            "username": "   ", "password": "x!yz",
                        })
                        self.assertEqual(short.status_code, 422)
                        self.assertNotIn("x!yz", short.text)
                        self.assertEqual(
                            [field["loc"][-1] for field in short.json()["detail"]],
                            ["username", "password"],
                        )
                        credentials = {"username": "  同学甲  ", "password": "test-password"}
                        self.assertEqual((await client.get("/")).status_code, 200)
                        self.assertEqual((await client.post("/api/auth/register", json=credentials)).status_code, 200)
                        self.assertEqual((await client.post("/api/auth/register", json=credentials)).status_code, 409)
                        denied = await client.post("/api/auth/login", json={**credentials, "password": "wrong-pass"})
                        self.assertEqual(denied.status_code, 401)
                        login = await client.post("/api/auth/login", json=credentials)
                        self.assertEqual(login.status_code, 200)
                        self.assertIn("HttpOnly", login.headers["set-cookie"])
                        self.assertEqual((await client.get("/api/auth/me")).json()["username"], "同学甲")
                        self.assertEqual((await client.post("/api/plans", json={"title": "出行测试"})).status_code, 200)
                        self.assertEqual(len((await client.get("/api/plans")).json()["plans"]), 1)
                        self.assertEqual((await client.post("/api/auth/logout")).status_code, 200)
                        self.assertEqual((await client.get("/api/plans")).status_code, 401)
                        old_token = login.json()["token"]
                        self.assertEqual((await client.get("/api/auth/me", headers={
                            "Authorization": f"Bearer {old_token}",
                        })).status_code, 401)
                        second = {**credentials, "username": "同学乙"}
                        self.assertEqual((await client.post("/api/auth/register", json=second)).status_code, 200)
                        self.assertEqual((await client.post("/api/auth/login", json=second)).status_code, 200)
                        self.assertEqual((await client.get("/api/plans")).json()["plans"], [])
