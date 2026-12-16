"""SV3 preprocessing pipeline: NovAtel → RINEX → PRIDE-PPP → kinematic → shotdata."""

# stdlib
import dataclasses
import datetime
import re
import threading
from collections.abc import Callable
from functools import wraps
from pathlib import Path

# third-party
from earthscope_sfg_tools.sfg import RinexMetadata, SfgError
from pride_ppp import (
    PrideProcessor,
    ProcessingMode,
    rinex_get_time_range,
)
from rich.progress import track

from earthscope_sfg_workflows.data_mgmt.ports import AssetCatalogPort
from earthscope_sfg_workflows.logging import ProcessLogger

# local
from ..data_mgmt.iceberg import CampaignTables
from ..data_mgmt.iceberg.store import ingested
from ..data_mgmt.model import (
    RINEX_KINDS,
    AssetEntry,
    AssetKind,
    CampaignLayout,
    SFGScope,
    rinex_kind_for_version,
)
from ..data_mgmt.utils import get_merge_signature_shotdata
from .config import PrideConfig, RinexConfig, SV3PipelineConfig
from .exceptions import (
    NoDFOP00Found,
    NoKinFound,
    NoNovatelFound,
    NoRinexBuilt,
    NoRinexFound,
    NoSVPFound,
)
from .shotdata_gnss_refinement import merge_shotdata_kinposition
from .svp_processing import process_svp_for_scope

_KIN_NAME = re.compile(r"kin_(\d{4})(\d{3})_")


def _kin_day(entry: AssetEntry) -> datetime.date | None:
    """The day a KIN file covers: its data start, else its ``kin_YYYYDDD_`` name."""
    if entry.timestamp_data_start is not None:
        return entry.timestamp_data_start.date()
    if (m := _KIN_NAME.match(Path(entry.local_path).name)) is not None:
        year, doy = map(int, m.groups())
        return datetime.date(year, 1, 1) + datetime.timedelta(days=doy - 1)
    return None


def kin_entries_to_ingest(
    catalog: AssetCatalogPort, scope: SFGScope, tables: CampaignTables, override: bool
) -> list[AssetEntry]:
    """KIN entries to write into the PPP table.

    The unprocessed ones, plus processed ones whose day has no PPP rows in
    the catalog (e.g. processed into an earlier store), so the catalog is
    complete without an override.
    """
    pending = catalog.assets_to_process(
        network=scope.network,
        station=scope.station,
        campaign=scope.campaign,
        kind=AssetKind.KIN,
        override=override,
    )
    if not override:
        have = {d.astype(object) for d in tables.kin_position.get_unique_dates()}
        seen = {e.id for e in pending}
        for entry in catalog.assets_for(
            network=scope.network,
            station=scope.station,
            campaign=scope.campaign,
            kind=AssetKind.KIN,
        ):
            if entry.id not in seen and entry.is_processed and _kin_day(entry) not in have:
                pending.append(entry)
    return [e for e in pending if e.local_path is not None and Path(e.local_path).exists()]


def _pipeline_method(fn):
    """Wrap a pipeline method so only one runs at a time per instance."""

    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        if not self._lock.acquire(blocking=False):
            raise RuntimeError(
                f"Pipeline is busy: cannot call '{fn.__name__}' while another method is running."
            )
        _t0 = datetime.datetime.now(tz=datetime.UTC)
        try:
            return fn(self, *args, **kwargs)
        finally:
            elapsed = (datetime.datetime.now(tz=datetime.UTC) - _t0).total_seconds()
            ProcessLogger.debug(f"{fn.__name__} completed in {elapsed:.1f}s")
            self._lock.release()

    return wrapper


