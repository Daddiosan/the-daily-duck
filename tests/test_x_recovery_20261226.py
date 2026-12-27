import base64
import copy
import html
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from scripts import run_x_recovery_20261226 as cli
from scripts import x_recovery_20261226 as target


NOW = datetime(2026, 12, 26, 14, 0, tzinfo=timezone.utc)
CONTEXT = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': target.REPOSITORY,
           'GITHUB_ACTOR': 'Daddiosan', 'GITHUB_TRIGGERING_ACTOR': 'Daddiosan',
           'GITHUB_RUN_ATTEMPT': '1'}


def billing():
    source = {'url': 'https://console.x.com/', 'evidence_sha256': 'a' * 64}
    return {'account_id': target.ACCOUNT, 'auto_recharge': 'OFF',
            'confirmed_by': 'Daddiosan', 'human_confirmation_reference': 'TEST_ONLY_NOT_REAL_CONFIRMATION',
            'credit_purchase_authorized': False, 'verified_at': NOW.isoformat(),
            'upload_unit_price_usd': '.005', 'upload_price_source': source,
            'auto_recharge_source': source}


def capped_pilot_billing(**overrides):
    evidence = billing()
    evidence.pop('upload_unit_price_usd')
    evidence.pop('upload_price_source')
    evidence['pilot_upload_cap'] = {
        'issue_date': target.DATES[0], 'max_uploads': 1, 'account_id': target.ACCOUNT,
        'endpoint': 'POST /2/media/upload', 'currency': 'USD', 'verified_at': NOW.isoformat(),
        'basis': 'provider_guaranteed_all_in_per_request_maximum', 'amount_usd': '23.210',
        'source': {'url': 'https://console.x.com/', 'evidence_sha256': 'c' * 64},
        **overrides,
    }
    return evidence


def unpriced_pilot_billing(**overrides):
    evidence = billing()
    for field in ('upload_unit_price_usd', 'upload_price_source', 'auto_recharge_source'):
        evidence.pop(field)
    evidence['pilot_measurement'] = {
        'issue_date': target.DATES[0], 'max_uploads': 1, 'max_posts': 1,
        'confirmed_prepaid_balance_usd': '25', 'upload_upper_bound_guaranteed': False,
        'owner_confirmation_sha256': 'd' * 64, **overrides,
    }
    return evidence


def prepaid_continuation_billing(pilot_post_id='1000'):
    evidence = billing()
    for field in ('upload_unit_price_usd', 'upload_price_source', 'auto_recharge_source'):
        evidence.pop(field)
    evidence['prepaid_continuation'] = {
        'pilot_post_id': pilot_post_id, 'owner_confirmation_sha256': 'd' * 64,
    }
    return evidence


class Store:
    def __init__(self):
        self.state = {'version': 1, 'manifest_sha256': 'manifest', 'account_id': target.ACCOUNT,
                      'reserved_usd': '.055', 'records': {}}
        self.saved = []
        self.fail = None

    def load(self):
        return copy.deepcopy(self.state)

    def save(self, value):
        if self.fail and self.fail(value):
            raise RuntimeError('CAS conflict or unknown save result')
        self.saved.append(copy.deepcopy(value))
        self.state = copy.deepcopy(value)


