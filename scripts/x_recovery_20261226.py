"""December-only sequential recovery candidate. No implicit retries or billing changes.

The caller must hold the normal X workflow concurrency group. Billing is
validated before the workflow can use the saved publication state.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import html
import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

import requests
from PIL import Image
from scripts import daily_duck_operations as operations
from scripts import publish_x, x_recovery_preflight
from scripts.x_backfill_2026_10_11 import contains_cjk, operation_lock, sha256_file

REPOSITORY = 'Daddiosan/the-daily-duck'
ACCOUNT = '2086690259220471808'
STATE_FILE = 'x_recovery_20261226.json'
DATES = [(date(2026, 12, 10) + timedelta(days=i)).isoformat() for i in range(16)]
CAP = Decimal('25')
PREPAID_TIMELINE_SETTLE_SECONDS = 45


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(parsed.tzinfo is not None, 'Timezone missing')
    return parsed.astimezone(timezone.utc)


def validate_package(root: Path, expected_sha256: str):
    """Use the previously verified package, never regenerate or change approval."""
    raw = (root / 'validation.json').read_bytes()
    require(digest(raw) == expected_sha256, 'Prepared manifest changed')
    report = json.loads(raw)
    items = report['issues']
    require(report['status'] == 'OFFLINE_PREPARATION_PASS', 'Preparation not passed')
    require([v['issue_date'] for v in items] == DATES, 'Missing/reordered/duplicate date')
    for item in items:
        day = item['issue_date']
        folder = root / day
        ready_path = folder / 'ready.json'
        require(sha256_file(ready_path) == item['ready_exact_git_blob_sha256'], 'Ready changed')
        ready = json.loads(ready_path.read_text(encoding='utf-8'))
        require(ready['issue_date'] == day, 'Ready date mismatch')
        require(ready['selected_title'] == item['selected_title'], 'Title mismatch')
        require(item['article_url'] == f'https://www.thedailyduck.ai/ducks/{day}/', 'URL mismatch')
        require(not contains_cjk(item['post_text']), 'Post contains CJK')
        rebuilt = publish_x.trim_english_for_x(ready['gate_a_approved_story']['x_en'], item['article_url'])
        require(rebuilt == item['post_text'], 'Approved text mismatch')
        require(publish_x.x_weighted_length(item['post_text']) == item['weighted_length'] <= 280,
                'Weighted length mismatch')
        require(sha256_file(folder / 'approved-image.png') == item['approved_image_sha256'],
                'Approved image changed')
        card = folder / f'{day}-x-card.png'
        require(sha256_file(card) == item['card']['sha256'], 'Card changed')
        with Image.open(card) as image:
            require(image.size == (1500, 1200) and image.format == 'PNG', 'Invalid card')
        require(card.stat().st_size <= 5 * 1024 * 1024, 'Card exceeds upload limit')
    return items


def validate_billing_source(source):
    parsed = urlsplit(source['url'])
    require(parsed.scheme == 'https' and parsed.hostname in ('console.x.com', 'developer.x.com', 'docs.x.com'),
            'Official billing source required')
    validate_evidence_hash(source.get('evidence_sha256'))


def validate_evidence_hash(evidence_hash):
    require(isinstance(evidence_hash, str) and len(evidence_hash) == 64 and
            all(c in '0123456789abcdef' for c in evidence_hash), 'Billing evidence hash missing')


def validate_billing(evidence, now, *, pilot=False):
    require(evidence.get('account_id') == ACCOUNT, 'Billing account mismatch')
    require(evidence.get('auto_recharge') == 'OFF', 'Auto-recharge OFF unverified')
    require(evidence.get('confirmed_by') == 'Daddiosan', 'Human billing confirmation missing')
    require(bool(evidence.get('human_confirmation_reference')), 'Human evidence reference missing')
    require(evidence.get('credit_purchase_authorized') is False, 'Purchases forbidden')
    age = now - timestamp(evidence['verified_at'])
    require(timedelta(0) <= age <= timedelta(hours=24), 'Billing confirmation stale')
    measurement = evidence.get('pilot_measurement')
    continuation = evidence.get('prepaid_continuation')
    if continuation is not None:
        require(not pilot and isinstance(continuation, dict), 'Prepaid continuation cannot start a pilot')
        require(measurement is None and evidence.get('pilot_upload_cap') is None and
                evidence.get('upload_unit_price_usd') is None and evidence.get('pilot_readback') is None,
                'Prepaid continuation cannot claim a price, cap or measured debit')
        validate_evidence_hash(continuation.get('owner_confirmation_sha256'))
        # Only known charges are reserved locally in this mode. X draws
        # unmeasured upload charges from the owner's prepaid credits.
        return None
    if measurement is not None:
        require(pilot and isinstance(measurement, dict), 'Unpriced measurement is only allowed in a pilot')
        require(evidence.get('upload_unit_price_usd') is None and evidence.get('pilot_upload_cap') is None,
                'Unpriced measurement cannot claim an upload charge or ceiling')
        require(measurement.get('issue_date') == DATES[0] and
                type(measurement.get('max_uploads')) is int and measurement['max_uploads'] == 1 and
                type(measurement.get('max_posts')) is int and measurement['max_posts'] == 1 and
                measurement.get('confirmed_prepaid_balance_usd') == '25' and
                measurement.get('upload_upper_bound_guaranteed') is False,
                'Unpriced pilot scope or consent mismatch')
        validate_evidence_hash(measurement.get('owner_confirmation_sha256'))
        # No provider-side reservation or zero-price claim. Only this one attempt
        # may use the confirmed prepaid balance without a known upload ceiling.
        return None
    validate_billing_source(evidence['auto_recharge_source'])
    amount = evidence.get('upload_unit_price_usd')
    if amount is not None:
        validate_billing_source(evidence['upload_price_source'])
    else:
        cap = evidence.get('pilot_upload_cap')
        require(pilot and isinstance(cap, dict), 'Official upload price required outside a capped pilot')
        require(cap.get('issue_date') == DATES[0] and type(cap.get('max_uploads')) is int and cap['max_uploads'] == 1,
                'Upload ceiling must be scoped to one upload for the first issue')
        require(cap.get('endpoint') == 'POST /2/media/upload' and cap.get('currency') == 'USD' and
                cap.get('account_id') == ACCOUNT, 'Upload ceiling scope mismatch')
        require(cap.get('basis') == 'provider_guaranteed_all_in_per_request_maximum',
                'A provider-guaranteed upload ceiling is required')
        cap_age = now - timestamp(cap['verified_at'])
        require(timedelta(0) <= cap_age <= timedelta(hours=24), 'Upload ceiling evidence stale')
        validate_billing_source(cap['source'])
        amount = cap.get('amount_usd')
    try:
        ceiling = Decimal(str(amount))
    except InvalidOperation:
        raise ValueError('Upload charge unknown or invalid') from None
    require(ceiling.is_finite() and 0 <= ceiling <= CAP, 'Upload charge exceeds budget or is invalid')
    return ceiling


class GitHubState:
    """Fixed isolated file using the existing GitHub API transport and state branch."""
    def __init__(self):
        self.sha = None

    def load(self):
        result = operations.github_api(
            f'repos/{REPOSITORY}/contents/{STATE_FILE}?ref={operations.STATE_BRANCH}')
        require(result.get('type') == 'file' and bool(result.get('sha')), 'Remote state invalid')
        value = json.loads(base64.b64decode(result['content'], validate=False))
        self.sha = result['sha']
        return value

    def save(self, value):
        require(bool(self.sha), 'Existing remote recovery state required; no implicit initialization')
        content = (json.dumps(value, sort_keys=True, indent=2) + '\n').encode()
        result = operations.github_api(f'repos/{REPOSITORY}/contents/{STATE_FILE}', {
            'message': 'Record December X recovery transaction', 'branch': operations.STATE_BRANCH,
            'sha': self.sha, 'content': base64.b64encode(content).decode(),
        })
        expected = result['content']['sha']
        actual = self.load()
        require(self.sha == expected and actual == value, 'Remote state readback mismatch')


def runtime_guard(context):
    """No local live run or Actions retry; workflow must serialize with normal X."""
    require(context.get('GITHUB_ACTIONS') == 'true', 'Live execution requires guarded Actions workflow')
    require(context.get('GITHUB_REPOSITORY') == REPOSITORY, 'Repository mismatch')
    require(context.get('GITHUB_ACTOR') == context.get('GITHUB_TRIGGERING_ACTOR') == 'Daddiosan',
            'Owner execution required')
    require(context.get('GITHUB_RUN_ATTEMPT') == '1', 'Actions rerun forbidden')
    normal = operations.github_api(f'repos/{REPOSITORY}/actions/workflows/332837039')
    require(normal.get('state') == 'disabled_manually', 'Normal X hold missing')
    # Deployment must supply the reviewed shared-concurrency workflow; no live
    # entry point is provided by this candidate while that integration is absent.


def canonical_url(value):
    if not isinstance(value, str):
        return None
    text = value.strip('<>.,;:!?()[]{}\"\' ')
    if text.startswith(('www.thedailyduck.ai/', 'thedailyduck.ai/')):
        text = 'https://' + text
    parsed = urlsplit(text)
    if parsed.scheme not in ('http', 'https') or parsed.hostname not in ('www.thedailyduck.ai', 'thedailyduck.ai'):
        return None
    return parsed.path.rstrip('/')


def article_rows(rows, item):
    target = canonical_url(item['article_url'])
    found = []
    for row in rows:
        entities = row.get('entities', {})
        require(isinstance(entities, dict), 'Malformed URL entities')
        urls = entities.get('urls', [])
        require(isinstance(urls, list), 'Malformed URL list')
        values = [word for word in row.get('text', '').split() if word.startswith('http')]
        for entry in urls:
            require(isinstance(entry, dict), 'Malformed URL entry')
            # Short links must carry their expansion; do not treat unresolved
            # t.co links as proof that the article is absent.
            raw = entry.get('url', '')
            expanded = entry.get('unwound_url') or entry.get('expanded_url')
            if urlsplit(raw).hostname == 't.co':
                require(isinstance(expanded, str) and urlsplit(expanded).hostname != 't.co',
                        'Unresolved shortened URL')
            values.extend(entry.get(k, '') for k in ('unwound_url', 'expanded_url', 'display_url', 'url'))
        short_words = [word for word in values if urlsplit(word).hostname == 't.co']
        require(all(word in {entry.get('url') for entry in urls} for word in short_words),
                'Shortened URL entities missing')
        if any(canonical_url(value) == target for value in values):
            found.append(row)
    require(len(found) <= 1, 'Multiple posts for one article')
    return found


def newer_issue_exists(rows, day):
    for row in rows:
        urls = row.get('entities', {}).get('urls', [])
        values = row.get('text', '').split()
        values += [entry.get(field, '') for entry in urls
                   for field in ('unwound_url', 'expanded_url', 'display_url', 'url')]
        for value in values:
            match = re.fullmatch(r'/ducks/(\d{4}-\d{2}-\d{2})', canonical_url(value) or '')
            if match and match[1] > day:
                return True
    return False


def normalized_post_text(row):
    """Compare authored text, accounting for X escaping and attached-photo URL."""
    text = row['text']
    keys = row.get('attachments', {}).get('media_keys', [])
    for entity in row.get('entities', {}).get('urls', []):
        short = entity.get('url')
        expanded = entity.get('expanded_url')
        require(isinstance(short, str) and bool(short) and isinstance(expanded, str) and bool(expanded),
                'Malformed readback URL entity')
        require(text.count(short) == 1, 'Ambiguous readback URL span')
        url = urlsplit(expanded)
        own_photo = (url.hostname in ('x.com', 'twitter.com', 'www.twitter.com') and
                     re.fullmatch(r'/[^/]+/status/' + re.escape(row['id']) + r'/photo/1', url.path))
        if entity.get('media_key') or own_photo:
            require(own_photo and (not entity.get('media_key') or entity['media_key'] in keys),
                    'Unexpected media URL entity')
            require(text.endswith(' ' + short), 'Photo URL is not an appended suffix')
            text = text[:-len(short)].rstrip()
        else:
            text = text.replace(short, expanded)
    return html.unescape(text)


class Recovery:
    """One date at a time, durable reservation/arming, no resume of uncertain writes."""
    def __init__(self, store, session, auth, manifest_sha256):
        self.store, self.session, self.auth = store, session, auth
        self.manifest_sha256 = manifest_sha256
        self.state = None

    def persist(self):
        self.store.save(copy.deepcopy(self.state))

    def reserve(self, amount):
        total = Decimal(self.state['reserved_usd']) + amount
        require(total.is_finite() and total <= CAP, 'USD25 ceiling would be exceeded')
        self.state['reserved_usd'] = str(total)
        self.persist()  # Fail/unknown CAS means zero following API calls.

    def scan(self):
        recovery = self

        class BoundedRead:
            def get(self, url, **kwargs):
                require(not (kwargs.get('params') or {}).get('pagination_token'),
                        'History requires a second page; bounded scan incomplete')
                recovery.reserve(Decimal('.01') if url == publish_x.ME_URL else Decimal('.500'))
                response = recovery.session.get(url, **kwargs)
                payload = response.json()
                require(isinstance(payload, dict), 'Malformed response')
                require('errors' not in payload or payload['errors'] == [], 'Partial/malformed errors')
                return response

        report = x_recovery_preflight.run(session=BoundedRead(), auth=self.auth)
        require(report['status'] == 'PASS' and report['complete'], 'Complete history unavailable')
        require(report['identity']['id'] == ACCOUNT, 'X account mismatch')
        rows = report['posts']
        require(len({r['id'] for r in rows}) == len(rows), 'Repeated history post IDs')
        for row in rows:
            require(isinstance(row.get('text'), str), 'History post text missing')
            timestamp(row['created_at'])
        return rows

    def verify(self, post_id, item, media_id=None):
        require(isinstance(post_id, str) and post_id.isdigit(), 'Invalid post ID')
        self.reserve(Decimal('.005'))
        response = self.session.get(f'https://api.x.com/2/tweets/{post_id}', auth=self.auth,
            params={'tweet.fields': 'created_at,entities,author_id,attachments',
                    'expansions': 'attachments.media_keys', 'media.fields': 'type,media_key'},
            timeout=30, allow_redirects=False)
        payload = response.json()
        require(response.status_code == 200 and not payload.get('errors'), 'Post readback failed')
        row = payload['data']
        require(row['id'] == post_id and row['author_id'] == ACCOUNT, 'Post identity mismatch')
        require(len(article_rows([row], item)) == 1, 'Post article URL mismatch')
        require(normalized_post_text(row) == item['post_text'], 'Post text mismatch')
        keys = row.get('attachments', {}).get('media_keys', [])
        require(len(keys) == 1, 'Post must have exactly one image')
        media = payload.get('includes', {}).get('media', [])
        require(any(m.get('media_key') == keys[0] and m.get('type') == 'photo' for m in media),
                'Post media missing or not photo')
        if media_id:
            require(keys[0].split('_')[-1] == media_id, 'Post media ID mismatch')
        timestamp(row['created_at'])
        return {'state': 'X_VERIFIED', 'post_id': post_id,
                'post_url': f'https://x.com/i/web/status/{post_id}',
                'created_at': row['created_at'], 'article_url': item['article_url'],
                'issue_date': item['issue_date'], 'media_key': keys[0],
                'card_sha256': item['card']['sha256']}

    def cross_check(self, items, records, rows):
        previous = None
        for item in items:
            day = item['issue_date']
            if day not in records:
                continue
            record = records[day]
            matches = article_rows(rows, item)
            mismatch = f'Git/X publication state mismatch for {day}'
            require(len(matches) == 1, f'{mismatch}: {len(matches)} timeline matches for article URL')
            require(matches[0]['id'] == record['post_id'], f'{mismatch}: timeline post ID')
            require(matches[0]['created_at'] == record['created_at'], f'{mismatch}: timeline created_at')
            require(record['issue_date'] == day, f'{mismatch}: stored issue date')
            require(record['article_url'] == item['article_url'], f'{mismatch}: stored article URL')
            require(record['card_sha256'] == item['card']['sha256'], f'{mismatch}: stored card SHA-256')
            if previous:
                require(timestamp(previous['created_at']) <= timestamp(record['created_at']) and
                        int(previous['post_id']) < int(record['post_id']), 'Stored chronology mismatch')
            previous = record

    def run(self, items, root, billing, context, now=None, *, pilot=False, pilot_readback=None):
        now = now or datetime.now(timezone.utc)
        upload_ceiling = validate_billing(billing, now, pilot=pilot)
        unpriced_pilot = pilot and upload_ceiling is None
        prepaid_continuation = billing.get('prepaid_continuation')
        known_upload_reserve = Decimal(0) if upload_ceiling is None else upload_ceiling
        require(validate_package(root, self.manifest_sha256) == items, 'Unvalidated execution inputs')
        require([v['issue_date'] for v in items] == DATES, 'Sixteen ascending dates required')
        runtime_guard(context)
        with operation_lock(root / 'recovery-execution.json'):
            self.state = self.store.load()
            require(self.state['version'] == 1 and self.state['manifest_sha256'] == self.manifest_sha256,
                    'State/source binding mismatch')
            require(self.state['account_id'] == ACCOUNT, 'State account mismatch')
            reserved = Decimal(self.state['reserved_usd'])
            require(reserved.is_finite() and Decimal('.055') <= reserved <= CAP, 'Invalid cost ledger')
            records = self.state['records']
            require(isinstance(records, dict) and set(records).issubset(DATES), 'Unexpected state dates')
            require(all(record.get('state') == 'X_VERIFIED' for record in records.values()),
                    'Prior in-flight/unknown/HOLD record forbids automatic execution')
            available = CAP - reserved
            if pilot:
                require(not records and pilot_readback is None, 'Pilot requires an unused recovery state')
            first = records.get(DATES[0])
            if prepaid_continuation is not None:
                require(first is not None and first.get('upload_charge_status') == 'UNMEASURED_PREPAID_PILOT' and
                        first['post_id'] == prepaid_continuation.get('pilot_post_id'),
                        'Prepaid continuation requires the previously verified unmeasured pilot ID')
                require(pilot_readback is None, 'Prepaid continuation cannot use measured pilot evidence')
            elif first and first.get('upload_charge_status') == 'UNMEASURED_PREPAID_PILOT':
                require(not any(record.get('upload_charge_status') == 'UNMEASURED_PREPAID_CONTINUATION'
                                for record in records.values()),
                        'A pilot debit cannot account for later unmeasured uploads')
                require(pilot_readback is not None, 'Unpriced pilot debit must be reconciled before continuation')
            if pilot_readback is not None:
                require(first is not None and first['post_id'] == pilot_readback.get('post_id'),
                        'Billing readback must identify the verified pilot post')
                evidence = pilot_readback.get('evidence_sha256', '')
                require(isinstance(evidence, str) and len(evidence) == 64 and
                        all(c in '0123456789abcdef' for c in evidence), 'Saved pilot billing evidence required')
                before = Decimal(str(pilot_readback['balance_before_usd']))
                after = Decimal(str(pilot_readback['balance_after_usd']))
                require(before.is_finite() and after.is_finite() and 0 < after < before <= CAP,
                        'Invalid measured pilot balance decrease')
                if first.get('upload_charge_status') == 'UNMEASURED_PREPAID_PILOT':
                    # The measured debit includes the pilot's known-cost calls.
                    # Preserve older reservations and never lower the current ledger.
                    prior = Decimal(first['reserved_usd_before_pilot'])
                    require(prior.is_finite() and Decimal('.055') <= prior <= reserved,
                            'Invalid original pilot reservation')
                    reserved = max(reserved, prior + before - after)
                    require(reserved <= CAP, 'Measured pilot debit exhausts the budget')
                    self.state['reserved_usd'] = str(reserved)
                    first.update(upload_charge_status='MEASURED_PREPAID_PILOT',
                                 measured_pilot_debit_usd=str(before - after),
                                 measured_billing_sha256=digest(json.dumps(pilot_readback, sort_keys=True).encode()),
                                 reserved_usd_after_pilot=str(reserved))
                    self.persist()
                    available = CAP - reserved
                if first.get('upload_charge_status') == 'MEASURED_PREPAID_PILOT':
                    require(first['measured_billing_sha256'] == digest(json.dumps(pilot_readback, sort_keys=True).encode()),
                            'Measured pilot evidence cannot change after reconciliation')
                remaining_after_pilot = after - (reserved - Decimal(first['reserved_usd_after_pilot']))
                available = min(available, remaining_after_pilot)
            seen_gap = False
            for day in DATES:
                if day not in records:
                    seen_gap = True
                else:
                    require(not seen_gap, 'State contains a newer issue before a missing issue')
            target_items = items[:1] if pilot else items
            remaining = len(target_items) - len(records)
            worst_remaining = Decimal(2 * remaining + 1) * Decimal('.510') + remaining * (known_upload_reserve + Decimal('.205'))
            require(worst_remaining <= available, 'Insufficient budget for the complete remaining queue')
            for index, item in enumerate(target_items):
                day = item['issue_date']
                if day in records:
                    continue
                rows = self.scan()  # Fresh scan, not the saved historical preflight.
                matches = {v['issue_date']: article_rows(rows, v) for v in items}
                # Every stored ID must still exist at its URL, and an unrecorded
                # newer issue prevents starting an older missing one.
                self.cross_check(items, records, rows)
                if not matches[day]:
                    require(not newer_issue_exists(rows, day),
                            'Existing newer issue prevents chronological restoration')
                if matches[day]:
                    # An unrecorded post proves no duplicate should be created,
                    # but its image cannot be authenticated from text alone.
                    records[day] = {'state': 'EXISTING_POST_REVIEW_REQUIRED', 'issue_date': day,
                                    'post_id': matches[day][0]['id'],
                                    'post_url': 'https://x.com/i/web/status/' + matches[day][0]['id'],
                                    'automatic_retry_allowed': False}
                    self.persist()
                    raise ValueError('Existing post recorded; image reconciliation required before continuing')
                else:
                    records[day] = {'state': 'POST_IN_FLIGHT', 'issue_date': day,
                                    'automatic_retry_allowed': False,
                                    'billing_evidence_sha256': digest(json.dumps(billing, sort_keys=True).encode())}
                    if unpriced_pilot:
                        records[day].update(upload_charge_status='UNMEASURED_PREPAID_PILOT',
                                            upload_upper_bound_guaranteed=False,
                                            reserved_usd_before_pilot=str(reserved))
                    elif prepaid_continuation is not None:
                        records[day].update(upload_charge_status='UNMEASURED_PREPAID_CONTINUATION',
                                            upload_upper_bound_guaranteed=False)
                    self.persist()
                    final_rows = self.scan()
                    final_matches = {v['issue_date']: article_rows(final_rows, v) for v in items}
                    verified_records = {day: record for day, record in records.items()
                                        if record['state'] == 'X_VERIFIED'}
                    self.cross_check(items, verified_records, final_rows)
                    require(not final_matches[day] and not newer_issue_exists(final_rows, day),
                            'Duplicate/newer post appeared after arming')
                    card = root / day / f'{day}-x-card.png'
                    require(sha256_file(card) == item['card']['sha256'], 'Card changed before upload')
                    self.reserve(known_upload_reserve + Decimal('.200'))
                    # Uncertain upload/create/save/readback leaves a durable
                    # POST_IN_FLIGHT record. It can never be resumed automatically.
                    media_id = publish_x.upload_image(card, self.auth)
                    records[day]['media_id'] = media_id
                    self.persist()
                    post_id, _response = publish_x.create_post(item['post_text'], media_id, self.auth)
                    records[day]['post_id'] = post_id
                    self.persist()
                    verified = self.verify(post_id, item, media_id)
                    if unpriced_pilot:
                        verified.update(upload_charge_status='UNMEASURED_PREPAID_PILOT',
                                        upload_upper_bound_guaranteed=False,
                                        reserved_usd_before_pilot=str(reserved))
                    elif prepaid_continuation is not None:
                        verified.update(upload_charge_status=records[day]['upload_charge_status'],
                                        upload_upper_bound_guaranteed=False,
                                        billing_evidence_sha256=records[day]['billing_evidence_sha256'])
                if index:
                    previous = records[DATES[index - 1]]
                    require(timestamp(previous['created_at']) <= timestamp(verified['created_at']) and
                            int(previous['post_id']) < int(verified['post_id']), 'Post chronology mismatch')
                records[day] = verified
                self.persist()  # Next date is unreachable until remote readback agrees.
                if prepaid_continuation is not None:
                    # Direct lookup can succeed before the author timeline reflects
                    # the new post. Delay the first scan, without retrying it.
                    time.sleep(PREPAID_TIMELINE_SETTLE_SECONDS)
            self.cross_check(items, records, self.scan())
            if pilot:
                records[DATES[0]]['reserved_usd_after_pilot'] = self.state['reserved_usd']
            self.state['complete'] = not pilot
            self.persist()
            return copy.deepcopy(self.state)
