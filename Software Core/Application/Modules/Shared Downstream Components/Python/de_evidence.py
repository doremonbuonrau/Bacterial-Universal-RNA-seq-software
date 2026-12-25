"""Small evidence payload for the existing offline DE report."""

import csv
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd


def de_expression_units(config):
    raw = config.get("count_file")
    if not raw:
        return {}
    path = Path(raw)
    sep = "," if path.suffix.lower() == ".csv" else "\t"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        columns = next(csv.reader(stream, delimiter=sep), [])
    if not columns or len(set(columns)) != len(columns):
        return {}
    gene = config.get("gene_column")
    if gene not in columns:
        gene = columns[0]
    samples = [name for name in columns if name != gene]
    if not samples:
        return {}
    counts = pd.read_csv(path, sep=sep, dtype={gene: str}, keep_default_na=False)
    if counts.empty or counts[gene].eq("").any() or counts[gene].duplicated().any():
        return {}
    matrix = counts[samples].apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float)
    if not np.isfinite(matrix).all() or (matrix < 0).any() or (matrix != np.rint(matrix)).any():
        return {}

    try:
        lengths = de_feature_lengths(config)
    except (OSError, ValueError) as exc:
        lengths = {}
        print(f"Optional DE feature lengths are unavailable: {exc}")
    length = counts[gene].map(pd.Series(lengths, dtype=float)).to_numpy(dtype=float)
    valid = np.isfinite(length) & (length > 0)
    library = matrix.sum(axis=0)
    rate = matrix[valid] / (length[valid, None] / 1000)
    tpm_supported = not matrix[~valid].any()
    tpm_denominator = rate.sum(axis=0)

    def per_million(values, denominator):
        scaled = np.full_like(values, np.nan)
        np.divide(values * 1e6, denominator, out=scaled, where=denominator > 0)
        return [[float(value) if np.isfinite(value) else None for value in row] for row in scaled]

    fpkm = per_million(rate, library)
    tpm = per_million(rate, tpm_denominator) if tpm_supported else [None] * len(rate)
    length_units = dict(zip(counts.loc[valid, gene], zip(fpkm, tpm)))
    return {"samples": samples, "library_sizes": library.tolist(),
            "values": [[gene_id, *length_units.get(gene_id, (None, None)), [int(value) for value in values]]
                       for gene_id, values in zip(counts[gene], matrix)],
            "tpm_available": bool(tpm_supported and valid.any()),
            "length_coverage": {"matched": int(valid.sum()), "total": int(len(valid))}}


def de_feature_lengths(config):
    lengths = {}
    raw = config.get("annotation_file") or config.get("coordinate_file")
    if not raw:
        return lengths
    annotation = Path(raw)
    tables = [annotation.parent / "gene lengths.tsv", annotation.parent / "gene_lengths.tsv"]
    if annotation.suffix.lower() in {".tsv", ".txt", ".csv"} and annotation not in tables:
        tables.append(annotation)
    for path in tables:
        if not path.is_file():
            continue
        sep = "," if path.suffix.lower() == ".csv" else "\t"
        frame = pd.read_csv(path, sep=sep, dtype=str, keep_default_na=False)
        keys = {name.casefold(): name for name in frame.columns}
        gene = next((keys[key] for key in ("gene_id", "geneid", "locus_tag") if key in keys), None)
        length = next((keys[key] for key in ("length_bp", "gene_length_bp", "feature_length_bp") if key in keys), None)
        if not gene or not length:
            continue
        values = pd.to_numeric(frame[length], errors="coerce")
        unique = ~frame[gene].duplicated(keep=False) & values.gt(0) & values.eq(values.round()) & np.isfinite(values)
        for name, value in zip(frame.loc[unique, gene], values[unique]):
            lengths.setdefault(name, float(value))

    saf = annotation.parent / "features.saf"
    if not saf.is_file():
        return lengths
    intervals = {}
    invalid = set()
    with saf.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t")
        if not {"GeneID", "Chr", "Start", "End", "Strand"} <= set(reader.fieldnames or ()):
            return lengths
        for row in reader:
            gene = row["GeneID"]
            try:
                start, end = int(row["Start"]), int(row["End"])
            except (ValueError, TypeError):
                invalid.add(gene)
                continue
            if not gene or not row["Chr"] or start < 1 or end < start:
                invalid.add(gene)
                continue
            intervals.setdefault(gene, []).append((row["Chr"], row["Strand"], start, end))
    for gene, features in intervals.items():
        if gene in lengths or gene in invalid or len({feature[:2] for feature in features}) != 1:
            continue
        total = right = 0
        for _, _, start, end in sorted(features):
            total += max(0, end - max(start, right + 1) + 1)
            right = max(right, end)
        lengths[gene] = total
    return lengths


