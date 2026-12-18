"""Local evidence from multi-line declarations; no new calls, no DS inputs."""
from copy import deepcopy
import re
from .harden import extract as prior,payment_text,validate
from .realtime import options
from .selectfacts import node
from .titles import clean,filenames

def declarations(lines,lookup):
    # Only accept complete unambiguous lists, never a partial split.
    for i,s in enumerate(lines[:9]):
        if i+1>=len(lines):continue
        if re.fullmatch(r'(?i)\W*(?:supported devices?|target devices?)\s*:',s):
            codes=re.split(r'\s*[|,/]\s*',lines[i+1])
            if 1<=len(codes)<=8 and all(re.fullmatch(r'[a-zA-Z0-9_-]{4,}',t) and lookup.resolve_codename(t) for t in codes):
                return dict(codenames=codes,marketing_names=[],evidence_quote=s+'\n'+lines[i+1])
    return None

def signatures(lines):
    for i,s in enumerate(lines):
        if re.fullmatch(r'(?i)\W*(?:ported and modified by|maintainers?|maintaner|built by|by)\s*:',s) and i+1<len(lines):
            if re.fullmatch(r'@[a-zA-Z][\w]{3,31}',lines[i+1]):
                yield lines[i+1],s+'\n'+lines[i+1]
        m=re.fullmatch(r'(?i)\W*(?:By|Maintaner|Maintainers?)[: -]+(@[a-z][\w]{3,31})(?:(?:\s+&?\s*)@[a-z][\w]{3,31})*(?:\s*\|\s*Donate)?',s)
        if m:yield m[1],s
        # The compact release template uses a gear directly after an ID row.
        if i<6 and any('🆔' in x for x in lines[:6]):
            m=re.fullmatch(r'⚙️?\s+([A-Za-z][\w.-]{3,25})',s)
            if m and m[1].lower() not in ('settings','changelog','support','kernel','firmware','device','download'):yield m[1],s

def extract(raw,msg,lookup,profile,normalize):
    if not isinstance(raw,dict) or raw.get('release') is not True:return prior(raw,msg,lookup,profile,normalize)
    d=deepcopy(raw)
    # Handles are people, never donor phone models.
    if isinstance(d.get('donors'),list):
        d['donors']=[t for t in d['donors'] if not (isinstance(t,str) and re.fullmatch(r'@[a-zA-Z][\w]{3,31}',t) and t in msg['raw_text'] and not lookup.resolve_codename(t) and not lookup.resolve_marketing(t))]
    lines=[s.strip() for s in msg['raw_text'].splitlines() if s.strip()]
    def fix(item,original):
        if not item['maintainer']['evidence_quote']:
            pairs=list(signatures(lines))
            if len(pairs)==1:
                who,quote=pairs[0]
                item['maintainer']=dict(handle=who if who.startswith('@') else None,display_name=who if not who.startswith('@') else None,evidence_quote=quote)
        if not d.get('donors') and not d.get('excluded') and not re.search(r'(?i)\b(?:not for|unsupported|except|donor|excluded?|incompatible)\b',msg['raw_text']):
            group=declarations(lines,lookup)
            if group:item['target_devices']=group
        if item['resource_kind']=='recovery' and not item['target_devices']['codenames'] and not item['target_devices']['marketing_names'] and not d.get('donors') and not d.get('excluded'):
            tested=[m for s in lines if (m:=re.fullmatch(r'(?i)\W*Tested on (RMX\d{4})\s*By:.*',s))]
            if len(tested)>=2 and all(lookup.resolve_marketing(m[1]) or lookup.resolve_codename(m[1]) for m in tested) and not re.search(r'(?i)\b(?:fail(?:ed)?|not working|unsupported|bricked)\b',msg['raw_text']):
                item['target_devices']=dict(codenames=[m[1] for m in tested],marketing_names=[],evidence_quote='\n'.join(m[0] for m in tested))
        if item['resource_kind']=='rom':
            for s in lines[:5]:
                build=re.fullmatch(r'([A-Za-z]+)\s+(V\d+(?:\.\d+){3,5}\.DEV)_([1][0-9])\.0\.?\s*\|\s*A\3',s)
                if build and build[1].lower() not in ('linux','kernel','android','firmware','vendor'):
                    item.update(project_name=node(build[1],s),project_version=node(build[2],s),android_version=node(build[3],s))
                # ID card or pipe-delimited platform, distinct from build version.
                label=re.fullmatch(r'🆔\s*(?:v[0-9.]+\s*\|\s*([QRST])|(\d{1,2}(?:\.0)?)\s*\|\s*(?:Pie|[QRST]))',s)
                if label and label[2]:item['android_version']=node(label[2],s)
                m=re.match(r'^([\w .-]+)\s+(\d+\.\d+)[^|]{0,35}\|\s*(1\d(?:\.\d)?)\s*\|',s)
                if m and clean(d.get('project')).removesuffix('os')==clean(m[1]).removesuffix('os') and str(d.get('version'))==m[2]:
                    item['project_name']=node(m[1].strip(),s)
                    item['project_version']=node(m[2],s)
                    item['android_version']=node(m[3],s)
                m=re.match(r'^([a-zA-Z]+\s+[A-Za-z]+)\((\d+\.\d+\.\d+)\)\s+(V\d+)\s+[^|]*\|\s*Android\b',s)
                if m and str(d.get('version')) in (m[2],m[3]) and not re.search(r'(?i)kernel|linux|firmware|vendor',s.split('|')[0]):
                    item['project_name']=node(m[1],s)
                    item['project_version']=node(m[3],s)
                    a=re.search(r'(?i)Android (1[0-9])\b',s)
                    if a:item['android_version']=node(a[1],s)
        return normalize(item,msg)
    n,h,c=prior(d,msg,lookup,profile,fix)
    if not n or n['decision']!='eligible':return n,h,c
    if not n['android_version']['value'] and n['resource_kind']=='rom':
        for s in lines[:5]:
            m=re.fullmatch(r'🆔\s*v\d+(?:\.\d+)+\s*\|\s*([QRST])',s)
            if m:n['android_version']=node(str(10+'QRST'.index(m[1])),s)
    if n['resource_kind']=='rom' and not n['project_version']['value']:
        targets=n['target_devices']
        codes={c} if c else set()
        for term in targets['codenames']+targets['marketing_names']:
            codes.update(x for x in (lookup.resolve_codename(term),lookup.resolve_marketing(term)) if x)
        tags={}
        for f in filenames(msg):
            m=re.fullmatch(r'(?i)([a-z0-9]+)[_-](v\d+\.\d+(?:\.\d+)?)(?:-[a-z]+)?-([a-z0-9]+)-(?:gapps|vanilla|official|unofficial)-[\w.-]+\.zip',f)
            if m and clean(m[1])==clean(n['project_name']['value']) and any(x in codes for x in (lookup.resolve_codename(m[3]),lookup.resolve_marketing(m[3]))):
                tags[m[2]]=f
        if len(tags)==1:n['project_version']=node(*next(iter(tags.items())))
    from .archive_platform import platform
    platform(msg,n,lookup,c)
    if c:
        for m in re.finditer(r'(?i)\b(?:attention|for|device:)\s+([a-z0-9_-]{4,})\s+(?:miui\s+)?users\b',msg['raw_text']):
            if lookup.resolve_codename(m[1]) not in (None,c):h.append('channel_conflict')
    return n,h,c
