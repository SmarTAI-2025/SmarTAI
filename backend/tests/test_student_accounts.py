from fastapi.testclient import TestClient
import pytest

from backend.main import app
from backend.config import settings
from backend.tests.registration_invite_helpers import invite_code
from backend.services.email_registration import request_registration, verify_registration, RegistrationError
from backend.services.password_reset import request_password_reset, confirm_password_reset


class Mailbox:
    def send(self, email, subject, body, html):
        self.token = body.split("#token=")[1].split()[0]
        self.subject = subject
        self.body = body


def test_same_identity_independent_sessions_password_reset_and_one_time_profile(monkeypatch):
    monkeypatch.setattr(settings, "allowed_email_domains", "example.edu")
    common = dict(username="same-name", email="Same@Example.edu")
    def register(role, mailbox):
        request_registration(**common, account_type=role, invite_code=invite_code(),
                             password=role + "-password", source_ip=None, sender=mailbox)

    teacher, student = Mailbox(), Mailbox()
    register("teacher", teacher)
    register("student", student)
    assert "学生" in student.subject and "教师" in teacher.subject
    assert "/register/verify?as=student#token=" in student.body
    assert verify_registration(student.token)["account_type"] == "student"
    assert verify_registration(teacher.token)["status"] == "registered"
    for role in ("teacher", "student"):
        with pytest.raises(RegistrationError) as e:
            register(role, Mailbox())
        assert e.value.code == "registration_username_taken"

    def login(role, password, email=False):
        identity = dict(email=common["email"], login_type="email") if email else dict(username=common["username"])
        return TestClient(app).post("/auth/login", json={**identity, "account_type": role, "password": password})

    assert login("student", "teacher-password").status_code == 401
    assert login("teacher", "student-password", True).status_code == 401
    assert login("admin", "student-password").status_code == 422
    client = TestClient(app)
    def headers(role):
        result = login(role, role + "-password", True).json()
        assert result["user"]["role"] == role
        return {"Authorization": "Bearer " + result["token"]}

    th, st = headers("teacher"), headers("student")
    url = "/auth/student-identity"
    assert client.get(url, headers=th).status_code == 403
    assert client.get("/tasks/", headers=st).status_code == 403
    data = {"real_name": "测试", "student_number": "001"}
    assert client.put(url, headers=st, json={**data, "real_name": "  "}).status_code == 422
    assert client.put(url, headers=st, json=data).status_code == 200
    assert client.put(url, headers=st, json={**data, "student_number": "002"}).status_code == 409
    assert client.get(url, headers=st).json() == data
    request_password_reset(email=common["email"], account_type="student", source_ip=None, sender=student)
    assert "/reset-password?as=student#token=" in student.body
    confirm_password_reset(student.token, "new-student-password")
    assert login("student", "new-student-password").status_code == 200
    assert login("teacher", "teacher-password").status_code == 200
    assert client.get(url, headers=st).status_code == 401
    assert client.get("/auth/me", headers=th).status_code == 200
