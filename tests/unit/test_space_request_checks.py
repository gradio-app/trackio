import httpx2
import pytest
from huggingface_hub.errors import HfHubHTTPError
from starlette.testclient import TestClient

from trackio import server
from trackio.sqlite_storage import SQLiteStorage

OWNER_COOKIE = {"Cookie": "trackio_hf_access_token=owner-oauth"}


class _Scheduler:
    def trigger(self):
        class _Done:
            def result(self):
                return None

        return _Done()


@pytest.fixture
def space_client(monkeypatch, temp_dir):
    monkeypatch.setenv("SYSTEM", "spaces")
    monkeypatch.setenv("SPACE_AUTHOR_NAME", "owner")
    monkeypatch.setenv("SPACE_REPO_NAME", "demo")
    monkeypatch.delenv("TRACKIO_BUCKET_ID", raising=False)
    monkeypatch.delenv("TRACKIO_DATASET_ID", raising=False)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setattr(
        server.HfApi, "whoami", lambda *a, **k: {"name": "owner", "orgs": []}
    )
    monkeypatch.setattr(server, "_oauth_write_cache", {})
    monkeypatch.setattr(server, "import_inbox_once", lambda: 0)
    monkeypatch.setattr(server, "start_inbox_poller", lambda: None)
    syncs = []
    monkeypatch.setattr(
        SQLiteStorage, "export_to_parquet", staticmethod(lambda: syncs.append(1))
    )
    monkeypatch.setattr(
        SQLiteStorage, "get_scheduler", staticmethod(lambda: _Scheduler())
    )
    app, _ = server.build_starlette_app_only()
    client = TestClient(app)
    client.syncs = syncs
    return client


@pytest.mark.parametrize(
    "content_type",
    ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data", None],
)
@pytest.mark.parametrize("route", ["/api/delete_run", "/gradio_api/call/delete_run"])
def test_cookie_write_without_json_content_type_is_rejected(
    space_client, content_type, route
):
    SQLiteStorage.bulk_log("proj", "victim", [{"loss": 1.0}], steps=[0])
    headers = dict(OWNER_COOKIE)
    if content_type is not None:
        headers["Content-Type"] = content_type

    response = space_client.post(
        route,
        content='{"project": "proj", "run": "victim"}',
        headers=headers,
    )

    assert response.status_code == 415
    assert SQLiteStorage.get_runs("proj") == ["victim"]


def test_cookie_write_with_json_content_type_still_works(space_client):
    SQLiteStorage.bulk_log("proj", "old", [{"loss": 1.0}], steps=[0])

    renamed = space_client.post(
        "/api/rename_run",
        json={"project": "proj", "old_name": "old", "new_name": "new"},
        headers={**OWNER_COOKIE, "Content-Type": "application/json; charset=utf-8"},
    )
    assert renamed.status_code == 200
    assert SQLiteStorage.get_runs("proj") == ["new"]

    deleted = space_client.post(
        "/api/delete_run",
        json={"project": "proj", "run": "new"},
        headers=OWNER_COOKIE,
    )
    assert deleted.status_code == 200
    assert SQLiteStorage.get_runs("proj") == []


def test_reads_and_cookieless_writes_do_not_need_json_content_type(
    space_client, monkeypatch
):
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])
    monkeypatch.setattr(server, "check_hf_token_has_write_access", lambda token: None)

    read = space_client.post(
        "/api/get_runs_for_project",
        content='{"project": "proj"}',
        headers={**OWNER_COOKIE, "Content-Type": "text/plain"},
    )
    assert read.status_code == 200

    synced = space_client.post(
        "/api/force_sync", headers={"Authorization": "Bearer hf_write"}
    )
    assert synced.status_code == 200


def test_force_sync_requires_write_access_on_spaces(space_client, monkeypatch):
    anonymous = space_client.post("/api/force_sync", json={})
    assert anonymous.status_code == 400
    assert "Write access" in anonymous.json()["error"]
    assert space_client.syncs == []

    def deny(token):
        raise PermissionError("no write access")

    monkeypatch.setattr(server, "check_hf_token_has_write_access", deny)
    denied = space_client.post(
        "/api/force_sync", json={}, headers={"Authorization": "Bearer hf_read"}
    )
    assert denied.status_code == 400
    assert space_client.syncs == []


