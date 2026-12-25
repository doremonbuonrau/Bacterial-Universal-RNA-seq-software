"""Environment-only operon adapter; the reference Bash/R retain all calculations."""
import importlib.metadata
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

from runtime_file_bridge import managed_path

SCIENCE = Path('/home/bra/bra-build')
R_BIN = SCIENCE / 'envs/prok-rnaseq-downstream/bin/Rscript'
OP_BIN = SCIENCE / 'envs/opdetect-pipeline/bin'
OP_REPO = SCIENCE / 'tool-sources/OpDetect'
MODULES = Path('Modules/Operon Prediction Suite/Applications')
OP_KEYS = {'PROJECT_ID', 'REFERENCE_FA', 'ANNOTATION_GFF', 'SAMPLES', 'THREADS',
           'ANNOTATION_FEATURE', 'HISAT2_EXTRA', 'PREDICTION_THRESHOLD',
           'MIN_REPLICATE_SUPPORT', 'REPLICON_TOPOLOGY', 'COPY_BAM_BAI_TO_IGV', 'OUTPUT'}
R_KEYS = {'BAM', 'GFF', 'FASTA', 'OUTPUT', 'CHROMOSOME', 'MIN_MAPQ',
          'MIN_BASE_QUALITY', 'COPY_BAM_BAI_TO_IGV'}
NO_INSTALL = 'INSTALL_PACKAGES <- !identical(Sys.getenv("BRA_BUNDLED_RUNTIME"), "1")'


def configure_rseqtu_runtime():
    """Resolve R only from the kernel-attested read-only component."""
    global R_BIN
    from rseqtu_runtime import component_prefix
    R_BIN = component_prefix() / 'env/bin/Rscript'


def scalar(value):
    if not isinstance(value, (str, int, float, bool)) or isinstance(value, str) and re.search(r'[\x00-\x1f]', value):
        raise ValueError('Only scalar options without control characters')
    return str(value)


