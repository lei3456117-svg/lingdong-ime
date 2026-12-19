"""扫描 app 内所有 Mach-O 文件；只用 Intel 切片的部署目标，不把 SDK 当 minos。"""
import re, sys, json, subprocess
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
app=Path(sys.argv[1]).resolve()
magic=set(bytes.fromhex(s) for s in 'feedface feedfacf cefaedfe cffaedfe cafebabe bebafeca cafebabf bfbafeca'.split())
def scan(p):
    with p.open('rb') as f:
        if f.read(4) not in magic: return
    arch=subprocess.check_output(['lipo','-archs',p],text=True).split()
    if 'x86_64' not in arch: raise ValueError(f'缺 x86_64: {p}')
    out=subprocess.check_output(['otool','-arch','x86_64','-l',p],text=True)
    vals=[]
    for block in re.split(r'(?m)^Load command \d+\s*$',out)[1:]:
        if 'cmd LC_BUILD_VERSION' in block:
            if not re.search(r'(?m)^\s*platform (?:1|MACOS|macos)\s*$',block): raise ValueError(block)
            vals.append(('LC_BUILD_VERSION',re.search(r'\bminos ([0-9.]+)',block)[1]))
        elif 'cmd LC_VERSION_MIN_MACOSX' in block:
            vals.append(('LC_VERSION_MIN_MACOSX',re.search(r'\bversion ([0-9.]+)',block)[1]))
    if len(vals)!=1: raise ValueError((p,vals))
    return {'file':str(p.relative_to(app)),'arch':sorted(arch),'cmd':vals[0][0],'minos':vals[0][1]}
with ThreadPoolExecutor(6) as pool: rows=[r for r in pool.map(scan,sorted(p for p in app.rglob('*') if p.is_file())) if r]
m=max((r['minos'] for r in rows),key=lambda v:tuple(map(int,v.split('.')))); highest=[r['file'] for r in rows if r['minos']==m]
summary=dict(total=len(rows),architectures=dict(Counter('+'.join(r['arch']) for r in rows)),commands=dict(Counter(r['cmd'] for r in rows)),maximum=m,highest=highest)
Path(sys.argv[2]).write_text(json.dumps(dict(summary=summary,files=rows),indent=2,ensure_ascii=False)+'\n');print(summary)
