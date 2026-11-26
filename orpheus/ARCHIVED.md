# Archived model artifacts (2026-07-21)

The stale v8/v9/v10 fine-tune artifacts (44G: Q4/F16 GGUFs, merged HF
models, LoRA adapters, training_data_v8/v10) were MOVED, not deleted, to:

    /var/mnt/hdd/ignis-archive/orpheus/     (ext4 since the HDD migration)

Why: only v11 is live (Modelfile.ignis) and v7_2's Q4 stays here as the
documented rollback; v8-v10 all lost their A/Bs (see memory /
probe_bare_*_results.csv) and were reproducible-from-scripts dead
weight on the ntfs3 disk — moving them cut the pending ext4 migration
rsync roughly in half (orpheus/ 69G -> 25G).

2026-11-26 (simplification pass): v7_2's Q4 GGUF — the rollback — and
outputs_v8/v9/v10 joined them there, and the v8/v9/v10 pipeline SCRIPTS
were deleted from the tree (recoverable from git at commit 1a32cc3).
`earc_extract.py` stays: the v11 pipeline imports it.

To restore any of it: `mv /var/mnt/hdd/ignis-archive/orpheus/<x> orpheus/`
To roll the voice back to v7_2: restore its GGUF, point Modelfile.ignis's
FROM at it, and `ollama create ignis-orpheus -f Modelfile.ignis`.
