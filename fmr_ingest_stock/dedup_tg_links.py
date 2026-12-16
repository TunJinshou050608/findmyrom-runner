"""Read-only report for the telegram_message_v2 delivery contract."""
import argparse
from collections import defaultdict
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3

def record(source,key,pkg,accepted=None,text=None):
    device=pkg.get('device_codename')
    channel=str(pkg.get('channel_username') or '').strip().lower().lstrip('@')
    msg=str(pkg.get('msg_id') or '')
    url=pkg.get('tg_post_url') or pkg.get('target_post_url') or pkg.get('source_post_url') or ''
    match=re.fullmatch(r'https://t\.me/(?:s/)?([a-zA-Z0-9_]+)/([1-9][0-9]*)/?(?:\?.*)?',url,re.I)
    if match:
        name,num=match.groups()
        if (channel and channel!=name.lower()) or (msg and msg!=num):
            raise ValueError('inconsistent Telegram message identity')
        channel,msg=name.lower(),num
    if not re.fullmatch('[a-z0-9_]+',channel) or not re.fullmatch('[1-9][0-9]*',msg):
        url=''
    else:
        url='https://t.me/'+channel+'/'+msg
    digest=pkg.get('raw_text_hash') or (hashlib.sha256(text.encode()).hexdigest() if text else None)
    return dict(source=source,key=key,accepted=accepted,device=device,project=pkg.get('project_name'),
                version=pkg.get('build_version_tag'),maintainer=pkg.get('maintainer_name'),
                text_hash=digest,post_url=url)

def load_state(tg):
    audits=tg/'clean/audits'
    run=str(json.loads((audits/'full-quality-latest.json').read_text())['audit_run_id'])
    if not re.fullmatch('[0-9]{1,32}',run): raise ValueError('invalid audit ID')
    folder=audits/('full-quality-'+run)
    audited={d['key'] for d in json.loads((folder/'decisions.json').read_text())['decisions']}
    products=json.loads((folder/'qualified.json').read_text())['products']
    records=[record('qualified',p['previous_key'],p['package'],text=p.get('observed_text')) for p in products]
    db=tg/'clean/search-v3/search.sqlite'
    with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as conn:
        for key,accepted,payload in conn.execute('SELECT key,accepted,payload FROM tg_search_records ORDER BY key'):
            if key not in audited:
                records.append(record('pending',key,json.loads(payload),bool(accepted)))
    return records

def groups(records):
    by_device,by_post,by_text=defaultdict(list),defaultdict(list),defaultdict(list)
    for row in records:
        device,url=row['device'],row['post_url']
        if device and url:
            by_device[device,url].append(row)
            by_post[url].append(row)
        if device and row['text_hash']:
            by_text[device,row['project'],row['version'],row['maintainer'],row['text_hash']].append(row)
    return {
        'same_device_post':[items for items in by_device.values() if len(items)>1],
        'cross_device_reference':[items for items in by_post.values() if len({i['device'] for i in items})>1],
        'same_text_candidate':[items for items in by_text.values() if len({i['post_url'] for i in items if i['post_url']})>1],
    }

def cell(value):
    text=re.sub(r'[\x00-\x1f\x7f]', ' ', str(value if value is not None else ''))
    return "'"+text if text.lstrip().startswith(('=', '+', '-', '@')) else text

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',required=True)
    parser.add_argument('--all',action='store_true')
    args=parser.parse_args(argv)
    records=load_state(Path(os.environ.get('FMR_TG_STATE_DIR','/var/lib/findmyrom/catalogue-v3/tg-v4')))
    selected=[r for r in records if r['source']=='qualified' or r['accepted']]
    report={'export':[selected]} if args.all else groups(records)
    fields='source key accepted device project version maintainer text_hash post_url'.split()
    rows=0
    with Path(args.output).open('x',encoding='utf-8') as handle:
        handle.write('\t'.join(([] if args.all else ['type','group'])+fields)+'\n')
        for kind,batches in report.items():
            for number,batch in enumerate(batches,1):
                for row in batch:
                    prefix=[] if args.all else [kind,str(number)]
                    handle.write('\t'.join(prefix+[cell(row[field]) for field in fields])+'\n')
                    rows+=1
    print(json.dumps(dict(records=len(records),eligible=len(selected),written=rows,
        missing_identity=sum(not r['post_url'] or not r['device'] for r in records),
        **({} if args.all else {k:len(v) for k,v in report.items()}))))
    return 0

if __name__=='__main__':
    raise SystemExit(main())
