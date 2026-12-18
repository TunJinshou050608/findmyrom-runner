import json
from pathlib import Path
from . import devices,people
from .scrub import scrub,archives,sensitive
from .paid import access
from .voluntary import reviewed

MODEL='qwen3.7-flash'
PROMPT=Path(__file__).with_name('prompt.txt').read_text()
def lines(msg):
    return [s.strip() for s in scrub(msg["raw_text"]).splitlines() if s.strip()]

def options(msg,lookup,profile):
    def safe(items):
        return [x for x in items if not sensitive(x.get('quote') or '') and x['value'] and scrub(x['value'])==x['value'] and len(x['value'])<=60 and '\n' not in x['value']]
    return safe(devices.options(msg,lookup,profile)),safe(people.options(msg))

def payload(msg,lookup,profile,second=False):
    targets,authors=options(msg,lookup,profile)
    labels=[scrub(str(x.get('label') or ''))[:90] for x in msg.get('link_items',[]) if isinstance(x,dict) and len(str(x.get('label') or '').splitlines())==1 and len(str(x.get('label') or ''))<=48]
    numbered=dict(body=lines(msg),buttons=list(dict.fromkeys(x for x in labels if x))[:18],
                  files=archives(msg),
                  devices={str(i):[x['value'],x['via']] for i,x in enumerate(targets,1)},
                  authors={str(i):x['value'] for i,x in enumerate(authors,1)})
    p=dict(model=MODEL,enable_thinking=False,temperature=0,max_tokens=1000,
                response_format={'type':'json_object'},messages=[
                    dict(role='system',content=PROMPT),
                    dict(role='user',content=json.dumps(numbered,ensure_ascii=False))])

    if second:
        p['messages'][0]['content']+='\n特别注意，禁止布尔值为null，五个布尔字段都必须出现。发布新构建并在正文列 Download 即有发布证据。没有撤回则 withdrawn=false。严格按此 JSON 结构输出并根据内容填写所有键：\n{"release":true,"withdrawn":false,"stock":false,"gsi":false,"paid":false,"kind":"rom","targets":[],"donors":[],"excluded":[],"writer":null,"author":null,"project":null,"version":null,"android":null,"kernel":null,"requires":null,"status":null,"stage":null,"base":null,"variants":[],"date":null}'
    return p

def required(raw,msg):
    if not isinstance(raw,dict):return False
    # Ambiguous positive signals must never be reversed by a second call.
    for key in ('withdrawn','stock','gsi','paid'):
        if raw.get(key) is not None and raw[key] is not False:
            return False
    if access(reviewed(msg),False)!='open':return False
    if not all(type(raw.get(k)) is bool for k in ('release','withdrawn','stock','gsi','paid')):return True
    return raw.get('release') is False and raw.get('kind') in ('kernel','rom','recovery')
