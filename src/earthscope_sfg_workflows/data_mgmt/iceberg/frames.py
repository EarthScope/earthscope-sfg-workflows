"""Conversions between the SFG Iceberg tables and the pipelines' DataFrames.

The catalog stores GNSS-A data in the sfg-tools canonical tables (see the
``sfg`` binary's schema); the processing code works on the column sets it has
always used. This module is the one place that knows both:

=================================  ======================================
Catalog table                      Pipeline frame
=================================  ======================================
``gnssa_community_standard``       shotdata (``GARPOSShotDataFrame``)
``gnss_antenna_positions_ppp``     kinematic positions (PRIDE PPP)
``inspva`` + ``insstdev``          IMU positions
=================================  ======================================

Shotdata times are GPS-scale Unix seconds (UTC + ``LEAP_SECONDS``), as the
SV3 parsers wrote them; catalog times are UTC timestamps. Shotdata positions
are ECEF, as are the catalog's. Catalog-only columns (transducer positions,
``stream_edid``, ...) ride along in the shotdata frame so a refined frame can
be written back without losing them.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pyarrow as pa
import pymap3d
from earthscope_sfg_tools.datamodels.observationdata.constants import LEAP_SECONDS

# gnssa_community_standard column -> shotdata column.
COMMUNITY_TO_SHOTDATA: dict[str, str] = {
    "MT_ID": "transponderID",
    "TravelTime": "tt",
    "aSNR": "snr",
    "dbV": "dbv",
    "acc": "xc",
    "ant_X0": "east0",
    "ant_Y0": "north0",
    "ant_Z0": "up0",
    "ant_sigX0": "east_std0",
    "ant_sigY0": "north_std0",
    "ant_sigZ0": "up_std0",
    "ant_X1": "east1",
    "ant_Y1": "north1",
    "ant_Z1": "up1",
    "ant_sigX1": "east_std1",
    "ant_sigY1": "north_std1",
    "ant_sigZ1": "up_std1",
    "heading0": "head0",
    "pitch0": "pitch0",
    "roll0": "roll0",
    "heading1": "head1",
    "pitch1": "pitch1",
    "roll1": "roll1",
}
SHOTDATA_TO_COMMUNITY = {v: k for k, v in COMMUNITY_TO_SHOTDATA.items()}

_UTC_US = pa.timestamp("us", tz="UTC")
_LEAP = pd.Timedelta(seconds=LEAP_SECONDS)

# The gnssa_community_standard schema (shared by gnssa_l0 and gnssa_l2), in
# table order. ``Sfg.write_table`` needs exactly these columns and types.
COMMUNITY_SCHEMA = pa.schema(
    [
        ("stream_edid", pa.string()),
        ("MT_ID", pa.string()),
        ("TravelTime", pa.float64()),
        ("T_transmit", _UTC_US),
        ("X_transmit", pa.float64()),
        ("Y_transmit", pa.float64()),
        ("Z_transmit", pa.float64()),
        ("T_receive", _UTC_US),
        ("X_receive", pa.float64()),
        ("Y_receive", pa.float64()),
        ("Z_receive", pa.float64()),
        ("TDC_ID", pa.string()),
        ("aSNR", pa.float64()),
        ("acc", pa.int32()),
        ("dbV", pa.float32()),
        ("quality_flag", pa.string()),
        *((f"ant_{a}{e}", pa.float64()) for e in "0" for a in "XYZ"),
        *((f"ant_sig{a}{e}", pa.float64()) for e in "0" for a in "XYZ"),
        *((f"ant_{a}{e}", pa.float64()) for e in "1" for a in "XYZ"),
        *((f"ant_sig{a}{e}", pa.float64()) for e in "1" for a in "XYZ"),
        ("heading0", pa.float64()),
        ("pitch0", pa.float64()),
        ("roll0", pa.float64()),
        ("heading1", pa.float64()),
        ("pitch1", pa.float64()),
        ("roll1", pa.float64()),
    ]
)


def utc_to_gps_seconds(t: pd.Series) -> pd.Series:
    """UTC timestamps -> GPS-scale Unix seconds, the shotdata time convention."""
    return pd.to_datetime(t, utc=True).astype("int64") / 1e6 + LEAP_SECONDS


def gps_seconds_to_utc(s: pd.Series) -> pd.Series:
    """GPS-scale Unix seconds -> UTC timestamps (µs), inverse of :func:`utc_to_gps_seconds`."""
    us = np.rint((pd.to_numeric(s) - LEAP_SECONDS) * 1e6).astype("int64")
    return pd.to_datetime(us, unit="us", utc=True)


def community_to_shotdata(table: pa.Table) -> pd.DataFrame:
    """Rows of ``gnssa_community_standard`` as a shotdata frame.

    Returns an empty frame when *table* has no rows.
    """
    df = table.to_pandas()
    if df.empty:
        return pd.DataFrame()
    df = df.rename(columns=COMMUNITY_TO_SHOTDATA)
    df["pingTime"] = utc_to_gps_seconds(df.pop("T_transmit"))
    df["returnTime"] = utc_to_gps_seconds(df.pop("T_receive"))
    return df.sort_values("pingTime", ignore_index=True)


def shotdata_to_community(df: pd.DataFrame) -> pa.Table:
    """A shotdata frame as ``gnssa_community_standard`` rows.

    Columns the table does not hold (``isUpdated``, ``tat``, ...) are dropped;
    table columns missing from *df* are written as nulls. *df* must carry the
    ``stream_edid`` of the rows it was read from.
    """
    out = df.rename(columns=SHOTDATA_TO_COMMUNITY).copy()
    out["T_transmit"] = gps_seconds_to_utc(out.pop("pingTime"))
    out["T_receive"] = gps_seconds_to_utc(out.pop("returnTime"))
    n = len(out)
    arrays = []
    for field in COMMUNITY_SCHEMA:
        if field.name in out.columns:
            col = out[field.name]
            if pa.types.is_integer(field.type):
                col = col.astype("Int32")
            arrays.append(pa.array(col, type=field.type, from_pandas=True))
        else:
            arrays.append(pa.nulls(n, field.type))
    return pa.Table.from_arrays(arrays, schema=COMMUNITY_SCHEMA)


def ppp_to_kin_position(table: pa.Table) -> pd.DataFrame:
    """Rows of ``gnss_antenna_positions_ppp`` as a kinematic-position frame.

    The frame has the PRIDE-era columns: ``time``, ``east``/``north``/
    ``up`` (the ECEF antenna position, as the refinement code expects),
    ``latitude``/``longitude``/``height``, ``number_of_satellites``,
    ``pdop`` and ``wrms`` [mm].

    ``time`` is the GPS wall clock of the ``.kin`` epochs: ``sfg`` stores
    them unconverted (labelled UTC), which is the scale shotdata uses.
    """
    df = table.to_pandas()
    if df.empty:
        return pd.DataFrame()
    lat, lon, height = pymap3d.ecef2geodetic(df["ant_x"], df["ant_y"], df["ant_z"])
    out = pd.DataFrame(
        {
            "time": pd.to_datetime(df["time"], utc=True),
            "latitude": np.asarray(lat),
            "longitude": np.asarray(lon),
            "height": np.asarray(height),
            "east": df["ant_x"],
            "north": df["ant_y"],
            "up": df["ant_z"],
            "number_of_satellites": df["number_of_satellites"],
            "pdop": df["pdop"],
            "wrms": df["wrms"],
        }
    )
    return out.sort_values("time", ignore_index=True)


def ins_to_imu_position(inspva: pa.Table, insstdev: pa.Table | None) -> pd.DataFrame:
    """INSPVA rows, with INSSTDEV sigmas matched in time, as an IMU-position frame.

    Each INSPVA epoch takes the sigmas of the nearest INSSTDEV epoch within
    one second; sigmas are NaN where there is none.

    ``sfg`` converts INSPVA times to UTC; ``time`` here is shifted back to the
    GPS wall clock (UTC + ``LEAP_SECONDS``) so it lines up with shotdata and
    PPP positions in the refinement.
    """
    pva = inspva.to_pandas()
    if pva.empty:
        return pd.DataFrame()
    out = pd.DataFrame(
        {
            "time": pd.to_datetime(pva["time"], utc=True) + _LEAP,
            "latitude": pva["lat"],
            "longitude": pva["lon"],
            "height": pva["alt"],
            "northVelocity": pva["north"],
            "eastVelocity": pva["east"],
            "upVelocity": pva["up"],
            "roll": pva["roll"],
            "pitch": pva["pitch"],
            "azimuth": pva["heading"],
        }
    ).sort_values("time", ignore_index=True)

    sigma_columns = {
        "lat_sig": "latitude_std",
        "lon_sig": "longitude_std",
        "alt_sig": "height_std",
        "north_sig": "northVelocity_std",
        "east_sig": "eastVelocity_std",
        "up_sig": "upVelocity_std",
        "cov_rr": "roll_std",
        "cov_pp": "pitch_std",
        "cov_hh": "azimuth_std",
    }
    std = insstdev.to_pandas() if insstdev is not None else pd.DataFrame()
    if std.empty:
        for name in sigma_columns.values():
            out[name] = np.nan
        return out
    std = std[["time", *sigma_columns]].rename(columns=sigma_columns)
    std["time"] = pd.to_datetime(std["time"], utc=True) + _LEAP
    std = std.sort_values("time", ignore_index=True)
    return pd.merge_asof(
        out, std, on="time", direction="nearest", tolerance=pd.Timedelta(seconds=1)
    )
