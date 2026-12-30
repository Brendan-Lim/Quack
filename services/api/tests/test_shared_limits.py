"""One visitor or one student mustn't be able to switch Quack off for the others."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient

from quack.main import build_services, create_app
from tests.accounts_support import account_settings, register
from tests.test_pipeline import CHAT, RIGHT, png, reading

NUL = "\x00"


def app(tmp_path: Path, **limits: int) -> Any:
    names = {"per_client": "QUACK_RATE_LIMIT_PER_MINUTE", "overall": "QUACK_GLOBAL_RATE_LIMIT_PER_MINUTE"}
    return create_app(build_services(account_settings(tmp_path, **{names[key]: value for key, value in limits.items()})))


def visitor(server: Any, address: str) -> TestClient:
    return TestClient(server, client=(address, 1))


def check(client: TestClient, headers: dict[str, str], version: int = 1) -> Any:
    body = {"sessionId": "s", "snapshotVersion": version, "image": png()}
    return client.post("/api/analyze", json=body, headers=headers)


SPENDING = ["/api/analyze", "/api/clear", "/api/hint", "/api/explain", "/api/ask", "/api/voice"]


class TestStrangersCantUseUpStudentsRequests:
    @respx.mock
    @pytest.mark.parametrize("path", SPENDING)
    @pytest.mark.parametrize("headers", [{}, {"authorization": "Bearer not-a-token"}], ids=["no login", "bad login"])
    def test_requests_without_a_login_leave_checks_alone(
        self, tmp_path: Path, path: str, headers: dict[str, str]
    ) -> None:
        respx.post(CHAT).mock(return_value=reading(*RIGHT))
        server = app(tmp_path, per_client=3, overall=6)
        student = visitor(server, "203.0.113.9")
        signed_in = register(student)
        for address in ("198.51.100.1", "198.51.100.2", "198.51.100.3"):
            for _ in range(4):
                assert visitor(server, address).post(path, json={}, headers=headers).status_code in (401, 422, 429)
        assert check(student, signed_in).status_code == 200

    @respx.mock
    def test_neither_do_public_pages_or_the_readiness_check(self, tmp_path: Path) -> None:
        respx.post(CHAT).mock(return_value=reading(*RIGHT))
        server = app(tmp_path, per_client=2, overall=4)
        student = visitor(server, "203.0.113.9")
        signed_in = register(student)
        for path in ("/api/ready", "/api/practice/topics", "/api/profile", "/api/learn"):
            for number in range(40):
                visitor(server, f"198.51.100.{number}").get(path)
        assert check(student, signed_in).status_code == 200
        for path in ("/api/profile", "/api/learn", "/api/auth/config"):
            assert student.get(path, headers=signed_in).status_code == 200, path
        # Someone new can still get as far as signing in.
        assert visitor(server, "192.0.2.1").get("/api/auth/config").status_code == 200

    def test_the_readiness_check_still_has_a_limit(self, tmp_path: Path) -> None:
        stranger = visitor(app(tmp_path, per_client=2, overall=4), "198.51.100.1")
        assert 429 in [stranger.get("/api/ready").status_code for _ in range(12)]


class TestStudentsAreCountedByAccount:
    @respx.mock
    def test_two_students_behind_one_address_each_have_their_own_allowance(self, tmp_path: Path) -> None:
        respx.post(CHAT).mock(return_value=reading(*RIGHT))
        client = visitor(app(tmp_path, per_client=2, overall=100), "203.0.113.9")
        one, two = register(client, "one@example.com"), register(client, "two@example.com")
        assert [check(client, one, version).status_code for version in (1, 2, 3)] == [200, 200, 429]
        assert check(client, two).status_code == 200

    @respx.mock
    def test_a_student_cant_get_more_by_changing_address(self, tmp_path: Path) -> None:
        respx.post(CHAT).mock(return_value=reading(*RIGHT))
        server = app(tmp_path, per_client=2, overall=100)
        signed_in = register(visitor(server, "203.0.113.9"))
        codes = [check(visitor(server, f"203.0.113.{n}"), signed_in, n).status_code for n in (1, 2, 3)]
        assert codes == [200, 200, 429]

    @respx.mock
    def test_the_overall_limit_still_bounds_spending(self, tmp_path: Path) -> None:
        respx.post(CHAT).mock(return_value=reading(*RIGHT))
        client = visitor(app(tmp_path, per_client=100, overall=2), "203.0.113.9")
        students = [register(client, f"{n}@example.com") for n in range(3)]
        assert [check(client, headers).status_code for headers in students] == [200, 200, 429]


class TestIdsAreIds:
    """They're copied into records and logs, and PostgreSQL refuses some characters outright."""

    @pytest.mark.parametrize("bad", [f"s{NUL}", "a b", "s\n", "é", "<b>", "\ud800"])
    def test_other_characters_are_refused_everywhere(self, tmp_path: Path, bad: str) -> None:
        client = visitor(app(tmp_path), "203.0.113.9")
        headers = {**register(client), "content-type": "application/json"}
        image = {"snapshotVersion": 1, "image": png()}
        requests: list[tuple[str, dict[str, Any]]] = [
            ("/api/analyze", {"sessionId": bad, **image}),
            ("/api/analyze", {"sessionId": "s", "requestId": bad, **image}),
            ("/api/analyze", {"sessionId": "s", "studySessionId": bad, **image}),
            ("/api/analyze", {"sessionId": "s", "acknowledgedMistakeIds": [bad], **image}),
            ("/api/clear", {"sessionId": bad, "snapshotVersion": 1}),
            ("/api/hint", {"sessionId": bad, "mistakeId": "m_1", "level": 1}),
            ("/api/hint", {"sessionId": "s", "mistakeId": bad, "level": 1}),
            ("/api/explain", {"sessionId": bad, "mistakeId": "m_1"}),
            ("/api/ask", {"sessionId": bad, "action": "check", "inkLines": [{"id": "l"}], "selectedLineIds": ["l"]}),
        ]
        for path, body in requests:
            response = client.post(path, content=json.dumps(body), headers=headers)
            assert response.status_code == 422, (path, body.keys(), response.text)

    @pytest.mark.parametrize("field", ["sessionId", "mistakeId", "studySessionId"])
    def test_voice_refuses_them_too(self, tmp_path: Path, field: str) -> None:
        client = visitor(app(tmp_path), "203.0.113.9")
        form = {"sessionId": "s", field: f"s{NUL}"}
        response = client.post("/api/voice", data=form, files={"audio": ("a.wav", b"x")}, headers=register(client))
        assert response.status_code == 422
        assert response.json()["fields"] == [f"body.{field}"]

    @respx.mock
    @pytest.mark.parametrize("good", [
        "3f0c9a52-7a43-4b8e-9d0e-0d7f1f0f7c11", "0f" * 16, "practice-3f0c9a52-7a43-4b8e-9d0e-0d7f1f0f7c11",
        "3f0c9a52-7a43-4b8e-9d0e-0d7f1f0f7c11-import-2",
    ])
    def test_every_kind_the_app_sends_is_accepted(self, tmp_path: Path, good: str) -> None:
        respx.post(CHAT).mock(return_value=reading(*RIGHT))
        client = visitor(app(tmp_path), "203.0.113.9")
        body = {"sessionId": good, "snapshotVersion": 1, "image": png(), "acknowledgedMistakeIds": ["m_0a1b2c"]}
        assert client.post("/api/analyze", json=body, headers=register(client)).status_code == 200