class SV3Pipeline:
    """End-to-end processor for Sonardyne SV3 / NovAtel GNSS seafloor geodesy data.

    **Stage order and data flow** (run via :meth:`run_pipeline` / ``job="all"``)::

        Novatel 770 ──► L0 gnss_observations ──► RINEX ──► PRIDE-PPP ──► KIN ──► L1 PPP
        Novatel 000 ──► L0 gnss_observations (secondary) + inspva/insstdev          │
                                                                                     ▼
        DFOP00 files ──► L0 gnssa_community_standard (shotdata_pre) ──► L2 (shotdata_final)
                                                    (acoustic ranges)    (+ positions)
        CTD / Seabird ──► SVP CSV  (processed independently; no blocking deps)

    Each stage checks the asset catalog to avoid redundant work.  Override
    behaviour is controlled per-stage via :class:`SV3PipelineConfig`.

    **Individual stages** (run via ``job=<name>``)::

        "process_novatel"   → pre_process_novatel()        Novatel → L0 tables
        "build_rinex"       → get_rinex_files()             L0 GNSS obs → RINEX
        "run_pride"         → process_rinex()               RINEX → KIN
        "process_kinematic" → process_kin()                 KIN → L1 PPP positions
        "process_dfop00"    → process_dfop00()              DFOP00 → preliminary shotdata
        "refine_shotdata"   → update_shotdata()             merge kin + acoustic → final shotdata
        "process_svp"       → process_svp()                 CTD/Seabird → SVP CSV
        "intermediate"      → run_intermediate_pipeline()   stages 3–7 (skips Novatel + RINEX)
        "all"               → run_pipeline()                stages 1–7 in order

    Asset bookkeeping flows through ``self.catalog``; the campaign's data
    lives in the SFG Iceberg catalog, reached through ``self.tables``.

    Attributes
    ----------
    scope : SFGScope
        Active network/station/campaign scope.
    catalog : AssetCatalogPort
        Asset catalog for tracking data provenance.
    config : SV3PipelineConfig
        Configuration for all pipeline stages.
    tables : CampaignTables
        The campaign's datasets in the SFG Iceberg catalog (preliminary and
        final shotdata, PPP and IMU positions, GNSS observations).

    Methods
    -------
    pre_process_novatel()
        Ingest Novatel 770 and 000 binary files into the Level 0 tables.
    get_rinex_files()
        Generate and catalog daily RINEX files from the GNSS observations.
    process_rinex()
        Run PRIDE-PPP on RINEX files to generate KIN and residual files.
    process_kin()
        Ingest KIN files into the Level 1 PPP position table.
    process_dfop00()
        Ingest Sonardyne DFOP00 files as preliminary shotdata.
    update_shotdata()
        Refine shotdata with interpolated high-precision kinematic positions.
    process_svp(override=False)
        Process CTD and Seabird files to generate sound velocity profiles.
    run_pipeline()
        Execute the complete SV3 data processing pipeline in sequence.
    run_intermediate_pipeline()
        Run the intermediate pipeline steps (skips Novatel and RINEX generation).
    """

    def __init__(
        self,
        catalog: AssetCatalogPort,
        scope: SFGScope | None = None,
        config: SV3PipelineConfig | None = None,
        campaign_layout: CampaignLayout | None = None,
        tables: CampaignTables | None = None,
        *,
        network: str | None = None,
        station: str | None = None,
        campaign: str | None = None,
    ):
        """Initialise the SV3Pipeline with a scope, catalog, and configuration.

        Parameters
        ----------
        catalog : AssetCatalogPort
            Asset catalog for provenance tracking.
        scope : SFGScope, optional
            Pre-built scope (preferred). Must have a hydrated station layout.
        config : SV3PipelineConfig, optional
            Pipeline configuration; defaults to :class:`SV3PipelineConfig`.
        campaign_layout : CampaignLayout, optional
            Directory layout for the active campaign.
        tables : CampaignTables
            The campaign's datasets in the SFG Iceberg catalog.
        network : str, optional
            Network name (used when *scope* is not provided).
        station : str, optional
            Station name (used when *scope* is not provided).
        campaign : str, optional
            Campaign name (used when *scope* is not provided).

        Raises
        ------
        ValueError
            If neither *scope* nor both *network* and *station* are supplied.
        """

        self._lock = threading.RLock()
        self.config = config if config is not None else SV3PipelineConfig()
        if scope is None:
            if network is None or station is None:
                raise ValueError("Must provide either scope or network/station.")
            scope = SFGScope.from_ids(network=network, station=station, campaign=campaign)

        self.scope: SFGScope = scope
        self.catalog: AssetCatalogPort = catalog
        self._campaign_layout = campaign_layout
        if tables is None:
            raise ValueError("SV3Pipeline needs the campaign's CampaignTables")
        self.tables = tables

    def _ingest(self, kind: AssetKind, override: bool) -> bool:
        """Ingest the campaign's *kind* files into Level 0, once per file set.

        Returns
        -------
        bool
            Whether the campaign has any *kind* files.
        """
        entries: list[AssetEntry] = self.catalog.assets_for(
            network=self.scope.network,
            station=self.scope.station,
            campaign=self.scope.campaign,
            kind=kind,
        )
        label = f"{kind.value} for {self.scope.network} {self.scope.station} {self.scope.campaign}"
        if not entries:
            ProcessLogger.info(f"No {label} files found to ingest")
            return False
        merge_signature = {
            "parent_type": kind.value,
            "child_type": AssetKind.SFG_L0.value,
            "parent_ids": [x.id for x in entries],
        }
        if not override and self.catalog.is_merge_complete(**merge_signature):
            ProcessLogger.info(f"{label} already ingested, skipping.")
            return True

        ProcessLogger.info(
            f"Ingesting {len(entries)} {label} files. This may take a few minutes..."
        )
        try:
            result = self.tables.ingest_raw([x.local_path for x in entries])
        except SfgError as e:
            ProcessLogger.error(f"Error ingesting {label} files: {e}")
            return True
        ok = ingested(result)
        rows = sum(stream.rows for stream in result.streams)
        ProcessLogger.info(
            f"Ingested {len(ok)} of {len(entries)} {label} files ({rows} rows) "
            f"in {result.elapsed_ms / 1000:.1f}s"
        )
        if ok:
            self.catalog.add_merge_job(**merge_signature)
            self.catalog.mark_processed_bulk(
                [x.id for x in entries if x.id is not None and str(x.local_path) in ok]
            )
        return True

    @_pipeline_method
    def pre_process_novatel(self) -> None:
        """Ingest Novatel 770 and 000 binary files into the Level 0 tables.

        Novatel 770 files give the primary GNSS observations; Novatel 000
        files give secondary GNSS observations and the INSPVA/INSSTDEV logs
        used as IMU positions. Each file set is skipped when a completed merge
        job already records it (unless ``config.novatel_config.override``).

        Raises
        ------
        NoNovatelFound
            If neither Novatel 770 nor Novatel 000 files are found for the
            active campaign.
        """
        override = self.config.novatel_config.override
        found_770 = self._ingest(AssetKind.NOVATEL770, override)
        found_000 = self._ingest(AssetKind.NOVATEL000, override)
        if not found_770 and not found_000:
            raise NoNovatelFound(
                f"No Novatel 770 or 000 files found for {self.scope.network} {self.scope.station} {self.scope.campaign}. Cannot proceed with GNSS processing."
            )

    @_pipeline_method
    def process_dfop00(self) -> None:
        """Ingest Sonardyne DFOP00 files: their shots become preliminary shotdata.

        ``sfg ingest`` writes each file's ping-reply sequences to
        ``gnssa_l0.gnssa_community_standard`` (and its INSPVA/GNSS logs to
        their own Level 0 tables). Skipped when a completed merge job already
        records the file set (unless ``config.dfop00_config.override``).

        Raises
        ------
        NoDFOP00Found
            If no DFOP00 files are cataloged for the active campaign.
        """
        if not self._ingest(AssetKind.DFOP00, self.config.dfop00_config.override):
            raise NoDFOP00Found(
                f"No DFOP00 Files Found to Process for {self.scope.network} {self.scope.station} {self.scope.campaign}"
            )

    @_pipeline_method
    def update_shotdata(self) -> None:
        """Refine shotdata with interpolated high-precision kinematic positions.

        Replaces the preliminary GNSS positions of ``tables.shotdata_pre`` with
        PRIDE-PPP kinematic solutions interpolated to each acoustic ping time,
        writing the result to ``tables.shotdata`` (Level 2).

        Returns
        -------
        None
            Returns early without raising if the merge-signature lookup fails.
        """

        ProcessLogger.info("Updating shotdata with interpolated KinPosition data")

        # 1. Get the merge signature
        try:
            merge_signature, dates = get_merge_signature_shotdata(
                self.tables.shotdata_pre, self.tables.kin_position
            )
        except ValueError as e:
            ProcessLogger.error(e)
            return
        merge_job = {
            "parent_type": AssetKind.KINPOSITION.value,
            "child_type": AssetKind.SFG_L2.value,
            "parent_ids": merge_signature,
        }
        # 2. Check if processing is needed
        if (
            not self.catalog.is_merge_complete(**merge_job)
            or self.config.position_update_config.override
        ):
            # 3. Merge shotdata with interpolated kinematic positions
            merge_shotdata_kinposition(
                shotdata_pre=self.tables.shotdata_pre,
                shotdata=self.tables.shotdata,
                kin_position=self.tables.kin_position,
                position_data=self.tables.imu_position,
                dates=dates,
            )
            self.catalog.add_merge_job(**merge_job)

    @_pipeline_method
    def process_svp(self, override: bool = False) -> None:
        """Process CTD and Seabird files to generate a sound velocity profile (SVP).

        Processing order:

        1. Tries each CTD file with ``ctd_to_svp_v2``, then ``ctd_to_svp_v1``.
        2. If no CTD file yields a valid SVP, tries each Seabird file with
           ``seabird_to_soundvelocity``.

        The first successful SVP is written to
        :attr:`CampaignLayout.svp_file` (``<campaign_root>/processed/svp.csv``)
        and processing stops.

        Parameters
        ----------
        override : bool, optional
            If ``True``, forces reprocessing even if the SVP CSV already
            exists.  Default is ``False``.

        Raises
        ------
        NoSVPFound
            If no CTD or Seabird files are cataloged for the active campaign.
        """
        process_svp_for_scope(
            catalog=self.catalog,
            scope=self.scope,
            destination=self._campaign_layout.svp_file,
            override=override,
        )

    def _build_rinex_meta(self) -> RinexMetadata:
        """The campaign's RINEX header settings, written to ``rinex_metav2.json`` if absent.

        A hand-edited ``rinex_metav2.json`` is kept, so its ``rinex_version``
        decides which :class:`AssetKind` the files are cataloged under.
        """
        meta_dir = self._campaign_layout.metadata_dir
        meta_dir.mkdir(parents=True, exist_ok=True)
        rinex_metav2 = meta_dir / "rinex_metav2.json"
        if rinex_metav2.exists():
            metadata = RinexMetadata.load(rinex_metav2)
        else:
            metadata = RinexMetadata.load(site=self.scope.station)
            metadata.write(rinex_metav2)
        self.config.rinex_config.settings_path = rinex_metav2
        return metadata

    @_pipeline_method
    def get_rinex_files(self) -> None:
        """Write and catalog daily RINEX files from the campaign's GNSS observations.

        ``sfg rinex export`` writes one file per GPS day from the Level 0
        ``gnss_observations`` of :attr:`CampaignTables.gnss_source`, and
        quality-checks each one (a ``.qc.json`` report beside it, rows in
        ``gnssa_l1.rinex_qc``).

        Raises
        ------
        NoRinexBuilt
            If no RINEX files are written.
        """
        metadata = self._build_rinex_meta()
        rinex_kind = rinex_kind_for_version(metadata.rinex_version)
        rinex_cfg: RinexConfig = self.config.rinex_config
        rinex_dest = self._campaign_layout.rinex

        days = self.tables.gnss_days()
        merge_signature = {
            "parent_type": AssetKind.SFG_L0.value,
            "child_type": rinex_kind.value,
            "parent_ids": [
                (
                    f"N-{self.scope.network}|ST-{self.scope.station}|SV-{self.scope.campaign}"
                    f"|SRC-{self.tables.gnss_source}|DAYS-{','.join(map(str, days))}"
                )
            ],
        }
        if not rinex_cfg.override and self.catalog.is_merge_complete(**merge_signature):
            ProcessLogger.info(
                f"RINEX already generated for {self.scope.network} {self.scope.station} "
                f"{self.scope.campaign} from {self.tables.gnss_source}, skipping."
            )
            return

        ProcessLogger.info(
            f"Generating RINEX files for {self.scope.network} {self.scope.station} "
            f"{self.scope.campaign} ({len(days)} days). This may take a few minutes..."
        )
        try:
            rinex_paths = self.tables.export_rinex(
                rinex_dest, metadata, modulo_ms=rinex_cfg.modulo_millis
            )
        except SfgError as e:
            ProcessLogger.error(f"Error generating RINEX files: {e}")
            raise NoRinexBuilt(f"RINEX generation failed: {e}") from e
        if not rinex_paths:
            raise NoRinexBuilt(
                f"No RINEX files were built for {self.scope.network} {self.scope.station} "
                f"{self.scope.campaign}."
            )

        known = {
            Path(e.local_path): e
            for e in self.catalog.assets_for(
                network=self.scope.network,
                station=self.scope.station,
                campaign=self.scope.campaign,
                kind=rinex_kind,
            )
            if e.local_path is not None
        }
        added = 0
        for rinex_path in rinex_paths:
            start, end = rinex_get_time_range(rinex_path)
            now = datetime.datetime.now(tz=datetime.UTC)
            if (existing := known.get(rinex_path)) is not None:
                # Rewritten in place: PRIDE must run on it again.
                self.catalog.update(
                    dataclasses.replace(
                        existing,
                        is_processed=False,
                        timestamp_data_start=start,
                        timestamp_data_end=end,
                        timestamp_created=now,
                    )
                )
                continue
            entry = AssetEntry(
                kind=rinex_kind,
                scope=self.scope,
                local_path=rinex_path,
                timestamp_data_start=start,
                timestamp_data_end=end,
                timestamp_created=now,
            )
            if self.catalog.add(entry) is not None:
                added += 1

        self.catalog.add_merge_job(**merge_signature)
        ProcessLogger.info(
            f"Generated {len(rinex_paths)} RINEX files in {rinex_dest} "
            f"({added} new catalog entries)"
        )

    @_pipeline_method
    def process_rinex(self) -> None:
        """Run PRIDE-PPP on RINEX files to generate KIN and residual files.

        Steps:

        1. Retrieves unprocessed RINEX entries from the asset catalog.
        2. Filters to entries that have a local path on disk.
        3. Runs ``PrideProcessor.process_batch`` to convert RINEX → KIN files.
        4. Creates :class:`~earthscope_sfg_workflows.data_mgmt.model.AssetEntry`
           records for each KIN and residual file and adds them to the catalog.

        Raises
        ------
        NoRinexFound
            If no processable RINEX files are found in the catalog for the
            active campaign.
        """
        pride_cfg: PrideConfig = self.config.pride_config

        ProcessLogger.info(
            f"Running PRIDE-PPPAR on RINEX for {self.scope.network} "
            f"{self.scope.station} {self.scope.campaign}. "
            "This may take a few minutes..."
        )

        pride_dir = self._campaign_layout.intermediate / "pride"
        intermediate_dir = self._campaign_layout.intermediate
        pride_dir.mkdir(parents=True, exist_ok=True)

        rinex_entries: list[AssetEntry] = self.catalog.assets_to_process(
            network=self.scope.network,
            station=self.scope.station,
            campaign=self.scope.campaign,
            override=pride_cfg.override,
        )
        rinex_entries = [
            e
            for e in rinex_entries
            if e.local_path is not None
            and e.kind in RINEX_KINDS
            and e.local_path.exists()
            and e.local_path.stat().st_size > 0
        ]

        if not rinex_entries:
            msg = (
                f"No RINEX files found to process for "
                f"{self.scope.network} {self.scope.station} "
                f"{self.scope.campaign}"
            )
            ProcessLogger.error(msg)
            raise NoRinexFound(msg)

        ProcessLogger.info(f"Found {len(rinex_entries)} RINEX files to process")

        processor = PrideProcessor(
            pride_dir=pride_dir,
            output_dir=intermediate_dir,
            cli_config=pride_cfg.cli,
            mode=ProcessingMode.DEFAULT,
            override_products_download=pride_cfg.override_products_download,
        )
        rinex_path_map = {e.local_path: e for e in rinex_entries}
        kin_count = res_count = upload_count = 0

        for result in track(
            processor.process_batch(
                [e.local_path for e in rinex_entries],
                max_workers=pride_cfg.n_processes,
                override=pride_cfg.override,
            ),
            description=(
                f"Processing RINEX with PRIDE-PPPAR for "
                f"{self.scope.network} {self.scope.station} "
                f"{self.scope.campaign} using {pride_cfg.n_processes} workers"
            ),
            total=len(rinex_entries),
        ):
            rinex_entry = rinex_path_map.get(result.rinex_path)
            if result.kin_path is not None:
                kin_count += 1
                rinex_entry = dataclasses.replace(rinex_entry, is_processed=True)
                self.catalog.update(rinex_entry)  # mark RINEX as processed

                kin_entry = AssetEntry(
                    kind=AssetKind.KIN,
                    scope=self.scope,
                    local_path=result.kin_path,
                    parent_id=rinex_entry.id,
                    timestamp_data_start=rinex_entry.timestamp_data_start,
                    timestamp_data_end=rinex_entry.timestamp_data_end,
                    timestamp_created=datetime.datetime.now(tz=datetime.UTC),
                )
                if self.catalog.add(kin_entry):
                    upload_count += 1

            # Handle both attribute names used across pipeline versions
            res_path = getattr(result, "res_path", None) or getattr(result, "residual_path", None)
            if res_path is not None:
                res_count += 1
                res_entry = AssetEntry(
                    kind=AssetKind.KINRESIDUALS,
                    scope=self.scope,
                    local_path=res_path,
                    parent_id=rinex_entry.id,
                    timestamp_data_start=rinex_entry.timestamp_data_start,
                    timestamp_data_end=rinex_entry.timestamp_data_end,
                    timestamp_created=datetime.datetime.now(tz=datetime.UTC),
                )
                if self.catalog.add(res_entry):
                    upload_count += 1

        ProcessLogger.info(
            f"Generated {kin_count} KIN files and {res_count} residual files from "
            f"{len(rinex_entries)} RINEX files, added {upload_count} to catalog"
        )

    @_pipeline_method
    def process_kin(self) -> None:
        """Ingest PRIDE KIN files into the Level 1 PPP position table.

        Each KIN file (with its ``.res`` residuals beside it) is written to
        ``gnssa_l1.gnss_antenna_positions_ppp`` under the GNSS stream the
        RINEX was made from; ingesting a file again replaces its rows. See
        :func:`kin_entries_to_ingest` for which files are taken.

        Raises
        ------
        NoKinFound
            If no KIN files are found for the active campaign in the catalog.
        """
        kin_entries = kin_entries_to_ingest(
            self.catalog, self.scope, self.tables, self.config.kin_config.override
        )
        if not kin_entries:
            msg = (
                f"No KIN files found to process for "
                f"{self.scope.network} {self.scope.station} "
                f"{self.scope.campaign}"
            )
            ProcessLogger.info(msg)
            raise NoKinFound(msg)

        ProcessLogger.info(f"Ingesting {len(kin_entries)} KIN files")
        try:
            result = self.tables.ingest_kin([e.local_path for e in kin_entries])
        except SfgError as e:
            ProcessLogger.error(f"Error ingesting KIN files: {e}")
            return
        ok = ingested(result)
        for entry in kin_entries:
            if str(entry.local_path) in ok:
                self.catalog.update(dataclasses.replace(entry, is_processed=True))
        ProcessLogger.info(
            f"Ingested {len(ok)} of {len(kin_entries)} KIN files "
            f"({sum(st.rows for st in result.streams)} positions)"
        )

    @_pipeline_method
    def run_pipeline(self) -> None:
        """Execute the complete SV3 data processing pipeline in sequence.

        Steps run in order:

        1. :meth:`pre_process_novatel` — Novatel binary files → Level 0 tables.
        2. :meth:`get_rinex_files` — Level 0 GNSS observations → daily RINEX files.
        3. :meth:`process_rinex` — RINEX → KIN + residual files via PRIDE-PPP.
        4. :meth:`process_kin` — KIN files → Level 1 PPP positions.
        5. :meth:`process_dfop00` — DFOP00 files → preliminary shotdata.
        6. :meth:`update_shotdata` — merge kinematic positions into final shotdata.
        7. :meth:`process_svp` — CTD/Seabird files → SVP CSV.

        Each step's expected exception is caught so that the remaining steps
        still execute.
        """

        ProcessLogger.info(
            f"Starting SV3 Processing Pipeline for {self.scope.network} {self.scope.station} {self.scope.campaign}"
        )
        try:
            self.pre_process_novatel()
        except NoNovatelFound as e:
            ProcessLogger.warning(f"Skipping Novatel processing: {e}")

        try:
            self.get_rinex_files()
        except NoRinexBuilt as e:
            ProcessLogger.warning(f"Skipping RINEX generation: {e}")

        try:
            self.process_rinex()
        except NoRinexFound as e:
            ProcessLogger.warning(f"Skipping PRIDE-PPP: {e}")

        try:
            self.process_kin()
        except NoKinFound as e:
            ProcessLogger.warning(f"Skipping KIN processing: {e}")

        try:
            self.process_dfop00()
        except NoDFOP00Found as e:
            ProcessLogger.warning(f"Skipping DFOP00 processing: {e}")

        self.update_shotdata()

        try:
            self.process_svp()
        except NoSVPFound as e:
            ProcessLogger.warning(f"Skipping SVP processing: {e}")

        ProcessLogger.info(
            f"Completed SV3 Processing Pipeline for {self.scope.network} {self.scope.station} {self.scope.campaign}"
        )

    @_pipeline_method
    def run_intermediate_pipeline(self) -> None:
        """Run only the intermediate pipeline steps, assuming RINEX already exists.

        Skips Novatel preprocessing and RINEX generation, enabling faster
        iteration on acoustic processing and position refinement.

        Steps run in order:

        1. :meth:`process_rinex` — RINEX → KIN + residual files via PRIDE-PPP.
        2. :meth:`process_kin` — KIN files → kinematic-position DataFrames.
        3. :meth:`process_dfop00` — DFOP00 files → preliminary shotdata.
        4. :meth:`update_shotdata` — merge kinematic positions into final shotdata.
        5. :meth:`process_svp` — CTD/Seabird files → SVP CSV.

        Each step's expected exception is caught so that the remaining steps
        still execute.
        """

        ProcessLogger.info(
            f"Starting SV3 Intermediate Pipeline for {self.scope.network} {self.scope.station} {self.scope.campaign}"
        )

        try:
            self.process_rinex()
        except NoRinexFound:
            pass

        try:
            self.process_kin()
        except NoKinFound:
            pass

        try:
            self.process_dfop00()
        except NoDFOP00Found:
            pass

        self.update_shotdata()

        try:
            self.process_svp()
        except NoSVPFound:
            pass

        ProcessLogger.info(
            f"Completed SV3 Intermediate Pipeline for {self.scope.network} {self.scope.station} {self.scope.campaign}"
        )


SV3_JOBS: dict[str, Callable[["SV3Pipeline"], None]] = {
    "all": lambda p: p.run_pipeline(),
    "intermediate": lambda p: p.run_intermediate_pipeline(),
    "process_novatel": lambda p: p.pre_process_novatel(),
    "build_rinex": lambda p: p.get_rinex_files(),
    "run_pride": lambda p: p.process_rinex(),
    "process_kinematic": lambda p: p.process_kin(),
    "process_dfop00": lambda p: p.process_dfop00(),
    "refine_shotdata": lambda p: p.update_shotdata(),
    "process_svp": lambda p: p.process_svp(override=p.config.svp_config.override),
}
