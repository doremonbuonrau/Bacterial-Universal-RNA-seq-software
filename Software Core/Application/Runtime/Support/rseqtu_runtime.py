"""Fixed immutable rSeqTU component profile; never resolve a host/user R path."""
import json
import os
from pathlib import Path
import subprocess

PREFIX = Path('/home/bra/work/builds/cd908e0f119e480581c894a917057e63')


def component_prefix():
    reply = subprocess.run(['findmnt', '-J', '-o', 'FSTYPE,OPTIONS,LABEL', '-M', str(PREFIX)],
                           capture_output=True, text=True, timeout=10, check=False)
    if reply.returncode:
        raise RuntimeError('MISSING_BUNDLED_COMPONENT: readonly rSeqTU data image missing; no install or fallback')
    mounts = json.loads(reply.stdout).get('filesystems', [])
    if (len(mounts) != 1 or mounts[0].get('fstype') != 'ext4' or
            mounts[0].get('label') != 'BRA_RSEQTU_DEV' or 'ro' not in mounts[0].get('options', '').split(',')):
        raise RuntimeError('INCOMPATIBLE_BUNDLED_COMPONENT: rSeqTU is not the immutable registered data image')
    manifest = PREFIX / 'public-manifest.json'
    if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > 64 * 1024 ** 2:
        raise RuntimeError('MISSING_BUNDLED_COMPONENT: public component identity missing')
    if json.loads(manifest.read_text())['prefix_root'] != str(PREFIX) or os.access(PREFIX / 'env/bin/Rscript', os.W_OK):
        raise RuntimeError('INCOMPATIBLE_BUNDLED_COMPONENT: unexpected or writable rSeqTU runtime')
    return PREFIX
