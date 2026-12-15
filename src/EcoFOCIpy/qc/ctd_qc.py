"""
ctd_qc.py

Oceanographic CTD Quality Control Utility.
Accepts CSV or NetCDF (.nc) CTD cast files (via xarray), runs automated
single-channel, dual-channel difference, and sigma-t density inversion QC tests,
preserves pre-existing flags (such as 8=interpolated, 9=missing, 3=questionable),
and outputs the quality-controlled dataset as a CSV file.
"""

from pathlib import Path
from typing import Dict, Any, Optional, Tuple, Union
import copy
import numpy as np
import pandas as pd
import xarray as xr
import gsw


# =====================================================================
# QC Flag Definitions (OceanSITES / Argo Convention)
# =====================================================================
FLAG_NO_QC = 0          # No QC performed yet
FLAG_GOOD = 1           # Good data
FLAG_PROBABLY_BAD = 3   # Probably bad / questionable (optional / user-defined)
FLAG_BAD = 4            # Bad data
FLAG_INTERPOLATED = 8   # Interpolated / extrapolated value (e.g., surface soak backfill)
FLAG_MISSING = 9        # Missing value (NaN)

# Flags that should be preserved and excluded from sequential/neighbor QC tests
PRESERVED_NON_OBSERVED_FLAGS = {FLAG_INTERPOLATED, FLAG_MISSING}


# =====================================================================
# Default QC Configuration
# =====================================================================
# You can customize any threshold below or pass a modified dictionary to run_ctd_qc().
# Note on Flag 3 (Probably Bad): Any test sub-dict supports an optional 'flag' key
# (defaults to FLAG_BAD = 4) or 'suspect_min'/'suspect_max'/'suspect_threshold' if
# you decide to enable Flag 3 rules later. Currently left inactive by default.
DEFAULT_QC_CONFIG: Dict[str, Any] = {
    "variables": {
        "temperature_ch1": {
            "gross_range": {"min": -2.5, "max": 35.0},
            "spike": {"window": 5, "threshold": 0.5},
            "stuck_value": {"consecutive_limit": 5},
            "gradient": {"threshold": 1.5},
        },
        "temperature_ch2": {
            "gross_range": {"min": -2.5, "max": 35.0},
            "spike": {"window": 5, "threshold": 0.5},
            "stuck_value": {"consecutive_limit": 5},
            "gradient": {"threshold": 1.5},
        },
        "salinity_ch1": {
            "gross_range": {"min": 0.0, "max": 42.0},
            "spike": {"window": 5, "threshold": 0.3},
            "stuck_value": {"consecutive_limit": 5},
            "gradient": {"threshold": 0.8},
        },
        "salinity_ch2": {
            "gross_range": {"min": 0.0, "max": 42.0},
            "spike": {"window": 5, "threshold": 0.3},
            "stuck_value": {"consecutive_limit": 5},
            "gradient": {"threshold": 0.8},
        },
        "oxy_conc_ch1": {
            # min=0.0 catches negative sentinel artifacts such as -9.99e-29
            "gross_range": {"min": 0.0, "max": 600.0},
            "spike": {"window": 5, "threshold": 50.0},
            "stuck_value": {"consecutive_limit": 5},
            "gradient": {"threshold": 150.0},
        },
        "oxy_conc_ch2": {
            "gross_range": {"min": 0.0, "max": 600.0},
            "spike": {"window": 5, "threshold": 50.0},
            "stuck_value": {"consecutive_limit": 5},
            "gradient": {"threshold": 150.0},
        },
        "oxy_percentsat_ch1": {
            "gross_range": {"min": 0.0, "max": 160.0},
            "spike": {"window": 5, "threshold": 15.0},
            "stuck_value": {"consecutive_limit": 5},
            "gradient": {"threshold": 50.0},
        },
        "oxy_percentsat_ch2": {
            "gross_range": {"min": 0.0, "max": 160.0},
            "spike": {"window": 5, "threshold": 15.0},
            "stuck_value": {"consecutive_limit": 5},
            "gradient": {"threshold": 50.0},
        },
        "chlor_fluorescence": {
            # Slight negative baseline noise (-0.05) is normal for fluorometers
            "gross_range": {"min": -0.05, "max": 50.0},
            "spike": {"window": 5, "threshold": 5.0},
            "stuck_value": {"consecutive_limit": 8},
            "gradient": {"threshold": 10.0},
        },
        "turbidity": {
            "gross_range": {"min": 0.0, "max": 50.0},
            "spike": {"window": 5, "threshold": 5.0},
            "stuck_value": {"consecutive_limit": 8},
            "gradient": {"threshold": 10.0},
        },
        "par": {
            "gross_range": {"min": 0.0, "max": 5000.0},
            "spike": {"window": 5, "threshold": 500.0},
            # Catches constant dead-channel values (e.g., 1e-12 across entire cast)
            "stuck_value": {"consecutive_limit": 10},
            "gradient": {"threshold": 1500.0},
        },
    },
    "difference_tests": [
        {
            "var1": "temperature_ch1",
            "var2": "temperature_ch2",
            "threshold": 0.05,  # deg C
        },
        {
            "var1": "salinity_ch1",
            "var2": "salinity_ch2",
            "threshold": 0.05,  # PSU
        },
        {
            "var1": "oxy_conc_ch1",
            "var2": "oxy_conc_ch2",
            "threshold": 15.0,  # micromole/kg
        },
        {
            "var1": "oxy_percentsat_ch1",
            "var2": "oxy_percentsat_ch2",
            "threshold": 5.0,   # percent
        },
    ],
    "density_inversion": {
        # Flag inversions where sigma-t decreases by more than 0.03 kg/m^3 with depth
        "threshold": -0.03,
        "channels": [
            {
                "temp": "temperature_ch1",
                "sal": "salinity_ch1",
                "sigma_t": "sigma_t_ch1",
            },
            {
                "temp": "temperature_ch2",
                "sal": "salinity_ch2",
                "sigma_t": "sigma_t_ch2",
            },
        ],
    },
}


