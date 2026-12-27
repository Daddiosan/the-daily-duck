"""Inspect the already-published pilot using two fixed, read-only X requests."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import requests

from scripts import publish_x, x_recovery_20261226 as recovery, x_recovery_preflight
from scripts.run_x_recovery_20261226 import MANIFEST_SHA256, RECOVERY_REF, WORKFLOW_REF


POST_ID = '2137010554229100728'
INSPECT = 'INSPECT-X-PILOT-2026-12-10'


def get_json(session, auth, path, params):
    response = session.get('https://api.x.com/2/' + path, auth=auth, params=params,
                           timeout=30, allow_redirects=False)
    recovery.require(response.status_code == 200, f'X read HTTP {response.status_code}')
    payload = response.json()
    recovery.require(isinstance(payload, dict) and not payload.get('errors'), 'Partial X read')
    return payload


def compare(record, item, single, timeline):
    rows, meta = timeline.get('data', []), timeline['meta']
    recovery.require(isinstance(rows, list) and isinstance(meta, dict), 'Malformed timeline')
    recovery.require(len(rows) <= 100 and meta.get('result_count') == len(rows), 'Invalid timeline count')
    ids = [row['id'] for row in rows]
    recovery.require(len(ids) == len(set(ids)), 'Repeated timeline post IDs')
    matches = [row for row in rows if recovery.article_rows([row], item)]
    matching = matches[0] if len(matches) == 1 else {}
    pilot_rows = [row for row in rows if row['id'] == record['post_id']]
    pilot = pilot_rows[0] if pilot_rows else {}
    stored_time = record['created_at']
    timeline_time = pilot.get('created_at')
    checks = {
        'one_article_url_match': len(matches) == 1,
        'matching_article_post_id': matching.get('id') == record['post_id'],
        'matching_article_created_at_raw': matching.get('created_at') == stored_time,
        'saved_issue_date': record['issue_date'] == item['issue_date'],
        'saved_article_url': record['article_url'] == item['article_url'],
        'saved_card_hash': record['card_sha256'] == item['card']['sha256'],
    }
    direct_checks = {
        'post_id': single['id'] == record['post_id'],
        'author': single['author_id'] == recovery.ACCOUNT,
        'article_url': bool(recovery.article_rows([single], item)),
        'text': recovery.normalized_post_text(single) == item['post_text'],
        'same_single_media_key': single.get('attachments', {}).get('media_keys') == [record['media_key']],
        'same_creation_instant': recovery.timestamp(single['created_at']) == recovery.timestamp(stored_time),
    }
    return {
        'post_id': record['post_id'], 'timeline_complete': not meta.get('next_token'),
        'timeline_count': len(rows), 'pilot_id_in_timeline': bool(pilot),
        'matching_article_ids': [row['id'] for row in matches],
        'cross_check_conditions': checks, 'direct_conditions': direct_checks,
        'timestamps': {'stored': stored_time, 'direct': single['created_at'], 'timeline': timeline_time,
                       'same_timeline_instant': (recovery.timestamp(timeline_time) == recovery.timestamp(stored_time)
                                                 if timeline_time is not None else None)},
        'pilot_timeline_urls': [{key: entity[key] for key in ('url', 'expanded_url', 'unwound_url', 'display_url')
                                 if key in entity} for entity in pilot.get('entities', {}).get('urls', [])],
    }


def main():
    env = os.environ
    recovery.require(env.get('GITHUB_REF') == RECOVERY_REF and env.get('GITHUB_WORKFLOW_REF') == WORKFLOW_REF and
                     env.get('RECOVERY_CONFIRMATION') == INSPECT, 'Unexpected diagnostic invocation')
    recovery.runtime_guard(env)
    raw = Path('automation_images/x_recovery_20261226/validation.json').read_bytes()
    recovery.require(recovery.digest(raw) == MANIFEST_SHA256, 'Prepared manifest mismatch')
    item = json.loads(raw)['issues'][0]
    recovery.require(item['issue_date'] == recovery.DATES[0], 'Unexpected pilot date')
    store = recovery.GitHubState()
    state = store.load()
    recovery.require(state.get('account_id') == recovery.ACCOUNT and state.get('manifest_sha256') == MANIFEST_SHA256,
                     'Incorrect stored account or manifest')
    record = state['records'][recovery.DATES[0]]
    recovery.require(record['state'] == 'X_VERIFIED' and record['post_id'] == POST_ID, 'Unexpected saved pilot')
    auth = publish_x.oauth()
    with requests.Session() as session:
        single = get_json(session, auth, f'tweets/{POST_ID}',
                          {'tweet.fields': 'created_at,entities,author_id,attachments'})
        timeline = get_json(session, auth, f'users/{recovery.ACCOUNT}/tweets',
                            {'tweet.fields': 'created_at,entities', 'max_results': 100,
                             'start_time': x_recovery_preflight.START})
    report = compare(record, item, single['data'], timeline)
    report.update(state_sha=store.sha, observed_at=datetime.now(timezone.utc).isoformat(), x_gets=2)
    print('PILOT_READ_ONLY_EVIDENCE ' + json.dumps(report, ensure_ascii=False, separators=(',', ':')))


if __name__ == '__main__':
    main()
