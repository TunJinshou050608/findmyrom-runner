"""Check access terms for the current package before publication."""
import re
import unicodedata
from urllib.parse import unquote


def _fields(msg):
    # A quoted parent may refer to a different build. URLs are not access terms.
    yield msg.get('raw_text')
    yield msg.get('file_attachment_name')
    for key in ('attachment_names', 'link_items'):
        items = msg.get(key) or []
        if not isinstance(items, (list, tuple)):
            items = [items]
        for item in items:
            if isinstance(item, dict):
                for field in ('label', 'text', 'name'):
                    yield item.get(field)
            else:
                yield item


def _lines(value):
    text = re.sub(r'(?i)(?:https?://|www\.)\S+', ' ', str(value or ''))
    text = unicodedata.normalize('NFKC', unquote(text)).casefold()
    text = ''.join(c for c in text if unicodedata.category(c) != 'Cf')
    for line in text.splitlines():
        line = re.sub(r'[_•|/+:=#*\-]+', ' ', line)
        line = re.sub(r'(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])', '', line)
        for clause in re.split(r'[;；]|(?<=[.!?。！？])\s+|\b(?:but|however)\b|但是|不过', line):
            if clause := ' '.join(clause.split()):
                yield clause


_PACKAGE = r'(?:rom|build|release|download|access|firmware|zip|package|update)'
_POSITIVE_AMOUNT = r'(?:[1-9]\d*(?:\.\d+)?|0\.0*[1-9]\d*)'
_AMOUNT = rf'(?:(?:[$₹€£¥]|usd|inr|idr|eur|rs\.?|rp)\s*{_POSITIVE_AMOUNT}|{_POSITIVE_AMOUNT}\s*(?:元|美元|卢比|₽|usd\b|inr\b))'
_GATE = re.compile(
    rf'\b(?:paid\s*(?:{_PACKAGE}|only|version|edition|subscription|membership)|'
    rf'{_PACKAGE} (?:is )?paid|buy (?:this |the )?{_PACKAGE}|'
    r'(?:payment|purchase|donation|donate|pay|sponsorship) (?:is )?(?:required|mandatory|compulsory)|'
    r'(?:mandatory|required|compulsory) (?:payment|purchase|donation)|must (?:pay|donate|purchase)|'
    r'(?:pay|purchase|donate|sponsor|donation|payment|buy me a coffee) (?:to|for) '
    rf'(?:the )?(?:get|unlock|access|download|{_PACKAGE})|'
    r'(?:paid membership|paid subscription|paying members?|paying customers?) (?:required|only|exclusive)|'
    r'(?:donors?|patrons?|patreon|paid members?|paying subscribers?) (?:only|exclusive)|'
    r'paywalled|платная сборка|платная прошивка|после оплаты|rom berbayar|rom de pago|rom paga|'
    r'pago obligatorio|pagamento obrigat[oó]rio|روم مدفوع|유료 롬)\b'
    rf'|\b(?:{_PACKAGE}(?: price)?|price|cost)\s*{_AMOUNT}'
    rf'|\b(?:pay|donate) {_AMOUNT} to (?:download|unlock|get|access)\b'
    r'|(?:付[费費]|收[费費])(?:包|版|下载|获取|解锁|会员|專屬|专属|rom|才能|才可|后)'
    r'|(?:强制|必须|须|需要|需|仅限)(?:先)?(?:付[费費]|付款|购买|捐赠|赞助|支付)'
    r'|(?:捐赠|赞助|支付|付款)\s*[1-9]\d*元(?:后|才|解锁|获取|下载)'
    r'|(?:捐赠|打赏|赞助|付款|购买|支付|付钱)(?:后|才能|才可|方可|解锁|获取|下载)'
    r'|(?:本包|此包|下载|获取)(?:需|须)?(?:付费|收费|付款|购买)|售价\s*[¥￥]?\s*[1-9]'
    r'|^(?:paid|收费|付费|付費|有料版|유료|مدفوع)[.!。]?$'
)
# Scope negation to the phrase, never to the entire post.
_NEGATED = re.compile(
    r'\b(?:not|no|never|formerly|previously|no longer) (?:a |an )?'
    r'(?:paid|payment|purchase|donation|pay|paywalled|charge|need to pay)\b'
    r'|\b(?:do not|don.t|need not|no need to) (?:pay|purchase|donate)\b'
    r'|\b(?:payment|purchase|donation|pay) (?:is )?(?:not |never )required\b'
    r'|(?:无需|无须|不用|不需要|不是|并非|非|免|不|原为|此前|之前|取消)(?:付费|收费|付款|购买|捐赠|赞助)'
)
_UNRELATED = re.compile(
    r'^(?:dropped|removed) (?:the )?support for (?:mlipay and )?(?:wechat|google) pay(?: completely)?[. ]*$'
    r'|\b(?:optional (?:paid (?:version|edition|subscription|membership)|subscription|membership)|'
    r'paid (?:version|edition) (?:also )?available|'
    r'paid (?:subscription|membership) (?:is )?(?:optional|voluntary))\b'
    r'|^(?:google pay|wechat pay)[.!]?$'
    r'|\b(?:paid|premium) (?:themes?|apps?|icons?|support|features?|plugins?|addons?|services?|mirrors?)\b'
    r'|\b(?:pay|donate|payment required|purchase required) (?:to |for )(?:unlock )?(?:the )?'
    r'(?:bootloader|bl|features?|themes?|support|apps?|mirrors?)\b'
    r'|(?:可选付费版|另有付费版)|(?:需|需要)?(?:付费|收费)(?:主题|功能|软件|应用|服务|支持|镜像站)|(?:付费|付款|购买)解锁(?:bl|引导程序)'
)
_FREE_PATH = re.compile(
    r'\b(?:now free|free (?:alternative|mirror|download|public link)(?! (?:manager|tool|app|guide)\b)|'
    r'(?:download|rom|build|firmware) (?:is |for )?free|free (?:rom|build|firmware|to download)|'
    r'also available for free|unpaid)\b'
    r'|\b(?:price|cost)\s*[$₹€£¥]?0(?:\.0+)?(?![.\d])'
    r'|(?:现已免费|现在免费|免费下载|免费链接|免费直链|自由下载)'
)
_NOT_FREE = re.compile(r'\b(?:not|no) (?:a )?free\b|(?:不能|没有|非)免费')
_SAME_PACKAGE_NOW_FREE = re.compile(
    r'^(?:paid (?:rom|build|release|version|edition)|(?:付[费費]|收[费費])(?:版|包))'
    r'(?:[,， ]*(?:is )?now free|现已免费|现在免费)[.!。]?$'
)
_OPTIONAL = re.compile(
    rf'\b(?:donat(?:e|ions?) (?:{_AMOUNT} )?(?:optional|welcome|via)|'
    r'voluntary donations?|optional (?:donations?|sponsor)|patreon optional|ko fi|'
    r'buy (?:me|us) a (?:coffee|beer))\b|(?:自愿|可选|隨意|随意)(?:捐赠|赞助|打赏)'
)
_AMBIGUOUS = re.compile(
    rf'\b(?:(?:vip|premium|members?|subscribers?|supporters?|early access) '
    rf'(?:only|exclusive|{_PACKAGE})|{_PACKAGE} (?:for )?(?:vip|members only|'
    r'subscribers only|supporters only)|(?:could|may|might) (?:be paid|require payment)|'
    r'check (?:the )?price|(?:ask|dm|contact) for (?:the )?price|'
    r'(?:price|cost) (?:tbd|to be announced|varies))\b'
    r'|(?:会员|會員|赞助者|贊助者)(?:专享|專享|专属|專屬|限定)'
    rf'|^(?:vip|checkout|buy(?: now)?|purchase|patreon(?: \S+)?|购买|購買|{_AMOUNT})[.!?。]?$'
)
_UNCERTAIN = re.compile(
    rf'\b(?:(?:paid (?:{_PACKAGE}|access)|payment required)\s*\?|'
    rf'(?:maybe|possibly) (?:a )?paid {_PACKAGE}|'
    rf'paid {_PACKAGE} or free (?:download|access)\s*\?)'
    r'|(?:可能|或许)(?:需要|需)?(?:收费|付费|付款|购买)|或需(?:付费|付款|购买)'
)


