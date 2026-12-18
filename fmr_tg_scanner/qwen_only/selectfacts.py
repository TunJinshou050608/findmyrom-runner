"""Construct production evidence from selected IDs. No historical labels or model calls."""
import re
from .realtime import options
from .paid import access
from .voluntary import reviewed
from .titles import title,from_files,filenames,clean,label_android
from .package_facts import repair
from .recover import filename_android

def pick(items,key):
    if type(key) is not int or not 1<=key<=len(items):raise ValueError('invalid choice')
    return items[key-1]

def node(value,quote=None):
    return dict(value=value,evidence_quote=quote)

def version(project,v,source,kind):
    if not project:return node(None)
    if v and re.fullmatch(r'(?i)(official|unofficial|nightly|beta|stable|alpha|community|port|gapps|vanilla)',v):v=None
    if kind=='rom':
        h=title(dict(project=project,version=v,kind=kind,release=True),source)
        if h and clean(h[0])==clean(project):v=h[1]
    if not v:return node(None)
    if re.search(r'(?i)^(?:(?:android|linux|kernel|firmware|vendor|fw|k|a)\s*[-:]?\s*\d|20\d{6}$|\d{1,2}[/.-]\d{1,2}[/.-]20\d\d$)',v):return node(None)
    for s in source:
        for m in re.finditer(r'(?i)(?<![\w.])'+re.escape(v)+r'(?!\w|\.\d)',s):
            left=s[:m.start()]
            if kind=='rom' and (re.search(r'(?i)\b(?:linux|kernel|vendor|firmware|security patch|changelog|requires?|previous|updated?|date|source|baseband|from)\b',left) or re.match(r'(?i)\s*(?:linux|kernel|firmware)\b',s[m.end():])):continue
            if re.search(r'(?i)\b(?:android|fw|a|k|linux|kernel)(?: version)?\W*$',left) and not clean(left).endswith(clean(project)):continue
            if re.search(r'(?i)\b(?:version|build number|release version)\W*$',left) or (s in source[:6] and (clean(project) in clean(left) or kind!='rom' or v.lower().startswith('v') and re.search(r'\d',v))):
                return node(v,s)
    return node(None)

def decode(d,msg,lookup,profile,normalize):
    if not isinstance(d,dict) or not all(type(d.get(k)) is bool for k in ('release','stock','paid','gsi','withdrawn')):raise ValueError()
    gate=access(reviewed(msg),d['paid'])
    if gate!='open':return None,['payment_'+gate],None
    if d['withdrawn'] or d['gsi']:return None,['withdrawal' if d['withdrawn'] else 'gsi'],None
    source=[s.strip() for s in msg['raw_text'].splitlines() if s.strip()]
    opts,authors=options(msg,lookup,profile)
    selected=[pick(opts,k) for k in d.get('targets',[])]
    if not selected and len(opts)==1 and opts[0]['via']=='profile':selected=opts
    channel=profile if any(x['via']=='profile' for x in selected) else None
    blocked=d.get('donors',[])+d.get('excluded',[])
    if blocked:channel=None
    for val in blocked:
        if not isinstance(val,str):raise ValueError()
        if any(x['code'] in (lookup.resolve_codename(val),lookup.resolve_marketing(val)) for x in selected):
            return None,['donor'],None
    writer=pick(authors,d['writer']) if d.get('writer') else None
    if not writer and len(authors)==1 and re.search(r'(?i)\b(?:by|maintainer|developer)\b',authors[0]['quote']):writer=authors[0]
    if not writer and isinstance(d.get('author'),str) and re.fullmatch(r'@?[\w.-]{3,36}',d['author']):
        for s in source:
            if re.search(r'(?i)\b(?:credits|thanks|tested|tester|follow|support|join)\b',s):continue
            if re.search(r'(?i)(?:\bby|maintainer|developer|👨|🧑|👤)\W*'+re.escape(d['author'])+r'\b',s):
                writer=node(d['author'],s);writer['quote']=s;break
    who=writer['value'] if writer else ''
    kind=d['kind']
    project=str(d.get('project') or '').strip()
    files=filenames(msg)
    def field(value):
        if value is None:return node(None)
        v=str(value).strip()
        for s in source+files:
            if v and re.search(r'(?i)(?<!\w)'+re.escape(v)+r'(?!\w)',s):return node(v,s)
        return node(None)
    proj=field(project)
    if not proj['value'] and len(clean(project))>=3:
        proj=next((node(project,s) for s in source[:6]+files if clean(project) in clean(s)),proj)
    ver=version(project,str(d.get('version') or '').strip(),source,kind)
    av=node(None)
    for s in source:
        if re.search(r'(?i)\b(?:firmware|vendor|requires?|based on|previous|changelog)\b',s):continue
        m=re.search(r'(?i)(?<!\w)(?:android[\W_]*(?:version[\W_]*)?|#?A)(1\dL?|[789])\b',s)
        if m:av=node(m[1].upper(),s);break
    status=field(d.get('status'))
    raw=dict(is_release=d['release'],is_withdrawal=False,is_oem_stock=d['stock'],is_paid_access=node(False),
        resource_kind=kind,project_name=proj,project_version=ver,android_version=av,kernel_version=field(d.get('kernel')),
        release_status=status,release_stage=d.get('stage'),system_base=d.get('base'),build_variants=d.get('variants') or [],
        required_firmware=field(d.get('requires')),build_date=field(d.get('date')),donor_devices=d.get('donors'),excluded_devices=d.get('excluded'),
        maintainer=dict(handle=who if who.startswith('@') else None,display_name=who if who and not who.startswith('@') else None,evidence_quote=writer and writer['quote']),
        target_devices=dict(codenames=[x['value'] for x in selected if x['via']=='code'],marketing_names=[x['value'] for x in selected if x['via']=='name'],
            evidence_quote='\n'.join(x['quote'] for x in selected if x['quote']) or None))
    n=normalize(raw,msg)
    holds=[]
    if n['decision']=='eligible' and kind=='rom':
        from_files(msg,n)
        if not n['android_version']['value']:n['android_version']=label_android(source) or filename_android(msg,project) or node(None)
        repair(n,holds,source,msg)
    return n,holds,channel

def extract(*args):
    try:return decode(*args)
    except (TypeError,ValueError,KeyError,IndexError,AttributeError):return None,['schema'],None
