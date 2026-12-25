"""Managed guest archive bridge; no extraction/export of links or outside paths."""
import hashlib
import base64
import json
import os
from pathlib import Path,PurePosixPath
import re
import shutil
import stat
import sys
import zipfile
import zlib
import tempfile
from concurrent.futures import ThreadPoolExecutor

ROOT=Path('/home/bra/work')


def managed_path(value):
    path=Path(value)
    if not path.is_absolute() or not path.is_relative_to(ROOT) or '..' in path.parts:
        raise ValueError('Only managed work paths')
    for part in (path,*path.parents):
        if part.is_symlink():raise ValueError('No linked managed paths')
        if part==ROOT:break
    return path


def sha(path):
    with path.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


class _ArchiveDigestWriter:
    """Fingerprint the exact forward-only ZIP byte stream, including its footer."""
    def __init__(self, stream, digest):
        self.stream = stream
        self.digest = digest
        self.position = 0

    def write(self, data):
        count = self.stream.write(data)
        if count != len(data):
            raise OSError('Incomplete result archive write')
        self.digest.update(data)
        self.position += count
        return count

    def tell(self):
        return self.position

    def seek(self, *args):
        raise OSError('Result archive digest requires forward-only writes')

    def flush(self):
        return self.stream.flush()


def entry_name(name):
    path=PurePosixPath(name)
    if (not name or not path.parts or '\\' in name or '\0' in name or path.is_absolute() or '..' in path.parts
            or any(re.search(r'[<>:"|?*\x00-\x1f]',p) or p.endswith(('.', ' ')) for p in path.parts)):
        raise ValueError('Archive path is not safe on both platforms')
    if any(re.fullmatch(r'(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?',p,re.I) for p in path.parts):
        raise ValueError('Windows device names are not output files')
    return path


def unpack(source,manifest,destination,*,cache=False,reference_context=False):
    source=managed_path(source);manifest=managed_path(manifest);destination=managed_path(destination)
    limit=512*1024*1024
    if reference_context:
        if cache or not re.fullmatch(r'runs/[0-9a-f]{32}/reference_context_[0-9]{4}',destination.relative_to(ROOT).as_posix()):
            raise ValueError('Only a dedicated managed reference context')
        if source!=destination.with_name(destination.name+'.zip') or manifest!=destination.with_name(destination.name+'.manifest.json'):
            raise ValueError('Reference context archive identity mismatch')
        limit=max(0,shutil.disk_usage(ROOT).free-1024*1024*1024)
    if cache:
        if destination!=ROOT/'database-library':raise ValueError('Only the managed database-library cache')
        limit=max(0,shutil.disk_usage(ROOT).free-1024*1024*1024)
    expected=json.loads(manifest.read_bytes())
    if sha(source)!=expected['sha256']:raise ValueError('Archive SHA mismatch')
    rows={r['path']:r for r in expected['files']}
    if len(rows)!=len(expected['files']) or not rows or len(rows)>100000:raise ValueError('Invalid archive inventory')
    if destination.exists():raise FileExistsError('Preserve existing staged files')
    with zipfile.ZipFile(source) as archive:
        entries=archive.infolist()
        if len(entries)!=len(rows) or sum(e.file_size for e in entries)>limit:
            raise ValueError('Application archive exceeds bounded limits')
        seen=set()
        for item in entries:
            name=entry_name(item.orig_filename).as_posix()
            if name.casefold() in seen:raise ValueError('Duplicate platform path')
            seen.add(name.casefold())
            if item.is_dir() or stat.S_ISLNK(item.external_attr>>16) or name not in rows or item.file_size!=rows[name]['bytes']:
                raise ValueError('Unexpected archive member')
        destination.mkdir()
        for item in entries:
            target=destination/item.filename;target.parent.mkdir(parents=True,exist_ok=True)
            with archive.open(item) as incoming,target.open('xb') as outgoing:
                for chunk in iter(lambda:incoming.read(1024*1024),b''):outgoing.write(chunk)
            if target.stat().st_size!=rows[item.filename]['bytes'] or sha(target)!=rows[item.filename]['sha256']:raise ValueError('Extracted application digest mismatch')
    return {'result':'PASS','files':len(rows),'source_unmodified':True}


