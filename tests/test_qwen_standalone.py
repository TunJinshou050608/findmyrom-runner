import sys,unittest,httpx
from pathlib import Path
from fmr_tg_scanner.qwen_only import evaluate,DashScope
from fmr_tg_scanner.attributed_extractor import DeviceLookupIndex

class Standalone(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.lookup=DeviceLookupIndex({'garnet':['Redmi Note 13 Pro']})
        self.msg=dict(raw_text='TestOS v1.3 | Android 14\n#garnet\nBy @ExampleDev',channel_username='exampledev',msg_id=121,published_timestamp=1720000000,tg_post_url='https://t.me/exampledev/121',link_items=[])
        self.raw=dict(release=True,stock=False,gsi=False,paid=False,withdrawn=False,kind='rom',targets=[1],writer=1,project='TestOS',version='v1.3',donors=[],excluded=[])
        self.counts=dict(prompt_tokens=50,completion_tokens=20)
    async def test_retry(self):
        sent=[]
        async def request(body):
            self.assertIs(body['enable_thinking'],False)
            self.assertEqual(body['model'],'qwen3.7-flash')
            sent.append(body)
            return (self.raw if len(sent)==2 else dict(self.raw,withdrawn=None)),self.counts
        action,items,counts=await evaluate(self.msg,self.lookup,None,request)
        self.assertEqual((len(sent),action,counts['total_tokens']),(2,'candidate',140))
        self.assertEqual(items[0]['device_codename'],'garnet')
    async def test_closed(self):
        for text in ['付费包','Paid ROM','Payment required','Donate to unlock','Patreon exclusive','收费下载','Платная прошивка']:
            sent=[]
            async def request(body):
                sent.append(body)
                return self.raw,self.counts
            action,items,_=await evaluate(dict(self.msg,raw_text=self.msg['raw_text']+'\n'+text),self.lookup,None,request)
            self.assertTrue(action.startswith('payment_'),text)
            self.assertEqual((items,len(sent)),([],1))
    async def test_failure(self):
        async def request(body):raise httpx.ConnectTimeout('test')
        self.assertEqual((await evaluate(self.msg,self.lookup,None,request))[:2],('transport_review',[]))
    async def test_explicit(self):
        for attr,expected in [('withdrawn','withdrawal_review')]:
            async def request(body):return dict(self.raw,**{attr:True}),self.counts
            self.assertEqual((await evaluate(self.msg,self.lookup,None,request))[:2],(expected,[]))
    async def test_truncated(self):
        async def send(req):
            self.assertEqual(req.url.host,'dashscope.aliyuncs.com')
            return httpx.Response(200,json={'usage':self.counts,'choices':[{'finish_reason':'length'}]})
        async with DashScope('sk-test') as client:
            await client._client.aclose()
            client._client=httpx.AsyncClient(transport=httpx.MockTransport(send))
            self.assertFalse((await evaluate(self.msg,self.lookup,None,client))[1])
