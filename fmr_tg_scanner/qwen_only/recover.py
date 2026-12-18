import re

def filename_android(msg,project):
    from urllib.parse import urlsplit,unquote
    source=[]
    for item in msg.get('link_items',[]):
        if not isinstance(item,dict):continue
        path=unquote(urlsplit(item.get('url') or '').path)
        source.extend(x for x in path.split('/') if x.lower().endswith('.zip'))
    source.extend(msg.get('attachment_names',[]))
    hits={}
    for file in source:
        if not project or not re.sub(r'\W','',file).lower().startswith(re.sub(r'\W','',project).lower()):continue
        match=re.search(r'[-_]([QRST])[-_]v?\d+\.\d+',file)
        if match:hits[dict(Q='10',R='11',S='12',T='13')[match[1]]]=file
    if len(hits)==1:
        value,quote=next(iter(hits.items()))
        return dict(value=value,evidence_quote=quote)
