"""Resolve release identity only from header, explicit fields and package filenames."""
import re
from urllib.parse import unquote,urlsplit

def clean(s):return re.sub('[^a-z0-9]','',str(s or '').casefold())

def filenames(msg):
    paths=list(msg.get('attachment_names',[]))
    for link in msg.get('link_items',[]):
        if isinstance(link,dict):paths.extend(unquote(urlsplit(link.get('url') or '').path).split('/'))
    for line in msg['raw_text'].splitlines():
        paths.extend(re.findall(r'(?i)[\w.+-]+\.zip\b',line))
    return [s for s in dict.fromkeys(paths) if s.lower().endswith(('.zip','.zip.txt'))]

def from_files(msg,n):
    project=clean(n['project_name']['value'])
    if len(project)<4:return
    matches=[s for s in filenames(msg) if clean(s).startswith(project)]
    versions={}
    android={}
    source=msg['raw_text']
    for line in source.splitlines():
        hit=re.search(r'(?i)\bbuild name\s*:\s*([a-z0-9]+)-(?:[QRST]-)?v(\d+(?:\.\d+){1,3})(?=-|$)',line)
        if hit and clean(hit[1])==project:
            versions[hit[2]]=line
    for name in matches:
        anchor=re.match(r'(?i)^([a-z0-9]+)-(1[0-9])\.\d+-20\d{8}-([a-z0-9]+)-v\d+\.',name)
        if anchor and clean(anchor[1])==project and anchor[3].lower() in [v.lower() for v in n['target_devices']['codenames']]:
            android[anchor[2]]=name
        field=re.search(r'(?i)-([a-z0-9_]+)-(1[0-9]\.\d+\.\d+)-OFFICIAL-',name)
        if field and field[1].lower() in [v.lower() for v in n['target_devices']['codenames']]:
            versions[field[2]]=name
            if re.search(r'(?i)^stagos-',name):
                android[field[2].split('.')[0]]=name
        hit=re.search(r'(?i)[_-](v\d+\.\d+(?:\.\d+)?(?:-[a-z]+)?)-RELEASE-20\d{6,}',name)
        if hit:versions[hit[1]]=name
        av=re.search(r'[_-]([a-z0-9]+)[_-](1[0-9])\.[01][-_]20\d{6}',name,re.I)
        if av and av[1].lower() in [v.lower() for v in n['target_devices']['codenames']]:
            android[av[2]]=name
    for item in msg.get('link_items',[]):
        if not isinstance(item,dict):continue
        path=unquote(urlsplit(item.get('url') or '').path)
        link=re.search(r'/rom-(1[0-9])-0-([a-z0-9]+)-([a-z0-9]+)-',path,re.I)
        if link and project==clean(link[3]) and link[2].lower() in [v.lower() for v in n['target_devices']['codenames']]:
            android[link[1]]=link[0]
        variant=re.search(r'/rom-(1[0-9])-0-official-([a-z0-9]+)-',path,re.I)
        if variant and clean(variant[2])==project and urlsplit(item['url']).hostname in ('forum.xda-developers.com','xdaforums.com'):
            android[variant[1]]=variant[0]
        topic=re.search(r'/rom-(1[0-9])-official-([a-z0-9]+)-for-([a-z0-9-]+)',path,re.I)
        if topic and clean(topic[2])==project and any(v.lower() in topic[3].split('-') for v in n['target_devices']['codenames']):
            android[topic[1]]=topic[0]
    for field,hits in [('project_version',versions),('android_version',android)]:
        if len(hits)==1 and not n[field]['value']:
            value,quote=next(iter(hits.items()))
            n[field]=dict(value=value,evidence_quote=quote)

def label_android(source):
    found={}
    for line in source:
        hit=re.search(r'(?i)^\W*Version\s*:\s*\d+\.\d+\s*\((1[0-9])\s*\([a-z]+\)\)',line)
        if hit:found[hit[1]]=line
        for label in re.findall(r'(?:^|\s)#([QRST])(?=\s|$)',line):
            if not re.search(r'(?i)\b(?:port|from|kernel|firmware|vendor)\b',line):
                found[dict(Q='10',R='11',S='12',T='13')[label]]=line
    if len(found)==1:
        value,quote=next(iter(found.items()))
        return dict(value=value,evidence_quote=quote)

def title(d,source):
    if d.get('kind')!='rom' or not d.get('release'):return None
    for line in source[:4]:
        if not line or line.startswith('#') or re.search(r'(?i)\b(?:kernel|linux|fw|firmware|vendor|changelog|from|requires?|baseband|donor|patch|previous|source|upgrade|downgrade|updated on)\b',line):continue
        s=re.sub(r'^[^\w@#]+','',line)
        if re.match(r'(?i)^(android|release|version|build|date|miui|security|gapps|rom version|updated?|aosp version)\b',s):continue
        special=re.match(r'^V(\d+)-([A-Za-z][A-Za-z0-9.]+(?: \d+)?(?: Lite)?)\s*\(',s)
        if special:return special[2],'V'+special[1],line
        release=re.fullmatch(r'New Release of ([\w .-]+?) (v\d+(?:\.\d+)+) for .+',s,re.I)
        if release:return release[1],release[2],line
        port_label=re.fullmatch(r'([a-zA-Z]+OS) (\d+\.\d+) Port(?: \| Hotfix)?',s,re.I)
        if port_label:return port_label[1],port_label[2],line
        standalone=re.match(r'^([a-zA-Z]+ UI) (\d+\.\d+) Port \| Based on [a-zA-Z]',s,re.I)
        if standalone and d.get('project')==standalone[1]+' Port':return standalone[1],standalone[2],line
        port=re.match(r'([\w.-]+)\s+v?\d+(?:\.\d+){2,}\s+\w+\s*[-|]\s*PORT\s+(v\d+(?:\.\d+)*)\b',s,re.I)
        if port:return port[1],port[2],line
        custom=re.match(r'([A-Za-z0-9.-]+)Android-(1[0-9])\.0\s+(v\d+\.\d+(?:-[A-Z]+)?)\b',s)
        if custom:
            d['android']=custom[2]
            return custom[1]+'Android',custom[3],line
        m=re.match(r"([A-Za-z][\w.'-]*(?: [A-Za-z][\w.'-]*){0,2}?)(?: +| *\| *|-(?=\d))((?:OS)?[vV]?\d{1,3}(?:\.\d{1,4}){0,4}(?:-[A-Za-z][\w.]+)?|v[A-Z]\.[a-z])(?=$|\s|\|)",s)
        if not m:continue
        name,v=m.groups()
        if len(clean(name))<3 or re.search(r'(?i)\b(?:android|version|build|date|device|updated|codename|release|rom|official|unofficial|beta|stable|weekly|port|note|redmi|poco|samsung|realme phone)\b',name):continue
        if re.fullmatch(r'\d{1,2}',v) and not re.search(r'(?i)^\s+(?:global|gaming edition|official|unofficial)\b',s[m.end():]):continue
        if re.fullmatch(r'\d{1,2}\.\d{1,2}\.\d{4}',v):continue
        if clean(name) in {'oxygenos','hyperos','oneui','coloros','realmeui','originos'} and not v.startswith('OS'):continue
        if not re.search(r'(?i)\b(?:android|a1\d|official|unofficial|port|global|community|stable|weekly|build|for)\b',s) and not clean(name)==clean(d.get('project')):continue
        if not d.get('version') or not d.get('project') or clean(d['version']).startswith(clean(v)) or clean(v)==clean(d['version']).lstrip('v'):
            return name,v,line
    return None
