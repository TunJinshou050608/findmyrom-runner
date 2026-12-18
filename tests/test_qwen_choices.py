import unittest
from fmr_tg_scanner.qwen_only.selectfacts import version,pick,extract
from fmr_tg_scanner.qwen_only.realtime import options
from fmr_tg_scanner.qwen_only.provider import assess
from fmr_tg_scanner.attributed_extractor import DeviceLookupIndex
from fmr_tg_scanner.qwen_only import people

class Check(unittest.TestCase):
    def setUp(self):
        self.lookup=DeviceLookupIndex({'demo':['Phone ABC'],'other':['Other Model']})
        self.msg=dict(raw_text='ExampleOS v2.1 | Android 14\nDevice: demo\nBy @ExistingUser')
        self.d=dict(release=True,paid=False,gsi=False,stock=False,withdrawn=False,kind='rom',project='ExampleOS',version='v2.1',targets=[1],writer=1)
    def test_components(self):
        for label in ['Kernel','Linux','K','Firmware','Android','Vendor','FW','Android Version']:
            self.assertIsNone(version('ExampleOS','5.10',['ExampleOS | '+label+' 5.10'],'rom')['value'],label)
    def test_explicit(self):
        self.assertEqual(version('ExampleOS','5.10',['ExampleOS 5.10 | Android 14'],'rom')['value'],'5.10')
    def test_choices(self):
        devices,authors=options(self.msg,self.lookup,None)
        self.assertEqual(devices[0]['code'],'demo')
        self.assertEqual(authors[0]['value'],'@ExistingUser')
        for key in [0,-1,2,True,'1',1.0,None]:
            with self.assertRaises(ValueError):pick(devices,key)
    def test_ineligible(self):
        def forbidden(*a,**kw):raise AssertionError('unexpected processing')
        for msg,d in [(dict(self.msg,raw_text='Pay to download'),self.d),(self.msg,dict(self.d,withdrawn=True)),(self.msg,dict(self.d,targets=[99])),(self.msg,dict(self.d,gsi=True)),(self.msg,dict(self.d,donors=['demo']))]:
            self.assertEqual(assess(msg,d,self.lookup,None,forbidden,forbidden,forbidden)[1],[])
    def test_roles(self):
        for s in ['Thanks to @ExistingUser','Tested by @ExistingUser','Follow @ExistingUser','By user@address.com','By @ExistingUser | UPI']:
            self.assertEqual(people.options(dict(raw_text=s)),[])