# =====================================================================
# 1. File Loading (CSV & NetCDF via xarray)
# =====================================================================

def load_ctd_data(filepath: Union[str, Path]) -> pd.DataFrame:
    """
    Loads CTD profile data from either a CSV (.csv) or NetCDF (.nc) file
    into a standardized pandas DataFrame.

    Uses xarray for NetCDF files and flattens multi-dimensional coordinates
    (e.g., latitude, longitude, time, depth) into columns matching the CSV layout.

    Args:
        filepath: Path to the input .csv or .nc file.

    Returns:
        pd.DataFrame: Tabular CTD dataset sorted by depth (or pressure).
    """
    path = Path(filepath)
    if not path.exists():
        raise FileNotFoundError(f"Input file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".csv":
        df = pd.read_csv(path)
    elif suffix in {".nc", ".nc4", ".cdf", ".netcdf"}:
        with xr.open_dataset(path) as ds:
            df = ds.to_dataframe().reset_index()

        # Order coordinate columns first to match standard EcoFOCI CSV layout
        coord_order = [c for c in ["latitude", "longitude", "time", "depth", "pressure"] if c in df.columns]
        other_cols = [c for c in df.columns if c not in coord_order]
        df = df[coord_order + other_cols]
    else:
        raise ValueError(f"Unsupported file extension '{suffix}'. Expected .csv or .nc.")

    return df


# =====================================================================
# 2. Helper Functions for Flag Merging
# =====================================================================

def _combine_flags(existing_qc: pd.Series, new_flags: pd.Series) -> pd.Series:
    """
    Combines existing QC flags with newly computed test flags while obeying
    flag preservation rules:
      - Pre-existing 8 (interpolated), 9 (missing), or 3 (user-set questionable)
        are preserved unless a worse observation flag (4) applies to a non-8/9 row.
      - Rows with 8 or 9 are never overwritten.
      - Rows with 0 (untested) become 1 (good), 3 (questionable), or 4 (bad).
    """
    combined = existing_qc.copy()

    # Identify rows eligible to be updated (not 8 and not 9)
    updatable = ~existing_qc.isin(PRESERVED_NON_OBSERVED_FLAGS)

    # Upgrade 0 -> 1 first for updatable rows, then take maximum against new_flags
    # (Notice: 1 < 3 < 4, so np.maximum naturally prioritizes 4 over 3 over 1!)
    base_flags = combined[updatable].replace(FLAG_NO_QC, FLAG_GOOD)
    combined.loc[updatable] = np.maximum(base_flags, new_flags.loc[updatable])

    return combined.astype(int)


# =====================================================================
# 3. Single-Variable QC Test Functions
# =====================================================================

def gross_range_test(data: pd.Series, config: Dict[str, Any]) -> pd.Series:
    """
    Flags values outside physically plausible [min, max] limits.
    Supports optional 'suspect_min' / 'suspect_max' for Flag 3 if user-defined.
    """
    flags = pd.Series(FLAG_GOOD, index=data.index, dtype=int)
    fail_flag = config.get("flag", FLAG_BAD)

    # Optional user-determined Flag 3 (suspect range)
    if "suspect_min" in config:
        flags[data < config["suspect_min"]] = FLAG_PROBABLY_BAD
    if "suspect_max" in config:
        flags[data > config["suspect_max"]] = FLAG_PROBABLY_BAD

    # Hard range limits (Flag 4 by default)
    if "min" in config:
        flags[data < config["min"]] = fail_flag
    if "max" in config:
        flags[data > config["max"]] = fail_flag

    return flags


def spike_test(data: pd.Series, config: Dict[str, Any]) -> pd.Series:
    """
    Flags single-point spikes using the absolute difference from a centered rolling median.
    """
    flags = pd.Series(FLAG_GOOD, index=data.index, dtype=int)
    window = config.get("window", 5)
    fail_flag = config.get("flag", FLAG_BAD)

    rolling_med = data.rolling(window=window, center=True, min_periods=3).median()
    median_diff = (data - rolling_med).abs()

    if "suspect_threshold" in config:
        flags[median_diff > config["suspect_threshold"]] = FLAG_PROBABLY_BAD

    flags[median_diff > config["threshold"]] = fail_flag
    return flags


def stuck_value_test(data: pd.Series, config: Dict[str, Any]) -> pd.Series:
    """
    Flags sequences where a sensor reports the exact same value for
    `consecutive_limit` or more consecutive measurements.
    Marks ALL points belonging to the stuck sequence.
    """
    flags = pd.Series(FLAG_GOOD, index=data.index, dtype=int)
    limit = config["consecutive_limit"]
    fail_flag = config.get("flag", FLAG_BAD)

    if limit < 2 or data.dropna().empty:
        return flags

    # Identify consecutive runs of identical non-NaN values
    # A new group starts whenever the value changes or is NaN
    changed = (data != data.shift()) | data.isna()
    run_id = changed.cumsum()

    # Count size of each run (ignoring NaNs)
    run_lengths = data.groupby(run_id).transform("count")
    is_stuck = (~data.isna()) & (run_lengths >= limit)

    flags[is_stuck] = fail_flag
    return flags


def gradient_test(data: pd.Series, config: Dict[str, Any]) -> pd.Series:
    """
    Flags excessive jumps between consecutive valid measurements.
    """
    flags = pd.Series(FLAG_GOOD, index=data.index, dtype=int)
    fail_flag = config.get("flag", FLAG_BAD)

    gradient = data.diff().abs()

    if "suspect_threshold" in config:
        flags[gradient > config["suspect_threshold"]] = FLAG_PROBABLY_BAD

    flags[gradient > config["threshold"]] = fail_flag
    return flags


# =====================================================================
# 4. Dual-Channel Difference Test
# =====================================================================

def difference_test(
    series1: pd.Series,
    series2: pd.Series,
    qc1: pd.Series,
    qc2: pd.Series,
    config: Dict[str, Any],
) -> Tuple[pd.Series, pd.Series]:
    """
    Compares primary (ch1) and secondary (ch2) sensors.
    Only compares rows where BOTH channels are currently valid observations
    (i.e. neither is NaN, 4=bad, 8=interpolated, or 9=missing), preventing a
    single dead/sentinel channel from flagging a healthy paired channel.

    Returns:
        Tuple[pd.Series, pd.Series]: Additional QC flags for (var1, var2).
    """
    flags1 = pd.Series(FLAG_GOOD, index=series1.index, dtype=int)
    flags2 = pd.Series(FLAG_GOOD, index=series2.index, dtype=int)
    fail_flag = config.get("flag", FLAG_BAD)

    excluded = {FLAG_BAD, FLAG_INTERPOLATED, FLAG_MISSING}
    valid_pair = (
        (~series1.isna())
        & (~series2.isna())
        & (~qc1.isin(excluded))
        & (~qc2.isin(excluded))
    )

    diff = (series1 - series2).abs()

    if "suspect_threshold" in config:
        suspect = valid_pair & (diff > config["suspect_threshold"])
        flags1[suspect] = FLAG_PROBABLY_BAD
        flags2[suspect] = FLAG_PROBABLY_BAD

    bad = valid_pair & (diff > config["threshold"])
    flags1[bad] = fail_flag
    flags2[bad] = fail_flag

    return flags1, flags2


# =====================================================================
# 5. Sigma-t Calculation & Density Inversion Test
# =====================================================================

def calculate_sigma_t(
    df: pd.DataFrame,
    temp_col: str,
    sal_col: str,
) -> pd.Series:
    """
    Calculates potential density anomaly sigma-t (sigma_0, in kg/m^3) using TEOS-10 (gsw).
    Derives sea pressure from 'pressure' if available, or from 'depth' and 'latitude'.
    """
    if "pressure" in df.columns:
        pressure = df["pressure"].to_numpy(dtype=float)
    elif "depth" in df.columns:
        lat_for_p = df["latitude"].to_numpy(dtype=float) if "latitude" in df.columns else 0.0
        # gsw.p_from_z expects height z (negative downward in meters)
        pressure = gsw.p_from_z(-df["depth"].to_numpy(dtype=float), lat_for_p)
    else:
        raise KeyError("DataFrame must contain either 'depth' or 'pressure' to compute sigma-t.")

    lon = df["longitude"].to_numpy(dtype=float) if "longitude" in df.columns else 0.0
    lat = df["latitude"].to_numpy(dtype=float) if "latitude" in df.columns else 0.0

    sp = df[sal_col].to_numpy(dtype=float)
    t = df[temp_col].to_numpy(dtype=float)

    sa = gsw.SA_from_SP(sp, pressure, lon, lat)
    ct = gsw.CT_from_t(sa, t, pressure)
    sigma0 = gsw.sigma0(sa, ct)

    return pd.Series(sigma0, index=df.index, name=f"sigma_t")


def density_inversion_test(
    df: pd.DataFrame,
    sigma_col: str,
    sigma_qc: pd.Series,
    config: Dict[str, Any],
) -> pd.Series:
    """
    Checks for water-column density inversions where sigma-t decreases with depth
    by more than the configured threshold (e.g., -0.03 kg/m^3).
    Only evaluates rows where sigma-t is valid (not bad, interpolated, or missing).
    """
    flags = pd.Series(FLAG_GOOD, index=df.index, dtype=int)
    raw_threshold = config.get("threshold", -0.03)
    # Accept either 0.03 or -0.03 in config to represent a -0.03 kg/m^3 inversion
    threshold = -abs(raw_threshold)
    fail_flag = config.get("flag", FLAG_BAD)

    vert_col = "depth" if "depth" in df.columns else "pressure"
    excluded = {FLAG_BAD, FLAG_INTERPOLATED, FLAG_MISSING}
    valid_mask = (~df[sigma_col].isna()) & (~sigma_qc.isin(excluded))

    # Sort valid points by depth/pressure so .diff() always checks downward stability
    valid_df = df.loc[valid_mask, [vert_col, sigma_col]].sort_values(vert_col)
    sigma_diff = valid_df[sigma_col].diff()

    if "suspect_threshold" in config:
        suspect_thresh = -abs(config["suspect_threshold"])
        suspect_idx = sigma_diff.index[sigma_diff < suspect_thresh]
        flags.loc[suspect_idx] = FLAG_PROBABLY_BAD

    inversion_idx = sigma_diff.index[sigma_diff < threshold]
    flags.loc[inversion_idx] = fail_flag

    return flags


# =====================================================================
# 6. Main QC Orchestrator & CSV File Processor
# =====================================================================

def run_ctd_qc(
    df: pd.DataFrame,
    config: Optional[Dict[str, Any]] = None,
) -> pd.DataFrame:
    """
    Runs the complete CTD quality control pipeline on a DataFrame:
      1. Initializes or preserves pre-existing *_QC columns (flags 8, 9, 3, etc.).
      2. Runs single-variable tests (gross range, spike, stuck value, gradient)
         across all configured variables while excluding pre-flagged 8/9 rows.
      3. Runs dual-sensor difference tests (ch1 vs ch2).
      4. Computes sigma_t_ch1 and sigma_t_ch2, creates their *_QC columns,
         and flags density inversions exceeding 0.03 kg/m^3.

    Args:
        df: Input CTD DataFrame.
        config: Optional QC configuration dict (defaults to DEFAULT_QC_CONFIG).

    Returns:
        pd.DataFrame: Copy of DataFrame with sigma-t columns and updated *_QC flags.
    """
    if config is None:
        config = copy.deepcopy(DEFAULT_QC_CONFIG)

    df_qc = df.copy()

    single_tests = {
        "gross_range": gross_range_test,
        "spike": spike_test,
        "stuck_value": stuck_value_test,
        "gradient": gradient_test,
    }

    # --- Step 1 & 2: Single-Variable QC ---
    for var_name, var_tests in config.get("variables", {}).items():
        if var_name not in df_qc.columns:
            continue

        qc_col = f"{var_name}_QC"
        if qc_col in df_qc.columns:
            existing_qc = df_qc[qc_col].fillna(FLAG_NO_QC).astype(int)
        else:
            existing_qc = pd.Series(FLAG_NO_QC, index=df_qc.index, dtype=int)

        # Ensure any NaN data values are flagged as 9 (Missing)
        existing_qc.loc[df_qc[var_name].isna()] = FLAG_MISSING
        df_qc[qc_col] = existing_qc

        # Mask out pre-existing non-observed rows (8=interpolated, 9=missing)
        # so surface back-fills don't distort stuck-value, spike, or gradient checks
        clean_series = df_qc[var_name].where(~existing_qc.isin(PRESERVED_NON_OBSERVED_FLAGS))

        # Run Gross Range first so extreme sentinels (e.g. -9.99e-29) can be masked
        # before neighbor-dependent tests (spike, gradient, stuck_value) run
        if "gross_range" in var_tests:
            gr_flags = gross_range_test(clean_series, var_tests["gross_range"])
            df_qc[qc_col] = _combine_flags(df_qc[qc_col], gr_flags)
            # Mask gross-range failures (e.g. -9.99e-29 dropouts) from neighbor tests
            clean_series = clean_series.where(df_qc[qc_col] != FLAG_BAD)

        for test_name in ("stuck_value", "spike", "gradient"):
            if test_name in var_tests:
                test_flags = single_tests[test_name](clean_series, var_tests[test_name])
                df_qc[qc_col] = _combine_flags(df_qc[qc_col], test_flags)

        # Even if no tests were configured for a variable, upgrade remaining 0 -> 1
        df_qc[qc_col] = _combine_flags(
            df_qc[qc_col],
            pd.Series(FLAG_GOOD, index=df_qc.index, dtype=int),
        )

    # --- Step 3: Dual-Channel Difference Tests ---
    for diff_cfg in config.get("difference_tests", []):
        v1, v2 = diff_cfg["var1"], diff_cfg["var2"]
        qc1, qc2 = f"{v1}_QC", f"{v2}_QC"
        if v1 in df_qc.columns and v2 in df_qc.columns:
            f1, f2 = difference_test(df_qc[v1], df_qc[v2], df_qc[qc1], df_qc[qc2], diff_cfg)
            df_qc[qc1] = _combine_flags(df_qc[qc1], f1)
            df_qc[qc2] = _combine_flags(df_qc[qc2], f2)

    # --- Step 4: Sigma-t Calculation & Density Inversion Tests ---
    inv_cfg = config.get("density_inversion", {})
    for ch in inv_cfg.get("channels", []):
        t_col = ch["temp"]
        s_col = ch["sal"]
        sig_col = ch["sigma_t"]
        sig_qc_col = f"{sig_col}_QC"

        if t_col not in df_qc.columns or s_col not in df_qc.columns:
            continue

        # Calculate sigma-t (kg/m^3)
        df_qc[sig_col] = calculate_sigma_t(df_qc, t_col, s_col)

        # Derive initial sigma-t QC from constituent T and S QC flags:
        # - If either is 9 (missing) or sigma-t is NaN -> 9
        # - Else if either is 4 (bad) -> 4 (and mask sigma-t to NaN? We keep value, flag 4)
        # - Else if either is 8 (interpolated) -> 8
        # - Else max(T_QC, S_QC) (e.g. 3 if suspect, 1 if both good)
        t_qc = df_qc[f"{t_col}_QC"]
        s_qc = df_qc[f"{s_col}_QC"]

        sig_qc = np.maximum(t_qc, s_qc)
        # Careful: flag 8 > flag 4 numerically, so if one sensor is 4 (bad) and
        # the other is 8 (interpolated), bad (4) must take precedence over 8,
        # while missing (9) always takes top precedence.
        either_missing = (t_qc == FLAG_MISSING) | (s_qc == FLAG_MISSING) | df_qc[sig_col].isna()
        either_bad = (t_qc == FLAG_BAD) | (s_qc == FLAG_BAD)
        either_interp = (t_qc == FLAG_INTERPOLATED) | (s_qc == FLAG_INTERPOLATED)

        sig_qc = pd.Series( np.maximum(t_qc, s_qc), index=df_qc.index, dtype=int)
        sig_qc.loc[either_interp] = FLAG_INTERPOLATED
        sig_qc.loc[either_bad] = FLAG_BAD
        sig_qc.loc[either_missing] = FLAG_MISSING

        # Run density inversion check (0.03 kg/m^3)
        inv_flags = density_inversion_test(df_qc, sig_col, sig_qc, inv_cfg)

        # Apply inversion flags to sigma-t QC as well as that channel's T and S QC
        df_qc[sig_qc_col] = _combine_flags(sig_qc, inv_flags)
        df_qc[f"{t_col}_QC"] = _combine_flags(df_qc[f"{t_col}_QC"], inv_flags)
        df_qc[f"{s_col}_QC"] = _combine_flags(df_qc[f"{s_col}_QC"], inv_flags)

    return df_qc


def process_ctd_file(
    input_path: Union[str, Path],
    output_csv_path: Optional[Union[str, Path]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> pd.DataFrame:
    """
    End-to-end entry point: reads a CSV or NetCDF CTD file, runs all QC checks
    and sigma-t calculations, and writes the result to a CSV file.

    Args:
        input_path: Path to input .csv or .nc file.
        output_csv_path: Destination .csv path. If omitted, saves alongside
                         input_path as '<stem>_qcd.csv'.
        config: Optional custom QC config dictionary.

    Returns:
        pd.DataFrame: The quality-controlled DataFrame written to disk.
    """
    in_path = Path(input_path)
    if output_csv_path is None:
        out_path = in_path.with_name(f"{in_path.stem}_qcd.csv")
    else:
        out_path = Path(output_csv_path)

    df = load_ctd_data(in_path)
    df_qcd = run_ctd_qc(df, config=config)
    df_qcd.to_csv(out_path, index=False)

    return df_qcd


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Run Quality Control on Oceanographic CTD data (CSV or NetCDF) and export CSV."
    )
    parser.add_argument("input_file", help="Path to input .csv or .nc CTD file")
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Path to output .csv file (default: <input_stem>_qcd.csv)",
    )
    args = parser.parse_args()

    result = process_ctd_file(args.input_file, args.output)
    out_file = args.output or Path(args.input_file).with_name(f"{Path(args.input_file).stem}_qcd.csv")
    print(f"QC complete! Wrote {len(result)} rows to {out_file}")