def access(msg, model_paid):
    """Hold ambiguous access terms and uncorroborated model flags for review."""
    if type(model_paid) is not bool:
        return 'review'
    counterevidence = False
    ambiguous = False
    for field in _fields(msg):
        lines = list(_lines(field))
        for index, line in enumerate(lines):
            if index + 1 < len(lines) and re.fullmatch(r'(?:paid (?:rom|build|version)|付费版)', line):
                if re.match(r'(?:now free|现已免费|现在免费)', lines[index + 1]):
                    counterevidence = True
                    continue
            if _SAME_PACKAGE_NOW_FREE.fullmatch(line):
                counterevidence = True
                continue
            is_optional = _OPTIONAL.search(line)
            stripped = _UNRELATED.sub(' ', _NEGATED.sub(' ', line))
            unresolved = stripped.strip(' ,，')
            unresolved, possible_payment = _UNCERTAIN.subn(' ', unresolved)
            if _GATE.search(unresolved):
                return 'block'
            non_free = _NOT_FREE.search(unresolved)
            if possible_payment or non_free or _AMBIGUOUS.search(_OPTIONAL.sub(' ', unresolved).strip()):
                ambiguous = True
            if stripped != line or is_optional or (_FREE_PATH.search(unresolved) and not non_free):
                counterevidence = True
    return 'review' if ambiguous or (model_paid and not counterevidence) else 'open'