def pack(source,destination,baseline_manifest=None):
    source=managed_path(source);destination=managed_path(destination)
    if not source.is_dir():raise ValueError('Result directory missing')
    rows=[]
    for directory,dirs,files in os.walk(source,followlinks=False):
        for name in dirs+files:
            path=Path(directory)/name;mode=path.lstat().st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):raise ValueError('No links or special result files')
            if stat.S_ISREG(mode):
                relative=entry_name(path.relative_to(source).as_posix()).as_posix()
                rows.append({'path':relative,'bytes':path.stat().st_size})
    if not rows or len(rows)>100000:raise ValueError('Empty or excessive result inventory')
    if baseline_manifest is not None:
        for row in rows:row['sha256']=sha(source/row['path'])
        baseline=managed_path(baseline_manifest)
        if baseline.is_file():
            previous=json.loads(baseline.read_bytes())
            old={row['path']:(row['bytes'],row['sha256']) for row in previous['files']}
            current={row['path']:(row['bytes'],row['sha256']) for row in rows}
            if len(old)==len(previous['files']) and old==current:
                return {'result':'UNCHANGED','files':len(rows),'bytes':sum(r['bytes'] for r in rows)}
    plotly_compressed = {}
    def compress(row):
        reuse_plotly = Path(row["path"]).name == "plotly.min.js"
        if reuse_plotly:
            identity = sha(source / row["path"])
            saved = plotly_compressed.get(identity)
            if saved is not None:
                import io
                compressed, total, crc = saved
                if total != row["bytes"]:
                    raise ValueError("Result changed during packing")
                reused = io.BytesIO(compressed)
                reused.seek(0, 2)
                return reused, total, identity, crc
        temporary=tempfile.TemporaryFile()
        try:
            digest=hashlib.sha256();crc=0;total=0
            encoder=zlib.compressobj(1,zlib.DEFLATED,-15)
            with managed_path(source/row['path']).open('rb') as incoming:
                for chunk in iter(lambda:incoming.read(1024*1024),b''):
                    digest.update(chunk);crc=zlib.crc32(chunk,crc);total+=len(chunk)
                    temporary.write(encoder.compress(chunk))
            temporary.write(encoder.flush())
            if total!=row['bytes'] or row.get('sha256',digest.hexdigest())!=digest.hexdigest():
                raise ValueError('Result changed during packing')
            identity = digest.hexdigest()
            if reuse_plotly and len(plotly_compressed) < 4:
                size = temporary.tell()
                if size <= 8*1024*1024:
                    temporary.seek(0)
                    plotly_compressed[identity] = (temporary.read(), total, crc)
                    temporary.seek(size)
            return temporary,total,identity,crc
        except BaseException:
            temporary.close();raise
    # Raw-entry assembly is qualified against the bundled CPython ZIP implementation.
    parallel_zip = sys.implementation.name == 'cpython' and sys.version_info[:2] == (3,12)
    eligible=iter(row for row in rows if parallel_zip and row['bytes']>=256*1024 and Path(row['path']).suffix.lower() not in {'.bam','.cram','.bw','.gz','.zip','.xlsx'})
    pending={}
    archive_digest=hashlib.sha256()
    with destination.open('xb') as archive_stream, ThreadPoolExecutor(max_workers=min(4,os.cpu_count() or 1)) as pool, zipfile.ZipFile(_ArchiveDigestWriter(archive_stream,archive_digest),'w',zipfile.ZIP_DEFLATED,compresslevel=1,allowZip64=True) as archive:
        def submit():
            row=next(eligible,None)
            if row is not None:pending[row['path']]=pool.submit(compress,row)
        for _ in range(4):submit()
        try:
          for row in rows:
            if row['path'] in pending:
                future=pending.pop(row['path'])
                temporary,total,digest,crc=future.result()
                try:
                    info=zipfile.ZipInfo.from_file(source/row['path'],row['path'])
                    info.compress_type=zipfile.ZIP_DEFLATED;info.CRC=crc;info.file_size=total;info.compress_size=temporary.tell()
                    info.header_offset=archive.fp.tell()
                    archive._writecheck(info)
                    archive.fp.write(info.FileHeader(zip64=max(info.file_size,info.compress_size)>=zipfile.ZIP64_LIMIT))
                    temporary.seek(0);shutil.copyfileobj(temporary,archive.fp,1024*1024)
                    archive.start_dir=archive.fp.tell();archive.filelist.append(info);archive.NameToInfo[info.filename]=info
                    row['sha256']=digest
                finally:temporary.close()
                submit();continue
            compression=zipfile.ZIP_STORED if Path(row['path']).suffix.lower() in {'.bam','.cram','.bw','.gz','.zip','.xlsx'} else zipfile.ZIP_DEFLATED
            info=zipfile.ZipInfo.from_file(source/row['path'],row['path'])
            info.compress_type=compression;info._compresslevel=1
            digest=hashlib.sha256();total=0
            with (source/row['path']).open('rb') as incoming,archive.open(info,'w',force_zip64=row['bytes']>=zipfile.ZIP64_LIMIT) as outgoing:
                for chunk in iter(lambda:incoming.read(1024*1024),b''):
                    outgoing.write(chunk);digest.update(chunk);total+=len(chunk)
            if total!=row['bytes'] or row.get('sha256',digest.hexdigest())!=digest.hexdigest():raise ValueError('Result changed during packing')
            row['sha256']=digest.hexdigest()
        finally:
            for future in pending.values():future.cancel()
            for future in pending.values():
                if not future.cancelled():
                    try:future.result()[0].close()
                    except BaseException:pass
    for row in rows:
        if sha(source/row['path'])!=row['sha256']:raise ValueError('Result changed during retrieval')
    receipt={'sha256':archive_digest.hexdigest(),'files':rows,'count':len(rows),'bytes':sum(r['bytes'] for r in rows)}
    with destination.with_suffix('.manifest.json').open('x',encoding='utf-8') as stream:json.dump(receipt,stream,ensure_ascii=False)
    return {'result':'PASS','files':len(rows),'bytes':receipt['bytes'],'archive_sha256':receipt['sha256']}


