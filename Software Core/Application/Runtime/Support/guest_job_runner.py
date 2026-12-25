"""Development-only typed job boundary; deployment/authentication remain separate gates."""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

ROOT=Path('/home/bra/work')
SCIENCE=Path('/home/bra/bra-build')
ENVIRONMENTS={'core':'prok-rnaseq','downstream':'prok-rnaseq-downstream','opdetect':'opdetect-pipeline','rseqtu':'prok-rnaseq-downstream'}


def validate_job(spec):
    if set(spec)!={'job_id','environment','executable','arguments'}:raise ValueError('Unexpected job fields')
    if not isinstance(spec['job_id'],str) or not re.fullmatch('[0-9a-f]{32}',spec['job_id']):raise ValueError('Invalid job identity')
    if not isinstance(spec['environment'],str) or spec['environment'] not in ENVIRONMENTS:raise ValueError('Unknown frozen environment')
    if not isinstance(spec['executable'],str) or spec['executable'] not in {'python','Rscript','fastp','hisat2','samtools','minimap2'}:raise ValueError('Unknown managed executable')
    if spec['environment']=='rseqtu' and spec['executable'] not in {'python','Rscript'}:raise ValueError('Unknown rSeqTU executable')
    args=spec['arguments']
    if not isinstance(args,list) or len(args)>256 or any(not isinstance(arg,str) or '\0' in arg for arg in args):raise ValueError('Arguments must be a bounded string array')
    if sum(len(arg) for arg in args)>1024**2:raise ValueError('Oversized argument vector')
    return spec


def save_status(directory,status):
    temporary=directory/'status.tmp'
    with temporary.open('w',encoding='utf-8') as stream:
        json.dump(status,stream,ensure_ascii=False);stream.flush();os.fsync(stream.fileno())
    os.replace(temporary,directory/'status.json')


def process_identity(pid):
    return (Path('/proc')/str(pid)/'stat').read_text().rsplit(')',1)[1].split()[19]


def run_job(source):
    source=Path(source)
    if source.is_symlink():raise ValueError('No linked job requests')
    source=source.resolve()
    if not source.is_relative_to(ROOT/'requests'):raise ValueError('Only managed job requests')
    spec=validate_job(json.loads(source.read_text(encoding='utf-8')))
    import fcntl
    lease=os.fdopen(os.open(ROOT/'active-job.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600),'a+b')
    try:
        fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError as exc:
        lease.close()
        if isinstance(exc,BlockingIOError):raise RuntimeError('Another scientific job is active in this private runtime') from exc
        raise
    try:
        return execute_job(spec)
    finally:
        lease.close()


def execute_job(spec):
    component=None
    if spec['environment']=='rseqtu':
        from rseqtu_runtime import component_prefix
        component=component_prefix()
    directory=ROOT/'jobs'/spec['job_id'];directory.mkdir(parents=False,exist_ok=False)
    executable=SCIENCE/'envs'/ENVIRONMENTS[spec['environment']]/'bin'/spec['executable']
    if component and spec['executable']=='Rscript':executable=component/'env/bin/Rscript'
    if not executable.is_file():raise FileNotFoundError('Frozen executable is missing')
    environment=os.environ.copy();environment['PATH']=str(executable.parent)+':'+environment.get('PATH','')
    environment['PYTHONDONTWRITEBYTECODE']='1'
    environment['CONDA_PREFIX']=str(executable.parent.parent)
    environment['LC_ALL']='C.UTF-8'
    temporary=directory/'tmp';temporary.mkdir(mode=0o700)
    environment['TMPDIR']=str(temporary)
    plot_cache=temporary/'matplotlib';plot_cache.mkdir(mode=0o700)
    environment['MPLCONFIGDIR']=str(plot_cache)
    if spec['environment']=='downstream':
        environment['BRA_BUNDLED_RUNTIME']='1'
        environment['R_LIBS_USER']=str(executable.parent.parent/'bra-go-renderer-library/4.4')
        environment['BIOCONDUCTOR_ONLINE_VERSION_DIAGNOSIS']='FALSE'
    if component:
        environment['PATH']=str(component/'env/bin')+':'+environment['PATH']
        environment['CONDA_PREFIX']=str(component/'env')
        environment['BRA_BUNDLED_RUNTIME']='1'
        environment['R_LIBS_USER']=str(component/'library')
        environment['R_LIBS_SITE']=''
        environment['R_ENVIRON_USER']='/dev/null';environment['R_PROFILE_USER']='/dev/null'
        environment.pop('R_HOME',None);environment.pop('R_LIBS',None)
        environment['BIOCONDUCTOR_ONLINE_VERSION_DIAGNOSIS']='FALSE'
    with (directory/'stdout.log').open('xb') as stdout,(directory/'stderr.log').open('xb') as stderr:
        process=subprocess.Popen([str(executable),*spec['arguments']],cwd=directory,env=environment,
                                 stdin=subprocess.DEVNULL,stdout=stdout,stderr=stderr,start_new_session=True)
        status={'job_id':spec['job_id'],'state':'Running','pid':process.pid,'start_ticks':process_identity(process.pid)}
        save_status(directory,status)
        code=process.wait()
    status.update(state='Cancelled' if (directory/'cancel.request').exists() else ('Succeeded' if code==0 else 'Failed'),exit_code=code)
    save_status(directory,status);return status


def group_members(group_id):
    members={}
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():continue
        try:
            stat=entry/'stat'
            if stat.stat().st_uid!=os.geteuid():continue
            fields=stat.read_text().rsplit(')',1)[1].split()
            if fields[0]!='Z' and int(fields[2])==group_id and int(fields[3])==group_id:
                members[int(entry.name)]=fields[19]
        except (FileNotFoundError,ProcessLookupError,PermissionError):pass
    return members


def cancel_job(job_id,grace_seconds=10):
    if not re.fullmatch('[0-9a-f]{32}',job_id):raise ValueError('Invalid job identity')
    directory=ROOT/'jobs'/job_id;status=json.loads((directory/'status.json').read_text())
    if status['state']!='Running':return status
    pid=status['pid']
    try:
        if process_identity(pid)!=status['start_ticks'] or os.getpgid(pid)!=pid:raise RuntimeError('Job process identity changed; no signal sent')
        owned=group_members(pid)
        if owned.get(pid)!=status['start_ticks']:raise RuntimeError('Job session identity changed; no signal sent')
        try:
            with (directory/'cancel.request').open('x'):pass
        except FileExistsError:pass
        os.killpg(pid,signal.SIGTERM)
        deadline=time.monotonic()+grace_seconds
        escalated=False
        while True:
            active=group_members(pid)
            if not active:break
            if not any(active.get(member)==ticks for member,ticks in owned.items()):
                raise RuntimeError('Remaining session identity is unverified; stop only the owned runtime')
            owned.update(active)
            if time.monotonic()>=deadline:
                if escalated:raise RuntimeError('Owned job did not stop; stop only the owned runtime')
                os.killpg(pid,signal.SIGKILL)
                escalated=True;deadline=time.monotonic()+2
            time.sleep(.05)
    except (ProcessLookupError,FileNotFoundError):pass
    return status


if __name__=='__main__':
    if len(sys.argv)!=3 or sys.argv[1] not in {'run','cancel'}:raise SystemExit('Expected run REQUEST or cancel JOB_ID')
    result=run_job(sys.argv[2]) if sys.argv[1]=='run' else cancel_job(sys.argv[2])
    print(json.dumps(result))
