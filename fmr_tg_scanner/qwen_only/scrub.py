import re
from urllib.parse import urlsplit,unquote
DANGER=r'(?i)(?:\d[\s().+-]*){8,}|\b(?:paypal|upi|donat\w*|paytm|phonepe|gpay|payment|bank|wallet|bitcoin|usdt|account number|password|token|secret|iban|passcode)\b|[\w.-]+@[\w.-]+|[A-Za-z0-9_]{28,}'
# Segmented credentials evade length-only filters. Apply this before title
# recovery and to every field (including the original author evidence line).
_CREDENTIAL = re.compile(
    r'(?i)(?:(?<![a-z0-9])sk-(?:ws-|proj-|[a-z0-9._-]{10,})|'
    r'\b(?:authorization|bearer|api[ _-]?key|access[ _-]?token|refresh[ _-]?token|client[ _-]?secret)'
    r'(?:\s*[:=]|\s+\S)|\beyJ[\w-]{6,}\.[\w-]+\.[\w-]+)'
)


def sensitive(text):
    return bool(_CREDENTIAL.search(unquote(text)))


def scrub(text):
    out=[]
    for line in text.splitlines():
        if sensitive(line):
            out.append('[redacted]')
            continue
        line=re.sub(r'(?i)(?:\w+://|t\.me/|www\.)\S+','[link]',line)
        line=re.sub(r'(?<!\d)20[12]\d(?:0[1-9]|1[012])(?:0[1-9]|[12]\d|3[01])(?!\d)','[date]',line)
        if re.search(DANGER,line):
            # Retain a public title from a redacted line, never arbitrary trailing data.
            hit=re.match(r"^(?:[\w .'-]{1,32} pinned «)?([A-Za-z][a-zA-Z .-]{2,32} (?:v?\d+(?:\.\d+){1,5}(?:\.DEV)?)(?: - PORT)? \| Android 1\d)\b",line)
            if hit and not re.search(DANGER,hit[1].split(' ')[0]):line=hit[1]+' [redacted]'
        out.append('[redacted]' if re.search(DANGER,line) else line)
    return '\n'.join(out)

def archives(msg):
    names=list(msg.get('attachment_names') or [])
    for x in msg.get('link_items',[]):
        if not isinstance(x,dict):continue
        try:u=urlsplit(x.get('url') or '')
        except ValueError:continue
        if u.hostname=='sourceforge.net' and u.path.startswith('/projects/'):
            names.extend(unquote(u.path).split('/'))
    return [scrub(x) for x in dict.fromkeys(names) if re.fullmatch(r'(?i)[a-z][a-z0-9_.+-]{5,130}\.(?:zip(?:\.txt)?|img)',x) and not re.search(r'[a-zA-Z0-9]{20,}',x) and '[redacted]' not in scrub(x)][:5]
