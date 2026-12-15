"""Tests for the packaged CTD QC pipeline.

Coverage includes individual checks, existing flag preservation, dual-channel
comparisons, density inversions, and CSV/NetCDF file processing.
"""

from pathlib import Path
import numpy as np
import pandas as pd
import xarray as xr
import pytest
from pandas.testing import assert_series_equal

from EcoFOCIpy.qc.ctd_qc import (
    FLAG_GOOD,
    FLAG_PROBABLY_BAD,
    FLAG_BAD,
    FLAG_INTERPOLATED,
    FLAG_MISSING,
    gross_range_test,
    spike_test,
    stuck_value_test,
    gradient_test,
    difference_test,
    run_ctd_qc,
    process_ctd_file,
)


def test_ctd_qc_is_exposed_from_package():
    """The QC package exposes its CTD module to package-level callers."""
    from EcoFOCIpy import qc

    assert qc.ctd_qc.run_ctd_qc is run_ctd_qc


def test_run_ctd_qc_returns_flagged_copy():
    """The public runner flags data without modifying the input frame."""
    data = pd.DataFrame(
        {
            "depth": [0.0, 1.0, 2.0],
            "temperature_ch1": [5.0, 100.0, 5.1],
        }
    )
    original = data.copy()
    config = {
        "variables": {
            "temperature_ch1": {
                "gross_range": {"min": -2.5, "max": 35.0},
            },
        },
        "difference_tests": [],
        "density_inversion": {"channels": []},
    }

    result = run_ctd_qc(data, config)

    pd.testing.assert_frame_equal(data, original)
    assert result is not data
    assert result["temperature_ch1_QC"].tolist() == [FLAG_GOOD, FLAG_BAD, FLAG_GOOD]


# =====================================================================
# Fixtures
# =====================================================================

@pytest.fixture
def realistic_ctd_df() -> pd.DataFrame:
    """
    Creates a clean, stable 20-meter CTD cast modeled after EcoFOCI dual-channel data,
    including interpolated surface bins (flag 8 at 0-2 m) and missing surface PAR (flag 9).
    """
    n = 20
    depths = np.arange(0, n, dtype=float)
    # Temperature cools smoothly with depth; salinity increases smoothly -> stable density
    temp1 = np.linspace(5.0, 3.5, n)
    temp2 = temp1 + 0.002
    sal1 = np.linspace(32.2, 33.0, n)
    sal2 = sal1 + 0.002
    oxy_c1 = np.linspace(340.0, 300.0, n)
    oxy_c2 = oxy_c1 - 1.5
    oxy_ps1 = np.linspace(105.0, 92.0, n)
    oxy_ps2 = oxy_ps1 - 0.5
    chlor = np.linspace(3.5, 0.5, n)
    turb = np.linspace(1.2, 1.0, n)
    par = np.linspace(150.0, 5.0, n)

    # Simulate surface back-filled values at indices 0..2 (identical values with QC=8)
    for arr in (temp1, temp2, sal1, sal2, oxy_c1, oxy_c2, oxy_ps1, oxy_ps2, chlor, turb):
        arr[:3] = arr[3]

    # Simulate missing PAR at indices 0..2 (NaN with QC=9)
    par[:3] = np.nan

    df = pd.DataFrame({
        "latitude": 54.199,
        "longitude": -166.6998,
        "time": "2026-05-20 09:27:00",
        "depth": depths,
        "chlor_fluorescence": chlor,
        "temperature_ch1": temp1,
        "temperature_ch2": temp2,
        "turbidity": turb,
        "par": par,
        "salinity_ch1": sal1,
        "salinity_ch2": sal2,
        "oxy_percentsat_ch1": oxy_ps1,
        "oxy_conc_ch1": oxy_c1,
        "oxy_percentsat_ch2": oxy_ps2,
        "oxy_conc_ch2": oxy_c2,
    })

    # Add pre-existing QC columns: 8 at 0..2 (9 for PAR), 0 everywhere else
    data_vars = [
        "chlor_fluorescence", "temperature_ch1", "temperature_ch2",
        "turbidity", "par", "salinity_ch1", "salinity_ch2",
        "oxy_percentsat_ch1", "oxy_conc_ch1", "oxy_percentsat_ch2", "oxy_conc_ch2",
    ]
    for v in data_vars:
        qc = np.zeros(n, dtype=float)
        qc[:3] = FLAG_MISSING if v == "par" else FLAG_INTERPOLATED
        df[f"{v}_QC"] = qc

    return df


# =====================================================================
# Unit Tests for Individual QC Tests
# =====================================================================

