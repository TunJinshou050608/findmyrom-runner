import asyncio
import json
import unittest
from unittest.mock import patch

import httpx

from fmr_tg_scanner.qwen_only import DashScope, evaluate, _cooldown
from fmr_tg_scanner.qwen_only.realtime import payload
from fmr_tg_scanner.qwen_only.provider import usage_stats
from fmr_tg_scanner.attributed_extractor import DeviceLookupIndex


class Runtime(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.msg = dict(raw_text='DemoOS v1.3 | Android 14\n#garnet\nBy @DemoDev',
                        channel_username='example', msg_id=12, published_timestamp=1700000000,
                        tg_post_url='https://t.me/example/12', link_items=[])
        self.lookup = DeviceLookupIndex({'garnet': ['Redmi Note 13 Pro']})
        self.usage = dict(prompt_tokens=12, completion_tokens=8, prompt_tokens_details=None)

    async def client(self, send):
        client = DashScope('sk-test', concurrency=1)
        await client._client.aclose()
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(send))
        return client

    async def run_one(self, request):
        return await evaluate(self.msg, self.lookup, None, request)

    async def test_429_pauses_queued_calls_and_recovers(self):
        calls = []
        async def send(req):
            calls.append(req)
            return httpx.Response(429, headers={'Retry-After':'20'})
        async with await self.client(send) as client:
            results = await asyncio.gather(*(self.run_one(client) for _ in range(4)))
            self.assertEqual(len(calls), 1)
            self.assertTrue(all(r == ('rate_limited', [], {}) for r in results))
            self.assertTrue(0 < client.retry_after <= 20)
            client._resume_at = 0
            await self.run_one(client)
            self.assertEqual(len(calls), 2)
        with patch('fmr_tg_scanner.qwen_only.time.time', return_value=0):
            self.assertEqual(_cooldown('Thu, 01 Jan 1970 00:02:00 GMT'), 120)
        self.assertEqual(_cooldown(None), 60)
        self.assertEqual(_cooldown('bad date'), 60)

    async def test_auth_latches(self):
        for status in (401, 403):
            calls = []
            async def send(req):
                calls.append(req)
                return httpx.Response(status)
            async with await self.client(send) as client:
                for _ in range(2):
                    self.assertEqual(await self.run_one(client), ('auth_review', [], {}))
                self.assertEqual(len(calls), 1)

    async def test_invalid_envelope_keeps_usage(self):
        for choice in ([], [None], [{'finish_reason':'stop','message':None}]):
            async def send(req):
                return httpx.Response(200, json={'choices':choice, 'usage':self.usage})
            async with await self.client(send) as client:
                self.assertEqual(await self.run_one(client), ('invalid_response', [], usage_stats(self.usage)))

    async def test_second_request_timeout_keeps_first_usage(self):
        calls = []
        async def request(body):
            calls.append(body)
            if len(calls)==1:
                return dict(release=True,paid=False,stock=False,gsi=False,withdrawn=None), self.usage
            raise asyncio.TimeoutError()
        self.assertEqual(await self.run_one(request), ('transport_review', [], usage_stats(self.usage)))
        self.assertEqual(len(calls), 2)

    async def test_malformed_signal_never_retried(self):
        for key in ('paid','withdrawn','stock','gsi'):
            calls = []
            async def request(body):
                calls.append(body)
                return dict({'release':True,'paid':False,'withdrawn':False,'stock':False,'gsi':False}, **{key:'true'}), self.usage
            self.assertEqual((await self.run_one(request))[1], [])
            self.assertEqual(len(calls), 1)

    async def test_cancellation_propagates(self):
        async def request(body):
            raise asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.run_one(request)

    def test_redaction_on_both_passes(self):
        fake = 'sk-ws-TEST.AbcD-Efgh.IjkL'
        msg = dict(self.msg,raw_text=self.msg['raw_text']+'\nAPI_KEY='+fake+'\nAuthorization: Bearer demo-1234-test\nBy @leakyAuthor | api_key=sample-key',
                   link_items=[dict(label=fake),dict(label='api%5Fkey%3Dprivate-demo')],
                   attachment_names=[fake+'.zip','DemoOS-v1.3-garnet.zip','ramdisk-something123.zip'])
        for second in (False,True):
            body=json.dumps(payload(msg,self.lookup,None,second))
            for value in (fake, 'demo-1234-test', 'private-demo','leakyAuthor','sample-key'):
                self.assertNotIn(value,body)
            for value in ('@DemoDev','DemoOS v1.3','DemoOS-v1.3-garnet.zip','ramdisk-something123.zip'):
                self.assertIn(value,body)


def test_metered_smoke(tmp_path, monkeypatch):
    from fmr_tg_scanner.qwen_only.smoke import smoke
    from fmr_core.traffic import TrafficLimit
    import pytest
    monkeypatch.setenv('DASHSCOPE_API_KEY', 'sk-test')
    monkeypatch.setenv('FMR_TRAFFIC_DIR', str(tmp_path))
    monkeypatch.delenv('FMR_TRAFFIC_PIN', raising=False)
    def respond(req):
        raw = dict(release=True,stock=False,gsi=False,paid=False,withdrawn=False,kind='rom',
                   targets=[1],writer=1,project='TestOS',version='v1.3',donors=[],excluded=[])
        return httpx.Response(200, json={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(raw)}}],
                                       'usage':dict(prompt_tokens=50,completion_tokens=20)})
    monkeypatch.setattr(httpx.AsyncClient, '_init_transport', lambda *a, **k: httpx.MockTransport(respond))
    smoke(tmp_path)
    monkeypatch.setenv('FMR_TRAFFIC_DAILY_BYTES','1')
    with pytest.raises(TrafficLimit):
        smoke(tmp_path)
