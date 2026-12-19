import sys, hashlib, unicodedata, json
from pathlib import Path

def manifest(root):
    rows={}
    for p in Path(root).rglob('*'):
        k=unicodedata.normalize('NFC',str(p.relative_to(root)))
        if p.is_symlink(): raise ValueError(('link',p))
        if k in rows: raise ValueError(('collision',k))
        if p.is_dir(): rows[k]='dir'; continue
        h=hashlib.sha256()
        with p.open('rb') as f:
            for chunk in iter(lambda:f.read(1048576),b''): h.update(chunk)
        rows[k]=h.hexdigest()
    return rows
a,b=map(manifest,sys.argv[1:3]); miss=sorted(a.keys()-b.keys()); extra=sorted(b.keys()-a.keys()); diff=sorted(k for k in a.keys()&b.keys() if a[k]!=b[k]); print(json.dumps(dict(stage=len(a),mounted=len(b),files=sum(v!='dir' for v in a.values()),missing=miss,extra=extra,different=diff),ensure_ascii=False));sys.exit(bool(miss or extra or diff))