def validate(config, mode):
    if mode not in {'opdetect', 'rseqtu'} or not isinstance(config, dict):
        raise ValueError('Unknown operon route/configuration')
    required = OP_KEYS if mode == 'opdetect' else R_KEYS
    allowed = required if mode == 'opdetect' else required | {'MAX_PILEUP_DEPTH'}
    if not required.issubset(config) or set(config) - allowed:
        raise ValueError('Unexpected or missing operon options')
    for key, value in config.items():
        if key != 'SAMPLES':
            scalar(value)
    if type(config['COPY_BAM_BAI_TO_IGV']) is not bool:
        raise ValueError('COPY_BAM_BAI_TO_IGV must be Boolean')
    if mode == 'rseqtu':
        depth = config.get('MAX_PILEUP_DEPTH', 0)
        if type(depth) is not int or not 0 <= depth <= 2147483646:
            raise ValueError('Invalid pileup depth limit')
        if not isinstance(config['CHROMOSOME'], str):
            raise ValueError('CHROMOSOME must be text')
        for key in ('MIN_MAPQ', 'MIN_BASE_QUALITY'):
            if type(config[key]) is not int or not 0 <= config[key] <= 255:
                raise ValueError('Invalid quality threshold')
        return config
    if not isinstance(config['PROJECT_ID'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', config['PROJECT_ID']):
        raise ValueError('Invalid safe project identifier')
    if type(config['THREADS']) is not int or config['THREADS'] < 1:
        raise ValueError('Invalid thread count')
    if config['ANNOTATION_FEATURE'] not in {'CDS', 'gene'} or config['REPLICON_TOPOLOGY'] not in {'auto', 'linear', 'circular'}:
        raise ValueError('Invalid annotation feature/topology')
    if not isinstance(config['HISAT2_EXTRA'], str):
        raise ValueError('HISAT2_EXTRA must be text')
    for key in ('PREDICTION_THRESHOLD', 'MIN_REPLICATE_SUPPORT'):
        value = config[key]
        if isinstance(value, bool) or not isinstance(value, (int, float, str)) or not math.isfinite(float(value)) or not 0 <= float(value) <= 1:
            raise ValueError('Invalid finite prediction/consensus threshold')
    samples = config['SAMPLES']
    if not isinstance(samples, list) or not 1 <= len(samples) <= 6:
        raise ValueError('Provide 1 to 6 independent replicates')
    names = set()
    for sample in samples:
        if not isinstance(sample, dict) or set(sample) != {'replicate', 'r1', 'r2'}:
            raise ValueError('Invalid replicate record')
        name = sample['replicate']
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name) or name in names:
            raise ValueError('Invalid/duplicate safe replicate name')
        names.add(name)
        for key in ('r1', 'r2'):
            if not isinstance(sample[key], str):
                raise ValueError('FASTQ paths must be text')
            scalar(sample[key])
    return config


def source_file(app, mode):
    app = managed_path(app)
    relative = (MODULES / 'OpDetect/App/run_opdetect_pipeline.sh' if mode == 'opdetect'
                else MODULES / 'rSeqTU/Application Files/rSeqTU backend.R')
    source = managed_path(app / relative)
    if not source.is_file():
        raise FileNotFoundError('Authenticated reference scientific source missing')
    return source


def prepare(config, mode, root, app):
    config = validate(config, mode)
    root = managed_path(root)
    if not re.fullmatch('[0-9a-f]{32}', root.name) or root.parent.name != 'runs':
        raise ValueError('Only an owned run root')
    if config['OUTPUT'] != str(root / 'output'):
        raise ValueError('Only new owned output')
    if managed_path(root / 'output').exists():
        raise FileExistsError('Existing output must be preserved')
    source = source_file(app, mode)
    def input_file(value):
        path = managed_path(value)
        if not path.is_relative_to(root / 'inputs') or not path.is_file():
            raise ValueError('Only staged regular input files')
        return str(path)
    if mode == 'rseqtu':
        if NO_INSTALL not in source.read_text(encoding='utf-8-sig'):
            raise RuntimeError('INCOMPATIBLE_BUNDLED_COMPONENT: native no-install backend hook missing')
        rows = dict(config)
        rows.setdefault('MAX_PILEUP_DEPTH', 0)
        for key in ('BAM', 'GFF', 'FASTA'):
            rows[key] = input_file(rows[key])
        rows['STATUS_FILE'] = str(root / 'rseqtu-status.tsv')
        rows['COPY_BAM_BAI_TO_IGV'] = str(rows['COPY_BAM_BAI_TO_IGV']).lower()
        destination = root / 'rseqtu-config.tsv'
        with destination.open('x', encoding='utf-8', newline='\n') as stream:
            for key in ('BAM', 'GFF', 'FASTA', 'OUTPUT', 'CHROMOSOME', 'MIN_MAPQ',
                        'MIN_BASE_QUALITY', 'MAX_PILEUP_DEPTH', 'COPY_BAM_BAI_TO_IGV', 'STATUS_FILE'):
                stream.write(f'{key}\t{rows[key]}\n')
        return [str(R_BIN), '--vanilla', str(source), str(destination)]
    rows = {key: value for key, value in config.items() if key not in {'SAMPLES', 'OUTPUT'}}
    for key in ('REFERENCE_FA', 'ANNOTATION_GFF'):
        rows[key] = input_file(rows[key])
    samples = []
    for sample in config['SAMPLES']:
        r2 = sample['r2'] if sample['r2'] in {'', '.', 'NA'} else input_file(sample['r2'])
        samples.append((sample['replicate'], input_file(sample['r1']), r2))
    with (root / 'samples.tsv').open('x', encoding='utf-8', newline='\n') as stream:
        stream.write('replicate\tr1\tr2\n')
        for sample in samples:
            stream.write('\t'.join(sample) + '\n')
    rows.update(SAMPLES_TSV=str(root / 'samples.tsv'), OUTDIR=str(root / 'internal-output'),
                OPDETECT_REPO=str(OP_REPO), COPY_BAM_BAI_TO_IGV='1' if config['COPY_BAM_BAI_TO_IGV'] else '0')
    with (root / 'opdetect-config.env').open('x', encoding='utf-8', newline='\n') as stream:
        for key, value in rows.items():
            stream.write(f'{key}={shlex.quote(str(value))}\n')
    # The exact GUI export/report orchestration must be qualified before admission.
    launch = managed_path(root / 'opdetect-launch.sh')
    if not launch.is_file():
        raise RuntimeError('UNVERIFIED_ROUTE: source-matched OpDetect export caller not staged')
    return ['/bin/bash', str(launch)]


def health(mode, app):
    source = source_file(app, mode)
    contract_path = Path(__file__).with_name('operon-reference-contract.json')
    if not contract_path.is_file() or contract_path.is_symlink() or contract_path.stat().st_size > 65536:
        return {'route': mode, 'status': 'UNVERIFIED_ROUTE', 'error': 'Trusted reference identity contract missing'}
    contract = json.loads(contract_path.read_text(encoding='utf-8-sig'))
    if contract.get('schema') != 1:
        raise ValueError('Invalid reference identity contract')
    if mode == 'opdetect':
        from opdetect_private_runtime import repository
        global OP_REPO
        OP_REPO = repository(source)
        versions = {}
        for package in ('tensorflow', 'keras', 'numpy', 'pandas', 'scipy', 'scikit-learn'):
            try:
                versions[package] = importlib.metadata.version(package)
            except importlib.metadata.PackageNotFoundError:
                versions[package] = None
        missing = [name for name in ('python', 'fastp', 'hisat2', 'hisat2-build', 'samtools', 'bedtools') if not (OP_BIN / name).is_file()]
        models = sorted((OP_REPO / '0_data/models/versions').glob('*.keras'))
        mismatches = {name: {'expected': version, 'actual': versions.get(name)} for name, version in contract['opdetect']['package_versions'].items() if versions.get(name) != version}
        status = 'MISSING_BUNDLED_COMPONENT' if missing or any(v is None for v in versions.values()) or len(models) != 10 else ('INCOMPATIBLE_BUNDLED_COMPONENT' if mismatches else 'READY')
        return {'route': mode, 'status': status, 'missing_tools': missing, 'versions': versions,
                'version_mismatches': mismatches,
                'model_files': len(models), 'private_asset_hashes_verified': True,
                'model_redistribution_qualified': False,
                'scientific_inference_ran': False, 'release_ready': False}
    if not R_BIN.is_file():
        return {'route': mode, 'status': 'MISSING_BUNDLED_COMPONENT', 'missing': ['Rscript']}
    text = source.read_text(encoding='utf-8-sig')
    packages = ['BiocManager', 'rSeqTU']
    for variable in ('cran_packages', 'bioc_packages'):
        match = re.search(r'\b' + variable + r'\s*<-\s*c\(([^)]*)\)', text)
        if match is None:
            raise RuntimeError('Reference package declaration changed')
        packages.extend(re.findall(r'"([A-Za-z][A-Za-z0-9.]*)"', match[1]))
    expected = contract['rseqtu']
    if set(packages) != set(expected['package_versions']) or not expected['function_sha256'] or any(not re.fullmatch('[A-Za-z][A-Za-z0-9_.]*', name) or not re.fullmatch('[a-f0-9]{64}', digest) for name, digest in expected['function_sha256'].items()):
        raise ValueError('Reference package/function contract changed')
    function_names = ','.join(json.dumps(name) for name in expected['function_sha256'])
    code = ('p <- c(' + ','.join(json.dumps(p) for p in packages) + '); '
            'ok <- vapply(p, requireNamespace, logical(1), quietly=TRUE); '
            'v <- vapply(p, function(x) if(requireNamespace(x,quietly=TRUE)) as.character(packageVersion(x)) else NA_character_, character(1)); '
            'exports <- c("gen_NA","gen_cTU_data","TU_SVM","generate_GTF_training"); '
            'available <- if(requireNamespace("rSeqTU",quietly=TRUE)) exports %in% getNamespaceExports("rSeqTU") else rep(FALSE,length(exports)); '
            'fn <- c(' + function_names + '); '
            'hashes <- if(requireNamespace("rSeqTU",quietly=TRUE)) setNames(lapply(fn,function(n){if(!exists(n,envir=asNamespace("rSeqTU"),inherits=FALSE))return(NA_character_);f<-get(n,envir=asNamespace("rSeqTU"),inherits=FALSE);digest::digest(enc2utf8(paste(deparse(removeSource(f),width.cutoff=500L),collapse="\\n")),algo="sha256",serialize=FALSE)}),fn) else list(); '
            'cat(jsonlite::toJSON(list(packages=setNames(as.list(v),p),missing=p[!ok],exports=setNames(as.list(available),exports),function_sha256=hashes,r_version=paste(R.version$major,R.version$minor,sep="."),r=R.version.string),auto_unbox=TRUE))')
    environment = os.environ.copy()
    environment.update(BRA_BUNDLED_RUNTIME='1', BIOCONDUCTOR_ONLINE_VERSION_DIAGNOSIS='FALSE')
    result = subprocess.run([str(R_BIN), '--vanilla', '-e', code], env=environment,
                            capture_output=True, text=True, timeout=120, check=False)
    if result.returncode:
        return {'route': mode, 'status': 'FAILED_HEALTH_CHECK', 'error': result.stderr[-4096:]}
    evidence = json.loads(result.stdout)
    mismatches = {name: {'expected': version, 'actual': evidence['packages'].get(name)} for name, version in expected['package_versions'].items() if str(evidence['packages'].get(name)).replace('-', '.') != version}
    functions_match = evidence.get('function_sha256') == expected['function_sha256']
    evidence.update(route=mode, version_mismatches=mismatches, function_identity_matches=functions_match,
                    status='MISSING_BUNDLED_COMPONENT' if evidence['missing'] else
                    ('INCOMPATIBLE_BUNDLED_COMPONENT' if mismatches or evidence.get('r_version') != expected['r_version'] or not functions_match or not all(evidence['exports'].values()) else 'READY'),
                    scientific_inference_ran=False, release_ready=False)
    return evidence


def run(mode, app, configuration):
    path = managed_path(configuration)
    if path.name != 'configuration.json' or path.stat().st_size > 1024 * 1024:
        raise ValueError('Only bounded managed configuration')
    config = validate(json.loads(path.read_text(encoding='utf-8')), mode)
    report = health(mode, app)
    print(json.dumps(report, ensure_ascii=False), flush=True)
    if report['status'] != 'READY':
        raise RuntimeError(report['status'] + ': bundled ' + mode + ' prerequisites are not qualified; no install or WSL fallback')
    argv = prepare(config, mode, path.parent, app)
    environment = os.environ.copy()
    environment.update(BRA_BUNDLED_RUNTIME='1', TF_CPP_MIN_LOG_LEVEL='3', CUDA_VISIBLE_DEVICES='-1',
                       BIOCONDUCTOR_ONLINE_VERSION_DIAGNOSIS='FALSE')
    if mode == 'opdetect':
        environment['PATH'] = str(OP_BIN) + ':' + environment.get('PATH', '')
    print('EXECUTION ARGV: ' + json.dumps(argv, ensure_ascii=False), flush=True)
    for source in (source_file(app, mode), path.parent / ('rseqtu-config.tsv' if mode == 'rseqtu' else 'opdetect-config.env')):
        print('EXACT SOURCE: ' + str(source), flush=True)
        for number, line in enumerate(source.read_text(encoding='utf-8-sig').splitlines(), 1):
            print(f'{number:05d} | {line}', flush=True)
    subprocess.run(argv, env=environment, check=True)
    output = managed_path(config['OUTPUT'])
    if mode == 'rseqtu':
        for pattern in ('* Final TU Table.xlsx', '* QuasR QC report.pdf', 'IGV Results/*.bedgraph', '* rSeqTU clean for SVM.gff'):
            if not any(p.is_file() and p.stat().st_size for p in output.glob(pattern)):
                raise RuntimeError('Expected reference result missing: ' + pattern)
    return {'route': mode, 'result': 'CALCULATION_FINISHED; host verification/publication still required'}


if __name__ == '__main__':
    if len(sys.argv) == 5 and sys.argv[1] == 'run' and sys.argv[2] in {'opdetect', 'rseqtu'}:
        if sys.argv[2] == 'rseqtu':
            configure_rseqtu_runtime()
        print(json.dumps(run(sys.argv[2], sys.argv[3], sys.argv[4]), ensure_ascii=False))
    elif len(sys.argv) == 4 and sys.argv[1] == 'check' and sys.argv[2] in {'opdetect', 'rseqtu'}:
        if sys.argv[2] == 'rseqtu':
            configure_rseqtu_runtime()
        report = health(sys.argv[2], sys.argv[3])
        print(json.dumps(report, ensure_ascii=False))
        raise SystemExit(0 if report['status'] == 'READY' else 2)
    else:
        raise SystemExit('Expected check MODE APP or run MODE APP CONFIGURATION')
