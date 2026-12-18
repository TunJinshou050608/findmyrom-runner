from .paid import access
from .structured import extract,payment_text

def usage_stats(usage):
    total=usage['prompt_tokens']
    details=usage.get('prompt_tokens_details')
    hit=0 if details is None else details.get('cached_tokens',0)
    output=usage['completion_tokens']
    if any(type(v) is not int or v<0 for v in (total,hit,output)) or hit>total:raise ValueError('token counts')
    return dict(prompt_cache_hit_tokens=hit,prompt_cache_miss_tokens=total-hit,
                completion_tokens=output,total_tokens=total+output)

def assess(msg,raw,lookup,profile,normalize,materialize,quality_errors):
    # Explicit withdrawals must go through a separate review, never through ADD.
    if not isinstance(raw,dict):return 'invalid_response',[]
    if raw.get('withdrawn') is True:return 'withdrawal_review',[]
    state=access(payment_text(msg),raw.get('paid'))
    if state!='open':return 'payment_'+state,[]
    n,holds,channel=extract(raw,msg,lookup,profile,normalize)
    if n is None:return 'invalid_response',[]
    if holds:return 'hold_'+holds[0],[]
    if n['decision']!='eligible':return n['decision'],[]
    mat=materialize(msg,n,lookup,channel_profile_device=channel)
    valid=[p for p in mat['publishable'] if not quality_errors(p['item']['package'],True)]
    return ('candidate' if valid else 'quality_hold' if mat['publishable'] else mat['status']),valid