class Fixture:
    def __init__(self, root):
        self.root, self.store = root, Store()
        self.items, self.posts = [], []
        self.http = Mock(spec=['get'])
        self.http.get.side_effect = self.get
        for day in target.DATES:
            folder = root / day
            folder.mkdir()
            card = folder / f'{day}-x-card.png'
            card.write_bytes(b'fixture image bytes')
            url = f'https://www.thedailyduck.ai/ducks/{day}/'
            self.items.append({'issue_date': day, 'article_url': url,
                               'post_text': 'English fixture\n\n' + url,
                               'card': {'sha256': target.sha256_file(card)}})
        self.runner = target.Recovery(self.store, self.http, object(), 'manifest')

    def row(self, index, media_id='999'):
        item = self.items[index]
        short = f'https://t.co/test{index}'
        photo = f'https://t.co/photo{index}'
        return {'id': str(1000 + index), 'author_id': target.ACCOUNT,
                'created_at': f'2026-12-26T14:00:{index:02d}Z',
                'text': html.escape(item['post_text'].replace(item['article_url'], short), quote=False) + ' ' + photo,
                'entities': {'urls': [{'url': short, 'expanded_url': item['article_url']},
                                     {'url': photo, 'expanded_url': f'https://x.com/TheDailyDuckAI/status/{1000+index}/photo/1',
                                      'media_key': '3_' + media_id}]},
                'attachments': {'media_keys': ['3_' + media_id]}}

    def get(self, url, **kwargs):
        if url == target.publish_x.ME_URL:
            data = {'data': {'id': target.ACCOUNT}}
        elif '/users/' in url:
            data = {'data': copy.deepcopy(self.posts), 'meta': {'result_count': len(self.posts)}}
        else:
            row = next(p for p in self.posts if url.endswith('/' + p['id']))
            data = {'data': copy.deepcopy(row), 'includes': {'media': [
                {'media_key': row['attachments']['media_keys'][0], 'type': 'photo'}]}}
        return Mock(status_code=200, json=Mock(return_value=data))

    def upload(self, card, auth):
        day = card.parent.name
        self.assert_durable(day)
        return '999'

    def assert_durable(self, day):
        assert self.store.state['records'][day]['state'] == 'POST_IN_FLIGHT'
        assert self.store.saved

    def create(self, text, media_id, auth):
        index = next(i for i, item in enumerate(self.items) if item['post_text'] == text)
        assert len(self.posts) == index
        self.assert_durable(self.items[index]['issue_date'])
        self.posts.append(self.row(index, media_id))
        return self.posts[-1]['id'], {'data': {'id': self.posts[-1]['id']}}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.f = Fixture(Path(self.temp.name))
        self.package = patch.object(target, 'validate_package', return_value=self.f.items).start()
        self.gh = patch.object(target.operations, 'github_api', return_value={'state': 'disabled_manually'}).start()
        self.upload = patch.object(target.publish_x, 'upload_image', side_effect=self.f.upload).start()
        self.create = patch.object(target.publish_x, 'create_post', side_effect=self.f.create).start()
        self.addCleanup(patch.stopall)

    def run_fixture(self, evidence=None, **options):
        return self.f.runner.run(self.f.items, self.f.root, evidence or billing(), CONTEXT, NOW, **options)

    def measured_pilot(self, **overrides):
        return {'post_id': '1000', 'balance_before_usd': '25', 'balance_after_usd': '24.5',
                'evidence_sha256': 'b' * 64, **overrides}

    def test_pilot_stops_after_durable_first_post_and_cannot_repost(self):
        state = self.run_fixture(pilot=True)
        self.assertFalse(state['complete'])
        self.assertEqual(list(state['records']), [target.DATES[0]])
        first = state['records'][target.DATES[0]]
        self.assertEqual(first['state'], 'X_VERIFIED')
        self.assertEqual(first['post_id'], '1000')
        self.assertEqual(first['reserved_usd_after_pilot'], state['reserved_usd'])
        self.upload.assert_called_once()
        self.create.assert_called_once()
        with self.assertRaisesRegex(ValueError, 'unused recovery state'):
            self.run_fixture(pilot=True)
        self.create.assert_called_once()

    def test_following_dates_run_after_measured_pilot_cost_without_reposting(self):
        self.run_fixture(pilot=True)
        state = self.run_fixture(pilot_readback=self.measured_pilot())
        self.assertTrue(state['complete'])
        self.assertEqual(list(state['records']), target.DATES)
        self.assertEqual([row['id'] for row in self.f.posts], [str(1000 + i) for i in range(16)])
        self.assertEqual(self.create.call_count, 16)

    def test_prepaid_continuation_skips_unmeasured_pilot_and_reserves_known_costs(self):
        pilot = self.run_fixture(unpriced_pilot_billing(), pilot=True)['records'][target.DATES[0]]
        self.upload.reset_mock()
        self.create.reset_mock()
        self.f.http.get.reset_mock()
        visible = 1

        def timeline_before_indexing(url, **kwargs):
            if url.endswith(f'/users/{target.ACCOUNT}/tweets'):
                return Mock(status_code=200, json=Mock(return_value={
                    'data': copy.deepcopy(self.f.posts[:visible]), 'meta': {'result_count': visible},
                }))
            return self.f.get(url, **kwargs)

        def index_after_wait(seconds):
            nonlocal visible
            self.assertEqual(seconds, 45)
            self.assertEqual(len(self.f.posts), visible + 1)
            saved = self.f.store.state['records'][target.DATES[visible]]
            self.assertEqual((saved['state'], saved['post_id']), ('X_VERIFIED', self.f.posts[visible]['id']))
            visible += 1

        self.f.http.get.side_effect = timeline_before_indexing
        with patch.object(target.time, 'sleep', side_effect=index_after_wait) as wait:
            state = self.run_fixture(prepaid_continuation_billing())
        self.assertEqual(wait.call_count, 15)
        self.assertEqual(self.f.http.get.call_count, 77)
        records = state['records']
        self.assertTrue(state['complete'])
        self.assertEqual(list(records), target.DATES)
        self.assertEqual(records[target.DATES[0]], pilot)
        self.assertEqual(self.create.call_count, 15)
        self.assertEqual([call.args[0].parent.name for call in self.upload.call_args_list], target.DATES[1:])
        self.assertEqual([records[day]['post_id'] for day in target.DATES], [str(n) for n in range(1000, 1016)])
        self.assertEqual(state['reserved_usd'], '20.675')
        for day in target.DATES[1:]:
            record = records[day]
            self.assertEqual(record['upload_charge_status'], 'UNMEASURED_PREPAID_CONTINUATION')
            self.assertFalse(record['upload_upper_bound_guaranteed'])
            self.assertEqual(len(record['billing_evidence_sha256']), 64)
            self.assertNotIn('measured_pilot_debit_usd', record)
        with self.assertRaisesRegex(ValueError, 'cannot account for later unmeasured uploads'):
            self.run_fixture(pilot_readback=self.measured_pilot())

    def test_prepaid_continuation_requires_single_mode_consent_pilot_and_budget(self):
        evidence = prepaid_continuation_billing()
        with self.assertRaisesRegex(ValueError, 'requires the previously verified'):
            self.run_fixture(evidence)
        with self.assertRaisesRegex(ValueError, 'cannot start a pilot'):
            self.run_fixture(evidence, pilot=True)
        self.f.http.get.assert_not_called()
        self.upload.assert_not_called()
        self.run_fixture(unpriced_pilot_billing(), pilot=True)
        self.f.http.get.reset_mock()
        cases = [
            (prepaid_continuation_billing('9999'), 'previously verified'),
            ({**evidence, 'upload_unit_price_usd': '0'}, 'cannot claim a price'),
            ({**evidence, 'pilot_readback': self.measured_pilot()}, 'cannot claim a price'),
            ({**evidence, 'auto_recharge': 'ON'}, 'Auto-recharge OFF'),
            ({**evidence, 'credit_purchase_authorized': True}, 'Purchases forbidden'),
            ({**evidence, 'prepaid_continuation': {'pilot_post_id': '1000'}}, 'evidence hash missing'),
        ]
        for changed, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                self.run_fixture(changed)
        self.f.store.state['reserved_usd'] = '24'
        with self.assertRaisesRegex(ValueError, 'Insufficient budget'):
            self.run_fixture(evidence)
        self.f.http.get.assert_not_called()
        self.upload.assert_called_once()
        self.create.assert_called_once()

    def test_prepaid_continuation_retains_unknown_attempt_and_refuses_reexecution(self):
        pilot = self.run_fixture(unpriced_pilot_billing(), pilot=True)['records'][target.DATES[0]]
        self.create.side_effect = requests.Timeout('unknown result')
        with patch.object(target.time, 'sleep') as wait, self.assertRaises(requests.Timeout):
            self.run_fixture(prepaid_continuation_billing())
        wait.assert_not_called()
        records = self.f.store.state['records']
        self.assertEqual(list(records), target.DATES[:2])
        self.assertEqual(records[target.DATES[0]], pilot)
        attempted = records[target.DATES[1]]
        self.assertEqual(attempted['state'], 'POST_IN_FLIGHT')
        self.assertEqual(attempted['upload_charge_status'], 'UNMEASURED_PREPAID_CONTINUATION')
        with self.assertRaisesRegex(ValueError, 'in-flight/unknown'):
            self.run_fixture(prepaid_continuation_billing())
        self.assertEqual((self.create.call_count, self.upload.call_count), (2, 2))

    def test_existing_dispatch_caller_accepts_explicit_prepaid_mode_without_a_readback(self):
        billing_evidence = prepaid_continuation_billing()
        env = {'GITHUB_REF': cli.RECOVERY_REF, 'GITHUB_WORKFLOW_REF': cli.WORKFLOW_REF,
               'RECOVERY_CONFIRMATION': cli.CONTINUE, 'RECOVERY_BILLING': json.dumps(billing_evidence)}
        with (patch.dict(os.environ, env, clear=True),
              patch('sys.argv', ['run_x_recovery_20261226', str(self.f.root)]),
              patch.object(cli, 'assemble_package', return_value=self.f.items),
              patch.object(cli.publish_x, 'oauth'),
              patch.object(target, 'Recovery') as engine):
            engine.return_value.run.return_value = {'records': {}}
            cli.main()
        call = engine.return_value.run.call_args
        self.assertEqual(call.args[2], billing_evidence)
        self.assertEqual(call.kwargs, {'pilot': False, 'pilot_readback': None})

    def test_cross_check_reports_each_mismatch_for_the_issue(self):
        state = self.run_fixture(pilot=True)
        day = target.DATES[0]
        record = state['records'][day]
        row = self.f.posts[0]
        cases = [
            ('0 timeline matches', record, []),
            ('timeline post ID', record, [dict(row, id='2000')]),
            ('timeline created_at', record, [dict(row, created_at='2026-12-26T14:00:01Z')]),
            ('stored issue date', dict(record, issue_date=target.DATES[1]), [row]),
            ('stored article URL', dict(record, article_url='https://www.thedailyduck.ai/'), [row]),
            ('stored card SHA-256', dict(record, card_sha256='0' * 64), [row]),
        ]
        for reason, stored, rows in cases:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, f'for {day}: {reason}'):
                    self.f.runner.cross_check(self.f.items, {day: stored}, rows)
        with self.assertRaisesRegex(ValueError, 'Multiple posts for one article'):
            self.f.runner.cross_check(self.f.items, {day: record}, [row, dict(row, id='2000')])

    def test_missing_pilot_from_timeline_keeps_verified_record_without_reposting(self):
        get = self.f.get

        def missing_from_timeline(url, **kwargs):
            if url.endswith(f'/users/{target.ACCOUNT}/tweets'):
                return Mock(status_code=200, json=Mock(return_value={'meta': {'result_count': 0}}))
            return get(url, **kwargs)

        self.f.http.get.side_effect = missing_from_timeline
        with self.assertRaisesRegex(ValueError, '0 timeline matches'):
            self.run_fixture(unpriced_pilot_billing(), pilot=True)
        first = copy.deepcopy(self.f.store.state['records'][target.DATES[0]])
        self.assertEqual((first['state'], first['post_id']), ('X_VERIFIED', '1000'))
        with self.assertRaisesRegex(ValueError, '0 timeline matches'):
            self.run_fixture(pilot_readback=self.measured_pilot())
        records = self.f.store.state['records']
        self.assertEqual(list(records), [target.DATES[0]])
        for field in ('state', 'post_id', 'created_at', 'article_url', 'media_key', 'card_sha256'):
            self.assertEqual(records[target.DATES[0]][field], first[field])
        self.upload.assert_called_once()
        self.create.assert_called_once()

    def test_continuation_blocks_wrong_or_unaffordable_pilot_evidence(self):
        self.run_fixture(pilot=True)
        for readback, error in [(self.measured_pilot(post_id='5000'), 'verified pilot post'),
                                (self.measured_pilot(evidence_sha256=''), 'billing evidence required'),
                                (self.measured_pilot(balance_after_usd='25'), 'Invalid measured'),
                                (self.measured_pilot(balance_after_usd='1'), 'Insufficient budget')]:
            with self.subTest(error=error):
                with self.assertRaisesRegex(ValueError, error):
                    self.run_fixture(pilot_readback=readback)
        self.create.assert_called_once()

    def test_guaranteed_cap_reserves_full_pilot_budget_and_posts_only_once(self):
        state = self.run_fixture(capped_pilot_billing(), pilot=True)
        self.assertEqual(state['reserved_usd'], '25.000')
        self.assertFalse(state['complete'])
        self.assertEqual(list(state['records']), [target.DATES[0]])
        self.upload.assert_called_once()
        self.create.assert_called_once()
        prior_requests = self.f.http.get.call_count
        with self.assertRaisesRegex(ValueError, 'Official upload price required'):
            self.run_fixture(capped_pilot_billing(), pilot_readback=self.measured_pilot())
        self.assertEqual(self.f.http.get.call_count, prior_requests)
        self.create.assert_called_once()

    def test_invalid_cap_and_budget_overrun_stop_before_any_api_read(self):
        overrides = [
            {'amount_usd': '23.211'}, {'amount_usd': 'NaN'}, {'amount_usd': 'Infinity'},
            {'amount_usd': '-.01'}, {'amount_usd': True}, {'amount_usd': None},
            {'account_id': 'other'}, {'issue_date': target.DATES[1]}, {'max_uploads': 2},
            {'max_uploads': True}, {'currency': 'EUR'}, {'endpoint': 'POST /2/tweets'},
            {'basis': 'prepaid_balance'}, {'verified_at': '2026-12-24T00:00:00Z'},
            {'source': {'url': 'https://console.x.com.example/', 'evidence_sha256': 'c' * 64}},
            {'source': {'url': 'https://console.x.com/', 'evidence_sha256': ''}},
        ]
        for fields in overrides:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.run_fixture(capped_pilot_billing(**fields), pilot=True)
        with self.assertRaisesRegex(ValueError, 'Official upload price required'):
            self.run_fixture({**billing(), 'upload_unit_price_usd': None}, pilot=True)
        self.f.http.get.assert_not_called()
        self.upload.assert_not_called()
        self.create.assert_not_called()

    def test_unpriced_pilot_records_unknown_before_upload_and_stops(self):
        def upload(card, auth):
            record = self.f.store.state['records'][target.DATES[0]]
            self.assertEqual(record['upload_charge_status'], 'UNMEASURED_PREPAID_PILOT')
            self.assertIs(record['upload_upper_bound_guaranteed'], False)
            return self.f.upload(card, auth)
        self.upload.side_effect = upload
        state = self.run_fixture(unpriced_pilot_billing(), pilot=True)
        self.assertEqual(list(state['records']), [target.DATES[0]])
        self.assertFalse(state['complete'])
        self.assertEqual(state['records'][target.DATES[0]]['upload_charge_status'], 'UNMEASURED_PREPAID_PILOT')
        with self.assertRaisesRegex(ValueError, 'debit must be reconciled'):
            self.run_fixture()
        self.upload.assert_called_once()
        self.create.assert_called_once()

    def test_unpriced_pilot_is_rejected_for_other_dates_or_ambiguous_consent(self):
        cases = [{'max_uploads': 2}, {'max_uploads': True}, {'max_posts': 0},
                 {'issue_date': target.DATES[1]}, {'owner_confirmation_sha256': ''},
                 {'upload_upper_bound_guaranteed': True}, {'confirmed_prepaid_balance_usd': '500'}]
        for fields in cases:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.run_fixture(unpriced_pilot_billing(**fields), pilot=True)
        with self.assertRaisesRegex(ValueError, 'only allowed in a pilot'):
            self.run_fixture(unpriced_pilot_billing())
        self.f.http.get.assert_not_called()
        self.upload.assert_not_called()

    def test_real_unpriced_pilot_debit_is_counted_once_before_continuation(self):
        self.run_fixture(unpriced_pilot_billing(), pilot=True)
        measured = self.measured_pilot(balance_after_usd='22.50')
        state = self.run_fixture(pilot_readback=measured)
        self.assertTrue(state['complete'])
        first = state['records'][target.DATES[0]]
        self.assertEqual(first['reserved_usd_after_pilot'], '2.555')
        self.assertEqual(first['measured_pilot_debit_usd'], '2.50')
        self.assertEqual(self.create.call_count, 16)
        with self.assertRaisesRegex(ValueError, 'cannot change'):
            self.run_fixture(pilot_readback=self.measured_pilot(balance_after_usd='24.90'))
        self.assertEqual(self.create.call_count, 16)

    def test_sixteen_dates_are_serial_and_remotely_verified(self):
        state = self.run_fixture()
        self.assertTrue(state['complete'])
        self.assertEqual(list(state['records']), target.DATES)
        self.assertEqual([r['post_id'] for r in state['records'].values()], [str(1000+i) for i in range(16)])
        self.assertEqual(self.upload.call_count, 16)
        self.assertEqual(self.create.call_count, 16)
        self.assertLessEqual(float(state['reserved_usd']), 25)
        # 33 complete two-request scans + 16 individual post readbacks. Never
        # repeat the final scan once per remaining issue.
        self.assertEqual(self.f.http.get.call_count, 82)
        # Every new API post was preceded by persisted IN_FLIGHT and followed by
        # verified persistence before the next day (fixture asserts at each write).
        for index in range(1, 16):
            armed = next(v for v in self.f.store.saved
                         if v['records'].get(target.DATES[index], {}).get('state') == 'POST_IN_FLIGHT')
            self.assertEqual(armed['records'][target.DATES[index-1]]['state'], 'X_VERIFIED')

    def test_billing_unknown_on_wrong_account_stale_or_invalid_stops_without_network(self):
        changes = [('auto_recharge', 'ON'), ('auto_recharge', 'UNVERIFIED'),
                   ('upload_unit_price_usd', None), ('upload_unit_price_usd', 'NaN'),
                   ('upload_unit_price_usd', '-1'), ('account_id', 'other'),
                   ('credit_purchase_authorized', True), ('verified_at', '2026-12-24T00:00:00Z')]
        for key, value in changes:
            with self.subTest(key=key, value=value):
                evidence = billing(); evidence[key] = value
                with self.assertRaises(Exception):
                    self.run_fixture(evidence)
                self.f.http.get.assert_not_called()
                self.upload.assert_not_called()

    def test_missing_date_or_reversed_input_stops(self):
        original = list(self.f.items)
        for items in (original[:-1], list(reversed(original))):
            self.f.items = items
            self.package.return_value = items
            with self.assertRaises(ValueError):
                self.run_fixture()
        self.upload.assert_not_called()
        self.f.http.get.assert_not_called()

    def test_remote_state_reservation_failure_stops_before_api(self):
        self.f.store.fail = lambda state: True
        with self.assertRaises(RuntimeError):
            self.run_fixture()
        self.f.http.get.assert_not_called()
        self.upload.assert_not_called()

    def test_arm_save_conflict_stops_before_upload(self):
        self.f.store.fail = lambda state: bool(state['records'])
        with self.assertRaises(RuntimeError):
            self.run_fixture()
        self.upload.assert_not_called()

    def test_unknown_upload_or_create_never_retries(self):
        for which in ('upload', 'create'):
            with self.subTest(stage=which):
                self.f.store = Store(); self.f.runner.store = self.f.store
                self.upload.reset_mock(); self.create.reset_mock()
                self.upload.side_effect = self.f.upload
                self.create.side_effect = self.f.create
                getattr(self, which).side_effect = requests.Timeout('unknown result')
                with self.assertRaises(requests.Timeout):
                    self.run_fixture()
                self.assertEqual(self.f.store.state['records'][target.DATES[0]]['state'], 'POST_IN_FLIGHT')
                calls = (self.upload.call_count, self.create.call_count, self.f.http.get.call_count)
                with self.assertRaises(ValueError):
                    self.run_fixture()
                self.assertEqual((self.upload.call_count, self.create.call_count, self.f.http.get.call_count), calls)

    def test_post_success_then_save_failure_stops_next_day_and_rerun(self):
        self.f.store.fail = lambda state: any('post_id' in r for r in state['records'].values())
        with self.assertRaises(RuntimeError):
            self.run_fixture()
        self.assertEqual(self.create.call_count, 1)
        with self.assertRaises(ValueError):
            self.run_fixture()
        self.assertEqual(self.create.call_count, 1)

    def test_verified_save_failure_keeps_remote_inflight(self):
        self.f.store.fail = lambda state: any(r['state'] == 'X_VERIFIED' for r in state['records'].values())
        with self.assertRaises(RuntimeError):
            self.run_fixture()
        self.assertEqual(self.create.call_count, 1)
        self.assertEqual(self.f.store.state['records'][target.DATES[0]]['state'], 'POST_IN_FLIGHT')

    def test_readback_text_or_media_mismatch_stops_next_date(self):
        original = self.f.create
        def create_wrong(*args):
            result = original(*args)
            entities = self.f.posts[-1]['entities']['urls']
            self.f.posts[-1]['text'] = 'Wrong text ' + entities[0]['url'] + ' ' + entities[1]['url']
            return result
        self.create.side_effect = create_wrong
        with self.assertRaisesRegex(ValueError, 'text mismatch'):
            self.run_fixture()
        self.assertEqual(self.create.call_count, 1)

    def test_readback_unescapes_authored_special_characters_with_photo_suffix(self):
        self.f.items[0]['post_text'] = 'Birds & frogs < nature > puzzles\n\n' + self.f.items[0]['article_url']
        self.assertTrue(self.run_fixture()['complete'])

    def test_malformed_or_wrong_media_url_entity_stops(self):
        row = self.f.row(0)
        row['entities']['urls'][0]['url'] = ''
        with self.assertRaises(ValueError):
            target.normalized_post_text(row)
        row = self.f.row(0)
        row['entities']['urls'][1]['expanded_url'] = 'https://x.com/other/status/987654/photo/1'
        with self.assertRaises(ValueError):
            target.normalized_post_text(row)

    def test_newer_existing_issue_stops_before_older_upload(self):
        self.f.posts = [self.f.row(1)]
        with self.assertRaisesRegex(ValueError, 'newer'):
            self.run_fixture()
        self.upload.assert_not_called()

    def test_next_day_outside_target_range_also_blocks_older_upload(self):
        row = self.f.row(0)
        row['entities']['urls'][0]['expanded_url'] = 'https://www.thedailyduck.ai/ducks/2026-12-26/'
        self.f.posts = [row]
        with self.assertRaisesRegex(ValueError, 'newer'):
            self.run_fixture()
        self.upload.assert_not_called()

    def test_existing_first_issue_records_id_without_reposting(self):
        self.f.posts = [self.f.row(0)]
        with self.assertRaisesRegex(ValueError, 'image reconciliation'):
            self.run_fixture()
        self.upload.assert_not_called()
        self.assertEqual(self.f.store.state['records'][target.DATES[0]]['post_id'], '1000')

    def test_incomplete_or_rate_limited_history_stops(self):
        for payload, status in [({'data': [], 'meta': {'result_count': 0, 'next_token': 'more'}}, 200),
                                ({'data': [], 'meta': {'result_count': 1}}, 200),
                                ({'errors': {'partial': True}}, 200), ({}, 429)]:
            with self.subTest(payload=payload, status=status):
                self.f.store = Store(); self.f.runner.store = self.f.store
                self.f.http.get.side_effect = [self.f.get(target.publish_x.ME_URL),
                                              Mock(status_code=status, json=Mock(return_value=payload))]
                with self.assertRaises(ValueError):
                    self.run_fixture()
                self.upload.assert_not_called()

    def test_budget_exhaustion_stops_before_upload(self):
        self.f.store.state['reserved_usd'] = '24.6'
        with self.assertRaises(ValueError):
            self.run_fixture()
        self.upload.assert_not_called()

    def test_entire_queue_must_fit_budget_before_first_api_read(self):
        evidence = billing(); evidence['upload_unit_price_usd'] = '.50'
        with self.assertRaisesRegex(ValueError, 'complete remaining queue'):
            self.run_fixture(evidence)
        self.f.http.get.assert_not_called()
        self.upload.assert_not_called()

    def test_runtime_owner_normal_hold_and_rerun_guards(self):
        for key, value in [('GITHUB_ACTIONS', 'false'), ('GITHUB_ACTOR', 'other'),
                           ('GITHUB_RUN_ATTEMPT', '2'), ('GITHUB_REPOSITORY', 'other/repo')]:
            context = dict(CONTEXT); context[key] = value
            with self.assertRaises(ValueError):
                target.runtime_guard(context)
        self.gh.return_value = {'state': 'active'}
        with self.assertRaises(ValueError):
            target.runtime_guard(CONTEXT)

    def test_shortened_urls_and_query_variants_match(self):
        row = self.f.row(0)
        row['entities']['urls'][0]['expanded_url'] = 'https://thedailyduck.ai/ducks/2026-12-10?x=1'
        self.assertEqual(target.article_rows([row], self.f.items[0]), [row])
        del row['entities']['urls'][0]['expanded_url']
        with self.assertRaises(ValueError):
            target.article_rows([row], self.f.items[0])

    def test_duplicate_posts_block(self):
        rows = [self.f.row(0), self.f.row(0)]
        rows[1]['id'] = '2000'
        with self.assertRaises(ValueError):
            target.article_rows(rows, self.f.items[0])


