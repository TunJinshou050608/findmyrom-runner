import unittest

from fmr_tg_scanner.qwen_only.paid import access


class TestQwenPaid(unittest.TestCase):
    def check_text(self, expected, examples):
        for text in examples:
            for flag in (True, False):
                with self.subTest(text=text, model_paid=flag):
                    self.assertEqual(access({'raw_text': text}, flag), expected)

    def test_explicit(self):
        self.check_text('block', [
            '#Paid_ROM', 'ＰＡＩＤ build', 'pa\u200bid release', 'Paid members only',
            'Payment required', 'Purchase required', 'Pay to download', 'donation required',
            'donors only', 'Must donate', 'Sponsor to unlock', 'Buy this ROM', 'Price: $5',
            '收费包', '付 費版', '赞助后解锁', '付款后下载', '必须购买', '付费会员专享',
            'Rom berbayar', 'ROM de pago', 'Платная сборка', 'روم مدفوع', '유료 롬',
            'Buy me a coffee\nPaid only', 'Paid ROM, no free download',
            'Paid ROM\nFree download manager', 'No payment for support. Pay to download',
            'Free download manager. Paid ROM', 'Free download but paid members only',
            'Optional donation for the developer. Pay to download',
            'Optional membership to support us, payment required to download',
            'No need to pay for the theme, Donate $5 to unlock',
            'ROM price $0.50',
            '强制捐赠', '赞助10元解锁', 'Donate $5 to unlock', 'Pay $5 to get it', 'ROM ₹199', 'Patreon only',
        ])

    def test_optional_unrelated_and_clearly_free(self):
        self.check_text('open', [
            'Donate $5 optional', 'Donations welcome', 'Buy me a coffee', 'Buy us a beer',
            '自由下载，自愿捐赠', 'Download\nDonate via PayPal',
            'Ko-fi', 'unpaid', 'free ROM',
            'Google Pay', 'Pay to unlock bootloader', 'Paid themes available',
            'No payment required', 'Not a paid build', 'Formerly paid ROM, now free',
            'Price: $0', '无需付费下载', '不收费', '自愿赞助', '增加付费主题',
            'Paid mirror or free download', 'Paid ROM now free', '付费版现已免费',
            'Optional paid subscription', 'Paid version available', '另有付费版',
            'Paid ROM\nNow free', 'Optional sponsor', 'Pay for support',
            'No need to pay to download', 'Download for free', 'Donation not required',
            'Patreon optional', 'Paid membership is optional', 'Optional membership',
        ])

    def test_ambiguous_access_terms_require_review(self):
        self.check_text('review', [
            'VIP', 'Checkout', 'Buy now', '会员专享', 'Buy', 'Purchase', '购买',
            'Patreon: example', '₹199', 'Donate\n$5',
            'ExampleOS v2.1\nDownload for supporters only',
            'ExampleOS v2.1. The ROM may require payment',
            'ExampleOS v2.1\n可能需要付费', 'Paid firmware?',
            'Optional donation welcome. Ask for price', 'Paid ROM or free download?',
            'ExampleOS, not free to download', 'ROM price TBD',
        ])

    def test_model_flag_without_explanatory_evidence(self):
        for text in ('Standalone build v1.2', 'PremiumROM', 'https://example.org/paid-rom',
                     'https://buymeacoffee.com/dev', 'Free download manager'):
            with self.subTest(text=text):
                self.assertEqual(access({'raw_text': text}, False), 'open')
                self.assertEqual(access({'raw_text': text}, True), 'review')

    def test_other_fields(self):
        for msg in [{'link_items': [{'label': 'Purchase to download'}]},
                    {'attachment_names': ['my-PAID-ROM.zip']},
                    {'file_attachment_name': 'Paid_build.zip'}]:
            self.assertEqual(access(msg, False), 'block')
        msg = {'link_items': [{'url': 'https://example.org/paid-rom'}],
               'reply_text': 'Paid ROM'}
        self.assertEqual(access(msg, False), 'open')
        self.assertEqual(access(msg, True), 'review')
        self.assertEqual(access({'link_items': [{'label': 'Members only'}]}, False), 'review')

    def test_schema(self):
        for signal in [None, 1, 'false', {}, []]:
            self.assertEqual(access({}, signal), 'review')