def test_force_sync_allowed_for_writers_on_spaces(space_client, monkeypatch):
    seen = []
    monkeypatch.setattr(server, "check_hf_token_has_write_access", seen.append)

    bearer = space_client.post(
        "/api/force_sync", json={}, headers={"Authorization": "Bearer hf_write"}
    )
    assert bearer.status_code == 200
    assert seen == ["hf_write"]

    oauth = space_client.post("/api/force_sync", json={}, headers=OWNER_COOKIE)
    assert oauth.status_code == 200
    assert len(space_client.syncs) == 2


def test_force_sync_requires_write_token_locally(space_client, monkeypatch):
    monkeypatch.delenv("SYSTEM")

    anonymous = space_client.post("/api/force_sync", json={})
    assert anonymous.status_code == 400
    assert space_client.syncs == []

    authorized = space_client.post(
        "/api/force_sync",
        json={},
        headers={"X-Trackio-Write-Token": server.write_token},
    )
    assert authorized.status_code == 200
    assert space_client.syncs == [1]


def test_force_sync_does_not_skip_the_dataset_import(space_client, monkeypatch):
    monkeypatch.setattr(server, "check_hf_token_has_write_access", lambda token: None)
    monkeypatch.setattr(SQLiteStorage, "_dataset_import_attempted", False)
    loads = []
    monkeypatch.setattr(
        SQLiteStorage, "load_from_dataset", staticmethod(lambda: loads.append(1))
    )

    response = space_client.post(
        "/api/force_sync", json={}, headers={"Authorization": "Bearer hf_write"}
    )

    assert response.status_code == 200
    assert loads == [1]
    assert SQLiteStorage._dataset_import_attempted is False


WRITE_BEARER = {"Authorization": "Bearer hf_write"}
READ_BEARER = {"Authorization": "Bearer hf_read"}


def _hub_error(status_code):
    response = httpx2.Response(
        status_code,
        request=httpx2.Request("GET", "https://huggingface.co/api/whoami-v2"),
    )
    return HfHubHTTPError("Invalid user token.", response=response)


def _only_hf_write_token(token):
    if token != "hf_write":
        raise PermissionError("no write access")


def _fail_whoami(monkeypatch, status_code):
    def whoami(*args, **kwargs):
        raise _hub_error(status_code)

    monkeypatch.setattr(server.HfApi, "whoami", whoami)


def _mutation_status(client, **kwargs):
    response = client.post("/api/get_run_mutation_status", json={}, **kwargs)
    assert response.status_code == 200
    return response.json()["data"]


def test_bearer_token_with_write_access_can_mutate_runs(space_client, monkeypatch):
    monkeypatch.setattr(server, "check_hf_token_has_write_access", _only_hf_write_token)
    SQLiteStorage.bulk_log("proj", "old", [{"loss": 1.0}], steps=[0])

    assert _mutation_status(space_client, headers=WRITE_BEARER) == {
        "spaces": True,
        "allowed": True,
        "auth": "hf_token",
    }

    renamed = space_client.post(
        "/api/rename_run",
        json={"project": "proj", "old_name": "old", "new_name": "new"},
        headers=WRITE_BEARER,
    )
    assert renamed.status_code == 200
    assert SQLiteStorage.get_runs("proj") == ["new"]

    deleted = space_client.post(
        "/api/delete_run", json={"project": "proj", "run": "new"}, headers=WRITE_BEARER
    )
    assert deleted.status_code == 200
    assert SQLiteStorage.get_runs("proj") == []


def test_bearer_token_without_write_access_cannot_mutate_runs(
    space_client, monkeypatch
):
    monkeypatch.setattr(server, "check_hf_token_has_write_access", _only_hf_write_token)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])

    assert _mutation_status(space_client, headers=READ_BEARER) == {
        "spaces": True,
        "allowed": False,
        "auth": "none",
    }
    denied = space_client.post(
        "/api/delete_run", json={"project": "proj", "run": "run"}, headers=READ_BEARER
    )
    assert denied.status_code == 400
    assert denied.json()["error"] == "no write access"
    assert SQLiteStorage.get_runs("proj") == ["run"]


