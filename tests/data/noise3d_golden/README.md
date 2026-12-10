# 3-D noise golden vectors (frozen C++ reference)

Committed copies of the authoritative `cases/*.json` produced by the standalone
harness built from the unmodified `optmeas-usb/processing/noise3d_dn.cpp`
(`golden_gen.exe`).  Each file holds `input` (frames / mask / kMap / bMap /
parameters) and `expected` (status, the nine `DELTA_*` scalars, maps and
histograms).

* `mask != 0` means **invalid/blind**.
* `frames` is a flat `T*rows*cols` list; `mask`/maps are flat `rows*cols` lists.
* Error cases (`err_empty_row`, `err_one_valid`) must raise
  `DriftMetricsError`, never return zeros.

`tests/test_drift_metrics.py` replays every case through
`ir_test_runner.drift_metrics.compute_noise3d_dn` and checks all nine scalars at
`1e-9` relative tolerance.  `GOLDEN_SUMMARY.md` is the full-precision table from
the same reference artifact.

Re-run the external harness (outside the repo, read-only):

```
<venv-python> compare_impl.py --impl src/ir_test_runner/drift_metrics.py --func compute_noise3d_dn
```
