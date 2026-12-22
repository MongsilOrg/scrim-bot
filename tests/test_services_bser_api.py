import asyncio
import json
import unittest
from unittest import mock

import aiohttp

from services import bser_api, holidays_api
from services.bser_api import UID_ERROR, UID_FOUND, UID_NOT_FOUND, BSERAPIClient


class FakeResponse:
    def __init__(self, status, body=None, *, raw=None, headers=None):
        self.status = status
        self.body = body
        self.raw = raw
        self.headers = headers or {}

    async def json(self, content_type=None):
        if self.raw is not None:
            return json.loads(self.raw)
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []

    def get(self, url, params=None):
        self.urls.append(url)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def make_client(responses, *, quiet=False):
    client = BSERAPIClient(quiet=quiet)
    client.session = FakeSession(responses)
    return client


class BSERTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        BSERAPIClient._nickname_cache.clear()
        BSERAPIClient._mmr_cache.clear()
        patcher = mock.patch.object(bser_api.asyncio, 'sleep', new=mock.AsyncMock())
        patcher.start()
        self.addCleanup(patcher.stop)
        seasons = mock.patch.object(holidays_api, 'rank_season_ids',
                                    new=mock.AsyncMock(return_value=(41, 39)))
        seasons.start()
        self.addCleanup(seasons.stop)


class RequestStatusTest(BSERTestCase):
    async def test_html_5xx_is_retried(self):
        client = make_client([
            FakeResponse(502, raw='<html>Bad Gateway</html>'),
            FakeResponse(200, {'code': 200, 'ok': True}),
        ])
        data = await client._request('u')
        self.assertEqual(data, {'code': 200, 'ok': True})
        self.assertEqual(len(client.session.urls), 2)

    async def test_5xx_exhausted_returns_none(self):
        responses = [FakeResponse(503, raw='<html></html>') for _ in range(BSERAPIClient.MAX_RETRIES + 1)]
        client = make_client(responses)
        self.assertIsNone(await client._request('u'))
        self.assertEqual(client.session.responses, [])

    async def test_connection_errors_are_retried_then_logged(self):
        for error, level in ((aiohttp.ClientConnectionError(), 'ERROR'), (asyncio.TimeoutError(), 'WARNING')):
            with self.subTest(level=level):
                client = make_client([error, FakeResponse(200, {'code': 200})])
                self.assertEqual(await client._request('u'), {'code': 200})

                client = make_client([error] * (BSERAPIClient.MAX_RETRIES + 1))
                with self.assertLogs('scrim-bot.bser_api') as logs:
                    self.assertIsNone(await client._request('u'))
                self.assertEqual([r.levelname for r in logs.records], [level])
                self.assertEqual(client.session.responses, [])

    async def test_backoff_doubles_and_follows_retry_after(self):
        client = make_client([
            FakeResponse(503), FakeResponse(503),
            FakeResponse(429, headers={'Retry-After': '7'}), FakeResponse(429),
            FakeResponse(200, {'code': 200}),
        ])
        with mock.patch.object(bser_api.random, 'random', return_value=0):
            await client._request('u')
        self.assertEqual([c.args[0] for c in bser_api.asyncio.sleep.await_args_list], [1, 2, 8, 16])

    async def test_non_json_body_returns_none(self):
        client = make_client([FakeResponse(200, raw='<html></html>')])
        self.assertIsNone(await client._request('u'))

    async def test_4xx_body_is_returned_for_code_check(self):
        client = make_client([FakeResponse(403, {'code': 403, 'message': 'User Mismatch'})])
        self.assertEqual((await client._request('u'))['code'], 403)

    async def test_429_retry_logs_count_at_info(self):
        client = make_client([
            FakeResponse(429, raw='', headers={'Retry-After': '1'}),
            FakeResponse(200, {'code': 200}),
        ])
        with self.assertLogs('scrim-bot.bser_api', level='DEBUG') as logs:
            await client._request('u')
        self.assertEqual(logs.records[-1].levelname, 'INFO')
        self.assertIn('429 재시도 1회', logs.records[-1].getMessage())
        self.assertFalse([r for r in logs.records if r.levelname == 'WARNING'])


