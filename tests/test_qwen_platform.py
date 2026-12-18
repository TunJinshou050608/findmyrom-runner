import unittest
from fmr_tg_scanner.attributed_extractor import DeviceLookupIndex
from fmr_tg_scanner.qwen_only.archive_platform import platform
class Platform(unittest.TestCase):
    def test_platform(self):
        lookup=DeviceLookupIndex({'phone':['Device'],'other':['Another']})
        for filename,expected in [('Example-4.0-R-OFFICIAL-phone-20210110-1120.zip','11'),('Example-4.0-R-OFFICIAL-other-20210110-1120.zip',None),('Example-3.0-Q-OFFICIAL-phone-20210110-1120.zip',None),('Another-4.0-Q-OFFICIAL-phone-20210110-1120.zip',None)]:
            n=dict(project_name=dict(value='Example'),project_version=dict(value='4.0'),android_version=dict(value=None),resource_kind='rom',target_devices=dict(codenames=['phone'],marketing_names=[]))
            platform(dict(raw_text='',attachment_names=[filename]),n,lookup,None)
            self.assertEqual(n['android_version']['value'],expected)
