"""Check the actual selection against device declarations, brands and ROM filenames."""
import re
from copy import deepcopy
from .extended import extract as prior
from .realtime import options
from .titles import clean,filenames
def brands(text):
    labels=re.findall(r'(?i)\b(?:vivo|iqoo|realme|oneplus|oppo|infinix|tecno|itel|motorola|asus|samsung|xiaomi|poco|redmi|zte|nokia|honor|huawei|nothing)\b',text.casefold())
    return {'xiaomi' if v in ('xiaomi','poco','redmi') else 'vivo' if v=='iqoo' else v for v in labels}

def wrong_brand(codes,lines,lookup):
    wanted=brands(' '.join(lines))
    if not wanted:return False
    for code in codes:
        actual=brands(' '.join(lookup.names.get(code,())))
        if actual and actual.isdisjoint(wanted):return True
    return False
from .archive_guard import check
from .voluntary import reviewed
from .selectfacts import node

def payment_text(msg):
    return reviewed(msg)

def author(msg,raw):
    for line in [s.strip() for s in msg['raw_text'].splitlines() if s.strip()]:
        m=re.fullmatch(r'(?i)(?:by|maintainer)\s*[:=-]?\s*([^\W\d_][\w∂.-]{1,25}(?: [\w∂.-]{1,25}){0,2})',line)
        if m and not re.search(r'(?i)\b(?:thanks|tester|support|follow|developer|anonymous|channel|unknown|default|team|group|credits?|owner)\b',m[1]):
            yield m[1],line
        m=re.fullmatch(r'(?i)(?:by|maintainer)\s*[:=-]?\s*(@[a-z][a-z0-9_]{3,31})\s*[|•-]\s*(?:donate|buy me a coffee)\W*',line)
        if m:yield m[1],line

def validate(n,msg,raw,lookup,profile,channel,holds):
    lines=[s.strip() for s in msg['raw_text'].splitlines() if s.strip()]
    dev,_=options(msg,lookup,profile)
    declared=[x for x in dev if x['quote'] and re.match(r'(?i)^\W*(?:target )?devices?\s*[:=-]',x['quote'])]
    targets=n['target_devices']
    if len(declared)==1 and not any((raw.get('excluded'),raw.get('donors'),n['excluded_devices'],n['donor_devices'])) and not re.search(r'(?i)\b(?:port|ported|not for|unsupported|except|exclude)\b',msg['raw_text']):
        x=declared[0]
        if not profile or x['code']==profile:
            targets.update(codenames=[x['value']] if x['via']=='code' else [],marketing_names=[x['value']] if x['via']=='name' else [],evidence_quote=x['quote'])
            channel=None
    codes={channel} if channel else set()
    for v in targets['codenames']+targets['marketing_names']:
        codes.update(c for c in (lookup.resolve_codename(v),lookup.resolve_marketing(v)) if c)
    for s in lines[:8]:
        if re.match(r'(?i)^\W*(?:for|devices?|target|supported devices?)\b',s) and wrong_brand(codes,[s],lookup):
            holds.append('brand_conflict')
    if check(msg,n,lookup,channel):holds.append('archive_target_conflict')
    return channel

def extract(raw,msg,lookup,profile,normalize):
    try:
        d=deepcopy(raw)
        if not isinstance(d,dict) or not d.get('release'):return prior(d,msg,lookup,profile,normalize)
        lines=[s.strip() for s in msg['raw_text'].splitlines() if s.strip()]
        for line in lines[:4]:
            m=re.match(r'^([A-Za-z][\w .-]{1,35}?)\s+-\s+(\d+(?:\.\d+){1,3})\s+-\s+(?:Un)?official\b',line,re.I)
            if m and clean(m[1])==clean(d.get('project')) and str(d.get('version')).lower().lstrip('v')==m[2]:
                d['version']=m[2]
        def annotated(item,original):
            if not item['maintainer']['evidence_quote']:
                matched=list(author(original,d))
                if len(matched)==1:
                    value,s=matched[0]
                    item['maintainer']=dict(handle=value if value.startswith('@') else None,
                        display_name=None if value.startswith('@') else value,evidence_quote=s)
            return normalize(item,msg)
        n,h,c=prior(d,payment_text(msg),lookup,profile,annotated)
        if not n or n['decision']!='eligible':return n,h,c
        c=validate(n,msg,d,lookup,profile,c,h)
        return n,h,c
    except (ValueError,KeyError,AttributeError,IndexError,TypeError):
        return None,['schema'],None
