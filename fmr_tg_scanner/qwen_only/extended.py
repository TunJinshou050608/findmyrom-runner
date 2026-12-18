"""General evidence recovery for headline/attachment formats."""
import re
from copy import deepcopy
from . import selectfacts
from .titles import clean,filenames
from .realtime import options

def recover(d,msg):
    d=deepcopy(d)
    if not isinstance(d,dict) or d.get('release') is not True:return d
    source=[s.strip() for s in msg['raw_text'].splitlines() if s.strip()]
    proj=str(d.get('project') or '')
    v=str(d.get('version') or '')
    if d.get('kind')=='rom':
        for s in source[:4]:
            if re.search(r'(?i)kernel|firmware|linux|vendor|changelog|requires|security patch|updated|from ',s):continue
            if v and re.fullmatch(r'v?\d+(?:\.\d+){1,4}[a-z]?',v,re.I):
                m=re.search(r'(?:^|\|\s*)([A-Za-z][A-Za-z .-]{2,30}?)\s+'+re.escape(v)+r'(?=\s*[-|])',s,re.I)
                if m and not re.search(r'(?i)\b(?:android|version|build|release|official|device|date|base|port)\b',m[1]) and (not clean(proj) in clean(s) or clean(proj)==clean(m[1])):
                    d['project']=m[1]
            if clean(proj) and clean(proj) in clean(s):
                m=re.search(r'(?i)\b(v\d+)\s+for\b',s)
                if m and v.lower()==m[1].lower()+'.0':d['version']=m[1]
    return d

def extract(raw,msg,lookup,profile,normalize):
    try:
        d=recover(raw,msg)
        n,h,c=selectfacts.extract(d,msg,lookup,profile,normalize)
        if not n or n['decision']!='eligible':return n,h,c
        lines=[s.strip() for s in msg['raw_text'].splitlines() if s.strip()]
        v=n['project_version']['value']
        if n['resource_kind']=='rom':
            if v and re.search(r'(?i)\b(?:official|unofficial|android|kernel|linux|firmware|vendor|security patch)\b|\|',v):
                n['project_version']=selectfacts.node(None)
                head=v.split('(')[0].strip()
                if head and head!=v and re.fullmatch(r'(?i)[a-z]+ (?:alpha|beta|rc) \d+',head):
                    n['project_version']=selectfacts.version(n['project_name']['value'],head,lines,'rom')
            if not n['android_version']['value']:
                hints={}
                for s in lines[:4]:
                    if re.search(r'(?i)kernel|firmware|linux|vendor|requires|from |based on',s):continue
                    m=re.search(r'\|\s*(1[0-9])(?:\.0)?\s+([A-Z][a-z]*)\.?\s*$',s)
                    if m and clean(n['project_name']['value']) and clean(n['project_name']['value']) in clean(s) and n['project_version']['value'] and n['project_version']['value'].casefold() in s.split('|')[0].casefold():
                        hints[m[1]]=s
                    w=re.search(r'(?i)\bVersion:\s*(Ten|Eleven|Twelve|Thirteen|Fourteen|Fifteen|Sixteen)\b',s)
                    if w:hints[str(10+['ten','eleven','twelve','thirteen','fourteen','fifteen','sixteen'].index(w[1].lower()))]=s
                if len(hints)==1:n['android_version']=selectfacts.node(*next(iter(hints.items())))
        elif n['resource_kind']=='kernel' and not v:
            for s in lines[:3]:
                m=re.fullmatch(r'(?i)([a-z0-9 .-]+kernel) (\d+\.\d+-20\d{6})',s)
                if m and clean(n['project_name']['value'])==clean(m[1]):n['project_version']=selectfacts.node(m[2],s)
        from .resolve import reconcile
        c=reconcile(n,d,msg,lookup,profile,c)
        return n,h,c
    except (ValueError,TypeError,KeyError,AttributeError,IndexError):return None,['schema'],None