@pytest.mark.parametrize("authorization", ["", "Basic abc", "Bearer", "Bearer a b"])
def test_malformed_authorization_header_is_not_a_credential(
    space_client, monkeypatch, authorization
):
    seen = []
    monkeypatch.setattr(server, "check_hf_token_has_write_access", seen.append)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])

    denied = space_client.post(
        "/api/delete_run",
        json={"project": "proj", "run": "run"},
        headers={"Authorization": authorization},
    )

    assert denied.status_code == 400
    assert "Sign in with Hugging Face" in denied.json()["error"]
    assert seen == []
    assert SQLiteStorage.get_runs("proj") == ["run"]


def test_read_only_bearer_does_not_block_a_valid_write_token(space_client, monkeypatch):
    monkeypatch.setattr(server, "check_hf_token_has_write_access", _only_hf_write_token)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])
    headers = {**READ_BEARER, "X-Trackio-Write-Token": server.write_token}

    assert _mutation_status(space_client, headers=headers)["auth"] == "write_token"
    deleted = space_client.post(
        "/api/delete_run", json={"project": "proj", "run": "run"}, headers=headers
    )
    assert deleted.status_code == 200
    assert SQLiteStorage.get_runs("proj") == []


@pytest.mark.parametrize("status_code", [401, 403])
def test_expired_sign_in_is_reported_instead_of_a_server_error(
    space_client, monkeypatch, status_code
):
    _fail_whoami(monkeypatch, status_code)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])

    assert _mutation_status(space_client, headers=OWNER_COOKIE) == {
        "spaces": True,
        "allowed": False,
        "auth": "oauth_invalid",
    }
    denied = space_client.post(
        "/api/delete_run", json={"project": "proj", "run": "run"}, headers=OWNER_COOKIE
    )
    assert denied.status_code == 400
    assert "Sign in with Hugging Face again" in denied.json()["error"]
    assert SQLiteStorage.get_runs("proj") == ["run"]
    assert server._oauth_write_cache == {}

    headers = {**OWNER_COOKIE, "X-Trackio-Write-Token": server.write_token}
    assert _mutation_status(space_client, headers=headers)["auth"] == "write_token"
    deleted = space_client.post(
        "/api/delete_run", json={"project": "proj", "run": "run"}, headers=headers
    )
    assert deleted.status_code == 200
    assert SQLiteStorage.get_runs("proj") == []


def test_hub_outage_during_sign_in_check_fails_closed(space_client, monkeypatch):
    _fail_whoami(monkeypatch, 503)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])

    response = space_client.post(
        "/api/delete_run",
        json={"project": "proj", "run": "run"},
        headers=OWNER_COOKIE,
    )

    assert response.status_code == 500
    assert SQLiteStorage.get_runs("proj") == ["run"]


def test_local_mode_ignores_bearer_token_for_run_mutations(space_client, monkeypatch):
    monkeypatch.delenv("SYSTEM")
    monkeypatch.setattr(server, "check_hf_token_has_write_access", lambda token: None)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])

    assert _mutation_status(space_client, headers=WRITE_BEARER) == {
        "spaces": False,
        "allowed": False,
        "auth": "none",
    }
    denied = space_client.post(
        "/api/delete_run", json={"project": "proj", "run": "run"}, headers=WRITE_BEARER
    )
    assert denied.status_code == 400
    assert SQLiteStorage.get_runs("proj") == ["run"]


def test_json_content_type_guard_applies_with_bearer_and_cookie(
    space_client, monkeypatch
):
    monkeypatch.setattr(server, "check_hf_token_has_write_access", lambda token: None)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])

    response = space_client.post(
        "/api/delete_run",
        content='{"project": "proj", "run": "run"}',
        headers={**WRITE_BEARER, **OWNER_COOKIE, "Content-Type": "text/plain"},
    )

    assert response.status_code == 415
    assert SQLiteStorage.get_runs("proj") == ["run"]


def _fail_bearer_check(monkeypatch, status_code=503):
    calls = []

    def auth_check(*args, **kwargs):
        calls.append(kwargs.get("token"))
        raise _hub_error(status_code)

    monkeypatch.setattr(server.HfApi, "auth_check", auth_check)
    server.check_hf_token_has_write_access.cache_clear()
    return calls


def _fail_any_hub_call(monkeypatch):
    calls = []

    def unexpected(*args, **kwargs):
        calls.append(args)
        raise _hub_error(503)

    monkeypatch.setattr(server.HfApi, "auth_check", unexpected)
    monkeypatch.setattr(server.HfApi, "whoami", unexpected)
    server.check_hf_token_has_write_access.cache_clear()
    return calls


