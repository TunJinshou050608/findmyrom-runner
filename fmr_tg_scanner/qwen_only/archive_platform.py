"""Read Android branch letters only from a package matching all three identity fields."""
import re
from .titles import clean,filenames

def platform(msg,n,lookup,profile):
    if not n or n['resource_kind']!='rom' or n['android_version']['value']:return
    project=clean(n['project_name']['value'])
    version=clean(n['project_version']['value']).removeprefix('v')
    if len(project)<4 or not version:return
    t=n['target_devices']
    codes={profile} if profile else set()
    for item in t['codenames']+t['marketing_names']:
        codes.update(x for x in [lookup.resolve_codename(item),lookup.resolve_marketing(item)] if x)
    if len(codes)!=1:return
    matches={}
    for line in [s.strip() for s in msg['raw_text'].splitlines() if s.strip()][:3]:
        if project not in clean(line) or re.search(r'(?i)\b(?:kernel|linux|vendor|requires?|firmware|from|donor|changelog|baseband)\b',line):continue
        m=re.search(r'(?i)\bbased on Android (1\d|[789])\b',line)
        if m:matches[m[1]]=line
        m=re.search(r'(?i)\bv?\d+(?:\.\d+)+\s+(oreo|pie)\s+(?:initial |stable |official )?build\b',line)
        if m:matches[{'oreo':'8','pie':'9'}[m[1].lower()]]=line
    for name in filenames(msg):
        hit=re.fullmatch(r'(?i)([a-z0-9]+)-(v?\d+(?:\.\d+){1,3})-([PQRSTU])-(?:UNOFFICIAL|OFFICIAL|STABLE|BETA)-([a-z0-9_]+)-20\d{6}(?:-\d{4,6})?\.zip',name)
        if not hit or clean(hit[1])!=project or clean(hit[2]).removeprefix('v')!=version:continue
        if lookup.resolve_codename(hit[4]) not in codes:continue
        matches[str(9+'PQRSTU'.index(hit[3].upper()))]=name
    if len(matches)==1:
        v,s=next(iter(matches.items()))
        n['android_version']=dict(value=v,evidence_quote=s)
