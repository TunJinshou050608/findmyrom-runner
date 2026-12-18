import unittest
from fmr_tg_scanner.qwen_only.structured import declarations,signatures
from fmr_tg_scanner.attributed_extractor import DeviceLookupIndex
from fmr_tg_scanner.qwen_only.provider import assess
from fmr_tg_scanner.attributed_extractor import normalize_and_verify_extraction,materialize_publishable_items
from fmr_tg_scanner.quality_audit import quality_errors

class Structured(unittest.TestCase):
    def setUp(self):
        self.lookup=DeviceLookupIndex({'curtana':['Redmi Note 9S'],'joyeuse':['Redmi Note 9 Pro']})
        self.lines=['ExampleOS v2.5 | Android 13','Supported devices:','Curtana | Joyeuse','Maintainer:','@ExampleDev']
        self.raw=dict(release=True,withdrawn=False,stock=False,paid=False,gsi=False,kind='rom',project='ExampleOS',version='v2.5',targets=[],writer=None,donors=['@ExampleDev'],excluded=[])
    def run_case(self):
        msg=dict(raw_text='\n'.join(self.lines),channel_username='exampleupdates',msg_id=125,published_timestamp=1700000000,tg_post_url='https://t.me/exampleupdates/125',link_items=[])
        return assess(msg,self.raw,self.lookup,None,normalize_and_verify_extraction,materialize_publishable_items,quality_errors)
    def test_multiline(self):
        self.assertEqual(declarations(self.lines,self.lookup)['codenames'],['Curtana','Joyeuse'])
        self.assertEqual(next(signatures(self.lines))[0],'@ExampleDev')
        action,items=self.run_case()
        self.assertEqual(action,'candidate')
        self.assertEqual(sorted(x['device_codename'] for x in items),['curtana','joyeuse'])
    def test_paid(self):
        self.lines.append('Payment required')
        self.assertEqual(self.run_case(),('payment_block',[]))
    def test_donor(self):
        self.raw['donors']=['joyeuse']
        self.assertEqual(self.run_case()[1],[])
    def test_unresolved(self):
        self.lines[2]='Curtana | NotReal'
        self.assertIsNone(declarations(self.lines,self.lookup))
