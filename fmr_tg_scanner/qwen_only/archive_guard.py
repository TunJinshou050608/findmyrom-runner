"""Detect explicit ROM filename vs selected target conflicts before issuing a candidate."""
import re
from .titles import clean,filenames
from .declarations import suffix_only

def check(msg,normalized,lookup,profile):
    if not normalized or normalized['resource_kind']!='rom':return None
    targets=normalized['target_devices']
    expected={profile} if profile else set()
    for s in targets['codenames']+targets['marketing_names']:
        expected.update(code for code in (lookup.resolve_codename(s),lookup.resolve_marketing(s)) if code)
    if not expected:return None
    project=clean(normalized['project_name']['value'])
    for filename in filenames(msg):
        base=filename.lower().removesuffix('.txt').removesuffix('.zip')
        parts=re.split('[-_]+',base)
        if len(parts)<3 or len(parts[0])<3:continue
        if not project.startswith(clean(parts[0])) or not clean(parts[0]):continue
        if re.search(r'(?i)\b(?:firmware|gapps.only|recovery|twrp|orangefox|kernel|magisk)\b',base.replace('_',' ')):continue
        tokens={v for v in parts[1:] if re.fullmatch(r'[a-z][a-z0-9]{3,}',v) and not suffix_only(v)
                and v not in {'release','official','unofficial','vanilla','gapps','microg','user','userdebug','community','stable','nightly','weekly','global','india','china','extended','beta','test','signed','alpha','android','build','update','aosp','port','pixel','core','lite','plus','full','lineage','google','mod','final','vendor'}}
        models={v for v in tokens if re.fullmatch(r'(?:rmx|cph|x|sm)\d{3,6}[a-z]?',v)}
        if models:
            if not all(any(v.lower()==alias.lower() for code in expected for alias in lookup.names.get(code,[])) for v in models):return 'archive_target_conflict'
            continue
        codes={lookup.resolve_codename(v) for v in tokens}-{None}
        if codes and not codes<=expected:return 'archive_target_conflict'
    return None
