from __future__ import annotations

import csv
import hashlib
import math
from pathlib import Path
from typing import Callable, Mapping


def _count_value(value: str, path: Path, line: int) -> float:
    try:
        count = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid count at {path}:{line}: {value!r}") from exc
    if not math.isfinite(count) or count < 0:
        raise ValueError(f"Counts must be finite and non-negative at {path}:{line}.")
    return count


def _store_count(counts: dict[str, float], gene: str, value: str, path: Path, line: int) -> None:
    if not gene or not gene.strip() or gene in counts:
        raise ValueError(f"Missing or duplicate gene identifier at {path}:{line}: {gene!r}")
    counts[gene] = _count_value(value, path, line)


def parse_featurecounts_assigned(summary_path: Path) -> int:
    with summary_path.open("r", encoding="utf-8", errors="replace") as handle:
        reader = csv.reader(handle, delimiter="\t")
        for line, row in enumerate(reader, 1):
            if row and row[0] == "Assigned":
                count = _count_value(row[1] if len(row) >= 2 else None, summary_path, line)
                if not count.is_integer():
                    raise ValueError(f"Assigned read count must be an integer at {summary_path}:{line}.")
                return int(count)
    raise ValueError(f"Assigned count is missing from the featureCounts summary: {summary_path}")


def parse_featurecounts_counts(path: Path) -> dict[str, float]:
    counts: dict[str, float] = {}
    first_record = True
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line, raw in enumerate(handle, 1):
            if not raw.strip() or raw.startswith("#"):
                continue
            fields = raw.rstrip("\r\n").split("\t")
            if first_record and fields[0] == "Geneid":
                first_record = False
                continue
            first_record = False
            if len(fields) < 2:
                raise ValueError(f"Incomplete featureCounts row at {path}:{line}.")
            _store_count(counts, fields[0], fields[-1], path, line)
    if not counts:
        raise ValueError(f"No gene counts were found in featureCounts output: {path}")
    return counts


def parse_htseq_counts(path: Path) -> dict[str, float]:
    counts: dict[str, float] = {}
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line, raw in enumerate(handle, 1):
            if not raw.strip():
                continue
            fields = raw.rstrip("\r\n").split("\t")
            if len(fields) != 2:
                raise ValueError(f"Incomplete HTSeq count row at {path}:{line}.")
            if fields[0].startswith("__"):
                continue
            _store_count(counts, fields[0], fields[1], path, line)
    if not counts:
        raise ValueError(f"No gene counts were found in HTSeq output: {path}")
    return counts


def parse_fadu_counts(path: Path) -> dict[str, float]:
    counts: dict[str, float] = {}
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        fields = reader.fieldnames or []
        gene_column = next((name for name in ("featureID", "gene_id", "Name") if name in fields), None)
        count_column = next((name for name in ("counts", "num_alignments") if name in fields), None)
        if gene_column is None or count_column is None:
            raise ValueError(f"FADU output lacks a supported gene/count header: {path}")
        for row in reader:
            _store_count(counts, row.get(gene_column), row.get(count_column), path, reader.line_num)
    return counts


