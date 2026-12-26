from datetime import UTC, datetime

import pytest

from core.app import _qq_console_state


@pytest.mark.parametrize('heartbeat,startup,active,enabled,expected', [
    ({'online': True, 'at': '2026-12-07T01:00:00+00:00'}, {}, {}, True, 'connected'),
    ({'online': True, 'at': '2026-12-07T00:00:00+00:00'}, {}, {}, True, 'disconnected'),
    ({'online': True, 'at': 'bad'}, {}, {}, True, 'disconnected'),
    ({'online': True, 'at': '2026-12-07T01:00:00'}, {}, {}, True, 'disconnected'),
    ({'online': True, 'at': '2026-12-07T01:00:00+00:00'}, {}, {}, False, 'disconnected'),
    ({}, {'state': 'login-wait', 'utc': '2026-12-07T01:00:00+00:00', 'runId': 'a'}, {'runId': 'a'}, True, 'waiting_login'),
    ({}, {'state': 'login-wait', 'utc': '2026-12-07T00:00:00+00:00', 'runId': 'a'}, {'runId': 'a'}, True, 'connecting'),
    ({}, {'state': 'login-wait', 'utc': '2026-12-07T01:00:00+00:00', 'runId': 'a'}, {'runId': 'b'}, True, 'connecting'),
    ({}, {'state': 'attached', 'utc': '2026-12-07T01:00:00+00:00', 'runId': 'a'}, {'runId': 'a'}, True, 'connecting'),
    ({'online': False, 'at': '2026-12-07T01:00:00+00:00'}, {}, {}, True, 'disconnected'),
])
def test_qq_console_state(heartbeat, startup, active, enabled, expected):
    assert _qq_console_state(heartbeat, startup, active, enabled, datetime(2026, 12, 7, 1, 0, 5, tzinfo=UTC)) == expected


def test_new_nero_run_does_not_reuse_older_online_heartbeat():
    assert _qq_console_state(
        {"online": True, "at": "2026-12-07T01:00:00+00:00"},
        {"state": "login-wait", "utc": "2026-12-07T01:00:02+00:00", "runId": "new"},
        {"runId": "new"}, now=datetime(2026, 12, 7, 1, 0, 5, tzinfo=UTC),
    ) == "waiting_login"
