from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock

from scripts import inspect_x_recovery_20261226 as target


ARTICLE = 'https://www.thedailyduck.ai/ducks/2026-12-10/'
ITEM = {'issue_date': '2026-12-10', 'article_url': ARTICLE, 'card': {'sha256': 'approved-card'},
        'post_text': f'Approved text\n\n{ARTICLE}'}
RECORD = {'post_id': target.POST_ID, 'created_at': '2026-12-27T02:19:54.000Z',
          'issue_date': ITEM['issue_date'], 'article_url': ARTICLE, 'card_sha256': 'approved-card',
          'media_key': '3_987'}
ROW = {'id': target.POST_ID, 'author_id': target.recovery.ACCOUNT, 'created_at': RECORD['created_at'],
       'text': 'Approved text\n\nhttps://t.co/test', 'attachments': {'media_keys': ['3_987']},
       'entities': {'urls': [{'url': 'https://t.co/test', 'expanded_url': ARTICLE}]}}


class PilotInspectionTests(TestCase):
    def test_current_read_separates_normalized_timestamp_and_old_string_condition(self):
        timeline = deepcopy(ROW)
        timeline['created_at'] = '2026-12-27T02:19:54Z'
        result = target.compare(RECORD, ITEM, ROW, {'data': [timeline], 'meta': {'result_count': 1}})
        self.assertTrue(all(result['direct_conditions'].values()))
        self.assertTrue(result['timestamps']['same_timeline_instant'])
        self.assertEqual([k for k, v in result['cross_check_conditions'].items() if not v],
                         ['matching_article_created_at_raw'])

    def test_incomplete_timeline_and_article_entity_mismatch_are_distinct(self):
        timeline = deepcopy(ROW)
        timeline['entities']['urls'][0]['expanded_url'] = 'https://example.com/a'
        result = target.compare(RECORD, ITEM, ROW, {'data': [timeline], 'meta': {
            'result_count': 1, 'next_token': 'more'}})
        self.assertFalse(result['timeline_complete'])
        self.assertTrue(result['pilot_id_in_timeline'])
        self.assertFalse(result['cross_check_conditions']['one_article_url_match'])
        self.assertTrue(result['direct_conditions']['article_url'])

    def test_wrong_media_and_repeated_article_are_reported(self):
        single = deepcopy(ROW)
        single['attachments']['media_keys'] = ['3_654']
        duplicate = {**ROW, 'id': '9999'}
        result = target.compare(RECORD, ITEM, single, {'data': [ROW, duplicate], 'meta': {'result_count': 2}})
        self.assertFalse(result['direct_conditions']['same_single_media_key'])
        self.assertFalse(result['cross_check_conditions']['one_article_url_match'])
        self.assertEqual(len(result['matching_article_ids']), 2)

    def test_non_200_response_is_not_retried_or_followed(self):
        session = Mock(spec=['get'])
        session.get.return_value.status_code = 307
        with self.assertRaisesRegex(ValueError, 'HTTP 307'):
            target.get_json(session, object(), 'tweets/' + target.POST_ID, {})
        session.get.assert_called_once()
        self.assertFalse(session.get.call_args.kwargs['allow_redirects'])
