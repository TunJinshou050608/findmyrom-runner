import re
def reviewed(msg):
    # Keep the entire line and all other fields, normalize just the method label.
    text=msg.get('raw_text','')
    if not re.search(r'(?i)if you like our work and want to help us with the server costs,',text):return msg
    text=re.sub(r'(?im)^UPI/Google Pay (\([^\n:]{1,30}\):\s*[\w.-]+@[\w.-]+\s*$)',r'UPI/GooglePay \1',text)
    return dict(msg,raw_text=text)
