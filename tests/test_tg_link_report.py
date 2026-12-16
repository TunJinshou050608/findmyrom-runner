import json
import sqlite3
import pytest
from fmr_ingest_stock import dedup_tg_links as report

def test_qualified_and_pending(tmp_path,monkeypatch):
    monkeypatch.setenv('FMR_TG_STATE_DIR',str(tmp_path))
    audits=tmp_path/'clean/audits'
    folder=audits/'full-quality-123'
    folder.mkdir(parents=True)
    (audits/'full-quality-latest.json').write_text('{"audit_run_id":"123"}')
    (folder/'decisions.json').write_text('{"decisions":[{"key":"old"}]}')
    pkg=dict(device_codename='abc',project_name='=test\tname',build_version_tag='v2',
             tg_post_url='https://t.me/sample/1',raw_text_hash='sum')
    (folder/'qualified.json').write_text(json.dumps({'products':[dict(previous_key='old',package=pkg)]}))
    output=tmp_path/'report.tsv'
    sql=tmp_path/'clean/search-v3/search.sqlite'
    sql.parent.mkdir()
    with pytest.raises(sqlite3.OperationalError):
        report.main(['--output',str(output)])
    assert not sql.exists() and not output.exists()
    with sqlite3.connect(sql) as db:
        db.execute('CREATE TABLE tg_search_records(key TEXT,accepted INTEGER,payload TEXT)')
        for key,accepted in [('old',1),('new',1),('other',0)]:
            db.execute('INSERT INTO tg_search_records VALUES(?,?,?)',(key,accepted,json.dumps(dict(pkg,download_links_json=['https://example.invalid/test'] if accepted else [],raw_text_hash='sum' if accepted else 'no',tg_post_url='https://t.me/sample/1' if accepted else 'https://t.me/sample/2'))))
    db.close()
    before=sql.read_bytes()
    assert report.main(['--output',str(output)])==0
    rows=output.read_text().splitlines()
    assert len(rows)==3 and all(len(row.split('\t'))==11 for row in rows)
    assert sum(row.startswith('same_device_post\t') for row in rows)==2
    assert all("'=test name" in line and line.endswith('https://t.me/sample/1') and 'example.invalid' not in line for line in rows[1:])
    other=tmp_path/'all.tsv'
    assert report.main(['--all','--output',str(other)])==0
    assert len(other.read_text().splitlines())==3
    assert before==sql.read_bytes()
    with pytest.raises(SystemExit):
        report.main(['--apply','--output',str(output)])

def test_same_text_and_cross_device_are_not_same_post():
    def row(device,channel,msg):
        return report.record('qualified','key',dict(device_codename=device,channel_username=channel,
            msg_id=msg,raw_text_hash='sum'))
    a=row('abc','@Sample',1)
    b=row('def','sample',1)
    c=row('abc','sample',2)
    groups=report.groups([a,b,c])
    assert groups['same_device_post']==[]
    assert groups['cross_device_reference']==[[a,b]]
    assert groups['same_text_candidate']==[[a,c]]
    assert report.groups([a,a])['same_text_candidate']==[]
    assert report.groups([a,a])['same_device_post']==[[a,a]]

def test_missing_and_conflicting_identities():
    r=report.record('pending','key',dict(device_codename='abc',tg_post_url='https://example.invalid/x'))
    assert not any(report.groups([r,r]).values())
    with pytest.raises(ValueError):
        report.record('pending','key',dict(channel_username='different',tg_post_url='https://t.me/sample/1'))
