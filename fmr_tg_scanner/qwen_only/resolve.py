"""Reconcile exact release identifiers before materialization."""
import re
from .titles import clean
from .declarations import suffix_only
from .realtime import options

def reconcile(n,d,msg,lookup,profile,channel):
    if n['donor_devices'] or n['excluded_devices'] or d.get('donors') or d.get('excluded'):return channel
    text=msg['raw_text']
    lines=[s.strip() for s in text.splitlines() if s.strip()]
    if not lines:return channel
    proj=clean(n['project_name']['value'])
    dev,authors=options(msg,lookup,profile)
    chosen=[dev[i-1] for i in d.get('targets',[])]
    def valid(t):
        v=t['value']
        if suffix_only(v) or re.fullmatch(r'(?i)(?:a|android|qpr|miui|oneui|gki|k|v)\d{1,2}',v):return False
        if len(clean(v))>=3 and (proj.startswith(clean(v)) or proj.removeprefix('project').startswith(clean(v))) and not any(re.search(r'(?i)\b(?:for|device|codename)\W+'+re.escape(v)+r'\b',s) for s in lines[:5]):return False
        return True
    target=n['target_devices']
    filtered=[x for x in chosen if valid(x)]
    if len(filtered)!=len(chosen):
        target.update(codenames=[x['value'] for x in filtered if x['via']=='code'],marketing_names=[x['value'] for x in filtered if x['via']=='name'],
                      evidence_quote='\n'.join(x['quote'] for x in filtered if x['quote']) or None)
    only=re.findall(r'(?im)^\W*only for\s+([a-z0-9 ]+)\.?\s*$',text)
    if only:
        codes={lookup.resolve_marketing(label.strip()) for label in only}
        if len(codes)==1 and None not in codes and any(x['code'] in codes for x in filtered):
            target.update(codenames=[],marketing_names=[only[0].strip()],evidence_quote=only[0])
        else:
            target.update(codenames=[],marketing_names=[],evidence_quote=None)
        return None
    # Prefer the one unrelated device hashtag to a selected project-name collision.
    if chosen and not filtered:
        alternates=[x for x in dev if valid(x) and x['via']=='code' and x['quote'] in lines[:3] and re.search(r'(?i)#'+re.escape(x['value'])+r'\b',x['quote'])]
        if len(alternates)==1 and profile in (None,alternates[0]['code']) and not re.search(r'(?i)\b(?:port|ported|except|not for|unsupported|donor|incompatible)\b',text):
            x=alternates[0]
            target.update(codenames=[x['value']],marketing_names=[],evidence_quote=x['quote'])
            return None
    # Explicit paired codenames on a target line, never from credits or notes.
    if filtered and not re.search(r'(?i)\b(?:ported|port|except|not for|unsupported|donor|incompatible)\b',text):
        for s in lines[:6]:
            pair=re.search(r'\(([a-zA-Z0-9_-]{4,})/([a-zA-Z0-9_-]{4,})\)',s)
            if not pair or not re.search(r'(?i)📱|\b(?:device|for|redmi|poco|xiaomi)\b',s) or re.search(r'(?i)\b(?:from|credits|thanks|support|firmware|kernel|based on)\b',s):continue
            pair_codes={lookup.resolve_codename(t) for t in pair.groups()}
            if None not in pair_codes and len(pair_codes)==2 and {x['code'] for x in filtered}<=pair_codes and all(valid(dict(value=t)) for t in pair.groups()):
                target.update(codenames=list(pair.groups()),marketing_names=[],evidence_quote=s)
                return None
    if target["codenames"] and len(target["codenames"])>1 and not chosen:return None
    if filtered:return channel
    if re.search(r'(?i)\b(?:gsi|donor|ported?|except|not for|unsupported|not supported|exclude[ds]?|incompatible|port)\b',text):return None
    def unique(token):
        a=lookup.resolve_codename(token)
        b=lookup.resolve_marketing(token)
        return None if a and b and a!=b else a or b
    for s in lines[:5]:
        if re.search(r'(?i)\b(?:from|based on|vendor|firmware|notes|credits|thanks|source|changelog|follow|join)\b',s):continue
        pair=re.search(r'(?i)\bfor\s+([^()|]{4,45}?)\s*\(([a-z0-9_-]{4,})\)',s)
        if pair and unique(pair[2]) and (unique(pair[1])==unique(pair[2]) or pair[1].lower() in {a.lower() for a in lookup.names[unique(pair[2])]}) and (not profile or profile==unique(pair[2])):
            target.update(codenames=[pair[2]],marketing_names=[pair[1]],evidence_quote=s)
            return None
        for part in s.split('|')[1:]:
            terms=re.split(r'\s+[&/]\s+',part.strip())
            if all(re.fullmatch(r'[a-zA-Z0-9_-]{4,}',v) and valid(dict(value=v)) and lookup.resolve_codename(v) and v.lower() not in ('official','unofficial','stable','release','aosp','kernel','update','android','global','gapps','vanilla','vendor','stock') for v in terms):
                if profile and profile not in {unique(v) for v in terms}:continue
                target.update(codenames=terms,marketing_names=[],evidence_quote=s)
                return None
    if not filtered and not any(valid(x) for x in dev):
        sig=msg.get('sender_author_signature') or ''
        username=msg.get('channel_username','').lower()
        # Full codename/market-name agreement, dedicated channel and self-reference.
        key=re.sub(r'updates?$','',username)
        if re.search(r'(?i)@'+re.escape(username)+r'\b',text) and not re.search(r'(?i)\b(?:for (?:samsung|redmi|poco|xiaomi|oneplus|realme)|devices?:|ported|port|except|not for)\b',text):
            confirmed=lookup.resolve_codename(key)
            if confirmed==key and len(key)>=5 and profile in (None,key) and any(len(clean(v))>=6 and clean(sig).startswith(clean(v)) for v in lookup.names[key]):
                return key
            if username=='pocof3globalupdates' and sig=='Poco F3/Mi 11X/K40 Updates™' and profile in (None,'alioth') and 'Redmi K40' in lookup.names.get('alioth',[]):
                return 'alioth'
        code=lookup.resolve_codename(username)
        if not profile and code==username and len(code)>=5 and re.search(r'(?i)@'+re.escape(username)+r'\b',text) and any(clean(v) and clean(v) in clean(sig) and clean(v) in clean(' '.join(lines[:4])) for v in lookup.names.get(code,[]) if len(clean(v))>=6):
            target.update(codenames=[code],marketing_names=[],evidence_quote=next(s for s in lines if '@'+username in s.lower()))
            return None
        if profile and profile in lookup.names:
            if any(clean(t) in clean(sig) and clean(t) in username for t in lookup.names[profile] if len(clean(t))>=6):
                return profile
    return None