def test_gross_range_and_sentinel_detection():
    """Catches out-of-bounds values, including -9.99e-29 oxygen sentinels."""
    data = pd.Series([320.0, -9.99e-29, 650.0, 250.0])
    config = {"min": 0.0, "max": 600.0}

    result = gross_range_test(data, config)
    expected = pd.Series([FLAG_GOOD, FLAG_BAD, FLAG_BAD, FLAG_GOOD])
    assert_series_equal(result, expected, check_names=False)


def test_optional_flag_3_support():
    """Verifies Flag 3 (probably bad) works when user defines suspect thresholds."""
    data = pd.Series([10.0, 28.0, 40.0])
    config = {"min": -2.0, "max": 35.0, "suspect_max": 25.0}

    result = gross_range_test(data, config)
    expected = pd.Series([FLAG_GOOD, FLAG_PROBABLY_BAD, FLAG_BAD])
    assert_series_equal(result, expected, check_names=False)


def test_spike_test():
    """Flags an isolated single-point spike."""
    data = pd.Series([4.0, 4.01, 4.02, 6.5, 4.03, 4.04])
    config = {"window": 5, "threshold": 0.5}

    result = spike_test(data, config)
    expected = pd.Series([FLAG_GOOD, FLAG_GOOD, FLAG_GOOD, FLAG_BAD, FLAG_GOOD, FLAG_GOOD])
    assert_series_equal(result, expected, check_names=False)


def test_stuck_value_test_flags_entire_run():
    """Flags all points in a stuck sensor run (e.g., dead PAR sensor at 1e-12)."""
    data = pd.Series([10.0, 1e-12, 1e-12, 1e-12, 1e-12, 5.0])
    config = {"consecutive_limit": 4}

    result = stuck_value_test(data, config)
    expected = pd.Series([FLAG_GOOD, FLAG_BAD, FLAG_BAD, FLAG_BAD, FLAG_BAD, FLAG_GOOD])
    assert_series_equal(result, expected, check_names=False)


def test_gradient_test():
    """Flags sudden jumps exceeding threshold."""
    data = pd.Series([4.2, 4.1, 2.0, 1.95])
    config = {"threshold": 1.5}

    result = gradient_test(data, config)
    expected = pd.Series([FLAG_GOOD, FLAG_GOOD, FLAG_BAD, FLAG_GOOD])
    assert_series_equal(result, expected, check_names=False)


def test_difference_test_healthy_vs_divergent_and_dead_twin():
    """
    Ensures dual-channel difference test:
    - Passes matching channels
    - Flags both channels when both are otherwise valid but disagree > threshold
    - Does NOT flag ch1 when ch2 is already flagged 4 (bad) due to sensor dropout
    """
    s1 = pd.Series([4.20, 4.20, 4.20])
    s2 = pd.Series([4.21, 4.50, -99.0])
    qc1 = pd.Series([FLAG_GOOD, FLAG_GOOD, FLAG_GOOD])
    qc2 = pd.Series([FLAG_GOOD, FLAG_GOOD, FLAG_BAD])  # index 2 already failed gross range

    f1, f2 = difference_test(s1, s2, qc1, qc2, {"threshold": 0.05})

    assert_series_equal(f1, pd.Series([FLAG_GOOD, FLAG_BAD, FLAG_GOOD]), check_names=False)
    assert_series_equal(f2, pd.Series([FLAG_GOOD, FLAG_BAD, FLAG_GOOD]), check_names=False)


# =====================================================================
# Sigma-t & Density Inversion Tests
# =====================================================================

def test_calculate_sigma_t_and_density_inversion(realistic_ctd_df):
    """
    Verifies sigma-t calculation for both channels and checks that a >0.03 kg/m^3
    density inversion is flagged on sigma_t, temperature, and salinity.
    """
    df = realistic_ctd_df.copy()

    # Introduce a strong warm/fresh anomaly at depth index 10 on ch1 only
    # so sigma_t_ch1 drops by well over 0.03 kg/m^3 relative to depth index 9
    df.loc[10, "temperature_ch1"] = df.loc[9, "temperature_ch1"] + 0.4
    df.loc[10, "salinity_ch1"] = df.loc[9, "salinity_ch1"] - 0.2

    result = run_ctd_qc(df)

    # Both sigma-t columns and their QC columns should exist
    assert "sigma_t_ch1" in result.columns
    assert "sigma_t_ch2" in result.columns
    assert "sigma_t_ch1_QC" in result.columns
    assert "sigma_t_ch2_QC" in result.columns

    # Verify inversion magnitude exceeds 0.03 kg/m^3 on ch1
    delta_sigma = result.loc[10, "sigma_t_ch1"] - result.loc[9, "sigma_t_ch1"]
    assert delta_sigma < -0.03

    # Index 10 on ch1 should be flagged 4 (bad)
    assert result.loc[10, "sigma_t_ch1_QC"] == FLAG_BAD
    assert result.loc[10, "temperature_ch1_QC"] == FLAG_BAD
    assert result.loc[10, "salinity_ch1_QC"] == FLAG_BAD

    # Meanwhile ch2 (no anomaly, difference test only sees index 10 ch1 already or flags diff)
    # Check surface interpolated flags (0..2) remain preserved as 8!
    assert (result.loc[0:2, "sigma_t_ch1_QC"] == FLAG_INTERPOLATED).all()
    assert (result.loc[0:2, "temperature_ch1_QC"] == FLAG_INTERPOLATED).all()


