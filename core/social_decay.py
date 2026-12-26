"""Slow, bounded cooling after delivered private outreach goes unanswered."""
import json
from datetime import UTC, datetime

from .db import timestamp


def _profile(relation):
    value = relation.get('profile_json') or {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = {}
    return dict(value) if isinstance(value, dict) else {}


def greeting_probability(relation):
    days = _profile(relation).get('ignored_outreach', {}).get('days', 0)
    return max(.1, .9 ** days)


def apply_ignored_outreach_decay(db, now, *, owner_id=''):
    """72h grace, then one point/day, capped at 30 points per unanswered streak.

    Replies restore greeting willingness, while earned/lost affinity stays intact.
    Persist both reply and outreach watermarks so pruning cannot resurrect a streak.
    """
    now = now.astimezone(UTC)
    def instant(value):
        result = datetime.fromisoformat(value)
        return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)

    with db.transaction():
        # Three bulk reads, independent of the number of untouched acquaintances.
        outreach = {}
        for row in db.query(
            """SELECT target_id, coalesce(sent_at, created_at) AS at FROM outbox
               WHERE platform='qq' AND session_type='private' AND status='sent'
               AND reason IN ('greeting_morning', 'greeting_night', 'proactive_friend')
               AND julianday(coalesce(sent_at, created_at))<=julianday(?)
               ORDER BY julianday(coalesce(sent_at, created_at))""", (timestamp(now),)):
            outreach.setdefault(row['target_id'], []).append(row['at'])
        incoming = {row['sender_id']: row['at'] for row in db.query(
            """SELECT sender_id, created_at AS at FROM messages
               WHERE platform='qq' AND sender_id=session_id AND direction='in'
               AND coalesce(json_extract(CASE WHEN json_valid(meta_json) THEN meta_json END,
                                         '$.session_type'), 'private')='private'
               AND julianday(created_at)<=julianday(?) GROUP BY sender_id HAVING julianday(created_at)=max(julianday(created_at))""", (timestamp(now),))}
        relations = {row['entity_id']: row for row in db.query(
            """SELECT * FROM relations WHERE platform='qq' AND
               (entity_id IN (SELECT DISTINCT target_id FROM outbox WHERE platform='qq'
                 AND session_type='private' AND status='sent'
                 AND reason IN ('greeting_morning', 'greeting_night', 'proactive_friend'))
                OR json_type(CASE WHEN json_valid(profile_json) THEN profile_json END,
                             '$.ignored_outreach')='object')""")}
        for entity in outreach.keys() | relations.keys():
            relation = relations.get(entity)
            if entity == owner_id or (relation and relation['role'] == 'owner'):
                continue
            profile = _profile(relation or {})
            old = profile.get('ignored_outreach') or {}
            reply = max(filter(None, [incoming.get(entity), old.get('last_reply_at')]),
                        key=instant, default=None)
            anchors = [at for at in outreach.get(entity, []) if not reply or instant(at)>instant(reply)]
            if old.get('since') and (not reply or instant(old['since'])>instant(reply)):
                anchors.append(old['since'])
            anchor = min(anchors, key=instant, default=None)
            if not anchor and not old:
                continue
            days = min(30, max(0, int((now-instant(anchor)).total_seconds() // 86400)-3)) if anchor else 0
            previous = old.get('days', 0) if old.get('since') == anchor else 0
            delta = max(0, days-previous)
            state = {'since': anchor, 'days': max(days, previous), 'last_reply_at': reply}
            if old == state:
                continue
            profile['ignored_outreach'] = state
            if not relation:
                db.insert('relations', entity_id=entity, platform='qq', role='friend', affinity=0,
                          profile_json=profile)
                continue
            updates = {'profile_json': profile}
            if delta:
                updates['affinity'] = max(0, min(1, float(relation['affinity'] or 0)) - delta*.01)
                if 'legacy_score' in profile:
                    try:
                        profile['legacy_score'] = max(-100, min(100, float(profile['legacy_score'])) - delta)
                    except (TypeError, ValueError):
                        pass
            db.update('relations', entity, **updates)