def save_de_report_context(output: Path, config: dict) -> None:
    try:
        expression = de_expression_units(config)
    except (OSError, ValueError) as exc:
        expression = {}
        print(f"Optional DE expression units are unavailable: {exc}")
    folder = output / "Intermediate files"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "de report context.json"
    with path.open("w", encoding="utf-8") as stream:
        json.dump({"qc": config.get("de_rna_qc", []), "expression": expression}, stream, ensure_ascii=False)


def report_evidence(output: Path) -> dict:
    def read_json(name):
        for path in (output / (name.replace(" ", "_") + ".json"),
                     output / "Intermediate files" / (name + ".json")):
            if path.is_file():
                with path.open(encoding="utf-8-sig") as stream:
                    return json.load(stream)
        return {}

    summary = read_json("analysis summary")
    config = read_json("de configuration") or read_json("de config")
    context = read_json("de report context")
    engine = str(summary.get("engine", "")).lower()
    group, key = (("deseq2_results", "pAdjustMethod") if engine.startswith("deseq2")
                  else ("edger_top_tags", "adjust.method") if engine.startswith("edger")
                  else ("limma_top_table", "adjust.method"))
    options = (summary.get("advanced_package_options") or {}).get(group) if isinstance(summary.get("advanced_package_options"), dict) else None
    if isinstance(options, str):
        try:
            options = json.loads(options)
        except ValueError:
            options = None
    summary["de_p_adjustment"] = (options.get(key) or "BH") if isinstance(options, dict) else "BH"
    return {
        "expression": context.get("expression", {}),
        "summary": {key: summary.get(key) for key in
                    ("engine", "design", "advanced_design", "effect_threshold", "contrast",
                     "contrasts", "reference_level", "padj_cutoff", "lfc_cutoff", "de_p_adjustment")},
        "qc": context.get("qc", config.get("de_rna_qc", [])),
    }


def regional_expression_statistics(summary, expression, tables):
    """Compute descriptive two-group comparisons once, using the full retained DE family."""
    if "".join(str(summary.get("design") or "").split()) != "~.condition" or not expression.get("values"):
        return {}
    from itertools import combinations
    from math import comb

    from scipy import special, stats

    def rows(*names):
        return next((entry["rows"] for entry in tables.values()
                     if (entry.get("sheet_name") or entry.get("filename") or "").casefold() in names), [])

    metadata = rows("sample metadata", "analysis metadata.tsv", "analysis_metadata.tsv")
    conditions = {str(row["sample_id"]): str(row[".condition"]) for row in metadata
                  if row.get("sample_id") is not None and row.get(".condition") is not None}
    samples = expression.get("samples", [])
    values = expression["values"]
    if not samples or not values:
        return {}
    main = rows("differential expression", "differential expression.tsv", "differential_expression.tsv")
    contrasts = rows("all contrast rows", "differential expression long.tsv", "differential_expression_long.tsv")
    if any(entry.get("truncated") for entry in tables.values() if entry.get("rows") is main or entry.get("rows") is contrasts):
        return {}
    output = {}
    for index, contrast in enumerate(summary.get("contrasts") or []):
        name = contrast["contrast"]
        test, reference = str(contrast.get("test_level", "")), str(contrast.get("reference_level", ""))
        comparison = {"test": test, "reference": reference, "units": {}}
        output[name] = comparison
        a = [i for i, sample in enumerate(samples) if conditions.get(sample) == test]
        b = [i for i, sample in enumerate(samples) if conditions.get(sample) == reference]
        if not test or not reference or test == reference or min(len(a), len(b)) < 3:
            continue
        selected = [row for row in contrasts if row.get("contrast") == name] if contrasts else main if index == 0 else []
        tested = {str(row["gene_id"]) for row in selected if row.get("padj") is not None}
        n, m = len(a), len(b)
        permutations = comb(n + m, n)
        assignments = None
        if permutations <= 1000:
            assignments = np.zeros((n + m, permutations))
            for j, chosen in enumerate(combinations(range(n + m), n)):
                assignments[list(chosen), j] = 1

        for metric, col in (("cpm", 3), ("fpkm", 1), ("tpm", 2)):
            usable = [(row[0], row[col]) for row in values if row[0] in tested and row[col] is not None]
            if not usable:
                continue
            ids, profiles = zip(*usable)
            matrix = np.asarray(profiles, dtype=float)
            if metric == "cpm":
                libraries = np.asarray(expression["library_sizes"], dtype=float)
                normalized = np.full_like(matrix, np.nan)
                np.divide(matrix * 1e6, libraries, out=normalized, where=libraries > 0)
                matrix = normalized
            valid = np.isfinite(matrix[:, a + b]).all(axis=1)
            keys = np.asarray(ids)[valid].tolist()
            if not keys:
                continue
            matrix = matrix[valid][:, a + b]
            for scale in ("raw", "log2"):
                data = np.log1p(matrix) / np.log(2) if scale == "log2" else matrix
                group_a, group_b = data[:, :n], data[:, n:]
                difference = group_a.mean(axis=1) - group_b.mean(axis=1)
                sa, sb = group_a.var(axis=1, ddof=1), group_b.var(axis=1, ddof=1)
                usable_welch = sa / n + sb / m > 0
                welch, low, high = (np.full(len(data), np.nan) for _ in range(3))
                if usable_welch.any():
                    test_result = stats.ttest_ind_from_stats(
                        group_a.mean(axis=1)[usable_welch], np.sqrt(sa[usable_welch]), n,
                        group_b.mean(axis=1)[usable_welch], np.sqrt(sb[usable_welch]), m, equal_var=False)
                    va, vb = sa[usable_welch] / n, sb[usable_welch] / m
                    se = np.sqrt(va + vb)
                    df = (va + vb)**2 / (va**2 / (n - 1) + vb**2 / (m - 1))
                    half_width = stats.t.ppf(.975, df) * se
                    welch[usable_welch] = test_result.pvalue
                    low[usable_welch] = difference[usable_welch] - half_width
                    high[usable_welch] = difference[usable_welch] + half_width
                pooled_sd = np.sqrt(((n - 1) * sa + (m - 1) * sb) / (n + m - 2))
                d = np.full(len(data), np.nan)
                np.divide(difference, pooled_sd, out=d, where=pooled_sd > 0)
                df = n + m - 2
                factor = np.sqrt(1 / n + 1 / m)
                correction = np.exp(special.gammaln(df / 2) - special.gammaln((df - 1) / 2)) / np.sqrt(df / 2)
                d_low = factor * special.nctdtrinc(df, .975, d / factor)
                d_high = factor * special.nctdtrinc(df, .025, d / factor)
                if assignments is not None:
                    ranks = stats.rankdata(data, axis=1)
                    mann = _exact_regional_tails(ranks, assignments, n)
                    permutation = _exact_regional_tails(data, assignments, n)
                else:
                    mann = stats.mannwhitneyu(group_a, group_b, axis=1, method="asymptotic").pvalue
                    permutation = np.full(len(data), np.nan)
                adjusted = []
                for pvalues in (welch, mann, permutation):
                    finite = np.isfinite(pvalues)
                    qvalues = np.full(len(data), np.nan)
                    if finite.any():
                        qvalues[finite] = stats.false_discovery_control(pvalues[finite], method="bh")
                    adjusted.extend((pvalues, qvalues))
                results = {}
                for gene, row in zip(keys, np.column_stack((difference, low, high, *adjusted, d, d_low, d_high,
                                                                                   d * correction, d_low * correction, d_high * correction))):
                    results[gene] = [float(f"{v:.8g}") if np.isfinite(v) else None for v in row]
                comparison["units"][metric + ":" + scale] = results
        comparison["rank_exact"] = assignments is not None
    return output


