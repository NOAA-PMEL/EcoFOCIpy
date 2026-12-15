# CTD QC Test Coverage

The CTD cast QC tests are in
[`qc/test_ctd_qc.py`](qc/test_ctd_qc.py). Run them from the
repository root with:

```bash
python -m pytest tests/qc/test_ctd_qc.py -v
```

The suite covers the individual QC checks, preservation of existing flags,
dual-channel comparisons, sigma-t density inversion handling, and CSV/NetCDF
input with CSV output, plus the package-level API.
