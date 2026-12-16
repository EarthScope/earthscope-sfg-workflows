"""One campaign's GNSS-A datasets in the SFG Iceberg catalog.

:class:`CampaignTables` is what the pipelines hold in place of the old
per-station TileDB arrays. Raw files go in through ``sfg ingest``; the
pipelines then read and write the datasets as the DataFrames they already
use (see :mod:`.frames`)::

    tables = CampaignTables(local_catalog(root / "Iceberg"), scope)
    tables.ingest_raw(dfop00_paths)                 # -> shotdata_pre (+ L0 logs)
    df = tables.shotdata_pre.read_df(start=day)     # shotdata frame
    tables.shotdata.write_df(refined_df)            # -> gnssa_l2

Which rows belong to which dataset:

================  ===============================  ==========================
Dataset           Table                            Rows
================  ===============================  ==========================
``shotdata_pre``  gnssa_l0.gnssa_community_standard  ``shot_source`` stream
``shotdata``      gnssa_l2.gnssa_community_standard  ``shot_source`` stream
``kin_position``  gnssa_l1.gnss_antenna_positions_ppp  PPP of ``gnss_source``
``imu_position``  gnssa_l0.inspva + insstdev       ``ins_source`` streams
================  ===============================  ==========================

``shot_source`` is the SV3 file type the shots were parsed from: ``DFOP00``
for the SV3 pipeline, ``QCPIN`` for the QC pipeline, so both live in the same
tables without mixing.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
from earthscope_sfg_tools.sfg import QcOptions, Result, RinexMetadata, Scope, Sfg, SfgError

from earthscope_sfg_workflows.logging import ProcessLogger as logger

from ..model import SFGScope
from . import frames
from .catalog import SFGCatalog

L0 = "gnssa_l0"
L1 = "gnssa_l1"
L2 = "gnssa_l2"

COMMUNITY_STANDARD = "gnssa_community_standard"
PPP = "gnss_antenna_positions_ppp"
GNSS_OBSERVATIONS = "gnss_observations"

TimeLike = dt.datetime | dt.date | np.datetime64 | pd.Timestamp


def _utc(t: TimeLike) -> dt.datetime:
    """*t* as an aware UTC datetime; a bare date is its midnight."""
    ts = pd.Timestamp(t)
    return (ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")).to_pydatetime()


def _window(start: TimeLike, end: TimeLike | None) -> tuple[dt.datetime, dt.datetime]:
    """``[start, end)``; without *end*, the day from *start* (the TileDB convention)."""
    s = _utc(start)
    return s, (_utc(end) if end is not None else s + dt.timedelta(days=1))


def _from_source(table: pa.Table, source: str | None) -> pa.Table:
    """Rows of *table* whose ``stream_edid`` names the file type or stream *source*.

    A Level 0 stream EDID is ``net.sta.camp.FILE_TYPE.LOG_SOURCE``; a product's
    is ``net.sta.camp.PRODUCT.FILE_TYPE.LOG_SOURCE``. *source* is matched as
    whole dotted parts, e.g. ``"DFOP00"`` or ``"NOV770.RANGECMPB"``.
    """
    if source is None or table.num_rows == 0 or "stream_edid" not in table.column_names:
        return table
    edids = table["stream_edid"].to_pandas()
    keep = (edids + ".").str.contains("." + source + ".", regex=False)
    return table.filter(pa.array(keep.to_numpy()))


class _Dataset:
    """Rows of one catalog table for one campaign, optionally one source."""

    def __init__(
        self,
        client: Sfg,
        scope: Scope,
        table: str,
        database: str,
        time_column: str,
        source: str | None,
    ) -> None:
        self._client = client
        self._scope = scope
        self.table = table
        self.database = database
        self._time_column = time_column
        self.source = source

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._scope} {self.database}.{self.table} source={self.source})"

    def _read(
        self,
        start: TimeLike | None = None,
        end: TimeLike | None = None,
        columns: Sequence[str] | None = None,
    ) -> pa.Table:
        window = {} if start is None else dict(zip(("start", "end"), _window(start, end)))
        if columns is not None and "stream_edid" not in columns:
            columns = ["stream_edid", *columns]
        try:
            table = self._client.read_table(
                self._scope, self.table, database=self.database, columns=columns, **window
            )
        except SfgError as e:
            # The table does not exist until something is written to it.
            logger.debug(f"No rows read from {self!r}: {e}")
            return pa.table({})
        return _from_source(table, self.source)

    def get_unique_dates(self) -> np.ndarray:
        """The UTC days (``datetime64[D]``) that have rows, ascending."""
        times = self._read(columns=[self._time_column])
        if times.num_rows == 0:
            return np.array([], dtype="datetime64[D]")
        days = pd.to_datetime(times[self._time_column].to_pandas(), utc=True).dt.tz_localize(None)
        return np.unique(days.to_numpy().astype("datetime64[D]"))


class ShotDataTable(_Dataset):
    """GNSS-A shots (``gnssa_community_standard``) as shotdata frames."""

    def __init__(self, client: Sfg, scope: Scope, database: str, source: str) -> None:
        super().__init__(client, scope, COMMUNITY_STANDARD, database, "T_transmit", source)

    def read_df(self, start: TimeLike, end: TimeLike | None = None) -> pd.DataFrame:
        """Shots transmitted in ``[start, end)`` (or the day from *start*)."""
        return frames.community_to_shotdata(self._read(start, end))

    def write_df(self, df: pd.DataFrame, validate: bool = False) -> None:
        """Write *df* (shotdata read from this campaign, e.g. after refinement).

        ``sfg`` replaces the table's rows of each stream over the rows' span,
        so writing the same shots again replaces them.
        """
        if df is None or df.empty:
            return
        if "stream_edid" not in df.columns:
            # Shots that lost their stream on the way (e.g. rebuilt frames) are
            # the campaign's acoustic stream of this source.
            df = df.assign(
                stream_edid=f"{self._scope.network}.{self._scope.station}.{self._scope.campaign}.{self.source}.INTG-RPLY"
            )
        result = self._client.write_table(
            frames.shotdata_to_community(df), self._scope, self.table, database=self.database
        )
        _log_result(f"write {self.database}.{self.table}", result)


class KinPositionTable(_Dataset):
    """PRIDE PPP antenna positions (``gnss_antenna_positions_ppp``) as kin frames."""

    def __init__(self, client: Sfg, scope: Scope, source: str | None) -> None:
        super().__init__(client, scope, PPP, L1, "time", source)

    def read_df(self, start: TimeLike, end: TimeLike | None = None) -> pd.DataFrame:
        """Positions in ``[start, end)`` (or the day from *start*)."""
        return frames.ppp_to_kin_position(self._read(start, end))


class IMUPositionTable(_Dataset):
    """NovAtel INSPVA with INSSTDEV sigmas as IMU-position frames."""

    def __init__(self, client: Sfg, scope: Scope, source: str) -> None:
        super().__init__(client, scope, "inspva", L0, "time", source)
        self._stdev = _Dataset(client, scope, "insstdev", L0, "time", source)

    def read_df(self, start: TimeLike, end: TimeLike | None = None) -> pd.DataFrame:
        """IMU positions in ``[start, end)`` (or the day from *start*)."""
        return frames.ins_to_imu_position(self._read(start, end), self._stdev._read(start, end))


class CampaignTables:
    """The catalog datasets of one campaign.

    Parameters
    ----------
    catalog : SFGCatalog
        The SFG catalog.
    scope : SFGScope
        Network, station and campaign.
    shot_source : str, optional
        SV3 file type the GNSS-A shots come from: ``"DFOP00"`` (default) or
        ``"QCPIN"``.
    gnss_source : str or None, optional
        ``gnss_observations`` stream (``FILE_TYPE.LOG_SOURCE``) that RINEX and
        PPP positions are made from; ``None`` picks the campaign's NOV770
        stream for DFOP00 shots and its QCPIN stream for QCPIN shots.
    ins_source : str, optional
        File type of the INSPVA/INSSTDEV rows used as IMU positions.
    """

    def __init__(
        self,
        catalog: SFGCatalog,
        scope: SFGScope,
        *,
        shot_source: str = "DFOP00",
        gnss_source: str | None = None,
        ins_source: str = "NOV000",
    ) -> None:
        if scope.campaign is None:
            raise ValueError("CampaignTables needs a campaign scope")
        self.catalog = catalog
        self.client = catalog.client
        self.scope = Scope(scope.network, scope.station, scope.campaign)
        self.shot_source = shot_source
        self._gnss_source = gnss_source
        self.shotdata_pre = ShotDataTable(self.client, self.scope, L0, shot_source)
        self.shotdata = ShotDataTable(self.client, self.scope, L2, shot_source)
        self.imu_position = IMUPositionTable(self.client, self.scope, ins_source)

    def __repr__(self) -> str:
        return f"CampaignTables({self.scope}, shots={self.shot_source}, gnss={self._gnss_source})"

    @property
    def kin_position(self) -> KinPositionTable:
        """PPP positions made from :attr:`gnss_source`."""
        return KinPositionTable(self.client, self.scope, self.gnss_source)

    # ------------------------------------------------------------------
    # GNSS streams, from partition metadata (no rows read)
    # ------------------------------------------------------------------

    def _gnss_partitions(self) -> pd.DataFrame:
        parts = self.catalog.partitions(L0, GNSS_OBSERVATIONS)
        if parts.num_rows == 0:
            return pd.DataFrame(columns=["stream", "day"])
        rows = pd.DataFrame(parts["partition"].to_pylist())
        prefix = f"{self.scope.network}.{self.scope.station}.{self.scope.campaign}."
        rows = rows[rows["stream_edid"].str.startswith(prefix)]
        return pd.DataFrame(
            {"stream": rows["stream_edid"].str.removeprefix(prefix), "day": rows["time_gpst_day"]}
        )

    def gnss_streams(self) -> list[str]:
        """The campaign's ``gnss_observations`` streams, as ``FILE_TYPE.LOG_SOURCE``."""
        return sorted(self._gnss_partitions()["stream"].unique())

    @property
    def gnss_source(self) -> str | None:
        """The GNSS stream RINEX and PPP come from; ``None`` if the campaign has none."""
        if self._gnss_source is None:
            family = "QCPIN" if self.shot_source == "QCPIN" else "NOV770"
            matches = [s for s in self.gnss_streams() if s.split(".")[0] == family]
            if len(matches) > 1:
                logger.warning(f"Several {family} GNSS streams {matches}; using {matches[0]}")
            self._gnss_source = matches[0] if matches else None
        return self._gnss_source

    def gnss_days(self) -> list[dt.date]:
        """GPS days with observations in :attr:`gnss_source`, ascending."""
        source = self.gnss_source
        if source is None:
            return []
        parts = self._gnss_partitions()
        return sorted(set(parts.loc[parts["stream"] == source, "day"]))

    # ------------------------------------------------------------------
    # Writes through sfg
    # ------------------------------------------------------------------

    def ingest_raw(self, paths: Iterable[Path | str], workers: int | None = None) -> Result:
        """Parse raw files (NOV770, NOV000, DFOP00, QCPIN, ...) into Level 0.

        Re-ingesting a file replaces its rows.
        """
        result = self.client.ingest([str(p) for p in paths], self.scope, workers=workers)
        _log_result("ingest", result)
        return result

    def ingest_kin(self, paths: Iterable[Path | str]) -> Result:
        """Write PRIDE ``.kin`` files (with their ``.res``) into the PPP table."""
        result = self.client.ingest(
            [str(p) for p in paths],
            self.scope,
            database=L1,
            table=PPP,
            log_source=self.gnss_source,
        )
        _log_result(f"ingest {L1}.{PPP}", result)
        return result

    def export_rinex(
        self,
        out_dir: Path,
        settings: RinexMetadata | Path | str,
        *,
        modulo_ms: int = 0,
        day: dt.date | None = None,
        qc: bool = True,
    ) -> list[Path]:
        """Write daily RINEX observation files of :attr:`gnss_source` into *out_dir*.

        One file per GPS day (only *day*, if given), named by the RINEX 3
        convention, so writing again replaces each day's file. With *qc*, each
        file's QC report is written beside it as ``<name>.qc.json`` and its
        rows go into ``gnssa_l1.rinex_qc``.

        Returns
        -------
        list[Path]
            The files written; empty if the campaign has no GNSS observations.
        """
        source = self.gnss_source
        if source is None:
            logger.warning(f"{self.scope}: no GNSS observations to write RINEX from")
            return []
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        result = self.client.export_rinex(
            out_dir,
            settings=settings,
            scope=self.scope,
            log_source=source,
            day=day,
            modulo_ms=modulo_ms,
            qc=QcOptions(output=("report", "catalog"), database=L1) if qc else None,
        )
        _log_result("rinex", result)
        return [p for p in result.paths if p.suffix != ".json"]


def ingested(result: Result) -> set[str]:
    """Paths of the inputs *result* reports as ingested (status ``ok``)."""
    return {i.path for i in result.inputs if i.status == "ok"}


def _log_result(what: str, result: Result) -> None:
    for stream in result.streams:
        logger.debug(f"{what}: {stream.table} {stream.edid} {stream.rows} rows")
    for error in result.errors:
        logger.error(f"{what}: {error}")