def _exact_regional_tails(values, assignments, group_size):
    """Two-sided exact p from both inclusive label-permutation tails."""
    result = np.empty(len(values))
    for start in range(0, len(values), 256):
        block = values[start:start+256]
        observed = block[:, :group_size].sum(axis=1, keepdims=True)
        permuted = block @ assignments
        tolerance = 100 * np.finfo(float).eps * np.maximum(1, np.abs(observed))
        tail = np.minimum((permuted <= observed + tolerance).mean(axis=1),
                          (permuted >= observed - tolerance).mean(axis=1))
        result[start:start+len(block)] = np.minimum(1, 2 * tail)
    return result



def mapping_coverage(output: Path) -> None:
    """Use each analysis's persisted universe and mapping independently."""
    tested_path = output / "de_tested_genes.tsv"
    if not tested_path.is_file():
        return
    test_table = pd.read_csv(tested_path, sep="\t", dtype=str, keep_default_na=False)
    if "gene_id" not in test_table:
        return
    tested = set(test_table.gene_id) - {""}
    if not tested:
        return
    rows, unmatched = [], []
    for source, universe_name, mapping_name in (
        ("Primary enrichment", "gene_universe_used.tsv", "annotation_mapping_direct.tsv"),
        ("Integrated pathways", "de_tested_genes.tsv", "pathway_gene_mapping.tsv"),
    ):
        universe_path, mapping_path = output / universe_name, output / mapping_name
        if not (universe_path.is_file() and mapping_path.is_file()):
            continue
        universe, mapping = [pd.read_csv(p, sep="\t", dtype=str, keep_default_na=False)
                             for p in (universe_path, mapping_path)]
        if not {"gene_id"} <= set(universe) or not {"gene_id", "term_id"} <= set(mapping):
            continue
        if "source" not in mapping:
            mapping["source"] = source
        digest = hashlib.sha256(mapping_path.read_bytes()).hexdigest()
        for database, block in mapping.groupby("source", sort=True):
            mapped = set(block.loc[block.term_id.ne(""), "gene_id"]) - {""}
            if source == "Integrated pathways":
                background = tested & mapped
            elif mapping.source.nunique() == 1:
                background = set(universe.gene_id) - {""}
            else:
                background = None
            covered = tested & mapped
            rows.append(dict(analysis=source, database=database, tested_genes=len(tested),
                             mapped_tested_genes=len(covered), mapped_fraction=len(covered) / len(tested),
                             background_genes=len(background) if background is not None else None,
                             background_source=("Tested genes intersected with this database mapping" if source == "Integrated pathways"
                                                else universe_name if background is not None else "No source-specific universe retained"),
                             mapping_source=mapping_name, mapping_sha256=digest))
            unmatched.extend(dict(analysis=source, database=database, gene_id=gene) for gene in sorted(tested - covered))
    if rows:
        pd.DataFrame(rows).to_csv(output / "tested_gene_mapping_coverage.tsv", sep="\t", index=False)
        pd.DataFrame(unmatched, columns=["analysis", "database", "gene_id"]).to_csv(
            output / "tested_genes_without_mapping.tsv", sep="\t", index=False)


