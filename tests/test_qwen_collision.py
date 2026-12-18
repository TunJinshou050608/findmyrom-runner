import unittest
from fmr_tg_scanner.attributed_extractor import DeviceLookupIndex
from fmr_tg_scanner.qwen_only.realtime import options
from fmr_tg_scanner.qwen_only.resolve import reconcile

class Identity(unittest.TestCase):
    def setUp(self):
        self.lookup=DeviceLookupIndex({x:[] for x in ['flare','garnet','cereus','cactus']})
    def case(self,text,selection):
        msg={'raw_text':text,'channel_username':'testing'}
        dev,_=options(msg,self.lookup,None)
        n=dict(project_name={'value':'Project Flare'},target_devices={'codenames':[selection],'marketing_names':[]},donor_devices=[],excluded_devices=[])
        keys=[i for i,x in enumerate(dev,1) if x['code']==selection]
        self.assertTrue(keys)
        reconcile(n,dict(targets=keys),msg,self.lookup,None,None)
        return n['target_devices']['codenames']
    def test_name(self):
        self.assertEqual(self.case('#Flare #garnet #Android15 #OFFICIAL\nProject Flare v1.1 - OFFICIAL | Android 15','flare'),['garnet'])
    def test_pair(self):
        self.assertEqual(self.case('#Cereus\n📱 Redmi 6/6A (Cereus/Cactus)','cereus'),['Cereus','Cactus'])
    def test_no_pair_from_credits(self):
        self.assertEqual(self.case('#cereus\nCredits for Redmi 6/6A (Cereus/Cactus)','cereus'),['cereus'])