def write_count_matrix(path: Path, per_sample: Mapping[str, Mapping[str, float]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    samples = sorted(per_sample)
    genes = sorted({gene for counts in per_sample.values() for gene in counts})
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("gene_id\t" + "\t".join(samples) + "\n")
        for gene in genes:
            values = []
            for sample in samples:
                value = per_sample[sample].get(gene, 0)
                if float(value).is_integer():
                    values.append(str(int(value)))
                else:
                    values.append(f"{value:.8g}")
            handle.write(gene + "\t" + "\t".join(values) + "\n")


def sha256_file(path: Path, chunk_size: int = 1024 * 1024, *, check_stop: Callable[[], None] | None = None) -> str:
    digest = hashlib.sha256()
    if check_stop:
        check_stop()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            if check_stop:
                check_stop()
            digest.update(chunk)
    return digest.hexdigest()



def filter_long_fastq(source, destination, minimum_quality: float, minimum_length: int,
                      maximum_length: int | None = None, inverse: bool = False,
                      maximum_quality: float | None = None, rejected_destination=None) -> None:
    """Apply inclusive quality/length limits without accumulated Phred rounding."""
    from collections import Counter
    import math

    if (not math.isfinite(minimum_quality) or (maximum_quality is not None and not math.isfinite(maximum_quality))
            or minimum_length < 0 or (maximum_length is not None and maximum_length < 0)):
        raise ValueError("Long-read quality must be finite and lengths nonnegative.")
    errors = tuple(10 ** (-q / 10) for q in range(94))
    while header := source.readline():
        if not header.startswith(b"@") or not header[1:].strip():
            raise ValueError("Invalid FASTQ read header.")
        sequence_parts = []
        while True:
            line = source.readline()
            if not line:
                raise ValueError("Truncated FASTQ sequence.")
            if line.startswith(b"+"):
                separator = line
                break
            sequence_parts.append(line.rstrip(b"\r\n"))
        sequence = b"".join(sequence_parts)
        quality_parts, size = [], 0
        while not quality_parts or size < len(sequence):
            line = source.readline()
            if not line:
                raise ValueError("Truncated FASTQ quality.")
            part = line.rstrip(b"\r\n")
            quality_parts.append(part)
            size += len(part)
        quality = b"".join(quality_parts)
        if len(quality) != len(sequence) or any(q < 33 or q > 126 for q in quality):
            raise ValueError("Invalid FASTQ quality length or Phred+33 character.")
        if not sequence:
            continue
        histogram = Counter(quality)
        if len(histogram) == 1:
            mean_quality = next(iter(histogram)) - 33
        else:
            probability = math.fsum(count * errors[q - 33] for q, count in histogram.items()) / len(quality)
            mean_quality = -10 * math.log10(probability)
        passed = (mean_quality >= minimum_quality and (maximum_quality is None or mean_quality <= maximum_quality)
                  and len(sequence) >= minimum_length
                  and (maximum_length is None or len(sequence) <= maximum_length))
        target = destination if passed != inverse else rejected_destination
        if target is not None:
            target.write(header.rstrip(b"\r\n") + b"\n" + sequence + b"\n"
                              + separator.rstrip(b"\r\n") + b"\n" + quality + b"\n")


def filter_long_fastq_expert(source, destination, minimum_quality, minimum_length, options, extra, threads):
    """Keep stable quality before the original combined predicate, inverse and trim."""
    import shutil
    import subprocess
    import sys
    import tempfile

    delegated = []
    index = 0
    while index < len(extra):
        item = extra[index]
        if item == "--maxqual":
            index += 2
            continue
        if item.startswith("--maxqual="):
            index += 1
            continue
        delegated.append(item)
        index += 1
    with tempfile.TemporaryFile() as accepted, tempfile.TemporaryFile() as rejected:
        filter_long_fastq(source, accepted, minimum_quality, 0,
                          maximum_quality=options.maxqual, rejected_destination=rejected)
        rejected_size = rejected.tell()
        partitions = [(accepted, "0")]
        if options.inverse and rejected_size:
            # With inverse, a failed quality predicate accepts the read before trimming.
            partitions.append((rejected, "inf"))
        for stream, gate in partitions:
            stream.seek(0)
            command = ["chopper", "--quality", gate, "--maxqual", "1000", "--minlength", str(minimum_length),
                       "--threads", str(threads), *delegated]
            print("Stable quality partition; delegated Chopper: " + repr(command), file=sys.stderr, flush=True)
            process = subprocess.Popen(command, stdin=stream, stdout=subprocess.PIPE)
            try:
                shutil.copyfileobj(process.stdout, destination)
                if process.wait() != 0:
                    raise RuntimeError("Expert Chopper filtering failed; incomplete output is not a completed result.")
            finally:
                process.stdout.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    import argparse
    import math
    import sys

    parser = argparse.ArgumentParser(description="Stable quality selection with original Chopper expert filtering/trimming.")
    parser.add_argument("--quality", type=float, required=True)
    parser.add_argument("--minlength", type=int, required=True)
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("chopper_options", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    expert = argparse.ArgumentParser(description="Chopper0.13 expert options; input, minimum quality/length and threads are pipeline-managed.", allow_abbrev=False)
    expert.add_argument("--maxlength")
    expert.add_argument("--inverse", action="store_true")
    expert.add_argument("--maxqual", type=float)
    expert.add_argument("--mingc", type=float)
    expert.add_argument("--maxgc", type=float)
    expert.add_argument("-c", "--contam")
    expert.add_argument("--trim-approach", choices=("fixed-crop", "trim-by-quality", "best-read-segment", "split-by-low-quality"))
    for flag in ("--cutoff", "--split-window", "--headcrop", "--tailcrop"):
        expert.add_argument(flag, type=int)
    extra = args.chopper_options[1:] if args.chopper_options[:1] == ["--"] else args.chopper_options
    seen = set()
    for token in extra:
        key = token.split("=", 1)[0]
        if key == "-c" or (key.startswith("-c") and not key.startswith("--")):
            key = "--contam"
        if key in expert._option_string_actions:
            if key in seen:
                expert.error("Each expert flag may be supplied only once: " + key)
            seen.add(key)
    options = expert.parse_args(extra)
    if not math.isfinite(args.quality) or args.minlength < 0 or args.threads < 1:
        parser.error("Quality must be finite, minimum length nonnegative and threads positive.")
    if options.maxlength is not None and options.maxlength.upper() != "INF":
        try:
            maximum_length = int(options.maxlength)
            if maximum_length < 0:
                raise ValueError()
        except ValueError:
            expert.error("Maximum length must be a nonnegative integer or INF.")
    else:
        maximum_length = None
    for key in ("maxqual", "mingc", "maxgc"):
        value = getattr(options, key)
        if value is not None and (not math.isfinite(value) or (key != "maxqual" and not 0 <= value <= 1)):
            expert.error("Invalid finite quality/GC limit: " + key)
    for key in ("cutoff", "split_window", "headcrop", "tailcrop"):
        value = getattr(options, key)
        if value is not None and (value < 0 or (key == "cutoff" and value > 255)):
            expert.error("Invalid nonnegative trimming parameter: " + key)
    if options.contam is not None and (not Path(options.contam).is_absolute() or not Path(options.contam).is_file()):
        expert.error("Select an existing absolute contaminant FASTA path.")
    extended = any(getattr(options, key) is not None for key in
                   ("maxqual", "mingc", "maxgc", "contam", "trim_approach", "cutoff", "split_window", "headcrop", "tailcrop"))
    if extended:
        filter_long_fastq_expert(sys.stdin.buffer, sys.stdout.buffer, args.quality, args.minlength, options, extra, args.threads)
    else:
        filter_long_fastq(sys.stdin.buffer, sys.stdout.buffer, args.quality, args.minlength, maximum_length, options.inverse)
