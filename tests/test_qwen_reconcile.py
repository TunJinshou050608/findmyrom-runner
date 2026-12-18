import unittest
from fmr_tg_scanner.attributed_extractor import (
    DeviceLookupIndex, materialize_publishable_items, normalize_stored_message,
)
from fmr_tg_scanner.qwen_only.extended import extract
from fmr_tg_scanner.qwen_only.resolve import reconcile
from fmr_tg_scanner.qwen_only.realtime import required
from fmr_tg_scanner.qwen_only.runner import QwenClient
from test_tg_v2_phase4_cleaner import _base_msg

class Guard(unittest.TestCase):
    def setUp(self):
        self.lookup=DeviceLookupIndex({'citrus':['Phone ABC'],'sweetin':['Pro Max'],'itel-a11':['A11'],'ginkgo':['Redmi Note 8']})
        self.n=dict(donor_devices=[],excluded_devices=[],target_devices=dict(codenames=[],marketing_names=[]),project_name=dict(value='Citrus Kernel'))
    def test_collisions(self):
        for token in ['#A11','Device: Pro Max','#Citrus']:
            m=dict(raw_text=token,channel_username='test')
            from fmr_tg_scanner.qwen_only.realtime import options
            devices,_=options(m,self.lookup,None)
            self.n['target_devices']['codenames']=[t['value'] for t in devices]
            reconcile(self.n,dict(targets=list(range(1,len(devices)+1))),m,self.lookup,None,None)
            self.assertEqual(self.n['target_devices']['codenames'],[])
    def test_retry(self):
        raw=dict(release=True,stock=False,paid=False,gsi=False,withdrawn=None)
        for k in ('gsi','withdrawn','stock','paid'):
            self.assertFalse(required(dict(raw,**{k:True}),{'raw_text':'news'}))
        self.assertTrue(required(raw,{'raw_text':'news'}))
        self.assertFalse(required(raw,{'raw_text':'VIP only'}))

    def test_ambiguous_terms_hold_a_release_for_review(self):
        text = 'TestOS v1.3 | Android 14\n#ginkgo\nBy @ExampleDev\nDownload'
        raw = dict(release=True, stock=False, paid=False, gsi=False, withdrawn=False,
                   kind='rom', targets=[1], writer=1, project='TestOS', version='v1.3',
                   donors=[], excluded=[])
        client = QwenClient(self.lookup, lambda msg: None, None)
        for terms, model_paid in (('\nVIP only', False), ('', True)):
            with self.subTest(terms=terms, model_paid=model_paid):
                msg = normalize_stored_message(_base_msg('channel_a', 10, text + terms))
                normalized, profile = client.resolve(msg, dict(raw, paid=model_paid))
                result = materialize_publishable_items(
                    msg, normalized, self.lookup, channel_profile_device=profile, infer_paid=False,
                )
                self.assertEqual(result['status'], 'evidence_review')
                self.assertEqual(result['reason'], 'payment_review')
                self.assertEqual(result['publishable'], [])
