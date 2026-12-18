"""Reconcile recognized ROM archive formats only when identity matches the post."""
import re
from .titles import clean,filenames

def package_version(msg,n):
    if n['resource_kind']!='rom':return None
    project=clean(n['project_name']['value']).removeprefix('the').removesuffix('project')
    codes={clean(x) for x in n['target_devices']['codenames']}
    if len(project)<4 or not codes:return None
    hits={}
    for item in filenames(msg):
        name=item.removesuffix('.txt')
        if not clean(name).startswith(project):continue
        form1=re.fullmatch(r'([\w.]+)-(\d+(?:\.\d+){1,3})-20\d{6}(?:-\d{4,6})?-(?:NIGHTLY|RELEASE|STABLE|OFFICIAL)-([\w]+)\.zip',name,re.I)
        form2=re.fullmatch(r'([\w.]+)Android-\d+(?:\.\d+)?-20\d{6}-([\w]+)-v(\d+(?:\.\d+){1,3})\.zip',name,re.I)
        if form1 and clean(form1[1])==project and clean(form1[3]) in codes:hits[form1[2]]=item
        if form2 and clean(form2[1])==project and clean(form2[2]) in codes:hits[form2[3]]=item
    if len(hits)==1:
        v,q=next(iter(hits.items()))
        return dict(value=v,evidence_quote=q)

def explicit_version(source,project):
    for s in source[:10]:
        build=re.match(r'^([a-zA-Z0-9.]+)\s+(OS\d+(?:\.\d+){3}\.[A-Z]{7})\s*\|\s*Android\s*\d+',s)
        if build and clean(build[1])==clean(project):
            return dict(value=build[2],evidence_quote=s)
        text=re.fullmatch(r'[^\w]*Version\s*:\s*([A-Za-z]{2,12}(?:-[A-Za-z]{2,16}){1,3})',s)
        if text and clean(project).startswith(clean(text[1].split('-')[0])) and not re.search(r'(?i)kernel|firmware|android|linux|official|build',text[1]):
            return dict(value=text[1],evidence_quote=s)

def archive_tag(msg,n):
    project=clean(n['project_name']['value'])
    codes={clean(x) for x in n['target_devices']['codenames']}
    if n['resource_kind']!='rom' or len(project)<3 or not codes:return None
    hits={}
    for item in filenames(msg):
        name=item.removesuffix('.txt')
        m=re.fullmatch(r'(?i)([a-z0-9_]+)-(v\d+(?:\.\d+)+)-([a-z0-9_]+)-20\d{6}-\d{4}-(?:UN)?OFFICIAL\.zip',name)
        if m and clean(m[1])==project and clean(m[3]) in codes:hits[m[2]]=name
        alias=clean(n['project_name']['value']).removesuffix('rom').removesuffix('os')
        alt=re.fullmatch(r'(?i)([a-z]+)OS-[a-z]+-(v\d+(?:\.\d+)+)-([a-z0-9]+)-[a-z]+-20\d{6}-\d{4}-gapps\.zip',name)
        if alt and len(alias)>=4 and clean(alt[1])==alias and clean(alt[3]) in codes:
            hits[alt[2]]=item
    if len(hits)==1:
        v,s=next(iter(hits.items()))
        return dict(value=v,evidence_quote=s)

def platform(source):
    hits={}
    for line in source[:10]:
        if re.search(r'(?i)kernel|linux|firmware|vendor|changelog|based on',line):continue
        m=re.search(r'(?i)\bVersion\s*:\s*(?:v?\d+(?:\.\d+)*\s*\((Pie|[QRST])\)|(Ten) with GApps)',line)
        if m:hits[{'pie':'9','ten':'10','q':'10','r':'11','s':'12','t':'13'}[(m[1] or m[2]).lower()]]=line
    if len(hits)==1:
        v,q=next(iter(hits.items()))
        return dict(value=v,evidence_quote=q)

def repair(n,holds,source,msg):
    if n['resource_kind']!='rom':return
    labels={'ten':'10','eleven':'11','twelve':'12','thirteen':'13','fourteen':'14','fifteen':'15','sixteen':'16'}
    project=n['project_name']['value']
    version=n['project_version']
    alternative=explicit_version(source,project)
    if not version['value'] or 'no_project_anchor' in holds:
        alternative=alternative or package_version(msg,n) or archive_tag(msg,n)
    for s in source[:12]:
        found=re.fullmatch(r'[^\w]*(?:(\w+) )?Version\s*:\s*([a-z]+)',s,re.I)
        if found and (not found[1] or clean(project).startswith(clean(found[1]))):
            word=found[2].lower()
            named=found[1] and len(found[1])>=4 and len(word)>=4 and word not in ('official','unofficial','stable','unknown','update','gapps','android','nightly','kernel','latest','build','release')
            if named or word in labels or word in ('lts','elts'):
                alternative=dict(value=found[2],evidence_quote=s)
        region=re.match(r'(?i)^([a-z]+ [a-z]+OS) (?:CHINA|GLOBAL|INDIA) (\d+(?:\.\d+){3})$',s)
        if region and len(clean(project))>=5 and clean(region[1]).endswith(clean(project)):
            alternative=dict(value=region[2],evidence_quote=s)
        rom=re.match(r'^HyperOS (\d+(?:\.\d+){3}\.[A-Z]{7})\s*\|',s)
        if rom and clean(project)=='hyperos':
            alternative=dict(value=rom[1],evidence_quote=s)
    if alternative:
        n['project_version']=alternative
        holds[:]=[x for x in holds if x not in ('not_literal','no_numeric_release','no_project_anchor','mixed_fields')]
    file_hint=archive_tag(msg,n)
    if file_hint and (n['project_version']['value'] or '').casefold() in labels:
        release=n['project_version']
        n['android_version']=dict(value=labels[release['value'].casefold()],evidence_quote=release['evidence_quote'])
        n['project_version']=file_hint
        holds[:]=[x for x in holds if x!='android_evidence']
    platform_hint=platform(source)
    if platform_hint and ('android_evidence' in holds or not n['android_version']['value']):
        n['android_version']=platform_hint
        holds[:]=[x for x in holds if x!='android_evidence']
    if not n['android_version']['value'] and n['project_version']['value']:
        matches={}
        for item in msg.get('link_items',[]):
            if not isinstance(item,dict):continue
            label=item.get('label') or ''
            if not clean(project) or clean(project) not in clean(label) or clean(n['project_version']['value']) not in clean(label):continue
            found=re.search(r'(?i)\binitial A(1[0-9]) Build\b',label)
            if found:matches[found[1]]=found[0]
        if len(matches)==1:
            value,quote=next(iter(matches.items()))
            n['android_version']=dict(value=value,evidence_quote=quote)