class MaintenanceCheckTest(BSERTestCase):
    async def test_uses_rank_season(self):
        client = make_client([
            FakeResponse(200, {'code': 200, 'topRanks': [{'nickname': '백수'}]}),
            FakeResponse(200, {'code': 200, 'user': {'userId': 'u1'}}),
        ])
        self.assertFalse(await client.check_server_maintenance())
        self.assertIn('/rank/top/41/', client.session.urls[0])

    async def test_empty_rank_season_falls_back_to_previous_ranking(self):
        client = make_client([
            FakeResponse(200, {'code': 200, 'topRanks': []}),
            FakeResponse(200, {'code': 200, 'topRanks': [{'nickname': '백수'}]}),
            FakeResponse(200, {'code': 200, 'user': {'userId': 'u1'}}),
        ])
        self.assertFalse(await client.check_server_maintenance())
        self.assertIn('/rank/top/39/', client.session.urls[1])

    async def test_empty_ranking_is_maintenance(self):
        client = make_client([FakeResponse(200, {'code': 200, 'topRanks': []}) for _ in range(2)])
        self.assertTrue(await client.check_server_maintenance())

    async def test_ranking_failure_is_maintenance(self):
        client = make_client([FakeResponse(404, {'code': 404, 'message': 'Not Found'}) for _ in range(2)])
        self.assertTrue(await client.check_server_maintenance())

    async def test_ranking_request_failure_skips_previous_season(self):
        client = make_client([FakeResponse(503, raw='') for _ in range(BSERAPIClient.MAX_RETRIES + 1)])
        self.assertTrue(await client.check_server_maintenance())
        self.assertFalse(any('/rank/top/39/' in url for url in client.session.urls))

    async def test_without_season_list_uses_default_season(self):
        with mock.patch.object(holidays_api, 'rank_season_ids', new=mock.AsyncMock(return_value=None)):
            client = make_client([FakeResponse(200, {'code': 200, 'topRanks': []})])
            self.assertTrue(await client.check_server_maintenance())
        self.assertEqual(len(client.session.urls), 1)
        self.assertIn(f'/rank/top/{BSERAPIClient.RANK_SEASON_ID}/', client.session.urls[0])

    async def test_top_nickname_404_is_maintenance(self):
        client = make_client([
            FakeResponse(200, {'code': 200, 'topRanks': [{'nickname': '백수'}]}),
            FakeResponse(200, {'code': 404, 'message': 'Not Found'}),
        ])
        self.assertTrue(await client.check_server_maintenance())


class UidLookupTest(BSERTestCase):
    async def test_not_found_and_error_are_distinct(self):
        client = make_client([FakeResponse(200, {'code': 404, 'message': 'Not Found'})])
        self.assertEqual(await client.lookup_user_uid('없는닉'), (UID_NOT_FOUND, None))

        responses = [FakeResponse(429, raw='') for _ in range(BSERAPIClient.MAX_RETRIES + 1)]
        client = make_client(responses)
        self.assertEqual(await client.lookup_user_uid('혼잡'), (UID_ERROR, None))

    async def test_get_user_uid_keeps_old_contract(self):
        client = make_client([
            FakeResponse(200, {'code': 200, 'user': {'userId': 'uid-1'}}),
            FakeResponse(200, {'code': 404}),
        ])
        self.assertEqual(await client.get_user_uid('있는닉'), 'uid-1')
        self.assertIsNone(await client.get_user_uid('없는닉2'))
        self.assertEqual(await client.lookup_user_uid('있는닉'), (UID_FOUND, 'uid-1'))

    async def test_rank_403_drops_cached_uid(self):
        client = make_client([
            FakeResponse(200, {'code': 200, 'user': {'userId': 'old-uid'}}),
            FakeResponse(403, {'code': 403, 'message': 'User Mismatch'}),
            FakeResponse(200, {'code': 200, 'user': {'userId': 'new-uid'}}),
        ])
        self.assertEqual(await client.get_user_uid('개명닉'), 'old-uid')
        self.assertIsNone(await client.get_user_mmr('old-uid'))
        self.assertEqual(await client.get_user_uid('개명닉'), 'new-uid')

    async def test_mmr_uses_rank_season(self):
        client = make_client([FakeResponse(200, {'code': 200, 'userRank': {'mmr': 7000}})])
        self.assertEqual(await client.get_user_mmr('uid-s'), 7000)
        self.assertEqual(len(client.session.urls), 1)
        self.assertIn('/rank/uid/uid-s/41/3', client.session.urls[0])

    async def test_mmr_is_cached_for_one_minute(self):
        client = make_client([FakeResponse(200, {'code': 200, 'userRank': {'mmr': mmr}}) for mmr in (7000, 7100)])
        with mock.patch.object(bser_api.time, 'time', return_value=1000.0) as now:
            for at, expected in ((1000.0, 7000), (1059.0, 7000), (1060.0, 7100)):
                now.return_value = at
                self.assertEqual(await client.get_user_mmr('uid-c'), expected)

    async def test_mmr_without_rank_season_record_is_zero(self):
        client = make_client([FakeResponse(200, {'code': 200, 'userRank': {'mmr': 0, 'rank': 0}})])
        self.assertEqual(await client.get_user_mmr('uid-p'), 0)
        self.assertEqual(len(client.session.urls), 1)

    async def test_quiet_client_logs_404_at_debug(self):
        client = make_client([FakeResponse(200, {'code': 404})], quiet=True)
        with self.assertLogs('scrim-bot.bser_api', level='DEBUG') as logs:
            await client.get_user_uid('점검중닉')
        self.assertEqual({r.levelname for r in logs.records}, {'DEBUG'})


if __name__ == '__main__':
    unittest.main()
