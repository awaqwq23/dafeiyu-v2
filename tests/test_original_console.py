import json
from types import SimpleNamespace

import pytest
from core.db import timestamp
from sensors.original_posts import OriginalPosts, PLATFORMS
from test_core import config, db
from test_api import client


def posts(db, config, **status):
    return OriginalPosts(SimpleNamespace(db=db, settings=config.settings,
        accounts=SimpleNamespace(get_all_status=lambda: status)))


def test_empty_four_platforms_are_read_only(db, config):
    before = db.query('SELECT * FROM kv_state')
    result = posts(db, config).console_status()
    assert {i['platform'] for i in result['items']} == set(PLATFORMS)
    assert all(i['last_success'] is None and i['latest_status'] == 'empty' and i['next_at'] is None for i in result['items'])
    assert db.query('SELECT * FROM kv_state') == before


@pytest.mark.parametrize('platform', PLATFORMS)
def test_success_requires_receipt_and_excludes_secrets(db, config, platform):
    service = posts(db, config)
    first = db.add_draft(platform, 'private content', action_type='original_post')
    db.update_draft(first, status='published', published_at=timestamp(), result={'tid' if platform == 'qzone' else 'receipt_id':'123', 'qq':'123456', 'cookie':'secret-cookie'})
    second = db.add_draft(platform, 'new private content', action_type='original_post')
    db.update_draft(second, status='uncertain', result={'ok':True, 'error':'token=private-secret'})
    item = next(i for i in service.console_status()['items'] if i['platform'] == platform)
    assert item['last_success']['url'].startswith('https://')
    assert item['latest_status'] == 'uncertain'
    assert '核对' in item['operation']
    raw = json.dumps(service.console_status(), ensure_ascii=False)
    assert 'private' not in raw and 'cookie' not in raw
    db.update_draft(first, result={'ok':True})
    assert next(i for i in service.console_status()['items'] if i['platform'] == platform)['last_success'] is None


def test_qzone_queue_uses_outbox_and_login_action(db, config):
    draft = db.add_draft('qzone', 'secret', action_type='original_post')
    result = db.queue_qzone(draft, 'secret', '12345')
    service = posts(db, config, qq={'logged_in':False})
    item = service.console_status()['items'][0]
    assert item['latest_status'] == 'queued' and item['last_success'] is None
    assert '登录' in item['operation']
    db.update('outbox', result['outbox_id'], status='dispatching')
    assert service.console_status()['items'][0]['latest_status'] == 'sending'
    db.update('outbox', result['outbox_id'], status='failed')
    assert service.console_status()['items'][0]['latest_status'] == 'failed'


def test_console_endpoint_auth_and_four_platforms(client):
    route = "/api/v1/console/original-posts"
    response = client.get(route)
    assert response.status_code == 200
    assert len(response.json()["items"]) == 4
    client.app.state.config.save_config({"server": {"auth_token": "test-token"}})
    assert client.get(route).status_code == 401
    assert client.get(route, headers={"X-Dafeiyu-Token":"test-token"}).status_code == 200


def test_console_uses_existing_date_helper_and_refreshes_publishing():
    from pathlib import Path
    page = (Path(__file__).parents[1] / "console" / "index.html").read_text(encoding="utf-8")
    assert 'publishing:() => [loadPublishing(),loadOriginalPosts()]' in page
    assert 'if (tab === "publishing") loadOriginalPosts()' in page
    assert 'date(item.next_at)' in page and 'fmt(' not in page


def test_qzone_pending_cooldown_keeps_independent_originals(client):
    from datetime import UTC, datetime, timedelta
    db = client.app.state.db
    client.app.state.config.save_config({"platforms":{"qzone":{"mode":"auto"}}})
    regular = db.add_draft("qzone", "manual")
    regular_out = db.queue_qzone(regular, "manual", "12345")
    db.set_state("qq_heartbeat", {"bot_qq":"123456", "online":False})
    original = db.add_draft("qzone", "original", action_type="original_post")
    original_out = db.queue_qzone(original, "original", "12345", scheduled_original=True, ugc_right=4)
    db.set_state("next_social_write_at", timestamp(datetime.now(UTC) + timedelta(hours=48)))
    items = client.get("/api/v1/outbox/pending?platform=qzone&limit=1").json()["items"]
    assert [item["id"] for item in items] == [original_out["outbox_id"]]
    assert client.post(f"/api/v1/outbox/{regular_out['outbox_id']}/claim").json()["ok"] is False
    assert client.post(f"/api/v1/outbox/{original_out['outbox_id']}/claim").json()["ok"] is True
    assert client.get("/api/v1/console/original-posts").json()["items"][0]["last_success"] is None
    client.post(f"/api/v1/outbox/{original_out['outbox_id']}/ack", json={"ok":True,"receipt_id":"receipt_123"}).raise_for_status()
    item = client.get("/api/v1/console/original-posts").json()["items"][0]
    assert item["latest_status"] == "published"
    assert item["last_success"]["url"].endswith("/mood/receipt_123")
