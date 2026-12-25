"""Bound comparison concurrency by the CPUs and memory visible to the analysis guest."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import csv
import io
import os
from pathlib import Path, PureWindowsPath
import signal
import subprocess
import sys
import threading

GIB = 1024 ** 3
_cancel = threading.Event()


def read_comparison_manifest(output_dir):
    """Read the declared comparisons from fresh or already organized results.

    A present invalid index is an error; it must never turn a multi-comparison
    run into an implicit single comparison. Inputs may have moved since a saved
    report was created, so only active analysis callers check their existence.
    """
    output = Path(output_dir)
    candidates = (output / "comparison_manifest.tsv",
                  output / "Intermediate files/Supporting files/comparison manifest.tsv")
    selected = None
    for candidate in candidates:
        if not candidate.exists() and not candidate.is_symlink():
            continue
        current = output
        if current.is_symlink():
            raise ValueError("Comparison index must not traverse a symlink")
        for part in candidate.relative_to(output).parts:
            current = current / part
            if current.is_symlink():
                raise ValueError("Comparison index must not traverse a symlink")
        if not candidate.is_file() or not candidate.resolve().is_relative_to(output.resolve()):
            raise ValueError("Comparison index must stay inside its result folder")
        selected = candidate
        break
    if selected is None:
        return None, []
    try:
        with selected.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, delimiter="\t", strict=True)
            fields = reader.fieldnames or []
            if not {"contrast", "directory", "input"}.issubset(fields) or len(fields) != len(set(fields)):
                raise ValueError("Comparison index has missing or duplicate columns")
            if {"_disable_only", "_input_problem"}.intersection(fields):
                raise ValueError("Comparison index contains reserved execution columns")
            rows, directories = [], set()
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("Comparison index has a malformed row")
                if any(not row[key].strip() for key in ("contrast", "directory", "input")):
                    raise ValueError("Comparison index has an empty comparison field")
                raw = row["directory"]
                directory = Path(raw.replace("\\", "/"))
                if (raw != raw.strip() or directory.is_absolute() or PureWindowsPath(raw).drive
                        or ".." in directory.parts):
                    raise ValueError("Comparison directory must be result-relative without traversal")
                current = output
                for part in directory.parts:
                    current = current / part
                    if current.is_symlink():
                        raise ValueError("Comparison directory must not traverse a symlink")
                if not current.resolve().is_relative_to(output.resolve()):
                    raise ValueError("Comparison directory escapes the result folder")
                normalized = directory.as_posix()
                if normalized.casefold() in directories:
                    raise ValueError("Comparison index contains duplicate directories")
                directories.add(normalized.casefold())
                row["directory"] = normalized
                rows.append(row)
            if not rows:
                raise ValueError("Comparison index has no comparisons")
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ValueError("Could not read comparison index: " + str(exc)) from exc
    return selected, rows


def resolve_comparison_config(output_dir, row):
    """Resolve one declared, retained child configuration without cross-root replay."""
    output = Path(output_dir)
    def declared_path(key):
        raw = row.get(key, "")
        if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
            raise ValueError("Comparison index has no declared " + key)
        relative = Path(raw.replace("\\", "/"))
        if relative.is_absolute() or PureWindowsPath(raw).drive or ".." in relative.parts:
            raise ValueError("Comparison " + key + " must be result-relative without traversal")
        current = output
        if current.is_symlink():
            raise ValueError("Comparison paths must not traverse a symlink")
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise ValueError("Comparison paths must not traverse a symlink")
        if not current.resolve().is_relative_to(output.resolve()):
            raise ValueError("Comparison " + key + " escapes the result folder")
        return current
    declared_path("directory")
    source = declared_path("input")
    if not source.is_file():
        raise FileNotFoundError("Declared comparison input is missing: " + str(source))
    configuration = declared_path("config")
    if not configuration.exists() and configuration.suffix.lower() == ".json":
        compressed = configuration.with_suffix(".json.gz")
        if compressed.is_symlink():
            raise ValueError("Comparison configuration must not be a symlink")
        if compressed.is_file():
            configuration = compressed
    if not configuration.is_file():
        raise FileNotFoundError("Declared comparison configuration is missing: " + str(configuration))
    return configuration.resolve()


def resource_limits():
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    memory = 0
    try:
        values = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
        memory = int(values["MemAvailable"].split()[0]) * 1024
    except (OSError, KeyError, ValueError):
        pass
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            cpus = min(cpus, max(1, int(quota) // int(period)))
    except (OSError, ValueError):
        pass
    try:
        limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        if limit != "max":
            remaining = max(0, int(limit) - int(Path("/sys/fs/cgroup/memory.current").read_text()))
            memory = min(memory, remaining) if memory else remaining
    except (OSError, ValueError):
        pass
    return cpus, memory


def execution_plan(config, cpus=None, memory=None):
    raw = config.get("comparison_workers", 0)
    if isinstance(raw, bool) or str(raw) not in {"0", "1", "2", "3", "4", "6"}:
        raise ValueError("Comparisons at once must be Automatic (0), 1, 2, 3, 4 or 6.")
    if cpus is None or memory is None:
        cpus, memory = resource_limits()
    # Reserve guest overhead as well as the Windows reserve already applied by the launcher.
    worker_memory = 3 * GIB
    if config.get("nsea_alongside_ora") or config.get("enrichment_method") == "nsea":
        text = config.get("comparison_input_tsv", "")
        if text:
            reader = csv.DictReader(io.StringIO(text), delimiter="\t")
            gene = config.get("result_gene_column") or "gene_id"
            if reader.fieldnames and gene not in reader.fieldnames:
                gene = reader.fieldnames[0]
            count = len({row.get(gene, "") for row in reader})
            # Reserve extra working space for large network universes.
            worker_memory = max(worker_memory, GIB + 32 * count * count)
    memory_workers = max(1, (memory - 2 * GIB) // worker_memory) if memory else 1
    workers = max(1, min(int(raw) or 6, cpus, memory_workers))
    return dict(requested=int(raw), workers=workers, cpus=cpus, available_memory_bytes=memory,
                memory_per_worker_bytes=worker_memory, guest_reserve_bytes=2 * GIB,
                inner_threads=1, seed=42)


def worker_count(config, count):
    return max(1, min(count, int(config.get("comparison_execution", {}).get("workers", 1))))


def parallel_map(function, items, config):
    items = list(items)
    workers = worker_count(config, len(items))
    _cancel.clear()
    if workers == 1:
        return [function(item) for item in items]
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {pool.submit(function, item): index for index, item in enumerate(items)}
    try:
        results = [None] * len(items)
        for future in as_completed(futures):
            results[futures[future]] = future.result()
        return results
    except BaseException:
        _cancel.set()
        for future in futures:
            future.cancel()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def run_command(args, **options):
    if _cancel.is_set():
        raise InterruptedError("Comparison execution cancelled.")
    env = dict(os.environ)
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env[name] = "1"
    process = subprocess.Popen(args, env=env, start_new_session=os.name == "posix", **options)
    try:
        while True:
            if _cancel.is_set():
                raise InterruptedError("Comparison execution cancelled.")
            try:
                code = process.wait(timeout=.2)
                return subprocess.CompletedProcess(args, code)
            except subprocess.TimeoutExpired:
                pass
    except BaseException:
        if process.poll() is None:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            else:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
                process.wait()
        raise


def prepare(config_path):
    path = Path(config_path)
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    plan = execution_plan(config)
    config["comparison_execution"] = plan
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    output = Path(config["output_dir"]) / "Intermediate files" / "Comparison execution.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(plan, indent=2), encoding="utf-8")
    print(f"Comparison execution: up to {plan['workers']} at once; {plan['cpus']} guest CPUs; "
          f"{plan['available_memory_bytes']/GIB:.1f} GiB available RAM; one inner thread per worker.", flush=True)


if __name__ == "__main__":
    prepare(sys.argv[1])
