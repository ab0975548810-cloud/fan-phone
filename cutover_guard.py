"""Default-off write gate and immutable callback inbox for a single cutover."""
import hashlib
import json
import os
import re
from botocore.exceptions import ClientError
from flask import request

CALLBACKS = {'/api/print/callback': 'task', '/api/print/printer-callback': 'printer'}
PAUSE = 'FAN_CUTOVER_PAUSE'
REPLAY = 'FAN_CUTOVER_REPLAY'
WINDOW = 'FAN_CUTOVER_WINDOW'
FIELDS = {'device_id','once','time','sign','taskid','status','msg'}

def active(key): return os.environ.get(key, '').strip() == '1'

def setup(app_module):
    if not active(PAUSE) and not active(REPLAY):
        return None
    from object_storage import uses_r2, bucket
    if not uses_r2():
        raise RuntimeError('Cutover requires R2')
    if active(REPLAY) and not app_module.POSTGRES_MODE and not active('FAN_CUTOVER_ROLLBACK_REPLAY'):
        raise RuntimeError('Replay to original backend requires explicit rollback mode')
    if os.environ.get('R2_ROLLBACK_MIRROR','').strip().lower() == 'true':
        raise RuntimeError('Cutover inbox may not write through to legacy storage')
    name = os.environ.get(WINDOW, '')
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{7,62}', name):
        raise RuntimeError('A bounded cutover window identifier is required')
    return Guard(app_module, bucket(app_module, private=True), 'fan-cutover/'+name+'/')

class Guard:
    def __init__(self, app_module, storage, prefix):
        self.mod, self.storage, self.prefix = app_module, storage, prefix
        self.target = 'postgres' if getattr(app_module,'POSTGRES_MODE',False) else 'legacy'

    def _reply(self, payload, status=200):
        response = self.mod.no_cache_json(payload, status)
        if status == 503: response.headers['Retry-After'] = '30'
        return response

    def gate(self):
        # Browsing and retrieval continue. No state-changing storefront/admin
        # request reaches its handler while the cutover window is active.
        if request.method in ('GET','HEAD','OPTIONS'):
            return None
        kind=CALLBACKS.get(request.path) if request.method == 'POST' else None
        if kind is None:
            return self._reply({'status':'error','msg':'訂單系統切換中，請稍後再試；目前未建立訂單。'},503)
        if not request.content_length or request.content_length>8192:
            return self._reply({'status':'error','msg':'Invalid callback size.'},400)
        e=request.get_json(silent=True) if request.is_json else request.form.to_dict()
        if not isinstance(e,dict) or not all(isinstance(e.get(k),(str,int)) for k in ('device_id','once','time','sign','status')):
            return self._reply({'status':'error','msg':'Invalid callback.'},400)
        clean={k:str(e[k]) for k in FIELDS if k in e and isinstance(e[k],(str,int))}
        if not self.mod.print_center.client.valid_callback(clean):
            return self._reply({'status':'error','msg':'Invalid signature.'},403)
        if kind=='task' and not str(clean.get('taskid','')).strip():
            return self._reply({'status':'error','msg':'Missing task ID.'},400)
        token=json.dumps([kind,clean['device_id'],clean['once'],clean['time']],separators=(',',':'),ensure_ascii=False)
        key=self.prefix+'events/'+hashlib.sha256(token.encode()).hexdigest()+'.json'
        raw=json.dumps({'kind':kind,'payload':clean},separators=(',',':'),ensure_ascii=False,sort_keys=True).encode()
        duplicate=False
        try:
            self.storage.upload(key,raw,{'content-type':'application/json'})
        except ClientError as err:
            if err.response.get('ResponseMetadata',{}).get('HTTPStatusCode')!=412:
                return self._reply({'status':'error','msg':'Callback not saved.'},503)
            try: stored=self.storage.download(key)
            except Exception: return self._reply({'status':'error','msg':'Callback not verified.'},503)
            if stored!=raw:
                return self._reply({'status':'error','msg':'Invalid replay.'},403)
            duplicate=True
        except Exception:
            return self._reply({'status':'error','msg':'Callback not saved.'},503)
        return self._reply({'status':'success','queued':True,'duplicate':duplicate})

    def replay_once(self):
        # Do not bypass the normal signature/time or state transition checks.
        # An expired or unresolved event remains in the private inbox.
        result={'applied':0,'pending':0,'deferred':0}
        client=self.storage.client
        bucket=self.storage.name
        raw_keys=[]
        for page in client.get_paginator('list_objects_v2').paginate(Bucket=bucket,Prefix=self.prefix+'events/'):
            raw_keys.extend(obj['Key'] for obj in page.get('Contents',[]))
            if len(raw_keys)>2000: raise RuntimeError('Cutover inbox requires manual review')
        events=[]
        for key in raw_keys:
            ack=self.prefix+'applied-'+self.target+'/'+key.rsplit('/',1)[-1]
            try:
                client.head_object(Bucket=bucket,Key=ack)
                continue
            except ClientError as err:
                if err.response.get('ResponseMetadata',{}).get('HTTPStatusCode')!=404: raise
            raw=self.storage.download(key)
            item=json.loads(raw)
            events.append((int(item['payload']['time']),ack,item))
        for _,ack,item in sorted(events,key=lambda x:x[0]):
            payload=item['payload']
            try:
                if item['kind']=='task': self.mod.print_center.task_callback(payload)
                elif item['kind']=='printer': self.mod.print_center.printer_callback(payload)
                else: raise ValueError('unknown event type')
                try: self.storage.upload(ack,b'{}',{'content-type':'application/json'})
                except ClientError as err:
                    if err.response.get('ResponseMetadata',{}).get('HTTPStatusCode')!=412: raise
                result['applied']+=1
            except Exception:
                result['deferred']+=1
        result['pending']=result['deferred']
        return result

def install(app_module):
    guard=setup(app_module)
    if guard is None:
        return False
    if active(PAUSE):
        app_module.app.before_request(guard.gate)
    if active(REPLAY):
        from threading import Thread
        from time import monotonic, sleep
        def replay():
            until=monotonic()+900
            last=None
            while monotonic()<until:
                try:
                    with app_module.app.app_context():
                        result=guard.replay_once()
                    mark=(result['applied'],result['pending'])
                    if mark!=last:
                        app_module.app.logger.warning('FAN_CUTOVER_INBOX applied=%d pending=%d',*mark)
                        last=mark
                except Exception as err:
                    app_module.app.logger.warning('FAN_CUTOVER_INBOX_UNAVAILABLE %s',type(err).__name__)
                sleep(4)
        Thread(target=replay,name='fan-cutover-replay',daemon=True).start()
    return active(PAUSE)
