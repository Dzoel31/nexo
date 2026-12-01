import asyncio
import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cogs import webhook_deploy
from tests.test_github_webhook_routing import _push_payload
from utils import gateway_server as gateway


class ASGIClient:
    """Drive real ASGI requests without an optional HTTP client dependency."""

    def __init__(self, app):
        self.app = app

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def post(self, path, *, content, headers):
        headers = {key.lower(): value for key, value in headers.items()}
        if isinstance(content, bytes):
            headers["content-length"] = str(len(content))

            async def chunks():
                yield content

            stream = chunks().__aiter__()
        else:
            stream = content.__aiter__()
        messages = []
        complete = asyncio.Event()
        ended = False

        async def receive():
            nonlocal ended
            if ended:
                await complete.wait()
                return {"type": "http.disconnect"}
            try:
                return {
                    "type": "http.request",
                    "body": await anext(stream),
                    "more_body": True,
                }
            except StopAsyncIteration:
                ended = True
                return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body" and not message.get(
                "more_body", False
            ):
                complete.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (key.encode(), value.encode()) for key, value in headers.items()
            ],
            "server": ("audit", 80),
            "client": ("127.0.0.1", 1),
        }
        try:
            await self.app(scope, receive, send)
        except Exception:
            if not messages or messages[0].get("status", 0) < 500:
                raise
        body = b"".join(message.get("body", b"") for message in messages)
        return SimpleNamespace(
            status_code=messages[0]["status"], json=lambda: json.loads(body)
        )


@pytest.fixture
async def gateway_boundary(monkeypatch, tmp_path):
    monkeypatch.setattr(gateway.settings, "GITHUB_SECRET", "audit-secret")
    monkeypatch.setattr(gateway.settings, "GITHUB_WEBHOOK_MAX_BODY_BYTES", 8192)
    monkeypatch.setattr(gateway.settings, "WEBHOOK_RELEASE_NOTES_CHANNEL_ID", 333)
    monkeypatch.setattr(gateway.settings, "WEBHOOK_DEVLOGS_CHANNEL_ID", 222)
    monkeypatch.setattr(gateway.settings, "WEBHOOK_DEVLOGS_CHANNEL", "")
    route = {"discord_channel_id": 111, "discord_role_id": 654, "mention_mode": "role"}
    monkeypatch.setattr(
        gateway,
        "load_projects_config",
        lambda: {"org/project": route, "ksm-aiot-upnvj/nexo": route},
    )
    monkeypatch.setattr(
        gateway, "save_webhook_payload", lambda *_: tmp_path / "payload.json"
    )
    monkeypatch.setattr(gateway, "_bot", SimpleNamespace(get_cog=lambda _: object()))
    claim, enqueue, finish = (
        AsyncMock(return_value=True),
        AsyncMock(return_value=1),
        AsyncMock(),
    )
    monkeypatch.setattr(gateway, "claim_delivery", claim)
    monkeypatch.setattr(gateway, "enqueue_webhook_jobs", enqueue)
    monkeypatch.setattr(gateway, "finish_delivery", finish)
    async with ASGIClient(gateway.app) as client:

        def headers(body, delivery="delivery-audit", event="push"):
            digest = hmac.new(b"audit-secret", body, hashlib.sha256).hexdigest()
            return {
                "X-GitHub-Event": event,
                "X-GitHub-Delivery": delivery,
                "X-Hub-Signature-256": "sha256=" + digest,
            }

        yield SimpleNamespace(
            client=client,
            headers=headers,
            claim=claim,
            enqueue=enqueue,
            finish=finish,
            route=route,
        )


@pytest.mark.asyncio
async def test_signed_webhook_persists_outbox_before_success(gateway_boundary):
    env = gateway_boundary
    body = json.dumps(_push_payload("org/project")).encode()
    response = await env.client.post(
        "/nexo/webhook", content=body, headers=env.headers(body)
    )
    assert response.status_code == 200
    assert response.json()["status"] == "queued"
    env.enqueue.assert_awaited_once()
    delivery, jobs = env.enqueue.await_args.args
    assert delivery == "delivery-audit" and len(jobs) == 1
    assert jobs[0]["payload"]["target_channel_id"] == 111


@pytest.mark.asyncio
@pytest.mark.parametrize("signature", [None, "sha256=invalid"])
async def test_invalid_signature_cannot_claim_or_enqueue(gateway_boundary, signature):
    env = gateway_boundary
    body = b"{}"
    headers = env.headers(body)
    if signature is None:
        headers.pop("X-Hub-Signature-256")
    else:
        headers["X-Hub-Signature-256"] = signature
    response = await env.client.post("/nexo/webhook", content=body, headers=headers)
    assert response.status_code == 401
    env.claim.assert_not_awaited()
    env.enqueue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["", "x" * 129])