def _oneway_statistics(groups):
    """Rows of independent samples; Welch F/fÂ² and classical F/Î·Â²/Ï‰Â²."""
    from scipy import stats
    n = np.array([group.shape[1] for group in groups], dtype=float)
    k, total = len(n), n.sum()
    means = np.column_stack([group.mean(axis=1) for group in groups])
    variances = np.column_stack([group.var(axis=1, ddof=1) for group in groups])
    grand = (means * n).sum(axis=1) / total
    between = (n * (means - grand[:, None])**2).sum(axis=1)
    within = ((n - 1) * variances).sum(axis=1)
    ss = between + within
    count = len(means)
    equal = np.full((count, 8), np.nan)
    unequal = np.full_like(equal, np.nan)
    equal[:, 3:5] = [k - 1, total - k]
    equal[:, 6] = np.divide(between, ss, out=np.full(count, np.nan), where=ss > 0)
    residual = within / (total - k)
    equal[:, 7] = np.maximum(0, np.divide(between - (k - 1) * residual, ss + residual,
                                        out=np.full(count, np.nan), where=ss + residual > 0))
    valid = within > 0
    equal[valid, 0] = between[valid] / (k - 1) / residual[valid]
    equal[valid, 1] = stats.f.sf(equal[valid, 0], k - 1, total - k)
    equal[valid, 5] = between[valid] / within[valid]
    equal[(within == 0) & (between > 0), 1] = 0
    valid = (variances > 0).all(axis=1)
    if valid.any():
        weights = n / variances[valid]
        relative = weights / weights.sum(axis=1)[:, None]
        centre = (relative * means[valid]).sum(axis=1)
        weighted_ss = (weights * (means[valid] - centre[:, None])**2).sum(axis=1)
        correction = ((1 - relative)**2 / (n - 1)).sum(axis=1) / (k*k - 1)
        statistic = weighted_ss / (k - 1) / (1 + 2 * (k - 2) * correction)
        df2 = 1 / (3 * correction)
        unequal[valid, 0] = statistic
        unequal[valid, 1] = stats.f.sf(statistic, k - 1, df2)
        unequal[valid, 3] = k - 1
        unequal[valid, 4] = df2
        unequal[valid, 5] = weighted_ss / total
    for result in (equal, unequal):
        valid = np.isfinite(result[:, 1])
        result[valid, 2] = stats.false_discovery_control(result[valid, 1], method='bh')
    return {'anova': equal, 'welch_anova': unequal}


