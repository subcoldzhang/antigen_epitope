#!/usr/bin/env python3
"""Reassess fixed fold models using their historical Table 2 prediction caches."""

import argparse
from collections import Counter
import csv
from fractions import Fraction
from hashlib import file_digest
from itertools import groupby
import json
import math
from pathlib import Path
import re
from statistics import mean, stdev

ROOT = Path(__file__).resolve().parents[1]
FOLDS = range(1, 6)
STAGES = ("before", "after")
METRICS = ("accuracy", "precision", "recall", "f1", "roc_auc")
MODELS = {
    "CNN model": ("abdb_v4/combined_results/data_{fold}_combined_pred.csv", "pred", "pred"),
    "PLM": ("abdb_new_method/combined_results/fold_{fold}_final_combined.csv",
            "Normalized_Predicted_Status", "Predicted_Status"),
}
ID = re.compile(r"([A-Za-z0-9]{4}_[0-9]+)(?:_[A-Za-z0-9]+)*")
THRESHOLD_SOURCE = "Youden J on original outer-test labels, frozen before exclusion"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def complex_id(name):
    match = ID.fullmatch(name.removesuffix(".pdb"))
    require(match is not None, f"Invalid complex name {name!r}")
    return match[1].upper()


def read_rows(path, delimiter="\t"):
    with path.open(newline="", encoding="utf-8") as stream:
        yield from csv.DictReader(stream, delimiter=delimiter)


