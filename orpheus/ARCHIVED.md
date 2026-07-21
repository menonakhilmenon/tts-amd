# Archived model artifacts (2026-07-21)

The stale v8/v9/v10 fine-tune artifacts (44G: Q4/F16 GGUFs, merged HF
models, LoRA adapters, training_data_v8/v10) were MOVED, not deleted, to:

    /var/mnt/storage/ignis-archive/orpheus/     (nvme0n1p2, ext4)

Why: only v11 is live (Modelfile.ignis) and v7_2's Q4 stays here as the
documented rollback; v8-v10 all lost their A/Bs (see memory /
probe_bare_*_results.csv) and were reproducible-from-scripts dead
weight on the ntfs3 disk — moving them cut the pending ext4 migration
rsync roughly in half (orpheus/ 69G -> 25G).

To restore any of it: `mv /var/mnt/storage/ignis-archive/orpheus/<x> orpheus/`