async def test_invalid_delivery_header_is_rejected(gateway_boundary, delivery):
    env = gateway_boundary
    response = await env.client.post(
        "/nexo/webhook", content=b"{}", headers=env.headers(b"{}", delivery=delivery)
    )
    assert response.status_code == 400
    env.claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_server_secret_fails_before_claim(gateway_boundary, monkeypatch):
    env = gateway_boundary
    monkeypatch.setattr(gateway.settings, "GITHUB_SECRET", "")
    response = await env.client.post(
        "/nexo/webhook", content=b"{}", headers=env.headers(b"{}")
    )
    assert response.status_code == 500
    env.claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_signed_malformed_json_is_rejected(gateway_boundary):
    env = gateway_boundary
    response = await env.client.post(
        "/nexo/webhook", content=b"{bad", headers=env.headers(b"{bad")
    )
    assert response.status_code == 400
    env.claim.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("over_limit", [False, True])
async def test_body_exact_limit_and_one_byte_over(
    gateway_boundary, monkeypatch, streaming, over_limit
):
    env = gateway_boundary
    body = json.dumps(_push_payload("org/project")).encode()
    monkeypatch.setattr(gateway.settings, "GITHUB_WEBHOOK_MAX_BODY_BYTES", len(body))
    sent = body + (b" " if over_limit else b"")

    async def chunks():
        yield sent[:10]
        yield sent[10:]

    response = await env.client.post(
        "/nexo/webhook",
        content=chunks() if streaming else sent,
        headers=env.headers(sent),
    )
    assert response.status_code == (413 if over_limit else 200)
    if over_limit:
        env.claim.assert_not_awaited()
        env.enqueue.assert_not_awaited()
    else:
        assert response.json()["status"] == "queued"


@pytest.mark.asyncio
async def test_enqueue_failure_does_not_acknowledge_success(gateway_boundary):
    env = gateway_boundary
    body = json.dumps(_push_payload("org/project")).encode()
    env.enqueue.side_effect = RuntimeError("fake storage unavailable")
    response = await env.client.post(
        "/nexo/webhook", content=body, headers=env.headers(body)
    )
    assert response.status_code >= 500
    env.finish.assert_awaited_once_with("delivery-audit", error=True)


@pytest.mark.asyncio
async def test_concurrent_delivery_and_replay_enqueue_once(gateway_boundary):
    env = gateway_boundary
    entered, release = asyncio.Event(), asyncio.Event()
    claimed = set()

    async def claim(delivery, event):
        if delivery in claimed:
            return False
        claimed.add(delivery)
        entered.set()
        await release.wait()
        return True

    env.claim.side_effect = claim
    body = json.dumps(_push_payload("org/project")).encode()

    async def post():
        return await env.client.post(
            "/nexo/webhook", content=body, headers=env.headers(body)
        )

    first = asyncio.create_task(post())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        duplicate = await asyncio.wait_for(post(), 3)
        assert duplicate.json()["status"] == "duplicate_ignored"
        env.enqueue.assert_not_awaited()
    finally:
        release.set()
        original = await asyncio.wait_for(first, 3)
    assert original.json()["status"] == "queued"
    replay = await post()
    assert replay.json()["status"] == "duplicate_ignored"
    env.enqueue.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "destination"), [("released", 333), ("prereleased", 111)]
)
async def test_release_destination_uses_production_routing(
    gateway_boundary, action, destination
):
    data = json.loads(
        (Path(__file__).parent / "fixtures/release_payload.json").read_text(
            encoding="utf-8"
        )
    )
    data["action"] = action
    jobs = []
    await gateway._process_verified_webhook("release", "release-audit", data, jobs)
    assert len(jobs) == 1
    assert jobs[0]["payload"]["target_channel_id"] == destination


@pytest.mark.asyncio
async def test_unconfigured_release_has_no_fallback_job(gateway_boundary, monkeypatch):
    monkeypatch.setattr(gateway, "load_projects_config", dict)
    data = json.loads(
        (Path(__file__).parent / "fixtures/release_payload.json").read_text(
            encoding="utf-8"
        )
    )
    jobs = []
    await gateway._process_verified_webhook("release", "release-audit", data, jobs)
    assert jobs == []


