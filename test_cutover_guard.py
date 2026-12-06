from types import SimpleNamespace
from flask import Flask, make_response
from botocore.exceptions import ClientError
from cutover_guard import Guard

def code(n):
    return ClientError({'ResponseMetadata':{'HTTPStatusCode':n},'Error':{'Code':str(n)}},'Fixture')
class Store:
    def __init__(self): self.objects={};self.name='fake';self.client=self;self.fail=False
    def upload(self,key,value,opts):
        if self.fail: raise code(503)
        if key in self.objects: raise code(412)
        self.objects[key]=value
    def download(self,key):
        if key not in self.objects: raise code(404)
        return self.objects[key]
    def get_paginator(self,name): return self
    def paginate(self,Bucket,Prefix): return [{'Contents':[{'Key':k} for k in self.objects if k.startswith(Prefix)]}]
    def head_object(self,Bucket,Key): return self.download(Key)
def setup():
    app=Flask(__name__); sent=[]
    p=SimpleNamespace(client=SimpleNamespace(valid_callback=lambda d:d['sign']=='fixture-valid'),
                      task_callback=lambda d:sent.append(('task',d)),
                      printer_callback=lambda d:sent.append(('printer',d)))
    mod=SimpleNamespace(app=app, print_center=p, no_cache_json=lambda d,c:make_response(d,c))
    store=Store(); guard=Guard(mod,store,'fan-cutover/synthetic/')
    app.add_url_rule('/checkout','checkout',lambda:'order accepted',methods=['POST'])
    app.before_request(guard.gate)
    return app.test_client(),store,guard,sent
c,store,guard,sent=setup()
assert c.post('/checkout').status_code==503
payload={'device_id':'fixture','time':'1000','sign':'fixture-valid','once':'one','taskid':'fake-print','status':'2','msg':'OK'}
assert c.post('/api/print/callback',json={**payload,'sign':'fake'}).status_code==403
assert not store.objects
store.fail=True
assert c.post('/api/print/callback',json=payload).status_code==503
store.fail=False
assert c.post('/api/print/callback',json=payload).get_json()['queued']
assert c.post('/api/print/callback',json=payload).get_json()['duplicate']
assert c.post('/api/print/callback',json={**payload,'status':'3'}).status_code==403
assert not sent
assert guard.replay_once()=={'applied':1,'pending':0,'deferred':0}
assert sent==[('task',payload)]
assert guard.replay_once()['applied']==0
assert len(sent)==1
print('CUTOVER_PAUSE_AUTH_DURABILITY_AND_IDEMPOTENT_REPLAY_OK')
