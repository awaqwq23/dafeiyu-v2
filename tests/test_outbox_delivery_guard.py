import asyncio
from pathlib import Path
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from core.db import timestamp
from test_api import client
from bridges.astrbot_plugin import main as bridge


def test_delivery_rechecks_cancel_pause_silent_and_preserves_reminders(client):
    db = client.app.state.db
    client.app.state.config.save_config({"platforms":{"qq":{"mode":"auto"}}})
    item = db.insert("outbox", platform="qq", target_id="12345", session_type="private", reason="sensor_share", bubbles_json=["hello"])
    route = f"/api/v1/outbox/{item}/deliverable"
    assert client.get(route).json() == {"deliverable":True}
    db.set_state("outreach_pause:qq:12345", {"indefinite":True})
    assert not client.get(route).json()["deliverable"]
    db.set_state("outreach_pause:qq:12345", {})
    db.set_state("silent", True)
    assert not client.get(route).json()["deliverable"]
    db.update("outbox", item, reason="reminder")
    assert client.get(route).json()["deliverable"]
    db.update("outbox", item, status="cancelled")
    assert not client.get(route).json()["deliverable"]
    db.update("outbox", item, status="pending", platform="qzone")
    assert not client.get(route).json()["deliverable"]


def test_delivery_checks_followup_due_and_local_day(client):
    db = client.app.state.db
    client.app.state.config.save_config({"platforms":{"qq":{"mode":"auto"}}})
    now = datetime.now(UTC)
    item = db.insert("outbox", platform="qq", target_id="12345", session_type="private", reason="followup", bubbles_json=["hello"])
    followup = db.insert("followups", platform="qq", target_entity_id="12345", topic="test", status="completed", outbox_id=item, due_after=timestamp(now+timedelta(hours=1)), context_hint={"event_at":timestamp(now)})
    route = f"/api/v1/outbox/{item}/deliverable"
    assert not client.get(route).json()["deliverable"]
    db.update("followups", followup, due_after=timestamp(now-timedelta(minutes=1)))
    assert client.get(route).json()["deliverable"]
    db.update("followups", followup, due_after=timestamp(now-timedelta(days=2)))
    assert not client.get(route).json()["deliverable"]


def test_pacer_checks_withdrawal_after_wait_before_each_bubble():
    ticks = [0.0]
    action = AsyncMock()
    check = AsyncMock(side_effect=[True, False])
    async def sleep(seconds):
        ticks[0] += seconds
    async def exercise():
        pacer = bridge.GlobalOutboundPacer(10, 0, clock=lambda:ticks[0], sleep=sleep)
        await pacer.send(bridge.send_before_expiry, action, "first", deliverable=check)
        with pytest.raises(bridge.OutboxWithdrawn):
            await pacer.send(bridge.send_before_expiry, action, "second", deliverable=check)
    asyncio.run(exercise())
    assert action.await_count == 1 and check.await_count == 2 and ticks[0] == 10


@pytest.mark.parametrize("initially_allowed", [True, False])
def test_cached_batch_withdrawal_does_not_ack_success(monkeypatch, initially_allowed):
    import logging
    import runpy
    import sys
    from types import SimpleNamespace
    def decorator(*args, **kwargs):
        return lambda value:value
    class Star:
        def __init__(self, context): self.context = context
    modules = {
        "astrbot":SimpleNamespace(),
        "astrbot.api":SimpleNamespace(logger=logging.getLogger(__name__)),
        "astrbot.api.event":SimpleNamespace(AstrMessageEvent=object,MessageChain=object,
            filter=SimpleNamespace(event_message_type=decorator,EventMessageType=SimpleNamespace(ALL=0))),
        "astrbot.api.message_components":SimpleNamespace(At=object,Image=object,Record=object),
        "astrbot.api.star":SimpleNamespace(Star=Star,register=decorator)}
    for name, module in modules.items(): monkeypatch.setitem(sys.modules,name,module)
    loaded = runpy.run_path(str(Path(__file__).parents[1]/"bridges/astrbot_plugin/main.py"))
    action = AsyncMock()
    adapter = SimpleNamespace(bot=SimpleNamespace(call_action=action),client_self_id="999")
    worker = loaded["DafeiyuBridge"](SimpleNamespace(get_platform_inst=lambda _:adapter),{})
    cancelled = [not initially_allowed]
    calls = []
    async def request(method,path,**kwargs):
        calls.append((method,path,kwargs))
        if path == "outbox/pending":
            return {"items":[dict(id=1,platform="qq",reason="sensor_share",target_id="12345",session_type="private",bubbles=["first","second"])] if kwargs['params']['platform'] == "qq" else []}
        if path.endswith("/deliverable"): return {"deliverable":not cancelled[0]}
        return {}
    async def sleep(seconds):
        cancelled[0] = True
        ticks[0] += seconds
    ticks = [0.0]
    worker.pacer = loaded["GlobalOutboundPacer"](10,0,clock=lambda:ticks[0],sleep=sleep)
    worker.request = request
    asyncio.run(worker.deliver_outbox())
    assert action.await_count == int(initially_allowed)
    assert len([c for c in calls if c[1].endswith('/deliverable')]) == (2 if initially_allowed else 1)
    acks = [c for c in calls if c[1].endswith('/ack')]
    assert len(acks) == int(initially_allowed)
    if initially_allowed:
        assert acks[0][2]["json"]["ok"] is False
        assert "partially delivered" in acks[0][2]["json"]["error"]
    assert not worker.outbox_results


def test_unresolved_private_updates_defer_followup_without_consuming(client, monkeypatch):
    db = client.app.state.db
    client.app.state.config.save_config({"platforms":{"qq":{"mode":"auto"}}})
    item = db.insert("outbox", platform="qq", target_id="12345", session_type="private", reason="followup", bubbles_json=["old question"])
    monkeypatch.setattr("core.private_memory.memory_updates_pending", lambda db,platform,entity: True)
    assert not client.get(f"/api/v1/outbox/{item}/deliverable").json()["deliverable"]
    assert db.get("outbox",item)["status"] == "pending"


def test_legacy_followup_without_link_or_with_plain_hint_can_deliver(client):
    db = client.app.state.db
    client.app.state.config.save_config({"platforms":{"qq":{"mode":"auto"}}})
    item = db.insert("outbox", platform="qq", target_id="12345", session_type="private", reason="followup", bubbles_json=["legacy question"])
    route = f"/api/v1/outbox/{item}/deliverable"
    assert client.get(route).json()["deliverable"]
    db.insert("followups", platform="qq", target_entity_id="12345", topic="old", status="completed", outbox_id=item, due_after=timestamp(datetime.now(UTC)-timedelta(minutes=1)), context_hint="普通中文旧提示")
    assert client.get(route).json()["deliverable"]
    db.set_state("outreach_pause:qq:12345", {"indefinite":True})
    assert not client.get(route).json()["deliverable"]


def test_partial_delivery_failure_preserves_cancelled_and_finishes_pending(client):
    db = client.app.state.db
    for state in ("pending", "cancelled"):
        item = db.insert("outbox",platform="qq",target_id="12345",session_type="private",reason="sensor_share",status=state,bubbles_json=["first","second"])
        client.post(f"/api/v1/outbox/{item}/ack",json={"ok":False,"error":"automatic message partially delivered; remaining bubbles withdrawn"}).raise_for_status()
        assert db.get("outbox",item)["status"] == ("failed" if state == "pending" else "cancelled")