def multigroup_expression_statistics(summary, expression, tables):
    """Exploratory expression tests; never substitute for fitted DE contrasts."""
    from scipy import stats
    if ''.join(str(summary.get('design') or '').split()) != '~.condition' or not expression.get('values'):
        return {}
    def rows(name):
        return next((table['rows'] for table in tables.values() if table.get('sheet_name', '').casefold() == name), [])
    metadata = rows('sample metadata')
    conditions = {str(row['sample_id']): str(row['.condition']) for row in metadata
                  if row.get('sample_id') is not None and row.get('.condition') is not None}
    samples = expression['samples']
    names = list(dict.fromkeys(conditions[sample] for sample in samples if sample in conditions))
    reference = summary.get('reference_level') or (summary.get('contrasts') or [{}])[0].get('reference_level')
    family = rows('all contrast rows') or rows('differential expression')
    if any(table.get('truncated') for table in tables.values() if table.get('rows') is family):
        return {}
    tested = {str(row['gene_id']) for row in family if row.get('padj') is not None}
    output = {}
    pairs=[[row.get('test_level'),row.get('reference_level')] for row in summary.get('contrasts',[]) if row.get('test_level') and row.get('reference_level')]
    scopes={tuple(sorted(scope)):scope for scope in [names,[name for name in names if name!=reference],*pairs]}
    for scope in scopes.values():
        indices = [[i for i, sample in enumerate(samples) if conditions.get(sample) == name] for name in scope]
        if len(indices) < 2 or min(map(len, indices)) < 3:
            continue
        key = json.dumps(sorted(scope), ensure_ascii=False, separators=(',', ':'))
        unit_results = {}
        for metric, column in (('cpm', 3), ('fpkm', 1), ('tpm', 2)):
            usable = [row for row in expression['values'] if str(row[0]) in tested and row[column] is not None]
            if not usable:
                continue
            matrix = np.asarray([row[column] for row in usable], dtype=float)
            if metric == 'cpm':
                libraries = np.asarray(expression['library_sizes'], dtype=float)
                normalized = np.full_like(matrix, np.nan)
                np.divide(matrix * 1e6, libraries, out=normalized, where=libraries > 0)
                matrix = normalized
            valid = np.isfinite(matrix[:, sum(indices, [])]).all(axis=1) & (matrix >= 0).all(axis=1)
            ids = [str(row[0]) for row, keep in zip(usable, valid) if keep]
            matrix = matrix[valid]
            if not ids:
                continue
            for scale in ('raw', 'log2'):
                print('STATIC_INTERACTIVE_STAGE\tExpression statistics: '+metric+' / '+scale+' / '+str(len(scope))+' conditions', flush=True)
                values = np.log1p(matrix) / np.log(2) if scale == 'log2' else matrix.copy()
                # Scale each gene equally across groups to avoid overflow without changing F or effect sizes.
                maximum = np.max(values, axis=1)
                values /= np.where(maximum > 0, maximum, 1)[:, None]
                groups = [values[:, group] for group in indices]
                results = {} if len(scope)==2 else _oneway_statistics(groups)
                if len(scope)==2:
                    extra,grand={},_grand_mean_statistics(groups,np.where(maximum>0,maximum,1))
                else:
                    extra,grand=_additional_group_statistics(groups,np.where(maximum>0,maximum,1))
                if len(scope)==2:
                    unit_results[metric+':'+scale]={'grand_mean_pair':{gene:_finite_report_values([*grand[3][i,0],*grand[4][i,0]]) for i,gene in enumerate(ids)}}
                    continue
                results.update(extra)
                unit_results[metric + ':' + scale] = {method: {
                    gene: [float(f'{value:.8g}') if np.isfinite(value) else None for value in result]
                    for gene, result in zip(ids, result_rows)} for method, result_rows in results.items()}
                unit_results[metric + ':' + scale]['grand_mean'] = {gene: _finite_report_values([grand[0][i], grand[1][i], grand[2][i], grand[3][i], grand[4][i]]) for i, gene in enumerate(ids)}
        output[key] = {'conditions': scope, 'units': unit_results, 'family': 'All retained tested genes with finite expression in every included sample',
                       'sample_sizes':dict(zip(scope,map(len,indices))), 'mean_ci_critical':dict(zip(scope,stats.t.ppf(.975,np.array(list(map(len,indices)))-1).tolist())),
                       'grand_mean_reference':'Equal weight per condition', 'grand_mean_CI':'95% Bonferroni simultaneous within each gene',
                       'grand_mean_FDR':'BH across all eligible gene-group hypotheses in this scope, unit and transform',
                       'permutation_resamples':1999 if len(scope)>2 else 0, 'permutation_seed':42 if len(scope)>2 else None, 'kruskal_calibration':'Permutation when any group has fewer than five replicates; otherwise chi-square approximation'}
    return add_multigroup_effect_intervals(summary, expression, tables, output)