# =====================================================================
# Pre-existing Flag Preservation Tests
# =====================================================================

def test_preserves_preexisting_flags_8_9_and_3(realistic_ctd_df):
    """
    Verifies:
    - Pre-existing flag 8 (interpolated surface bins 0..2) stays 8 and does not
      trigger stuck-value flags on neighboring bin 3.
    - Pre-existing flag 9 (missing PAR at 0..2) stays 9.
    - Pre-existing user-assigned flag 3 stays 3 if no bad (4) error occurs.
    - Untested flag 0 rows with good data upgrade to flag 1.
    """
    df = realistic_ctd_df.copy()
    df.loc[6, "turbidity_QC"] = FLAG_PROBABLY_BAD  # Pre-existing flag 3

    result = run_ctd_qc(df)

    # 0..2 remain 8 for temperature, and index 3 (which had the same value backfilled to 0..2) is 1!
    assert list(result.loc[0:3, "temperature_ch1_QC"]) == [8, 8, 8, 1]

    # 0..2 remain 9 for PAR, while valid PAR below is upgraded from 0 -> 1
    assert list(result.loc[0:4, "par_QC"]) == [9, 9, 9, 1, 1]

    # Pre-existing Flag 3 on turbidity at index 6 is preserved
    assert result.loc[6, "turbidity_QC"] == FLAG_PROBABLY_BAD


# =====================================================================
# File I/O Integration Tests (CSV & xarray NetCDF -> CSV Output)
# =====================================================================

def test_process_csv_to_csv(tmp_path: Path, realistic_ctd_df: pd.DataFrame):
    """Tests reading a CSV input file and writing QC output to CSV."""
    in_csv = tmp_path / "cast_input.csv"
    out_csv = tmp_path / "cast_output.csv"
    realistic_ctd_df.to_csv(in_csv, index=False)

    process_ctd_file(in_csv, out_csv)

    assert out_csv.exists()
    reloaded = pd.read_csv(out_csv)
    assert len(reloaded) == len(realistic_ctd_df)
    assert "sigma_t_ch1" in reloaded.columns
    assert "sigma_t_ch2_QC" in reloaded.columns
    assert (reloaded.loc[3:, "temperature_ch1_QC"] == FLAG_GOOD).all()


def test_process_netcdf_via_xarray_to_csv(tmp_path: Path, realistic_ctd_df: pd.DataFrame):
    """
    Tests reading a 4D OceanSITES/EcoFOCI-style NetCDF file (latitude, longitude, time, depth)
    via xarray and exporting the quality-controlled result as a flat CSV file.
    """
    df = realistic_ctd_df.copy()
    depths = df["depth"].to_numpy()
    lat = np.array([54.199])
    lon = np.array([-166.6998])
    time = np.array([np.datetime64("2026-05-20T09:27:00")])

    # Build a 4D xarray Dataset matching DY2603c063_ctd.nc structure
    data_vars = {}
    coord_cols = {"latitude", "longitude", "time", "depth"}
    for col in df.columns:
        if col not in coord_cols:
            arr_4d = df[col].to_numpy().reshape(1, 1, 1, len(depths))
            data_vars[col] = (("latitude", "longitude", "time", "depth"), arr_4d)

    ds = xr.Dataset(
        data_vars=data_vars,
        coords={
            "latitude": lat,
            "longitude": lon,
            "time": time,
            "depth": depths,
        },
        attrs={"CruiseID": "DY2603", "Project": "EcoFOCI"},
    )

    in_nc = tmp_path / "DY2603_test.nc"
    out_csv = tmp_path / "DY2603_test_qcd.csv"
    # Use scipy engine for broad compatibility without requiring external C libraries
    ds.to_netcdf(in_nc, engine="scipy")

    process_ctd_file(in_nc, out_csv)

    assert out_csv.exists()
    reloaded = pd.read_csv(out_csv)
    assert len(reloaded) == len(depths)
    assert "sigma_t_ch1" in reloaded.columns
    assert "sigma_t_ch2" in reloaded.columns
    assert list(reloaded.loc[0:2, "temperature_ch1_QC"]) == [8, 8, 8]
    assert (reloaded.loc[3:, "temperature_ch1_QC"] == FLAG_GOOD).all()