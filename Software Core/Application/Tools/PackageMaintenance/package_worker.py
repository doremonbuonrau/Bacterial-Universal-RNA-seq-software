"""Isolated package maintenance. Production environments are never install targets."""
from __future__ import annotations
import argparse,hashlib,json,os,re,shutil,subprocess,sys,time,urllib.request,urllib.parse,tarfile
from pathlib import Path

ENVS=('prok-rnaseq','prok-rnaseq-downstream','opdetect-pipeline')
# Numerical/model packages require their own qualification; maintenance updates keep those exact bytes.
APPROVED=frozenset(('ca-certificates','certifi','tzdata','pip','setuptools','wheel','packaging','requests','urllib3','idna','charset-normalizer','r-askpass','r-cli','r-crayon','r-pkgconfig','r-prettyunits','r-rappdirs'))
CHANNELS=('conda-forge','bioconda')
MAX_ARTIFACT=512*1024**2

def atomic_json(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.new')
    with temporary.open('w',encoding='utf-8') as f:json.dump(value,f,indent=2);f.flush();os.fsync(f.fileno())
    os.replace(temporary,path)

def sha(path):
    with Path(path).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()

def reference_prefixes():
    root=Path.home()
    return {n:(root/'.local/share/prok-rnaseq/miniforge3/envs'/n if n!='opdetect-pipeline' else root/'miniforge3/envs'/n) for n in ENVS}

def reference_candidate(generation,name):return Path.home()/'.b'/generation[:10]/name

def metadata(prefix):
    records={}
    for p in sorted((Path(prefix)/'conda-meta').glob('*.json')):
        if p.is_symlink():raise ValueError('Linked package metadata refused')
        r=json.loads(p.read_text());name=r.get('name','')
        if not re.fullmatch(r'[a-z0-9_][a-z0-9_.-]*',name) or name in records:raise ValueError('Invalid or duplicate package identity: '+str(p.name)+' ('+str(name)+')')
        records[name]=r
    if not records:raise ValueError('Missing installed package metadata: '+str(prefix))
    return records

def public_records(records):
    return [{k:r.get(k) for k in ('name','version','build','subdir','url','sha256')} for r in records.values()]

def inventory(mode):
    prefixes={n:Path('/home/bra/bra-build/envs')/n for n in ENVS} if mode=='native' else {n:Path(reference_prefix(n)) for n in ENVS}
    result=[]
    for name,prefix in prefixes.items():
        if not prefix.is_dir():continue
        records=metadata(prefix)
        result.append(dict(environment=name,prefix=str(prefix),packages=public_records(records)))
    return result

def validate_url(url):
    p=urllib.parse.urlsplit(url)
    if p.scheme!='https' or p.hostname!='conda.anaconda.org' or p.port not in (None,443) or p.username or p.password or p.query or p.fragment:raise ValueError('Unapproved package origin')
    parts=p.path.strip('/').split('/')
    if len(parts)!=3 or parts[0] not in CHANNELS or parts[1] not in ('linux-64','noarch') or not re.fullmatch(r'[A-Za-z0-9_.+~-]+\.(?:conda|tar\.bz2)',parts[2]):raise ValueError('Unsafe package URL')
    return url

class Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        validate_url(newurl)
        return super().redirect_request(req,fp,code,msg,headers,newurl)

def acquire(row,cache):
    url=validate_url(row['url']);digest=row.get('sha256','')
    if not re.fullmatch('[a-f0-9]{64}',digest):raise ValueError('Package lacks strong SHA256')
    size=int(row.get('size',0))
    if size<0 or size>MAX_ARTIFACT:raise ValueError('Package exceeds quota')
    folder=Path(cache)/digest;folder.mkdir(parents=True,exist_ok=True);dest=folder/url.rsplit('/',1)[1]
    if dest.exists():
        if sha(dest)!=digest:raise ValueError('Cached package changed')
        return dest
    partial=dest.with_name(dest.name+'.partial')
    if partial.exists():raise FileExistsError('Preserve interrupted download: '+str(partial))
    opener=urllib.request.build_opener(Redirect());h=hashlib.sha256();count=0
    with opener.open(url,timeout=45) as incoming,partial.open('xb') as output:
        if incoming.headers.get_content_type()=='text/html':raise ValueError('HTML is not a package')
        length=incoming.headers.get('Content-Length')
        if length and int(length)>MAX_ARTIFACT:raise ValueError('Package exceeds quota')
        for block in iter(lambda:incoming.read(1024**2),b''):
            count+=len(block)
            if count>MAX_ARTIFACT:raise ValueError('Package exceeds quota')
            h.update(block);output.write(block)
        output.flush();os.fsync(output.fileno())
    if h.hexdigest()!=digest:raise ValueError('Downloaded package SHA256 differs')
    if size and count!=size:raise ValueError('Downloaded package length differs')
    partial.rename(dest);return dest

def bootstrap_manager(root):
    row=dict(url='https://conda.anaconda.org/conda-forge/linux-64/micromamba-2.9.0-0.tar.bz2',sha256='8761c382127e6363bd9e0a2451aa3ef90d071a79133f736e2f759a3bf13040dd',size=6988090)
    archive=acquire(row,root/'downloads');target=root/'bootstrap/micromamba';target.parent.mkdir(exist_ok=True)
    expected='366cd9cd8be14df1ab8ed50352a82111082a36686b2d389fdb79a92c3fafb3e3'
    if not target.exists():
        with tarfile.open(archive,'r:bz2') as t:
            member=t.getmember('bin/micromamba')
            if not member.isfile() or member.size>32*1024**2:raise ValueError('Invalid verified bootstrap member')
            source=t.extractfile(member)
            with target.open('xb') as out:
                for block in iter(lambda:source.read(1024**2),b''):out.write(block)
    if sha(target)!=expected:raise ValueError('Package manager bootstrap identity differs')
    target.chmod(0o700);return str(target)

def identities(records):return {n:(r.get('version'),r.get('build')) for n,r in records.items()}

def protected_digest(prefix,records,science_root=False,trace=None):
    """Hash runtime files, including non-Conda Python packages, except approved package-owned files/caches."""
    prefix=Path(prefix);excluded=set()
    for n,r in records.items():
        if n in APPROVED:
            for name in r.get('files',[]):
                if name.startswith('/') or '..' in Path(name).parts:raise ValueError('Unsafe installed package file list')
                excluded.add(name)
    h=hashlib.sha256();count=0;entries={}
    for p in sorted(prefix.rglob('*')):
        rel=p.relative_to(prefix).as_posix()
        if science_root and (rel.startswith('envs/') or rel=='envs' or rel.startswith('PACKAGE_BUILD_')):continue
        if rel in excluded or rel.startswith('conda-meta/') or '__pycache__' in p.parts or p.suffix=='.pyc' or (p.is_dir() and not p.is_symlink()):continue
        h.update(rel.encode());h.update(b'\0')
        payload=b'link\0'+os.readlink(p).encode() if p.is_symlink() else bytes.fromhex(sha(p))
        payload=bytes([0 if p.is_symlink() else p.stat().st_mode&0o111])+payload
        h.update(payload)
        if trace:entries[rel]=payload.hex()
        count+=1
    if trace:atomic_json(trace,entries)
    return dict(sha256=h.hexdigest(),files=count)

def relocated_content(data,prefix):
    data=data.replace(os.fsencode(prefix),b'$BRA_PREFIX')
    return re.sub(rb'(?<![^\x00])([^\x00]*\$BRA_PREFIX[^\x00]*)\x00+',lambda m:m[1]+b'\x00',data)

def validate_clone(original,prefix,records):
    excluded={f for n,r in records.items() if n in APPROVED for f in r.get('files',[])}
    for source in original.rglob('*'):
        rel=source.relative_to(original)
        if rel.as_posix() in excluded or rel.parts[0]=='conda-meta' or '__pycache__' in rel.parts or rel.suffix=='.pyc' or (source.is_dir() and not source.is_symlink()):continue
        target=prefix/rel
        if rel.parts[:3]==('share','gdb','auto-load'):
            target=prefix/rel.as_posix().replace(str(original).lstrip('/'),str(prefix).lstrip('/'))
        if source.is_symlink():
            if not target.is_symlink() or str(source.resolve()).replace(str(original),'$PREFIX')!=str(target.resolve()).replace(str(prefix),'$PREFIX'):raise ValueError('Reference clone changed a protected link: '+str(rel))
        else:
            if not target.is_file() or target.is_symlink():raise ValueError('Reference clone lost a protected file: '+str(rel))
            if source.stat().st_mode&0o111!=target.stat().st_mode&0o111:raise ValueError('Reference clone changed executable permissions: '+str(rel))
            if sha(source)==sha(target):continue
            # Conda relocates absolute prefixes in text and NUL-padded binaries; everything else must match.
            a=relocated_content(source.read_bytes(),original);b=relocated_content(target.read_bytes(),prefix)
            if a!=b:raise ValueError('Reference clone changed protected content: '+str(rel))

def clone_reference(request):
    from conda.core.portability import update_prefix
    from conda.models.enums import FileMode
    generation=request['generation'];name=request['name']
    if not re.fullmatch('[a-f0-9]{32}',generation) or name not in ENVS:raise ValueError('Invalid clone identity')
    root=Path.home()/'.local/share/prok-rnaseq/package-maintenance/generations'/generation
    receipt=json.loads((root/'result.json').read_text())
    if receipt['status']!='building' or receipt['generation']!=generation:raise ValueError('Clone requires its owned building receipt')
    original=Path(reference_prefix(name));prefix=reference_candidate(generation,name)
    if len(os.fsencode(prefix))>len(os.fsencode(original)):raise ValueError('Reference candidate prefix must fit the original binary prefix')
    if prefix.exists() or prefix.is_symlink() or any(p.is_symlink() for p in prefix.parents):raise ValueError('Never overwrite or follow a linked reference candidate')
    prefix.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    marker=prefix.parent/'generation.json'
    if marker.exists():
        if json.loads(marker.read_text()).get('generation')!=generation:raise ValueError('Short-prefix collision; prepare a fresh generation')
    else:atomic_json(marker,dict(generation=generation))
    # Copy the actual environment, including local R overrides; no cache reinstall or hard links.
    shutil.copytree(original,prefix,symlinks=True,copy_function=shutil.copy2)
    for source in original.rglob('*'):
        if not source.is_symlink():continue
        rel=source.relative_to(original).as_posix();target=prefix/rel;resolved=source.resolve()
        if resolved.is_relative_to(original):
            newrel=rel.replace(str(original).lstrip('/'),str(prefix).lstrip('/')) if rel.startswith('share/gdb/auto-load/') else rel
            newtarget=prefix/newrel
            if not newtarget.parent.resolve().is_relative_to(prefix):raise ValueError('Clone shortcut parent escaped')
            if target.is_symlink():target.unlink()
            newtarget.parent.mkdir(parents=True,exist_ok=True);newtarget.symlink_to(os.path.relpath(prefix/resolved.relative_to(original),newtarget.parent))
    paths={}
    for record in metadata(original).values():
        for row in record.get('paths_data',{}).get('paths',[]):
            if row.get('prefix_placeholder'):
                rel=row['_path']
                if Path(rel).is_absolute() or '..' in Path(rel).parts:raise ValueError('Unsafe prefix relocation path')
                paths[rel]=row.get('file_mode','text')
    for rel,mode in paths.items():
        p=prefix/rel
        source=original/rel
        if source.is_symlink() or not source.exists():continue
        if not p.is_file() or p.is_symlink() or not p.resolve().is_relative_to(prefix):raise ValueError('Unsafe prefix relocation target: '+rel)
        update_prefix(str(p),str(prefix),placeholder=str(original),mode=FileMode(mode),subdir='linux-64')
    for source in original.rglob('*'):
        rel=source.relative_to(original).as_posix();target=prefix/rel
        if not source.is_symlink() and source.is_file() and rel not in paths and not rel.startswith('conda-meta/') and source.suffix!='.pyc':
            data=source.read_bytes()
            if b'\x00' not in data and os.fsencode(original) in data:target.write_bytes(data.replace(os.fsencode(original),os.fsencode(prefix)))
    validate_clone(original,prefix,metadata(original))
    return dict(status='cloned',prefix=str(prefix),actual_source_overrides_preserved=True)

def debugger_links(prefix):
    return {p.relative_to(prefix).as_posix():os.readlink(p) for p in (prefix/'share/gdb/auto-load').rglob('*') if p.is_symlink()}

def restore_debugger_links(prefix,before):
    # Mamba regenerates debugger shortcuts for unrelated libraries; retain the original tree exactly.
    after=debugger_links(prefix)
    for rel,target in after.items():
        if rel not in before:
            p=prefix/rel
            if not p.is_symlink() or not p.name.endswith('-gdb.py'):raise ValueError('Unexpected generated debugger shortcut')
            # Unlink the new shortcut itself; never open or change its possibly external target.
            p.unlink()
    for rel,target in before.items():
        p=prefix/rel
        if p.is_symlink() and os.readlink(p)==target:continue
        if p.is_symlink():p.unlink()
        elif p.exists():raise ValueError('An existing debugger shortcut changed into a regular file')
        p.parent.mkdir(parents=True,exist_ok=True);p.symlink_to(target)
    return sorted(set(before)^set(after))

def command(argv,root,tag,timeout=900):
    print('PACKAGE_STAGE '+tag,flush=True)
    env=os.environ.copy();env.update(PYTHONDONTWRITEBYTECODE='1',MAMBA_ROOT_PREFIX=str(root/'mamba'),CONDA_PKGS_DIRS=str(root/'solver-cache'),XDG_CACHE_HOME=str(root/'cache'),CONDA_AUTO_UPDATE_CONDA='false')
    p=subprocess.run(list(map(str,argv)),capture_output=True,text=True,timeout=timeout,env=env)
    (root/(tag+'.stdout.log')).write_text(p.stdout);(root/(tag+'.stderr.log')).write_text(p.stderr)
    if p.returncode:raise RuntimeError(tag+' failed (exit '+str(p.returncode)+'): '+p.stderr[-2500:]+p.stdout[-1000:])
    return p.stdout

def selected_channel(root,before,wanted):
    """Resolve selected official builds against installed packages without loading entire channels."""
    records={};by_subdir={s:dict(packages={},**{'packages.conda':{}},info={'subdir':s},repodata_version=1) for s in ('linux-64','noarch')}
    for name,version in wanted.items():
        # Frozen environments were installed from local verified artifacts; maintenance packages use conda-forge.
        owner='conda-forge'
        url='https://api.anaconda.org/package/'+owner+'/'+name
        with urllib.request.urlopen(url,timeout=45) as response:
            if response.geturl()!=url:raise ValueError('Unapproved metadata redirect')
            raw=response.read(32*1024**2+1)
        if len(raw)>32*1024**2:raise ValueError('Package metadata exceeds quota')
        data=json.loads(raw)
        for row in data.get('files',[]):
            if row.get('version')!=version or 'main' not in row.get('labels',[]):continue
            parts=row.get('basename','').split('/')
            if len(parts)!=2 or parts[0] not in by_subdir:continue
            subdir,fn=parts;attrs=row.get('attrs',{});package={**attrs,'name':name,'version':version,'fn':fn,'md5':row.get('md5'),'sha256':row.get('sha256'),'size':row.get('size')}
            official='https://conda.anaconda.org/'+owner+'/'+subdir+'/'+fn;validate_url(official)
            if not re.fullmatch('[a-f0-9]{64}',str(package.get('sha256',''))):continue
            section='packages.conda' if fn.endswith('.conda') else 'packages'
            by_subdir[subdir][section][fn]=package;records[fn]={**package,'url':official}
        if not any(r['name']==name for r in records.values()):raise ValueError('No supported official build exists: '+name+'='+version)
    channel=root/'selected-channel'
    for subdir,data in by_subdir.items():atomic_json(channel/subdir/'repodata.json',data)
    return channel,records

def solver_changes(plan,before,requested,official=None):
    if not isinstance(plan,dict) or plan.get('success') is False:raise ValueError('Dependency resolution failed')
    actions=plan.get('actions',{});links=actions.get('LINK',[]);unlinks=actions.get('UNLINK',[])
    if not isinstance(links,list) or not isinstance(unlinks,list):raise ValueError('Unsupported solver response')
    for row in links+unlinks:
        if row.get('name') not in APPROVED:raise ValueError('Update needs scientific qualification: '+str(row.get('name')))
    new={r['name']:r for r in links}
    for name,version in requested.items():
        if name in new and str(new[name]['version'])!=version:raise ValueError('Solver changed requested version')
        if name not in new and str(before[name]['version'])!=version:raise ValueError('Solver did not provide requested update')
    fetch={r['name']:r for r in actions.get('FETCH',[])}
    artifacts=[]
    for row in links:
        r={**fetch.get(row['name'],{}),**row};url=r.get('url','')
        if official is not None:
            filename=r.get('fn') or urllib.parse.urlsplit(url).path.rsplit('/',1)[-1]
            source=official.get(filename)
            if not source or source['name']!=r['name'] or source['version']!=r['version'] or source['build']!=r['build_string' if 'build_string' in r else 'build']:raise ValueError('Solver selected an unverified package identity')
            r={**r,**source};url=r['url']
        if not url and r.get('channel'):
            channel=str(r['channel']).rstrip('/');url=channel+'/'+str(r.get('fn',''))
        r['url']=validate_url(url)
        if not re.fullmatch('[a-f0-9]{64}',str(r.get('sha256',''))):raise ValueError('Solver omitted SHA256; update not installed')
        artifacts.append(r)
    return artifacts

def validate_prefix(prefix,python_version,r_version):
    records=metadata(prefix)
    if records.get('python',{}).get('version')!=python_version or records.get('r-base',{}).get('version')!=r_version:raise ValueError('Python/R contract changed')
    # Import only; no model loading, fitting, annotation or scientific pipeline.
    probe="import ssl,sys,importlib.metadata,json; import numpy,pandas,scipy; print(json.dumps({'python':sys.version.split()[0],'ssl':ssl.OPENSSL_VERSION,'numpy':numpy.__version__,'pandas':pandas.__version__,'scipy':scipy.__version__}))"
    env=os.environ.copy();env.update(PYTHONDONTWRITEBYTECODE='1',CUDA_VISIBLE_DEVICES='-1',TF_CPP_MIN_LOG_LEVEL='3',PATH=str(Path(prefix)/'bin')+':'+env.get('PATH',''))
    if Path(prefix).name=='opdetect-pipeline':probe="import tensorflow,keras,sklearn; "+probe
    p=subprocess.run([str(Path(prefix)/'bin/python'),'-B','-c',probe],capture_output=True,text=True,timeout=120,env=env)
    if p.returncode:raise RuntimeError('Updated environment import check failed: '+p.stderr[-2000:])
    result=json.loads(p.stdout)
    if r_version:
        p=subprocess.run([str(Path(prefix)/'bin/Rscript'),'--vanilla','-e','stopifnot(requireNamespace("jsonlite",quietly=TRUE));cat(as.character(getRversion()))'],capture_output=True,text=True,timeout=120,env=env)
        if p.returncode or p.stdout.strip()!=r_version:raise ValueError('Updated R startup/namespace contract failed: '+p.stderr[-1000:])
        result['r']=p.stdout.strip()
    return result

def install(request):
    mode=request['mode'];generation=request['generation']
    if mode not in ('native','reference') or not re.fullmatch('[a-f0-9]{32}',generation):raise ValueError('Invalid candidate identity')
    selected=request['selected']
    if not isinstance(selected,list) or not selected or len(selected)>64:raise ValueError('Select a bounded compatible update set')
    specs={n:{} for n in ENVS}
    for r in selected:
        n=r.get('name','');v=r.get('version','');environment=r.get('environment')
        if n not in APPROVED or not isinstance(v,str) or not re.fullmatch('[A-Za-z0-9_.+-]{1,64}',v):raise ValueError('Selected package requires separate scientific qualification: '+str(n))
        if environment not in ENVS:raise ValueError('Select the package environment explicitly')
        if n in specs[environment] and specs[environment][n]!=v:raise ValueError('Conflicting package versions')
        specs[environment][n]=v
    if mode=='native':
        build=Path('/home/bra/bra-build');marker=build/('PACKAGE_BUILD_'+generation)
        if not marker.is_file() or marker.is_symlink() or not os.access(build,os.W_OK):raise ValueError('Never install into the frozen runtime; use an owned writable package candidate')
        root=Path('/home/bra/work/package-maintenance')/generation;prefixes={n:build/'envs'/n for n in ENVS};manager=None;mamba=True
    else:
        root=Path.home()/'.local/share/prok-rnaseq/package-maintenance/generations'/generation
        if root.exists():raise FileExistsError('Never overwrite a candidate generation')
        prefixes={n:reference_candidate(generation,n) for n in ENVS};base={n:Path(reference_prefix(n)) for n in ENVS};manager=None;mamba=True
    root.mkdir(parents=True,exist_ok=(mode=='native'))
    if root.is_symlink():raise ValueError('Linked package workspace refused')
    result=dict(schema=1,generation=generation,mode=mode,status='building',worker_sha256=sha(__file__),approved_packages=sorted(APPROVED),environments=[],scientific_analyses=0)
    atomic_json(root/'result.json',result)
    try:
        if manager is None:manager=[bootstrap_manager(root)]
        native_before={n:(metadata(p),protected_digest(p,metadata(p))) for n,p in prefixes.items()} if mode=='native' else {}
        outside=protected_digest(build,{},True) if mode=='native' else None
        for name,prefix in prefixes.items():
            original=prefix if mode=='native' else base[name]
            if not original.is_dir():continue
            original_meta=metadata(original);wanted={n:v for n,v in specs[name].items() if n in original_meta and str(original_meta[n]['version'])!=v}
            restored_source=[]
            if mode=='reference':
                clone_request=root/('clone-'+name+'.json');atomic_json(clone_request,dict(generation=generation,name=name))
                command([str(Path.home()/'.local/share/prok-rnaseq/miniforge3/bin/python'),'-I','-B',str(Path(__file__).resolve()),'clone-reference','--request',str(clone_request)],root,'clone-'+name,1800)
                if identities(original_meta)!=identities(metadata(prefix)):raise ValueError('Reference clone package versions/builds changed')
                validate_clone(original,prefix,original_meta)
                restored_source=['Actual source environment copied, including local overrides; Conda prefix relocation only']
            before=metadata(prefix);fingerprint=protected_digest(prefix,before,trace=root/(name+'.protected-before.json'))
            if not wanted:
                result['environments'].append(dict(name=name,prefix=str(prefix),requested={},packages=public_records(before),protected_before=fingerprint,protected_after=fingerprint,source_overrides_preserved=restored_source,probe=validate_prefix(prefix,before.get('python',{}).get('version'),before.get('r-base',{}).get('version')),downloads=[]))
                continue
            channel,official=selected_channel(root,before,wanted)
            args=manager+['install','--prefix',str(prefix),'--dry-run','--json','--offline','--override-channels','-c',channel.as_uri()]
            if mamba:args+=['--no-rc']
            args += [n+'='+v for n,v in wanted.items()]
            plan=json.loads(command(args,root,'resolve-'+name,1200));artifacts=solver_changes(plan,before,wanted,official)
            if not artifacts:continue
            downloads=[acquire(r,root/'downloads') for r in artifacts]
            for file,row in zip(downloads,artifacts):
                destination=channel/row['subdir']/row['fn']
                if not destination.exists():shutil.copyfile(file,destination)
                if sha(destination)!=row['sha256']:raise ValueError('Local verified repository artifact differs')
            args=manager+['install','--yes','--offline','--prefix',str(prefix),'--override-channels','-c',channel.as_uri()]
            if mamba:args+=['--no-rc']
            args += [r['name']+'='+r['version']+'='+r['build'] for r in artifacts]
            debug_links=debugger_links(prefix)
            command(args,root,'install-'+name,1200)
            restored_shortcuts=restore_debugger_links(prefix,debug_links)
            after=metadata(prefix);old=identities(before);new=identities(after)
            expected=old.copy()
            for r in plan['actions'].get('UNLINK',[]):expected.pop(r['name'],None)
            expected.update({r['name']:(r['version'],r.get('build',r.get('build_string'))) for r in plan['actions'].get('LINK',[])})
            if new!=expected:raise ValueError('Installed transaction differs from the reviewed dependency plan')
            if any(old.get(n)!=new.get(n) for n in set(old)|set(new) if n not in APPROVED):raise ValueError('Protected package version/build changed')
            if any(str(after[n]['version'])!=v for n,v in wanted.items()):raise ValueError('Requested package version not installed')
            old_allowed={f for n,r in before.items() if n in APPROVED for f in r.get('files',[])}
            protected_paths={f for n,r in before.items() if n not in APPROVED for f in r.get('files',[])}-old_allowed
            if any(f in protected_paths for n,r in after.items() if n in APPROVED for f in r.get('files',[])):raise ValueError('Maintenance package claimed a protected scientific file')
            protected_after=protected_digest(prefix,after,trace=root/(name+'.protected-after.json'))
            if protected_after!=fingerprint:
                oldfiles=json.loads((root/(name+'.protected-before.json')).read_text());newfiles=json.loads((root/(name+'.protected-after.json')).read_text())
                changed=[n for n in sorted(set(oldfiles)|set(newfiles)) if oldfiles.get(n)!=newfiles.get(n)]
                raise ValueError('Protected runtime files changed; candidate cannot activate: '+', '.join(changed[:12]))
            probe=validate_prefix(prefix,before.get('python',{}).get('version'),before.get('r-base',{}).get('version'))
            result['environments'].append(dict(name=name,prefix=str(prefix),requested=wanted,packages=public_records(after),protected_before=fingerprint,protected_after=protected_after,source_overrides_preserved=restored_source,restored_debugger_shortcuts=restored_shortcuts,probe=probe,downloads=[dict(url=r['url'],sha256=r['sha256'],bytes=p.stat().st_size) for r,p in zip(artifacts,downloads)]))
            atomic_json(root/'result.json',result)
        if not result['environments'] or not any(e['requested'] for e in result['environments']):raise ValueError('No selected newer compatible package was installed')
        if mode=='native':
            for name,(old,protected) in native_before.items():
                current=metadata(prefixes[name])
                if any(identities(old).get(n)!=identities(current).get(n) for n in set(old)|set(current) if n not in APPROVED):raise ValueError('A protected package changed in another environment')
                if protected_digest(prefixes[name],current)!=protected:raise ValueError('Protected files changed in another environment')
            if protected_digest(build,{},True)!=outside:raise ValueError('Runtime files outside package environments changed')
            result['outside_environments_unchanged']=True
        if mode=='reference' and request.get('expected'):
            actual={e['name']:identities({p['name']:p for p in e['packages']}) for e in result['environments']}
            for e in request['expected']:
                if actual.get(e['name'])!=identities({p['name']:p for p in e['packages']}):raise ValueError('Portable and Polished package versions/builds differ; neither candidate will activate')
        result['status']='validated';result['validation_scope']='Maintenance packages only; numerical/model package versions and runtime files unchanged; import checks passed; no scientific rerun.'
    except Exception as e:
        result.update(status='failed',error=str(e));atomic_json(root/'result.json',result);raise
    atomic_json(root/'result.json',result);return result

def activate_reference(root,generation):
    root=Path(root);expected=Path.home()/'.local/share/prok-rnaseq/package-maintenance/generations'/generation
    if root!=expected or root.is_symlink() or not re.fullmatch('[a-f0-9]{32}',generation):raise ValueError('Invalid reference generation')
    result=json.loads((root/'result.json').read_text())
    if result['status']!='validated' or result['generation']!=generation:raise ValueError('Candidate has not passed validation')
    for env in result['environments']:
        if protected_digest(Path(env['prefix']),metadata(Path(env['prefix'])))!=env['protected_after']:raise ValueError('Candidate changed after validation')
    parent=root.parent.parent;active=parent/'active.json'
    if active.is_symlink():raise ValueError('Linked active descriptor refused')
    old=json.loads(active.read_text()) if active.exists() else None
    snapshot=root/'previous-active.json'
    if snapshot.exists():raise ValueError('Never activate a generation twice')
    atomic_json(snapshot,old)
    prefixes={x['name']:x['prefix'] for x in result['environments']}
    worker=parent/'worker.py';temporary=parent/'worker.py.new'
    with temporary.open('xb') as f:f.write(Path(__file__).read_bytes());f.flush();os.fsync(f.fileno())
    os.replace(temporary,worker)
    atomic_json(active,dict(schema=1,generation=generation,prefixes=prefixes,result_sha256=sha(root/'result.json')))
    return dict(status='active',generation=generation,rollback=str(snapshot))

def reference_prefix(name):
    default=reference_prefixes()[name];root=Path.home()/'.local/share/prok-rnaseq/package-maintenance';active=root/'active.json'
    if not active.exists():return str(default)
    if active.is_symlink() or active.stat().st_size>65536:raise ValueError('Unsafe package activation descriptor')
    data=json.loads(active.read_text());generation=data.get('generation','')
    if data.get('schema')!=1 or not re.fullmatch('[a-f0-9]{32}',generation):raise ValueError('Invalid active package generation')
    prefix=data.get('prefixes',{}).get(name)
    if not prefix:return str(default)
    p=Path(prefix)
    if p!=reference_candidate(generation,name) or p.is_symlink() or not (p/'bin/python').is_file():raise ValueError('Invalid active package prefix')
    result=root/'generations'/generation/'result.json'
    if sha(result)!=data['result_sha256'] or json.loads(result.read_text())['status']!='validated':raise ValueError('Package validation receipt changed')
    return prefix

def reference_space():
    total=0;files=0
    for name in ENVS:
        prefix=Path(reference_prefix(name))
        for p in prefix.rglob('*'):
            if not p.is_symlink() and p.is_file():
                total+=p.stat().st_size;files+=1
                if files>1000000:raise ValueError('Reference environment file count exceeds bound')
    return dict(schema=1,copy_bytes=total,files=files)

def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=['reference-space','inventory','install','activate-reference','prefix','rollback-reference','state','clone-reference']);p.add_argument('--mode',choices=['native','reference'],default='native');p.add_argument('--request');p.add_argument('--generation');p.add_argument('--name',choices=ENVS);a=p.parse_args()
    if a.action=='reference-space':result=reference_space()
    elif a.action=='inventory':result=inventory(a.mode)
    elif a.action=='prefix':print(reference_prefix(a.name));return
    elif a.action=='state':
        q=Path.home()/'.local/share/prok-rnaseq/package-maintenance/active.json'
        current=json.loads(q.read_text()) if q.exists() else {}
        result=dict(generation=current.get('generation') if current.get('prefixes') else None)
    elif a.action in ('install','clone-reference'):
        q=Path(a.request)
        if q.is_symlink() or q.stat().st_size>2*1024**2:raise ValueError('Unsafe package request')
        result=(install if a.action=='install' else clone_reference)(json.loads(q.read_text()))
    elif a.action=='activate-reference':result=activate_reference(Path.home()/'.local/share/prok-rnaseq/package-maintenance/generations'/a.generation,a.generation)
    else:
        if not re.fullmatch('[a-f0-9]{32}',a.generation or ''):raise ValueError('Invalid rollback generation')
        root=Path.home()/'.local/share/prok-rnaseq/package-maintenance';active=root/'active.json';current=json.loads(active.read_text())
        if current['generation']!=a.generation:raise ValueError('A later update is active; preserve it')
        old=json.loads((root/'generations'/a.generation/'previous-active.json').read_text());atomic_json(active,old or dict(schema=1,generation=a.generation,prefixes={},result_sha256=current['result_sha256']))
        result=dict(status='rolled-back',generation=a.generation)
    print(json.dumps(result),flush=True)

if __name__=='__main__':main()