def _noncentral_f_interval(f, df1, df2, total, kind, cache=None):
    """Two-sided 95% noncentral-F limits, transformed to the reported effect."""
    from scipy import stats
    f, df1, df2 = np.broadcast_arrays(np.asarray(f, float), df1, df2)
    # ANOVA and permutation ANOVA share the same observed F and degrees of
    # freedom. Reuse their identical roots within this task, never across runs.
    key = (f.shape, f.tobytes(), df1.tobytes(), df2.tobytes(), total)
    cached = cache.get(key) if cache is not None else None
    if cached is None:
        roots = []
        central = stats.f.cdf(f, df1, df2)
        for probability in (.975, .025):
            low=np.zeros_like(f);high=np.maximum(100.,f*df1*2+100)
            valid=(f>=0)&np.isfinite(f)&(df2>0)&(central>probability)
            # Entries with a boundary-zero limit never need a noncentral CDF.
            if valid.any():
                fv, a, b = f[valid], df1[valid], df2[valid]
                lo, hi = low[valid], high[valid]
                for _ in range(30):
                    grow=stats.ncf.cdf(fv,a,b,hi)>probability
                    if not grow.any():break
                    hi=np.where(grow,hi*2,hi)
                for _ in range(55):
                    mid=(lo+hi)/2
                    below=stats.ncf.cdf(fv,a,b,mid)>probability
                    lo=np.where(below,mid,lo);hi=np.where(~below,mid,hi)
                low[valid], high[valid] = lo, hi
            roots.append(np.where(central<=probability,0.,(low+high)/2))
        cached = tuple(roots)
        if cache is not None:
            cache[key] = cached
    limits = []
    for nc in cached:
        nc = np.where((f >= 0) & np.isfinite(f) & (df2 > 0), np.maximum(0, nc), np.nan)
        f2 = nc / total
        if kind == 'omega':
            value = np.maximum(0, (f2 - df1 / df2) / (f2 + 1 + 1 / df2))
        elif kind == 'eta':
            value = f2 / (1 + f2)
        else:
            value = f2
        limits.append(value)
    return np.column_stack(limits)


def _rank_effect_bootstrap_interval(groups, resamples=1999, seed=42):
    """Independent within-condition resampling; percentile CI for rank epsilon²."""
    from scipy import stats
    sizes = [group.shape[1] for group in groups]
    total = sum(sizes)
    rng = np.random.default_rng(seed)
    draws = [rng.integers(size, size=(resamples, size)) for size in sizes]
    intervals = np.full((len(groups[0]), 2), np.nan)
    for start in range(0, len(intervals), 64):
        data = np.concatenate([group[start:start+64, draw] for group, draw in zip(groups, draws)], axis=2)
        ranks = stats.rankdata(data, axis=2)
        sums = np.split(ranks, np.cumsum(sizes)[:-1], axis=2)
        h = 12 / (total * (total+1)) * sum(part.sum(axis=2)**2 / size for part, size in zip(sums, sizes)) - 3 * (total+1)
        ordered = np.sort(data, axis=2)
        run = np.ones(data.shape[:2]);ties = np.zeros_like(run)
        for index in range(1, total):
            same = ordered[:,:,index] == ordered[:,:,index-1]
            ties += np.where(same, 0, run**3-run)
            run = np.where(same, run+1, 1)
        ties += run**3-run
        correction = 1-ties/(total**3-total)
        effect = np.divide(h, correction*(total-1), out=np.zeros_like(h), where=correction>0)
        intervals[start:start+len(data)] = np.quantile(np.clip(effect,0,1), [.025,.975], axis=1).T
    return intervals


def _effect_interval_task(task):
    unit, methods, total, k = task
    interval_cache = {}
    for method, kind, column in [('anova','omega',7), ('permutation_anova','eta',6), ('welch_anova','f2',5)]:
        rows = methods.get(method,{})
        if not rows:
            continue
        ids = list(rows)
        values = np.array([rows[gene][:8] for gene in ids],float)
        f = values[:,0]
        if method == 'welch_anova':
            f = values[:,column] * total / (k-1)
        ci = _noncentral_f_interval(f, values[:,3], values[:,4], total, kind, interval_cache)
        for gene, interval in zip(ids,ci):
            rows[gene] = rows[gene][:8] + _finite_report_values(interval)
    return methods


def _rank_interval_task(task):
    ranks, sizes = task
    return _rank_effect_bootstrap_interval(np.split(ranks, np.cumsum(sizes)[:-1], axis=1))


