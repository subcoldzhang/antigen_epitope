# Reassess the Table 2 outer test folds

[The reassessment script](../tools/reassess_outer_test.py) computes residue-level metrics from the original fold-specific CNN and PLM score caches. It verifies the original outer-test membership and filters complete complexes within the specified folds. It runs without a model runtime and leaves the original inputs untouched.

## Inputs

- Python 3.11 or later. The script uses the standard library.
- The extracted core data under a separate directory. It supplies the original residue and patch tables and the PDB files used to verify that excluded complexes and their retained partners are byte-identical. [Core data download](DATA.md)
- The original research project directory with five CNN caches at `abdb_v4/combined_results/data_<fold>_combined_pred.csv` and five PLM caches at `abdb_new_method/combined_results/fold_<fold>_final_combined.csv`. These files are separate from the core release. Supply the original Table 2 caches, with CNN scores in `pred` and PLM scores in `Normalized_Predicted_Status` together with `Predicted_Status`.
- The versioned outer membership in [DATA_FOLD_MEMBERSHIP.tsv](DATA_FOLD_MEMBERSHIP.tsv). The script checks the same-fold training partner against this inventory or against the original positive training patch list if the corresponding training directory is absent from the inventory.

## Run

From the repository root, set `TABLE2_CACHE_ROOT` to the original research project directory and `CORE_DATA_ROOT` to the extracted core data directory. Set `FOLD`, `EXCLUDED_COMPLEX` and `TRAINING_PARTNER` for one confirmed duplicate instance. Use a new output directory under an existing parent.

```sh
python3 tools/reassess_outer_test.py \
  --cache-root "$TABLE2_CACHE_ROOT" \
  --core-data-root "$CORE_DATA_ROOT" \
  --output-dir ../table2-reassessment \
  --exclude "$FOLD:$EXCLUDED_COMPLEX:$TRAINING_PARTNER"
```

Repeat `--exclude` for each confirmed test instance. Each value contains a fold, an excluded complex ID and the retained training partner. Complete complex IDs include the instance number. The original residue predictions keep their normalization and coverage. The script pools residues within each fold, computes ROC-AUC from continuous scores and reports the arithmetic mean and sample standard deviation across all five folds. It recovers the historical Youden J threshold from the original test labels and holds that threshold fixed after exclusions. A unique finite maximum is required.

To require agreement with independently archived fold values, pass `--baseline-reference` with a TSV containing `model`, `fold`, `accuracy`, `precision`, `recall`, `f1`, `roc_auc` and `threshold`. Model labels are `CNN model` and `PLM`. If a `stage` column is present, only `before` rows are used. The check uses four decimal places for metrics and three for thresholds. Supply an independently archived reference when using the outputs to update Table 2.

The output directory contains before and after fold metrics and confusion matrices, five-fold summaries, membership and exclusion lists, original residue and patch counts, and score coverage relative to all original SASA-eligible residue rows. It also records SHA-256 hashes for the source files it reads. Leave the raw caches, checkpoints and generated results in the research workspace.
