"""Catalogue-backed choices. Only value may leave the local evidence store."""
import re

_WORD = re.compile(r'[a-zA-Z0-9]+(?:[-_+.][a-zA-Z0-9]+)*\+?')
_NEG = re.compile(r'(?i)\b(?:from|donors?|based on|not for|except|exclude[ds]?|unsupported|incompatible|not supported|not compatible)\b')
_ROLE = re.compile(r'(?i)\b(?:credits?|thanks|tested by|maintainer|join|follow|changelog|screenshots?|donate|sponsor)\b')
_DEVICE = re.compile(r'(?i)\b(?:target|devices?|codename|downloads?|for|supports?)\b')
_SKIP = set('''android rom androidone stable official unofficial nightly alpha beta global release
update updates security kernel linux vendor stock firmware vanilla gapps recovery gsi port
project plus mini pro ultra max edition note lite prime redmi poco samsung google pixel
realme xiaomi oneplus aosp lineageos miui hyperos channel team build source download
support backup system boot flash tester link mirror test pie tiramisu baklava vanilla
changelog guide light dark space star power fire core superior custom new first open'''.split())
_EXT = re.compile(r'(?i)^\s+(?:5g|4g|pro|lite|plus|max|ultra|prime|mini|neo|fe|se|[0-9]+[a-z]?)\b')
_SAFE = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9 ._+\-]{2,54}')

def safe(value):
    return (_SAFE.fullmatch(value) and re.search('[a-zA-Z]',value)
            and not re.search(r'(?:\d[ .+-]*){8}|[a-zA-Z0-9]{28}',value))

def _matches(text,lookup,context):
    # Mask addresses without changing offsets into the source.
    clean=re.sub(r'(?i)(?:\w+://|t\.me/|www\.|\S*@)\S+',lambda m:' '*len(m[0]),text)
    spans=list(_WORD.finditer(clean))[:90]
    i=0
    while i<len(spans):
        start=spans[i].start()
        prefix=clean[:start]
        tagged=prefix.endswith('#')
        explicit=tagged or prefix.endswith(('(','[')) or _DEVICE.search(prefix) or _NEG.search(prefix)
        for j in range(min(len(spans),i+7),i,-1):
            end=spans[j-1].end()
            value=text[start:end]
            if not safe(value) or value.lower() in _SKIP:continue
            if _EXT.match(clean[end:]):continue
            if j==i+1 and not explicit and context=='signature' and not re.search(r'(?i)\b(?:updates?|roms?|devices?|builds?)\b',clean):continue
            if j==i+1 and not explicit and context=='body' and not re.search(r'\d',value):
                if not re.match(r'(?i)^\s+Downloads?\b',clean[end:]):continue
            if len(value)<4 and not explicit:continue
            code=lookup.resolve_codename(value)
            name=lookup.resolve_marketing(value)
            if not (code or name) or (code and name and code!=name):continue
            if not code and j==i+1 and not re.search(r'\d',value) and not explicit:continue
            yield value,code or name,'code' if code else 'name',start
            i=j
            break
        else:i+=1

def options(msg,lookup,profile):
    found={}
    blocked=set()
    def add(rank,value,quote,via,code):
        if code not in found or rank<found[code][0] or (rank==found[code][0] and via=='code' and found[code][1]['via']=='name'):
            found[code]=(rank,dict(value=value,quote=quote,via=via,code=code))

    body=msg.get('raw_text') or ''
    lines=[line.strip() for line in body.splitlines() if line.strip()]
    risky=bool(_NEG.search(body) or re.search(r'(?i)\b(?:ported?|port|gsi|universal)\b',body))
    for index,line in enumerate(lines):
        if len(line)>700:continue
        negative=_NEG.search(line)
        if index>=5 and not (negative or '#' in line or _DEVICE.search(line)):continue
        for value,code,via,start in _matches(line,lookup,'body'):
            before=line[:start]
            if _ROLE.search(before):continue
            neg=list(_NEG.finditer(before))
            if neg and not re.search(r'(?i)\b(?:for|to|target)\b',before[neg[-1].end():]):
                blocked.add(code)
                continue
            if re.match(r'(?i)^\s+(?:not supported|unsupported|excluded|donor)\b',line[start+len(value):]):
                blocked.add(code)
                continue
            rank=0 if _DEVICE.search(before) or before.endswith(('(','[')) else 1 if before.endswith('#') else 2
            add(rank,value,line,via,code)
    for filename in [*(msg.get('attachment_names') or []),msg.get('file_attachment_name')]:
        if not isinstance(filename,str) or not re.fullmatch(r'(?i)[\w.+-]{4,180}\.(?:zip|img|tar|tgz|gz)',filename):continue
        for token in re.split(r'[-_.]',filename):
            if len(token)<4 or not safe(token) or token.lower() in _SKIP:continue
            code=lookup.resolve_codename(token)
            name=lookup.resolve_marketing(token)
            if code and name and code!=name:continue
            if code or (name and re.search(r'\d',token)):
                add(3,token,filename,'code' if code else 'name',code or name)
    if not risky:
        sig=msg.get('sender_author_signature') or ''
        sigs=list(_matches(sig,lookup,'signature')) if len(sig)<160 else []
        unique={code for _,code,_,_ in sigs}
        if len(unique)==1:
            for value,code,via,_ in sigs:
                if (not profile or code==profile) and (not found or code in found):
                    add(4,value,sig,via,code)
        if not found and profile and profile in lookup.names and safe(profile) and (not unique or unique=={profile}):
            add(5,profile,None,'profile',profile)
    return [item for rank,item in sorted(found.values(),key=lambda x:x[0]) if item['code'] not in blocked][:12]