def progress(job_id,mode):
    if not re.fullmatch('[0-9a-f]{32}',job_id) or mode not in {'core','de','enrichment','network','combined','pathway_map','gene-range','opdetect','rseqtu'}:
        raise ValueError('Invalid progress identity or mode')
    if mode in {'opdetect','rseqtu'}:
        run=ROOT/'runs'/job_id
        path=managed_path(run/('opdetect-progress.tsv' if mode=='opdetect' else 'rseqtu-status.tsv'))
        if not path.is_file():return None
        try:
            with path.open('rb') as stream:
                stream.seek(max(0,path.stat().st_size-65536));text=stream.read(65536).decode('utf-8')
            if mode=='rseqtu':
                values=dict(line.split('\t',1) for line in text.splitlines() if '\t' in line)
                return {'workflow_step':int(values['workflow_step']),'percent':int(values['percent']),'state':values['state'],'message':values['message']}
            line=next(line for line in reversed(text.splitlines()) if line.startswith('OPDETECT_PROGRESS\t'))
            _,step,percent,state,message=line.split('\t',4)
            return {'workflow_step':int(step),'percent':int(percent),'state':state,'message':message}
        except (FileNotFoundError,ValueError,KeyError,StopIteration,UnicodeDecodeError):return None
    root=ROOT/'runs'/job_id/'output'
    path=managed_path(root/'.rnaseq_suite/state.json' if mode=='core' else root/'Intermediate files'/f'{mode} progress.json')
    if not path.is_file():return None
    try:
        with path.open('rb') as stream:data=stream.read(65537)
        if len(data)>65536:return None
        value=json.loads(data)
        return value if isinstance(value,dict) else None
    except (FileNotFoundError,json.JSONDecodeError,UnicodeDecodeError):return None


def logs(job_id,stdout_offset,stderr_offset,mode=None):
    if not re.fullmatch('[0-9a-f]{32}',job_id):raise ValueError('Invalid job identity')
    directory=managed_path(ROOT/'jobs'/job_id)
    result={'job_id':job_id,'streams':{}}
    for name,offset in (('stdout',stdout_offset),('stderr',stderr_offset)):
        offset=int(offset)
        if offset<0:raise ValueError('Invalid log offset')
        path=managed_path(directory/(name+'.log'))
        if path.exists():
            with path.open('rb') as stream:stream.seek(offset);data=stream.read(65536)
        else:data=b''
        result['streams'][name]={'base64':base64.b64encode(data).decode('ascii'),'next':offset+len(data)}
    status=managed_path(directory/'status.json')
    result['status']=json.loads(status.read_bytes()) if status.exists() else {'state':'Starting'}
    if mode is not None:result['progress']=progress(job_id,mode)
    return result


if __name__=='__main__':
    if len(sys.argv)==5 and sys.argv[1]=='unpack':result=unpack(*sys.argv[2:])
    elif len(sys.argv)==5 and sys.argv[1]=='unpack-cache':result=unpack(*sys.argv[2:],cache=True)
    elif len(sys.argv)==5 and sys.argv[1]=='unpack-context':result=unpack(*sys.argv[2:],reference_context=True)
    elif len(sys.argv)==4 and sys.argv[1]=='pack':result=pack(*sys.argv[2:])
    elif len(sys.argv)==5 and sys.argv[1]=='logs':result=logs(*sys.argv[2:])
    elif len(sys.argv)==6 and sys.argv[1]=='logs':result=logs(*sys.argv[2:])
    else:raise SystemExit('Expected unpack ZIP MANIFEST NEW_DIR or pack RESULTS NEW_ZIP')
    print(json.dumps(result))