class FakeResponse:
    status = 204

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "allowed"),
    [("none", {"parse": []}), ("role", {"parse": [], "roles": ["654"]})],
)
async def test_discord_http_payload_strips_internal_metadata(
    gateway_boundary, monkeypatch, mode, allowed
):
    captured = []

    class FakeSession(FakeResponse):
        def post(self, url, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse()

    monkeypatch.setattr(webhook_deploy.aiohttp, "ClientSession", FakeSession)
    monkeypatch.setattr(
        gateway.settings, "WEBHOOK_DEVLOGS_CHANNEL", "https://discord.invalid/webhook"
    )
    cog = webhook_deploy.WebhookDeployCog(SimpleNamespace(get_channel=lambda _: None))
    await cog.send_discord_notification(
        {
            "content": "<@&654> updated",
            "_nexo_mention_mode": mode,
            "_nexo_mention_role_id": 654,
        }
    )
    assert len(captured) == 1
    assert captured[0]["allowed_mentions"] == allowed
    assert not any(key.startswith("_nexo_") for key in captured[0])


@pytest.mark.asyncio
async def test_mirror_removes_project_mention_and_metadata(gateway_boundary):
    payload = {
        "content": "<@&654> updated",
        "_nexo_mention_mode": "role",
        "_nexo_mention_role_id": 654,
    }
    mirror = gateway._without_route_mentions(payload)
    assert mirror == {"content": "updated"}
    assert payload["content"] == "<@&654> updated"


@pytest.mark.asyncio
async def test_successful_workflow_routes_project_and_clean_devlogs_mirror(
    gateway_boundary,
):
    env = gateway_boundary
    env.route.update(
        deployment_mode="github_actions_status", deployment_workflows=["Deploy"]
    )
    data = _push_payload("org/project")
    data.update(
        action="completed",
        workflow_run={
            "id": 1,
            "name": "Deploy",
            "head_branch": "main",
            "head_sha": "a" * 40,
            "path": ".github/workflows/deploy.yml",
            "display_title": "Deploy",
            "run_number": 1,
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "html_url": "https://github.com/org/project/actions/runs/1",
            "created_at": "2026-12-01T00:00:00Z",
            "updated_at": "2026-12-01T00:01:00Z",
            "triggering_actor": data["sender"],
        },
    )
    jobs = []
    await gateway._process_verified_webhook(
        "workflow_run", "workflow-audit", data, jobs
    )
    assert [job["payload"]["target_channel_id"] for job in jobs] == [111, 222]
    assert all(job["job_type"] == "discord_notification" for job in jobs)
    project, mirror = [job["payload"] for job in jobs]
    assert project["mention_mode"] == "role"
    assert mirror["mention_role_id"] is None
    assert "<@&654>" not in mirror["message"]["content"]
    assert not any(key.startswith("_nexo_") for key in mirror["message"])


@pytest.mark.asyncio
async def test_successful_portainer_not_retried_when_mirror_fails(
    gateway_boundary, monkeypatch
):
    requests = []

    class FakeSession(FakeResponse):
        def post(self, url, **kwargs):
            requests.append(url)
            return FakeResponse()

    monkeypatch.setattr(webhook_deploy.aiohttp, "ClientSession", FakeSession)
    cog = webhook_deploy.WebhookDeployCog(SimpleNamespace())
    cog.send_discord_notification = AsyncMock(
        side_effect=[None, None, RuntimeError("mirror offline")]
    )
    await cog.trigger_portainer_webhook(
        "http://portainer.invalid/deploy",
        "org/service",
        target_channel_id=111,
        announcement_payload={"content": "release"},
        notify_start=False,
        raise_on_failure=True,
    )
    assert requests == ["http://portainer.invalid/deploy"]
    assert cog.send_discord_notification.await_count == 3


@pytest.mark.asyncio
async def test_terminal_deployment_failure_notifies_project_and_devlogs(
    gateway_boundary, monkeypatch
):
    job = {
        "id": "job-test",
        "job_type": "portainer_deployment",
        "attempt_count": 5,
        "payload": {"repo_key": "org/service", "target_channel_id": 111},
    }
    cog = SimpleNamespace(
        trigger_docker_compose=AsyncMock(
            side_effect=TimeoutError("fake Portainer timeout")
        ),
        send_discord_notification=AsyncMock(),
    )
    bot = SimpleNamespace(
        wait_until_ready=AsyncMock(),
        get_cog=lambda _: cog,
        get_channel=lambda _: object(),
    )
    monkeypatch.setattr(
        gateway,
        "claim_next_webhook_job",
        AsyncMock(side_effect=[job, asyncio.CancelledError()]),
    )
    retry, completed = AsyncMock(return_value=True), AsyncMock()
    monkeypatch.setattr(gateway, "fail_or_retry_webhook_job", retry)
    monkeypatch.setattr(gateway, "complete_webhook_job", completed)
    monkeypatch.setattr(
        gateway, "get_webhook_outbox_counts", AsyncMock(return_value={})
    )
    with pytest.raises(asyncio.CancelledError):
        await gateway.run_webhook_outbox_worker(bot)
    assert isinstance(retry.await_args.args[1], TimeoutError)
    completed.assert_not_awaited()
    assert [
        call.kwargs["target_channel_id"]
        for call in cog.send_discord_notification.await_args_list
    ] == [111, 222]
