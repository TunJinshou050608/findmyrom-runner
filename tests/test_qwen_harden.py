import unittest
from fmr_tg_scanner.attributed_extractor import DeviceLookupIndex
from fmr_tg_scanner.qwen_only.harden import wrong_brand,payment_text,validate
from fmr_tg_scanner.qwen_only.paid import access
class Hardening(unittest.TestCase):
    def test_brands(self):
        lookup=DeviceLookupIndex({'vivo-x50-pro':['vivo X50 Pro','x50-pro']})
        self.assertTrue(wrong_brand({'vivo-x50-pro'},['For Realme X50 Pro Player'],lookup))
        self.assertFalse(wrong_brand({'vivo-x50-pro'},['For Vivo X50 Pro'],lookup))
    def test_payment(self):
        t='• Dropped the support for mlipay and wechat pay completely'
        self.assertEqual(access(payment_text(dict(raw_text=t)),False),'open')
        for flag in ('Pay to download','Patreon only','Paid ROM','Donation required'):
            self.assertNotEqual(access(payment_text(dict(raw_text=t+'\n'+flag)),False),'open')
        self.assertEqual(access(payment_text(dict(raw_text=t)),True),'open')
    def test_explicit(self):
        l=DeviceLookupIndex({'ursa':['Mi 8 Explorer'],'beryllium':['Pocophone F1']})
        m=dict(raw_text='#ursa\nExampleOS 4.4 ursa\nDevice: Pocophone F1 (beryllium)',channel_username='test')
        n=dict(resource_kind='rom',project_name=dict(value='ExampleOS'),target_devices=dict(codenames=['ursa'],marketing_names=[]),excluded_devices=[],donor_devices=[])
        validate(n,m,{},l,None,None,[])
        self.assertEqual(n['target_devices']['codenames'],['beryllium'])