class GitHubStateTests(unittest.TestCase):
    def test_fixed_isolated_path_and_cas_readback(self):
        state = {'version': 1}
        encoded = base64.b64encode(json.dumps(state).encode()).decode()
        store = target.GitHubState()
        with patch.object(target.operations, 'github_api', side_effect=[
                {'type': 'file', 'sha': 'old', 'content': encoded},
                {'content': {'sha': 'new'}},
                {'type': 'file', 'sha': 'new', 'content': encoded}]) as api:
            self.assertEqual(store.load(), state)
            store.save(state)
            self.assertEqual(api.call_args_list[1].args[1]['sha'], 'old')
            for call in api.call_args_list:
                self.assertIn('/x_recovery_20261226.json', call.args[0])
                self.assertNotIn('/operations.json', call.args[0])

    def test_cas_error_unknown_response_and_wrong_readback_stop(self):
        for response in (RuntimeError('409 conflict'), {}, {'content': {'sha': 'new'}}):
            store = target.GitHubState(); store.sha = 'old'
            with patch.object(target.operations, 'github_api', side_effect=[response, {}]):
                with self.assertRaises(Exception):
                    store.save({'version': 1})


class ExistingXTransportTests(unittest.TestCase):
    def test_upload_and_create_refuse_redirect_without_second_request(self):
        with tempfile.TemporaryDirectory() as temporary:
            card = Path(temporary) / 'card.png'; card.write_bytes(b'image')
            for operation in ('upload', 'create'):
                with self.subTest(operation=operation):
                    with patch.object(target.publish_x.requests, 'post', return_value=Mock(
                            status_code=307, text='redirect refused')) as post:
                        with self.assertRaises(RuntimeError):
                            if operation == 'upload':
                                target.publish_x.upload_image(card, object())
                            else:
                                target.publish_x.create_post('approved text', '999', object())
                        self.assertEqual(post.call_count, 1)
                        self.assertFalse(post.call_args.kwargs['allow_redirects'])

    def test_upload_and_create_success_keep_existing_payloads(self):
        with tempfile.TemporaryDirectory() as temporary:
            card = Path(temporary) / 'card.png'; card.write_bytes(b'image')
            with patch.object(target.publish_x.requests, 'post', return_value=Mock(
                    status_code=201, json=Mock(return_value={'data': {'id': '999'}}))) as post:
                self.assertEqual(target.publish_x.upload_image(card, object()), '999')
                self.assertEqual(target.publish_x.create_post('approved text', '999', object())[0], '999')
                self.assertEqual(post.call_args.kwargs['json']['media']['media_ids'], ['999'])
                self.assertTrue(post.call_args.kwargs['json']['made_with_ai'])


if __name__ == '__main__':
    unittest.main()
