"""Conditional analyses with exact taxonomy provenance."""

import csv
import hashlib
from pathlib import Path


def regulon_enrichment(backend, mapping_path, taxon, output, minimum, maximum):
    taxon = str(taxon).strip()
    if not taxon.isascii() or not taxon.isdigit() or int(taxon) <= 0:
        raise ValueError("Regulon enrichment requires an exact numeric annotation taxonomy ID.")
    if not mapping_path or not Path(mapping_path).is_file():
        raise ValueError("A curated regulator-to-target TSV was not supplied.")
    mapping_path = Path(mapping_path)
    if mapping_path.stat().st_size > 16_000_000:
        raise ValueError("The regulon table exceeds the 16 MB limit.")
    required = {"regulator_id", "target_gene_id", "taxonomy_id", "source", "release"}
    mappings, identities = [], set()
    with mapping_path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t")
        if not required <= set(reader.fieldnames or []) or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError("The regulon TSV requires regulator_id, target_gene_id, taxonomy_id, source and release columns.")
        for line, row in enumerate(reader, start=2):
            fields = {key: (row[key] or "").strip() for key in required}
            if not all(fields.values()) or None in row:
                raise ValueError(f"Regulon TSV row {line} has a missing or malformed field.")
            if fields["taxonomy_id"] != taxon:
                raise ValueError(f"Regulon taxonomy ID at row {line} differs from the selected annotation taxon.")
            identities.add((fields["source"], fields["release"]))
            regulator = fields["regulator_id"]
            mappings.append(dict(gene_id=fields["target_gene_id"], term_id=regulator,
                                 term_name=(row.get("regulator_name") or regulator).strip(), source=fields["source"]))
    if not mappings or len(identities) != 1:
        raise ValueError("Supply one nonempty, curated regulon dataset from one documented source and release.")

    def genes(filename):
        with (output / filename).open(encoding="utf-8-sig", newline="") as stream:
            return {row["gene_id"] for row in csv.DictReader(stream, delimiter="\t") if row.get("gene_id")}

    tested = genes("de_tested_genes.tsv")
    mapped = tested & {row["gene_id"] for row in mappings}
    if not mapped:
        raise ValueError("No tested DE gene IDs match the curated regulon target IDs.")
    source, release = next(iter(identities))
    digest = hashlib.sha256(mapping_path.read_bytes()).hexdigest()
    rows, coverage = [], []
    for direction in ("higher", "lower"):
        selected = genes(f"de_{direction}_genes.tsv")
        results = backend.complete_ora(selected, tested, mappings, minimum, maximum, direction)
        for row in results:
            row.update(taxonomy_id=taxon, dataset_release=release, mapping_sha256=digest)
        rows.extend(results)
        coverage.append(dict(direction=direction, taxonomy_id=taxon, source=source, dataset_release=release,
                             tested_genes=len(tested), background_genes=len(mapped), selected_genes=len(selected & tested),
                             selected_mapped_genes=len(selected & mapped), tested_regulons=len(results), mapping_sha256=digest))
    return rows, coverage
