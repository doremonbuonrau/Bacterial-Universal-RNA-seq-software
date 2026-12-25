#!/usr/bin/env python3
"""Run pinned RSeQC; parallelize independent raw gene-body batches only."""
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor
from collections import defaultdict, deque
import hashlib
import multiprocessing
import os
import sys
import zipfile

sys.dont_write_bytecode = True
wheel = Path(__file__).resolve().with_name("rseqc-5.0.5-py3-none-any.whl")
expected = "a1fca6d455886b19bc2d58aa1e13b233977a2c835f676ef93bd0c6f4099b8452"
entry = "rseqc-5.0.5.data/scripts/geneBody_coverage.py"
_native = None


class _IndexedPositions(list):
    """Preserve native list order/duplicates with an index for membership only."""
    __slots__ = ("_members",)

    def __init__(self, positions):
        super().__init__(positions)
        self._members = frozenset(positions)

    def __contains__(self, position):
        return position in self._members


def _source():
    if not wheel.is_file() or hashlib.sha256(wheel.read_bytes()).hexdigest() != expected:
        raise RuntimeError("Bundled RSeQC 5.0.5 is missing or failed its SHA-256 check.")
    with zipfile.ZipFile(wheel) as archive:
        return archive.read(entry)


def _load_native():
    if str(wheel) not in sys.path:
        sys.path.insert(0, str(wheel))
    namespace = {"__name__": "bra_rseqc_native", "__file__": str(wheel) + "/" + entry}
    exec(compile(_source(), namespace["__file__"], "exec"), namespace)
    return namespace


def _worker_limit(requested, count):
    cpus = max(1, os.cpu_count() or 1)
    if hasattr(os, "sched_getaffinity"):
        try:
            cpus = min(cpus, len(os.sched_getaffinity(0)))
        except OSError:
            pass
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            cpus = min(cpus, max(1, int(quota) // int(period)))
    except (OSError, ValueError, ZeroDivisionError):
        pass
    # Each child imports the pinned tool and owns its own BAM reader. Retain
    # a reserve and a conservative per-process allowance; never run samples
    # or other heavy stages concurrently here.
    memory = 0
    try:
        info = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
        memory = int(info["MemAvailable"].split()[0]) * 1024
    except (OSError, KeyError, ValueError):
        pass
    try:
        limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        if limit != "max":
            remaining = max(0, int(limit) - int(Path("/sys/fs/cgroup/memory.current").read_text()))
            memory = min(memory, remaining) if memory else remaining
    except (OSError, ValueError):
        pass
    slots = max(1, (memory - 1024**3) // (768 * 1024**2)) if memory else 1
    return max(1, min(int(requested), cpus, slots, 24, max(1, (count + 63) // 64)))


def _initialize_worker():
    global _native
    # These imports perform no BLAS calculation; prevent each child from
    # allocating a second thread pool merely while importing NumPy/SciPy.
    for key in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"):
        os.environ[key] = "1"
    _native = _load_native()


def _profile_chunk(bam, items):
    positions = {name: (chrom, strand, _IndexedPositions(values))
                 for name, (chrom, strand, values) in items}
    return dict(_native["genebody_coverage"](Path(bam), positions))


def _coverage(namespace, bam, percentiles, requested):
    workers = _worker_limit(requested, len(percentiles))
    print(f"GENE-BODY EXECUTION: {workers} worker(s) within this sample; other heavy stages remain sequential.",
          file=sys.stderr, flush=True)
    if workers == 1:
        return namespace["genebody_coverage"](bam, percentiles)
    items = list(percentiles.items())
    batches = iter(items[index:index + 64] for index in range(0, len(items), 64))
    aggregated = defaultdict(int)
    # Preserve the original floating-zero/integer representation and exact sums.
    # Native pileup depth is at most 8,000 per feature; feasible feature counts
    # are far below the integer precision bound of float64.
    executor = ProcessPoolExecutor(max_workers=workers,
                                   mp_context=multiprocessing.get_context("spawn"),
                                   initializer=_initialize_worker)
    pending = deque()
    examined = 0
    try:
        for _ in range(workers * 2):
            batch = next(batches, None)
            if batch is None:
                break
            pending.append((len(batch), executor.submit(_profile_chunk, str(bam), batch)))
        while pending:
            count, future = pending.popleft()
            coverage = future.result()
            for index, value in coverage.items():
                aggregated[index] += value
            examined += count
            print(f"GENE-BODY PROGRESS: {examined}/{len(items)} features examined",
                  file=sys.stderr, flush=True)
            batch = next(batches, None)
            if batch is not None:
                pending.append((len(batch), executor.submit(_profile_chunk, str(bam), batch)))
    finally:
        for _, future in pending:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
    return aggregated


def main():
    if "--bra-coverage-only" not in sys.argv:
        if str(wheel) not in sys.path:
            sys.path.insert(0, str(wheel))
        exec(compile(_source(), str(wheel) + "/" + entry, "exec"),
             {"__name__": "__main__", "__file__": str(wheel) + "/" + entry})
        return
    namespace = _load_native()
    parser = namespace["build_parser"]()
    parser.add_argument("--bra-workers", type=int, default=1, help="Internal bounded raw-profile workers")
    args = parser.parse_args([value for value in sys.argv[1:] if value != "--bra-coverage-only"])
    namespace["validate_args"](parser, args)
    if args.bra_workers < 1:
        parser.error("--bra-workers must be at least 1")
    try:
        percentiles = namespace["genebody_percentile"](
            refbed=args.ref_gene_model, mrna_length_cutoff=args.min_mrna_length)
        percentiles = {name: (chrom, strand, _IndexedPositions(positions))
                       for name, (chrom, strand, positions) in percentiles.items()}
        bams = [Path(path) for path in namespace["getBamFiles"].get_bam_files(args.input_files)]
        if not bams:
            raise ValueError("no BAM files were found")
        names = []
        with Path(str(args.output_prefix) + ".geneBodyCoverage.txt").open("w", encoding="utf-8") as output:
            print("Percentile\t" + "\t".join(map(str, range(1, 101))), file=output)
            for bam in bams:
                if not bam.is_file():
                    print("Warning: BAM file does not exist; skipped: " + str(bam), file=sys.stderr)
                    continue
                coverage = _coverage(namespace, bam, percentiles, args.bra_workers)
                if not coverage:
                    print("Cannot get coverage signal; skipped: " + str(bam), file=sys.stderr)
                    continue
                name = namespace["valid_name"](bam.stem)
                sample = namespace["make_unique_sample_name"](name, names)
                names.append(name)
                print(sample + "\t" + "\t".join(str(coverage[index]) for index in sorted(coverage)), file=output)
        if not names:
            raise ValueError("no valid coverage profiles were generated")
    except (OSError, ValueError, ZeroDivisionError) as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
