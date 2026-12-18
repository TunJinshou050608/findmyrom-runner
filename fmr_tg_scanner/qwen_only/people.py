"""Identify public release signatures. Keep the evidence quote local."""
import re

_PRIVATE = re.compile(
    r'(?i)https?://|www\.|t\.me/|[\w.+-]@[\w.-]|(?:\d[\s().+-]*){7}|'
    r'\b(?:phone|address|wallet|paypal|upi|donat\w*|payment|pay|gpay|paytm|patreon|'
    r'buy|paid|premium|price|coffee|crypto|password|contact|email|bitcoin|account|usdt)\b|'
    r'[$₹€£¥]|付款|捐赠|赞助|电话|地址')
_OTHER = re.compile(
    r'(?i)\b(?:thanks?|thx|credits?|test(?:er|ing|ed)?s?|support|channel|chat|group|'
    r'follow|join|forwarded|reviewed|shared|posted|screenshots?|reported|verified|'
    r'designed|wallpaper|trees|sources?|mirror|banner|artwork|translations?|logo)\b|'
    r'感谢|鸣谢|测试者|频道|群组')
_ICON = r'(?:[👨🧑👩](?:[🏻-🏿])?(?:\u200d[💻🔧💼])?|👤|💻|🛠|🧑‍🚀)'
_LABEL = (r'(?:(?:compiled|built|build|maintained|ported|developed|created|made|updated)\s+)?by'
          r'|(?:(?:device|rom|kernel|recovery)\s+)?(?:maintainer(?:s|\(s\))?|developers?|dev|builder|author|porter)'
          r'|维护者|作者|开发者')
_START = re.compile(r'(?i)^[^\w@]*?(?:'+_LABEL+r')(?:\s*[:=»›➜→–—\->]+\s*|\s+)(.+)$')
_IN = re.compile(r'(?i)\bby\s*[:=-]?\s+(.+)$')
_PICT = re.compile(r'^[^\w@]*?'+_ICON+r'[^\w@]*([@\w].*)$')
_HANDLE = re.compile(r'(?<![\w.])@[a-zA-Z][a-zA-Z0-9_]{3,31}(?![\w.])')
_NAME = re.compile(r"[^\W\d_][\w'-]{1,30}(?:\.[\w-]+)*(?: [^\W\d_][\w'-]{0,20}){0,2}")
_SKIP = re.compile(r'(?i)\b(?:the|and|or|for|with|by|unknown|anonymous|maintainer|developer|'
                   r'author|default|official|unofficial|stable|kernel|android|update|rom|recovery|download|'
                   r'device|others|only|me|myself|team only)\b|(?:group|channel|updates|support|official|chat|bot)$')


def options(msg) -> list[dict]:
    ranked = []
    for pos, line in enumerate((msg.get('raw_text') or '').splitlines()):
        line = line.strip()
        if not line or len(line) > 240 or _PRIVATE.search(line) or _OTHER.search(line):
            continue
        m = _START.match(line)
        priority = 0
        if not m and (pos < 7 or re.search(r'(?i)\b(?:twrp|recovery|kernel|orangefox)\b', line)):
            m = _IN.search(line)
            if m and not re.search(r'(?i)\d|\b(?:rom|recovery|kernel|twrp|orangefox)\b', line[:m.start()]):
                m = None
            priority = 1
        if not m:
            m = _PICT.match(line)
            priority = 2
        if not m:
            continue
        tail = re.split(r'(?i)[|•;#]|\s+(?:for|on|with|via)\s+',m[1],maxsplit=1)[0]
        for part in re.split(r'(?i)\s+and\s+|[&,/]+',tail):
            handles = _HANDLE.findall(part)
            if not handles:
                name = re.split(r'[(\[<>]|\s+[-–—]\s+',part,maxsplit=1)[0].strip(' .:!')
                if priority == 1:
                    name = name.split(' ')[0]
                if not _NAME.fullmatch(name):
                    continue
                handles = [name]
            for value in handles:
                if not _SKIP.search(value) and value in line:
                    ranked.append((priority, pos, value, line))
    result = {}
    for _, _, value, quote in sorted(ranked,key=lambda r:r[:2]):
        result.setdefault(value.casefold().lstrip('@'),dict(value=value,quote=quote))
    return list(result.values())[:8]