def add_multigroup_effect_intervals(summary, expression, tables, output):
    """Share identical rank bootstrap inputs; retain every gene, draw and seed."""
    from concurrent.futures import ProcessPoolExecutor
    from scipy import stats
    import multiprocessing
    import os
    from comparison_execution import execution_plan
    metadata = next((table['rows'] for table in tables.values() if table.get('sheet_name','').casefold()=='sample metadata'), [])
    conditions = {str(row['sample_id']):str(row['.condition']) for row in metadata if '.condition' in row}
    samples = expression['samples']
    records = {str(row[0]):row for row in expression['values']}
    tasks, targets, scopes, rank_tasks, rank_targets, rank_keys = [], [], [], [], [], {}
    libraries = np.asarray(expression['library_sizes'])
    for scope in output.values():
        indices = [[i for i,sample in enumerate(samples) if conditions.get(sample)==condition] for condition in scope['conditions']]
        total, k = sum(map(len,indices)), len(indices)
        if k < 3:
            continue
        scopes.append(scope)
        for unit, methods in scope['units'].items():
            print('STATIC_INTERACTIVE_STAGE\tEffect-size intervals: '+unit+' / '+str(k)+' conditions',flush=True)
            tasks.append((unit, methods, total, k))
            targets.append((scope,unit))
            rows = methods.get('kruskal',{})
            if not rows:
                continue
            metric, transform = unit.split(':')
            column = {'cpm':3,'fpkm':1,'tpm':2}[metric]
            ids = tuple(rows)
            matrix = np.array([records[gene][column] for gene in ids],float)
            if metric == 'cpm':
                matrix = matrix * 1e6 / libraries
            if transform == 'log2':
                matrix = np.log1p(matrix) / np.log(2)
            # Bootstrap statistics use only ordering and ties. Rank the actual
            # transformed values, so rounding-created ties remain distinct keys.
            ranks = stats.rankdata(np.concatenate([matrix[:,index] for index in indices],axis=1),axis=1)
            sizes = tuple(map(len,indices))
            key = (ids, sizes, ranks.tobytes())
            if key not in rank_keys:
                rank_keys[key] = len(rank_tasks)
                rank_tasks.append((ranks,sizes))
            rank_targets.append((scope,unit,rank_keys[key],ids))
    workers = min(len(tasks)+len(rank_tasks), execution_plan({})['workers']) if tasks else 1
    print(f'STATIC_INTERACTIVE_STAGE\tEffect-size interval workers: {workers}; rank bootstrap jobs: {len(rank_tasks)} for {len(rank_targets)} units',flush=True)
    if workers > 1:
        variables = ('OMP_NUM_THREADS','OPENBLAS_NUM_THREADS','MKL_NUM_THREADS','VECLIB_MAXIMUM_THREADS','NUMEXPR_NUM_THREADS')
        previous = {name:os.environ.get(name) for name in variables}
        try:
            os.environ.update({name:'1' for name in variables})
            with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context('spawn')) as pool:
                rank_futures = [pool.submit(_rank_interval_task,task) for task in rank_tasks]
                futures = [pool.submit(_effect_interval_task,task) for task in tasks]
                results = [future.result() for future in futures]
                intervals = [future.result() for future in rank_futures]
        finally:
            for name,value in previous.items():
                if value is None:
                    os.environ.pop(name,None)
                else:
                    os.environ[name] = value
    else:
        results = list(map(_effect_interval_task,tasks))
        intervals = list(map(_rank_interval_task,rank_tasks))
    for (scope,unit), methods in zip(targets,results):
        scope['units'][unit] = methods
    for scope,unit,index,ids in rank_targets:
        rows = scope['units'][unit]['kruskal']
        for gene,interval in zip(ids,intervals[index]):
            rows[gene] = rows[gene][:8] + (_finite_report_values(interval) if rows[gene][5] is not None else [None,None])
    for scope in scopes:
        scope['effect_size_CI']={'level':.95,'coverage':'Pointwise per gene; not simultaneous or FDR-adjusted',
          'anova':'Noncentral F endpoint transformation to omega squared (normal equal variances)',
          'permutation_anova':'Noncentral F endpoint transformation to eta squared; normal equal-variance CI, separate from permutation p value',
          'welch_anova':'Approximate noncentral F with Welch denominator df and uncorrected weighted F; endpoint transformation to f squared',
          'kruskal':'Stratified percentile bootstrap; 1999 resamples within each independent condition, seed 42; exploratory with few replicates'}
    return output


def _permutation_group_test(groups, resamples=1999, seed=42):
    """Independent-label ANOVA randomization; exact when partitions fit the budget."""
    from itertools import combinations
    from math import factorial
    from scipy import stats
    sizes = [group.shape[1] for group in groups]
    n, k = sum(sizes), len(sizes)
    partitions = factorial(n)
    for size in sizes:
        partitions //= factorial(size)
    exact = partitions <= resamples
    def enumerate_groups(remaining, counts):
        if len(counts) == 1:
            yield [remaining]
            return
        for selected in combinations(remaining, counts[0]):
            keep = set(selected)
            for rest in enumerate_groups(tuple(i for i in remaining if i not in keep), counts[1:]):
                yield [selected] + rest
    if exact:
        assignments = list(enumerate_groups(tuple(range(n)), sizes))
    else:
        rng = np.random.default_rng(seed)
        cuts = np.cumsum(sizes)[:-1]
        assignments = [np.split(rng.permutation(n), cuts) for _ in range(resamples)]
    masks = [np.zeros((n, len(assignments))) for _ in sizes]
    for column, assignment in enumerate(assignments):
        for index, selected in enumerate(assignment):
            masks[index][list(selected), column] = 1
    values = np.concatenate(groups, axis=1)
    result = np.full((len(values), 8), np.nan)
    base = _oneway_statistics(groups)['anova']
    result[:] = base
    for start in range(0, len(values), 256):
        data = values[start:start+256]
        grand = data.mean(axis=1)
        total = ((data - grand[:, None])**2).sum(axis=1)
        observed = sum(size * (group[start:start+256].mean(axis=1) - grand)**2 for size, group in zip(sizes, groups))
        # Center first; permutation of centered sums is invariant and avoids cancellation.
        centred = data - grand[:, None]
        permuted = sum((centred @ mask)**2 / size for size, mask in zip(sizes, masks))
        tolerance = np.maximum(np.abs(observed), 1e-100) * np.finfo(float).eps * 100
        exceed = np.sum(permuted >= observed[:, None] - tolerance[:, None], axis=1)
        p = exceed / len(assignments) if exact else (exceed + 1) / (len(assignments) + 1)
        p[total <= 0] = np.nan
        result[start:start+len(data), 1] = p
    valid = np.isfinite(result[:, 1])
    result[valid, 2] = stats.false_discovery_control(result[valid, 1], method='bh')
    result[~valid, 2] = np.nan
    return result


