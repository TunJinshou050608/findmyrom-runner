"""Keep a confirmed withdrawal scoped to the original channel, post and revision."""
import re
from contextlib import contextmanager

from ..attributed_extractor import normalize_stored_message
from .runner import _WITHDRAW


def reply_target(msg):
    channel = msg["channel_username"]
    prefix = f"https://t.me/{channel}/"
    url = msg.get("reply_to_post_url")
    number = str(msg.get("reply_to_msg_id") or "")
    if url:
        if not isinstance(url, str) or not url.lower().startswith(prefix):
            return None
        supplied = url[len(prefix):]
        if number and number != supplied:
            return None
        number = supplied
    if not channel or not re.fullmatch(r"[1-9][0-9]{0,18}", number) or int(number) >= msg["msg_id"]:
        return None
    return prefix + number


def awaiting_confirmation(store):
    # Pending explicit replies may arrive while a previous result is already in the outbox.
    # Only defer publication here. Destructive action needs a verified withdrawal.
    rows = store.query("""
        SELECT m.channel_username, m.msg_id, m.raw_text, m.reply_context_json
        FROM tg_cleaning_queue q JOIN tg_raw_messages m ON q.post_key=m.post_key
        WHERE q.status IN ('pending','retry_wait') AND q.content_revision_hash=m.content_revision_hash
          AND (m.reply_context_json LIKE '%https://t.me/%'
               OR m.reply_context_json LIKE '%"reply_to_msg_id"%')
    """)
    return {target for row in rows if _WITHDRAW.search(row['raw_text'])
            if (target := reply_target(normalize_stored_message(row)))}


@contextmanager
def confirm(store, msg):
    """Retire pending additions and enqueue withdrawals in one transaction."""
    # The caller holds the same lock as local_runtime.publish_once.
    urls = {msg["tg_post_url"], reply_target(msg)} - {None}
    updates = []
    for url in urls:
        prefix = f"https://t.me/{msg['channel_username']}/"
        if not url.startswith(prefix) or not url[len(prefix):].isdigit():
            continue
        key = f"{msg['channel_username']}|{url[len(prefix):]}"
        updates.append(("""
            INSERT OR REPLACE INTO qwen_withdrawn(post_key, revision, notice)
            VALUES (?, COALESCE((SELECT content_revision_hash FROM tg_raw_messages
                                WHERE post_key=? AND tg_post_url=?), ''), ?)
        """, (key, key, url, msg['post_key'])))
        updates.append(("""
            UPDATE tg_publish_outbox SET status='superseded'
            WHERE status='pending' AND op_type IN ('ADD','UPDATE')
              AND resource_key=device_codename || '|' || ?
        """, (url,)))
    with store.connection:
        store.connection.execute("BEGIN IMMEDIATE")
        for sql, params in updates:
            store.execute(sql, params)
        yield


def withdrawn(store, msg):
    rows = store.query("SELECT revision FROM qwen_withdrawn WHERE post_key=?", (msg["post_key"],))
    if not rows:
        return False
    revision = rows[0]['revision']
    return revision == msg["content_revision_hash"] if revision else msg["content_revision_no"] == 1


def target_changed(store, msg):
    """Pin the target at first processing, before an asynchronous request can leave."""
    url = reply_target(msg)
    if not url or not _WITHDRAW.search(msg['raw_text']):
        return False
    target = msg['channel_username'] + '|' + url.rsplit('/', 1)[1]
    rows = store.query("SELECT content_revision_hash FROM tg_raw_messages WHERE post_key=?", (target,))
    current = rows[0]['content_revision_hash'] if rows else ''
    notice = (msg['post_key'], msg['content_revision_hash'])
    store.execute("INSERT OR IGNORE INTO qwen_notice_targets VALUES(?,?,?)", (*notice, current))
    saved = store.query("SELECT expected FROM qwen_notice_targets WHERE notice=? AND revision=?", notice)
    return saved[0]['expected'] != current
