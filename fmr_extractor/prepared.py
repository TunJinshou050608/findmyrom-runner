"""One bounded, private, short-lived image; never a firmware archive cache."""
import contextlib
import hashlib
import hmac
import json
import re
import tempfile
import threading
import time
import uuid
from .streaming_probe import LIMITS


def verify_control(body, signature, secret, now=None):
    now = int(time.time()) if now is None else now
    if len(body) > 1024 or not re.fullmatch('[0-9a-f]{64}', signature):
        raise ValueError('Invalid authentication')
    data = json.loads(body)
    expires = data.get('expires')
    if type(expires) is not int or not now <= expires <= now + 90:
        raise ValueError('Expired request')
    expected = hmac.new(secret.encode(), b'token=extract-job:' + body + f'&exp={expires}'.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ValueError('Invalid authentication')
    if data.get('op') not in {'registry', 'status', 'download', 'cancel'} or not re.fullmatch('[0-9a-f-]{36}', data.get('id', '')):
        raise ValueError('Invalid control')
    return data


class PreparedImages:
    RECEIPT_TTL = 1800
    MAX_TRACKED = 4096

    def __init__(self, server):
        self.server = server
        self.registry = uuid.uuid4().hex
        self.lock = threading.RLock()
        self.jobs = {}
        self.receipts = {}
        self.closed = threading.Event()
        threading.Thread(target=self._reaper, daemon=True).start()

    @property
    def job(self):
        with self.lock:
            return next(iter(self.jobs.values()), None)

    def _reaper(self):
        while not self.closed.wait(5):
            self.expire()
        while self.job is not None:
            self.expire()
            time.sleep(0.1)

    def _dispose(self, item, terminal):
        if item['file'] is not None:
            item['file'].close()
            item['file'] = None
        self.server.slot.release()
        self.jobs.pop(item['id'])
        receipt = dict(state=terminal, status=terminal, bytes=item['bytes'], total=item['total'],
                       sha256=item['sha256'] if terminal == 'ready' else None,
                       error_code=item.get('error_code') if terminal == 'failed' else None)
        self.receipts[item['id']] = (time.monotonic() + self.RECEIPT_TTL, receipt)

    def expire(self):
        with self.lock:
            now = time.monotonic()
            for key, (deadline, _) in list(self.receipts.items()):
                if now >= deadline:
                    del self.receipts[key]
            for item in list(self.jobs.values()):
                # Only a different thread can establish producer exit. No
                # terminal receipt while a decoder/context manager unwinds.
                if item['state'] in ('preparing', 'cancelling'):
                    if item['worker'].is_alive():
                        if now - item['seen'] > 120 or now - item['started'] > 480:
                            item['cancel'].set()
                            item['state'] = 'cancelling'
                        continue
                    if item['cancel'].is_set():
                        self._dispose(item, 'cancelled')
                        continue
                    if item['file'] is None:
                        self._dispose(item, 'failed')
                        continue
                    item['state'] = 'ready'
                if item['state'] == 'ready' and now > item['deadline']:
                    self._dispose(item, 'ready')

    def known(self, job_id):
        with self.lock:
            self.expire()
            return job_id in self.jobs or job_id in self.receipts

    def start(self, job):
        with self.lock:
            if self.known(job['id']) or self.closed.is_set():
                return False
            # Apply backpressure rather than evicting unexpired receipts.
            if len(self.jobs) + len(self.receipts) >= self.MAX_TRACKED:
                return False
            now = time.monotonic()
            item = dict(id=job['id'], state='preparing', bytes=0, total=None, sha256=None,
                        file=None, started=now, seen=now, deadline=now+480, cancel=threading.Event())
            item['filename'] = re.sub(r'[^A-Za-z0-9_.-]', '_', f"{job['device']}_{job['version']}_{job['partition']}.img")[-180:]
            item['worker'] = threading.Thread(target=self._produce, args=(item, job), daemon=True)
            # Authentication precedes registration and may have stalled. This lock
            # also protects status(), so no negative lookup can interleave here.
            if int(time.time()) > job['expires']:
                raise TimeoutError('Expired prepare')
            if not self.server.slot.acquire(False):
                return False
            self.jobs[job['id']] = item
            try:
                item['worker'].start()
            except Exception:
                del self.jobs[job['id']]
                self.server.slot.release()
                raise
            return True

    def _produce(self, item, job):
        # TemporaryFile is unlinked immediately on Unix; close/process exit frees it.
        # PrivateTmp=yes isolates it from other VPS services.
        output = None
        try:
            output = tempfile.TemporaryFile(mode='w+b', prefix='fmr-image-')
            digest = hashlib.sha256()
            with self.server.opener(job) as (chunks, metrics, raw):
                for chunk in chunks:
                    if item['cancel'].is_set() or time.monotonic()-item['started'] > 480:
                        raise TimeoutError('Preparation cancelled')
                    total = item['bytes'] + len(chunk)
                    if total > LIMITS[job['partition']][1]:
                        raise ValueError('Image exceeds limit')
                    output.write(chunk)
                    digest.update(chunk)
                    with self.lock:
                        item['bytes'] = total
                        size = metrics.get('output_size')
                        item['total'] = size if type(size) is int and 0 < size <= LIMITS[job['partition']][1] else None
                if not LIMITS[job['partition']][0] <= item['bytes'] <= LIMITS[job['partition']][1] or item['bytes'] != metrics.get('output_size'):
                    raise ValueError('Incomplete image')
            output.flush()
            output.seek(0)
            with self.lock:
                if item['cancel'].is_set():
                    raise TimeoutError('Preparation cancelled')
                item.update(file=output, total=item['bytes'], sha256=digest.hexdigest(), deadline=time.monotonic()+300)
                output = None
        except Exception as exc:
            # Only bounded diagnostics are exposed to the holder of this job's signed ticket.
            reason=type(exc).__name__
            if isinstance(exc,ValueError) and re.fullmatch(r'[A-Za-z0-9 _;:/.-]{1,160}',str(exc)):
                reason=str(exc)
            elif getattr(exc,'response',None) is not None:
                reason='UpstreamHTTP_'+str(exc.response.status_code)
            with self.lock:
                item['error_code'] = reason
        finally:
            if output is not None:
                output.close()

    def status(self, job_id, *, retained=False):
        with self.lock:
            self.expire()
            item = self.jobs.get(job_id)
            if item is None:
                record = self.receipts.get(job_id)
                if record and (retained or record[1]['state'] != 'ready'):
                    return record[1].copy()
                return None
            item['seen'] = time.monotonic()
            elapsed = max(time.monotonic()-item['started'], 0.001)
            state = 'cancelling' if item['cancel'].is_set() else item['state']
            return dict(state=state, status=state, bytes=item['bytes'], total=item['total'], error_code=item.get('error_code'),
                        bytes_per_second=int(item['bytes']/elapsed),
                        sha256=item['sha256'] if item['state']=='ready' else None)

    @contextlib.contextmanager
    def claim(self, job_id):
        with self.lock:
            self.expire()
            item = self.jobs.get(job_id)
            if item is None or item['state'] != 'ready' or time.monotonic() > item['deadline']:
                raise ValueError('Image expired or not ready')
            item['state'] = 'downloading'
        try:
            yield item
        finally:
            with self.lock:
                self._dispose(item, 'cancelled' if item['cancel'].is_set() else 'ready')

    def cancel(self, job_id):
        with self.lock:
            self.expire()
            item = self.jobs.get(job_id)
            if item is None:
                return self.status(job_id, retained=True)
            if item['state'] == 'ready':
                self._dispose(item, 'ready')
            else:
                item['cancel'].set()
                # A download owns the file and slot through claim.__exit__.
                if item['state'] == 'downloading':
                    return dict(state='cancelling', status='cancelling')
                item['state'] = 'cancelling'
            return self.status(job_id, retained=True)

    def close(self):
        self.closed.set()
        with self.lock:
            for item in list(self.jobs.values()):
                self.cancel(item['id'])