def _grand_mean_statistics(groups, scale):
    """Equal-condition grand mean; Bonferroni 95% contrast CIs and global BH."""
    from scipy import stats
    n = np.asarray([group.shape[1] for group in groups], dtype=float)
    k, total = len(groups), n.sum()
    means = np.column_stack([group.mean(axis=1) for group in groups])
    variance = np.column_stack([group.var(axis=1, ddof=1) for group in groups])
    grand = means.mean(axis=1)
    pooled = ((n - 1) * variance).sum(axis=1) / (total - k)
    weights = np.eye(k) - np.ones((k, k)) / k
    delta = means - grand[:, None]
    sample = np.stack([means, np.sqrt(variance), np.column_stack([group.min(axis=1) for group in groups]),
                       np.column_stack([group.max(axis=1) for group in groups])], axis=2) * scale[:, None, None]
    comparisons = {}
    for method in ('pooled', 'welch'):
        if method == 'pooled':
            errors = np.sqrt(pooled[:, None] * ((weights**2) / n).sum(axis=1))
            df = np.full_like(errors, total-k)
        else:
            components = variance[:, None, :] / n * weights[None, :, :]**2
            errors = np.sqrt(components.sum(axis=2))
            denominator = (components**2 / (n-1)).sum(axis=2)
            df = np.divide(errors**4, denominator, out=np.full_like(errors, np.nan), where=denominator>0)
        t = np.divide(delta, errors, out=np.full_like(delta, np.nan), where=errors>0)
        p = 2 * stats.t.sf(np.abs(t), df)
        half = stats.t.ppf(1-.05/(2*k), df) * errors
        half[errors<=0] = np.nan
        q = np.full_like(p, np.nan)
        valid = np.isfinite(p)
        q[valid] = stats.false_discovery_control(p[valid], method='bh')
        comparisons[method] = np.stack([half * scale[:, None], p, q, df], axis=2)
    return grand * scale, np.sqrt(pooled) * scale, sample, comparisons['pooled'], comparisons['welch']


def _additional_group_statistics(groups, scale):
    from scipy import stats
    data = np.concatenate(groups, axis=1)
    varying = np.ptp(data, axis=1)>0
    kruskal = np.full((len(data), 8), np.nan)
    if varying.any():
        test = stats.kruskal(*[group[varying] for group in groups], axis=1)
        kruskal[varying, 0] = test.statistic
        kruskal[varying, 1] = test.pvalue
        kruskal[varying, 2] = stats.false_discovery_control(test.pvalue, method='bh')
        kruskal[varying, 3] = len(groups)-1
        kruskal[varying, 5] = np.clip(test.statistic/(data.shape[1]-1), 0, 1)
        if min(group.shape[1] for group in groups)<5:
            ranked = stats.rankdata(data[varying], axis=1)
            rank_groups = np.split(ranked, np.cumsum([group.shape[1] for group in groups])[:-1], axis=1)
            calibrated = _permutation_group_test(rank_groups)
            kruskal[varying, 1:3] = calibrated[:, 1:3]
    return {'kruskal':kruskal, 'permutation_anova':_permutation_group_test(groups)}, _grand_mean_statistics(groups, scale)


def pack_multigroup_statistics(value):
    import base64
    import gzip
    raw = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return {'encoding':'gzip-base64', 'data':base64.b64encode(gzip.compress(raw, mtime=0)).decode('ascii')}


_REPORT_FLOAT_TYPES = (float, np.float16, np.float32, np.float64)


def _finite_report_values(value):
    if type(value) in _REPORT_FLOAT_TYPES:
        return float(f'{value:.8g}') if math.isfinite(value) else None
    # Bound temporary array conversion; unusual arrays retain scalar processing.
    if (type(value) is np.ndarray and value.ndim > 0 and value.size <= 1_000_000
            and value.dtype.kind in 'biuf' and value.dtype.itemsize <= 8):
        value = value.tolist()
    if isinstance(value, (list, tuple, np.ndarray)):
        return [_finite_report_values(item) for item in value]
    return float(f'{value:.8g}') if np.isfinite(value) else None
