import unittest
from fmr_tg_scanner.qwen_only import realtime
from fmr_tg_scanner.qwen_only.archive_guard import check
from fmr_tg_scanner.attributed_extractor import DeviceLookupIndex
class Archive(unittest.TestCase):
    def test_sidecar(self):
        l=DeviceLookupIndex({'sweet':['Device One'],'topaz':['Device Two']})
        n={'resource_kind':'rom','target_devices':{'codenames':['sweet'],'marketing_names':[]},'project_name':{'value':'ExampleOS Extended'}}
        msg={'raw_text':'#sweet','attachment_names':['Fox-1-sweet.zip','ExampleOS-RELEASE-topaz-GAPPS-20251201.zip']}
        self.assertEqual(check(msg,n,l,None),'archive_target_conflict')
        msg['attachment_names']=['Fox-1-topaz.zip','ExampleOS-RELEASE-sweet-GAPPS-20251201.zip']
        self.assertIsNone(check(msg,n,l,None))