def write_table(path, rows, fields=None):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fields or rows[0].keys(), delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def checksum(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def read_membership(path):
    cohort = {fold: {"train": set(), "test": set()} for fold in FOLDS}
    for row in read_rows(path):
        fold, role, member = int(row["fold"]), row["split"], complex_id(row["filename"])
        require(member not in cohort[fold][role], f"Duplicate membership for fold {fold}/{role}/{member}")
        cohort[fold][role].add(member)
    for fold in FOLDS:
        train, test = cohort[fold]["train"], cohort[fold]["test"]
        require(test and not train & test, f"Unexpected train/test overlap or empty test fold {fold}")
    return cohort


def patch_counts(path):
    counter = Counter()
    with path.open(encoding="utf-8") as stream:
        member = None
        for line in stream:
            line = line.strip()
            if line.startswith("Patches for protein ") and line.endswith(":"):
                member = complex_id(line.removeprefix("Patches for protein ")[:-1])
            elif member is not None and line.startswith("indices: ["):
                counter[member] += 1
            else:
                require(not line, f"Unexpected patch line in {path}: {line!r}")
    return counter


def validate_exclusions(specs, cohort, core):
    targets = {fold: {} for fold in FOLDS}
    hashes = {}
    for spec in specs:
        parts = spec.split(":")
        require(len(parts) == 3, f"Expected FOLD:EXCLUDED:TRAIN_PARTNER, got {spec!r}")
        fold, excluded, partner = int(parts[0]), complex_id(parts[1]), complex_id(parts[2])
        require(fold in FOLDS and excluded not in targets[fold], f"Invalid or duplicate exclusion {spec}")
        train, test = cohort[fold]["train"], cohort[fold]["test"]
        require(excluded in test and partner not in test, f"Exclusion is outside the original test scope: {spec}")
        if not train:
            path = core / f"abdb_v4/fold_{fold}/data_processed_step1_with_SI/cnn_positive_patch_3points.txt"
            hashes[str(path)] = checksum(path)
            train = set(patch_counts(path))
        require(partner in train, f"Could not verify the same-fold training partner: {spec}")

        digests = []
        for member in (excluded, partner):
            path = core / f"abdb_v3/pdb/{member}.pdb"
            digest = checksum(path)
            hashes[str(path)] = digest
            digests.append(digest)
        require(digests[0] == digests[1], f"Source PDB bytes differ for {spec}")
        targets[fold][excluded] = partner
    return targets, hashes


def read_source_residues(path):
    records, eligible_keys = [], set()
    for row in read_rows(path, ","):
        member = complex_id(row["name"])
        label = row["Status"]
        require(label in ("Interacting", "Non-Interacting"), f"Unexpected residue label {label!r}")
        eligible = float(row["SaSaRate"] or "nan") >= 0.1
        records.append((member, label == "Interacting", eligible))
        if eligible:
            eligible_keys.add((row["name"], row["ResID"], label))
    return records, eligible_keys


def read_cache(path, score_column, raw_column, eligible_keys):
    with path.open(newline="", encoding="utf-8") as stream:
        reader = csv.reader(stream)
        header = next(reader)
        name, residue, status, score, raw = (
            header.index(key) for key in ("name", "ResID", "Status", score_column, raw_column)
        )
        records = []
        for row in reader:
            member, label = complex_id(row[name]), row[status]
            require(label in ("", "Interacting", "Non-Interacting"), f"Unexpected cache label {label!r}")
            value, raw_value = float(row[score] or "nan"), float(row[raw] or "nan")
            if label and math.isfinite(value) and math.isfinite(raw_value):
                require(0 <= value <= 1, f"Score outside [0, 1] in {path}")
                require((row[name], row[residue], label) in eligible_keys,
                        f"Scored residue is absent from the SASA-filtered input: {path}, {row[name]}:{row[residue]}")
                records.append((member, label == "Interacting", value))
            else:
                records.append((member, label == "Interacting", None))
    return records


def score_groups(records):
    pairs = sorted(((score, label) for _, label, score in records if score is not None), reverse=True)
    groups = []
    for score, tied in groupby(pairs, key=lambda pair: pair[0]):
        size = positive = 0
        for _, label in tied:
            size += 1
            positive += label
        groups.append((score, positive, size - positive))
    return groups


def class_counts(groups):
    positives = sum(positive for _, positive, _ in groups)
    negatives = sum(negative for _, _, negative in groups)
    require(positives and negatives, "Both residue classes are required to compute ROC-AUC")
    return positives, negatives


def recover_threshold(groups):
    positives, negatives = class_counts(groups)
    tp = fp = best = 0
    maxima = [math.inf]
    for score, positive, negative in groups:
        tp += positive
        fp += negative
        # All Youden J values use the same denominator.
        numerator = tp * negatives - fp * positives
        if numerator > best:
            maxima = [score]
            best = numerator
        elif numerator == best:
            maxima.append(score)
    require(len(maxima) == 1 and math.isfinite(maxima[0]), "Original Youden maximum must be unique and finite")
    return maxima[0]


def metrics(groups, threshold):
    positives, negatives = class_counts(groups)
    tp = fp = seen_positives = ranked_pairs_twice = 0
    for score, positive, negative in groups:
        ranked_pairs_twice += negative * (2 * seen_positives + positive)
        seen_positives += positive
        if score >= threshold:
            tp += positive
            fp += negative
    tn, fn = negatives - fp, positives - tp
    values = (
        Fraction(tn + tp, positives + negatives),
        Fraction(tp, tp + fp) if tp + fp else Fraction(0),
        Fraction(tp, positives),
        Fraction(2 * tp, 2 * tp + fp + fn),
        Fraction(ranked_pairs_twice, 2 * positives * negatives),
    )
    return dict(zip(METRICS, values, strict=True)), {"tn": tn, "fp": fp, "fn": fn, "tp": tp}


def aggregate(rows):
    result = []
    for model in MODELS:
        item_rows = [row for row in rows if row["model"] == model]
        for metric in METRICS:
            before = [row[metric] for row in item_rows if row["stage"] == "before"]
            after = [row[metric] for row in item_rows if row["stage"] == "after"]
            result.append({
                "model": model, "metric": metric,
                "before_mean": float(mean(before)), "before_sample_sd": stdev(before),
                "after_mean": float(mean(after)), "after_sample_sd": stdev(after),
                "mean_change": float(mean(after) - mean(before)),
            })
    return result


def compare_baseline(rows, reference):
    expected = {}
    for row in read_rows(reference):
        if row.get("stage", "before") == "before":
            key = row["model"], int(row["fold"])
            require(key not in expected, f"Duplicate reference value for {key}")
            expected[key] = row
    require(set(expected) == {(model, fold) for model in MODELS for fold in FOLDS},
            "The baseline reference must include both models for all five folds")
    for row in rows:
        if row["stage"] == "before":
            key = row["model"], row["fold"]
            for metric, precision in [*((metric, 4) for metric in METRICS), ("threshold", 3)]:
                require(f"{float(row[metric]):.{precision}f}" == f"{float(expected[key][metric]):.{precision}f}",
                        f"Historical baseline mismatch for {key}: {metric}")


def run(args):
    cohort = read_membership(args.membership)
    requested, checksums = validate_exclusions(args.exclude, cohort, args.core_data_root)
    checksums[str(args.membership)] = checksum(args.membership)
    if args.baseline_reference:
        checksums[str(args.baseline_reference)] = checksum(args.baseline_reference)
    all_metrics, all_coverage, all_members, exclusions = [], [], [], []
    for fold in FOLDS:
        members = cohort[fold]["test"]
        targets = requested[fold]
        keep = members - targets.keys()
        data = args.core_data_root / f"abdb_v4/fold_{fold}"
        residue = data / "data_test/all_data_with_SI.csv"
        patches = data / "data_test_processed_step1_with_SI/cnn_testing_patch_3points.txt"
        for path in (residue, patches):
            checksums[str(path)] = checksum(path)
        raw, eligible_keys = read_source_residues(residue)
        patch = patch_counts(patches)
        require({row[0] for row in raw} == set(patch) == members,
                f"Fold {fold} source residue and patch membership does not match the test manifest")

        coverage = {}
        for stage, active in zip(STAGES, (members, keep), strict=True):
            all_members.extend({"fold": fold, "stage": stage, "complex_id": member} for member in sorted(active))
            residue_rows = [row for row in raw if row[0] in active]
            positives = sum(row[1] for row in residue_rows)
            coverage[stage] = {
                "fold": fold, "stage": stage, "test_complexes": len(active),
                "residue_rows": len(residue_rows), "positive_residue_rows": positives,
                "negative_residue_rows": len(residue_rows) - positives,
                "sasa_eligible_rows": sum(row[2] for row in residue_rows),
                "test_patches": sum(patch[member] for member in active),
            }
        for member, partner in sorted(targets.items()):
            exclusions.append({
                "fold": fold, "excluded_complex_id": member, "retained_training_partner": partner,
                "reason": "Byte-identical PDB is present on the same-fold training side",
                "removed_residue_rows": sum(row[0] == member for row in raw),
                "removed_test_patches": patch[member],
            })

        for model, (pattern, score, raw_score) in MODELS.items():
            cache = args.cache_root / pattern.format(fold=fold)
            checksums[str(cache)] = checksum(cache)
            records = read_cache(cache, score, raw_score, eligible_keys)
            retained = [row for row in records if row[0] in keep]
            require({row[0] for row in records} == members and {row[0] for row in retained} == keep,
                    f"{model} fold {fold} prediction cache membership differs from the test manifest")
            original = score_groups(records)
            threshold = recover_threshold(original)
            for stage, rows, groups in zip(STAGES, (records, retained), (original, score_groups(retained)), strict=True):
                values, confusion = metrics(groups, threshold)
                all_metrics.append({
                    "model": model, "fold": fold, "stage": stage, **values,
                    "threshold": threshold, "threshold_source": THRESHOLD_SOURCE, **confusion,
                })
                evaluated = sum(confusion.values())
                eligible = coverage[stage]["sasa_eligible_rows"]
                require(0 < evaluated <= len(rows) <= eligible, f"{model} fold {fold} {stage} coverage mismatch")
                all_coverage.append({
                    "model": model, **coverage[stage], "cached_rows": len(rows), "evaluated_rows": evaluated,
                    "evaluated_positive_rows": confusion["tp"] + confusion["fn"],
                    "evaluated_negative_rows": confusion["tn"] + confusion["fp"],
                    "coverage_of_sasa_eligible_rows": evaluated / eligible,
                })

    if args.baseline_reference:
        compare_baseline(all_metrics, args.baseline_reference)
    require(all(checksum(Path(path)) == digest for path, digest in checksums.items()),
            "An original input changed during reassessment")

    out = args.output_dir
    out.mkdir()
    write_table(out / "fold_metrics.tsv", [{k: float(v) if isinstance(v, Fraction) else v for k, v in row.items()}
                                          for row in all_metrics])
    write_table(out / "five_fold_summary.tsv", aggregate(all_metrics))
    write_table(out / "fold_counts_and_coverage.tsv", all_coverage)
    write_table(out / "test_membership.tsv", all_members)
    write_table(out / "test_exclusions.tsv", exclusions)
    validation = {
        "source_sha256": checksums, "inputs_unchanged": True,
        "archived_baseline_match": True if args.baseline_reference else None,
        "removed_test_instances": len(exclusions),
    }
    (out / "validation.json").write_text(json.dumps(validation, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-root", required=True, type=Path, help="Original project root with both score caches")
    parser.add_argument("--core-data-root", required=True, type=Path, help="Extracted core experiment data directory")
    parser.add_argument("--output-dir", required=True, type=Path, help="New directory for runs and reports")
    parser.add_argument("--membership", type=Path, default=ROOT / "docs/DATA_FOLD_MEMBERSHIP.tsv")
    parser.add_argument("--exclude", action="append", required=True, metavar="FOLD:EXCLUDED:TRAIN_PARTNER")
    parser.add_argument("--baseline-reference", type=Path, help="Optional TSV of archived model and fold results")
    args = parser.parse_args()
    if args.output_dir.exists() or not args.output_dir.parent.is_dir():
        parser.error("--output-dir must be a new directory under an existing parent")
    try:
        run(args)
    except (ValueError, OSError, KeyError) as error:
        parser.exit(1, f"Reassessment failed: {error}\n")


if __name__ == "__main__":
    main()