def _delete_run(client, headers):
    return client.post(
        "/api/delete_run", json={"project": "proj", "run": "run"}, headers=headers
    )


def test_valid_write_token_is_accepted_while_bearer_hub_check_errors(
    space_client, monkeypatch
):
    hub_calls = _fail_bearer_check(monkeypatch)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])
    headers = {**WRITE_BEARER, "X-Trackio-Write-Token": server.write_token}

    assert _mutation_status(space_client, headers=headers) == {
        "spaces": True,
        "allowed": True,
        "auth": "write_token",
    }
    deleted = _delete_run(space_client, headers)

    assert deleted.status_code == 200
    assert SQLiteStorage.get_runs("proj") == []
    assert hub_calls == []


@pytest.mark.parametrize(
    "extra_headers", [{}, WRITE_BEARER, OWNER_COOKIE, {**WRITE_BEARER, **OWNER_COOKIE}]
)
def test_valid_write_token_is_accepted_without_a_hub_call(
    space_client, monkeypatch, extra_headers
):
    hub_calls = _fail_any_hub_call(monkeypatch)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])
    headers = {**extra_headers, "X-Trackio-Write-Token": server.write_token}

    assert _mutation_status(space_client, headers=headers)["auth"] == "write_token"
    deleted = _delete_run(space_client, headers)

    assert deleted.status_code == 200
    assert SQLiteStorage.get_runs("proj") == []
    assert hub_calls == []


@pytest.mark.parametrize(
    "write_token_headers",
    [{}, {"X-Trackio-Write-Token": "wrong"}, {"X-Trackio-Write-Token": ""}],
)
@pytest.mark.parametrize("hub_headers", [WRITE_BEARER, OWNER_COOKIE])
def test_hub_error_fails_closed_without_a_valid_write_token(
    space_client, monkeypatch, write_token_headers, hub_headers
):
    hub_calls = _fail_any_hub_call(monkeypatch)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])
    headers = {**hub_headers, **write_token_headers}

    status = space_client.post("/api/get_run_mutation_status", json={}, headers=headers)
    denied = _delete_run(space_client, headers)

    assert status.status_code == 500
    assert denied.status_code == 500
    assert SQLiteStorage.get_runs("proj") == ["run"]
    assert len(hub_calls) == 2


def test_invalid_write_token_alone_is_rejected(space_client, monkeypatch):
    hub_calls = _fail_any_hub_call(monkeypatch)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])
    headers = {"X-Trackio-Write-Token": "wrong"}

    assert _mutation_status(space_client, headers=headers) == {
        "spaces": True,
        "allowed": False,
        "auth": "none",
    }
    denied = _delete_run(space_client, headers)

    assert denied.status_code == 400
    assert SQLiteStorage.get_runs("proj") == ["run"]
    assert hub_calls == []


def test_bearer_with_write_access_is_checked_against_the_hub_without_a_write_token(
    space_client, monkeypatch
):
    seen = []

    def auth_check(repo_id, **kwargs):
        seen.append((repo_id, kwargs.get("token"), kwargs.get("write")))

    monkeypatch.setattr(server.HfApi, "auth_check", auth_check)
    server.check_hf_token_has_write_access.cache_clear()
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])

    deleted = _delete_run(space_client, WRITE_BEARER)

    assert deleted.status_code == 200
    assert SQLiteStorage.get_runs("proj") == []
    assert seen == [("owner/demo", "hf_write", True)]
    server.check_hf_token_has_write_access.cache_clear()


def test_json_content_type_guard_applies_to_a_write_token_cookie(
    space_client, monkeypatch
):
    hub_calls = _fail_any_hub_call(monkeypatch)
    SQLiteStorage.bulk_log("proj", "run", [{"loss": 1.0}], steps=[0])

    response = space_client.post(
        "/api/delete_run",
        content='{"project": "proj", "run": "run"}',
        headers={
            "Cookie": f"trackio_write_token={server.write_token}",
            "Content-Type": "text/plain",
        },
    )

    assert response.status_code == 415
    assert SQLiteStorage.get_runs("proj") == ["run"]
    assert hub_calls == []
