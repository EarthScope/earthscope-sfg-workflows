"""
GarposHandler class for processing and preparing shot data for the GARPOS model.
"""

import shutil
from datetime import UTC, datetime, time
from pathlib import Path

# Plotting imports
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import seaborn as sns
from matplotlib import gridspec
from matplotlib.colors import Normalize

sns.set_theme(style="whitegrid")

from earthscope_sfg_tools.datamodels.metadata import Survey

from earthscope_sfg_workflows.data_mgmt.iceberg import ShotDataTable
from earthscope_sfg_workflows.logging import GarposLogger as logger
from earthscope_sfg_workflows.utils.model_update import validate_and_merge_config
from earthscope_sfg_workflows.workflows.session import StationSession

from ...config.loadconfigs import (
    GarposSiteConfig,
    get_garpos_site_config,
    get_survey_filter_config,
)
from ...data_mgmt.model import GARPOSLayout
from ...prefiltering import filter_shotdata
from .data_prep import (
    GP_Transponders_from_benchmarks,
    apply_survey_config,
    get_array_dpos_center,
    prepare_garpos_input_from_survey,
    prepare_shotdata_for_garpos,
)
from .functions import (
    CoordTransformer,
    drop_implausible_antenna_heights,
    garpos_results_to_gnatss_format,
    print_gnatss_format,
    process_garpos_results,
)
from .load_utils import get_drive_garpos, get_lib_paths
from .schemas import (
    GarposFixed,
    GarposInput,
    InversionParams,
    ObservationData,
)

colors = [
    "blue",
    "green",
    "red",
    "cyan",
    "magenta",
    "yellow",
    "black",
    "brown",
    "orange",
    "pink",
]


class GarposHandler:
    """High-level interface for running the GARPOS acoustic positioning model.

    Wraps a :class:`StationSession` to provide data preparation, model
    execution, and result visualisation for GARPOS inversions.

    Attributes
    ----------
    station_session : StationSession
        Active session providing scope, paths, and metadata.
    garpos_fixed : GarposFixed
        Fixed/inversion parameters passed to the GARPOS solver.
    current_garpos_survey_dir : GARPOSLayout or None
        Layout for the most recently activated survey.

    Methods
    -------
    prepare_garpos_survey()
        Materialise GARPOS survey directories and return the layout.
    set_campaign(campaign_id)
        Set the active campaign on the underlying station session.
    set_survey(survey_id)
        Set the active survey and validate that shotdata and rectified files exist.
    set_inversion_params(parameters)
        Update inversion parameters for the GARPOS solver.
    prepare_shotdata_garpos(campaign_id, survey_id, custom_filters, overwrite)
        Prepare shotdata for GARPOS processing for the active campaign.
    prepare_single_garpos_survey(survey, custom_filters, overwrite)
        Prepare a single survey for GARPOS processing.
    get_qc_surveys(shotdata, start, end, survey_id)
        Resolve which survey(s) to process for the QC pipeline.
    parse_surveys_qc(shotdata, override, start, end, survey_id)
        Parse QC survey(s) and produce GARPOS input files.
    run_garpos(survey_id, run_id, iterations, override, custom_settings, surveys)
        Run the GARPOS model for specified surveys or all campaign surveys.
    plot_shotdata_replies_per_transponder(savefig, showfig)
        Plot shotdata reply percentages per transponder for the active campaign.
    plot_residuals_per_transponder_before_and_after(survey_id, run_id, savefig, showfig, ymin, ymax)
        Plot per-transponder range residuals before and after inversion.
    plot_remaining_residuals_per_transponder(survey_id, run_id, subplots, savefig, showfig, ymin, ymax)
        Plot the remaining (unflagged) residuals for each transponder.
    plot_ts_results(survey_id, run_id, res_filter, savefig, showfig)
        Plot the time series results for a given survey.
    """

    def __init__(self, station_session: StationSession) -> None:
        """Initialize the GarposHandler.

        Parameters
        ----------
        station_session : StationSession
            The active session providing scope, paths, and metadata.
        """
        self.station_session = station_session
        self.garpos_fixed = GarposFixed()
        self.current_garpos_survey_dir: GARPOSLayout | None = None
        site = station_session.site
        if site is not None:
            self._coord_transformer: CoordTransformer | None = CoordTransformer(
                latitude=site.arrayCenter.latitude,
                longitude=site.arrayCenter.longitude,
                elevation=-float(site.localGeoidHeight),
            )
        else:
            self._coord_transformer = None

    def prepare_garpos_survey(self) -> GARPOSLayout:
        """Materialise GARPOS survey directories and return the layout.

        Returns
        -------
        GARPOSLayout
            Directory layout for the current survey's GARPOS workspace.
        """
        return self.station_session.prepare_garpos_survey()

    def _load_results_file(self, run_dir: Path) -> Path:
        """Return the last ``*-res.dat`` file in ``run_dir``, sorted by iteration number."""
        data_files = sorted(
            run_dir.glob("*-res.dat"),
            key=lambda x: int(x.stem.split("_")[-1].split("-")[0]),
        )
        if not data_files:
            raise FileNotFoundError(f"No *-res.dat files found in {run_dir}")
        logger.info(f"Using data file {data_files[-1]} for plotting.")
        return data_files[-1]

    def set_campaign(self, campaign_id: str) -> None:
        """Set the active campaign on the underlying station session.

        Network and station are already fixed on the underlying
        :class:`StationSession`; only the campaign is applied here.

        Parameters
        ----------
        campaign_id : str
            Identifier of the campaign to activate.
        """
        self.station_session.set_campaign(campaign_id)

    def set_survey(self, survey_id: str) -> None:
        """Set the active survey and validate that required data files exist.

        Parameters
        ----------
        survey_id : str
            Identifier of the survey to activate.

        Raises
        ------
        ValueError
            If the survey is not found in campaign metadata, if the shotdata
            CSV is missing, or if the rectified shotdata CSV is missing.
        """

        self.station_session.set_survey(survey_id)

        # Resolve the shotdata file produced by parse_surveys.
        campaign_meta = self.station_session.campaign_meta
        survey_type = None
        if campaign_meta is not None:
            for s in campaign_meta.surveys:
                if s.id == survey_id:
                    survey_type = s.type.value
                    break
        if survey_type is None:
            raise ValueError(
                f"Survey {survey_id} not found in campaign metadata; cannot locate shotdata."
            )

        survey_root = self.station_session.survey_dir
        shotdata_file = survey_root / f"{survey_id}_{survey_type}_shotdata.csv".replace(" ", "")
        if not shotdata_file.exists():
            raise ValueError(
                f"Shotdata for survey {survey_id} not found at {shotdata_file}. "
                "Please run parse_surveys() first."
            )

        garpos_layout = self.prepare_garpos_survey()
        rectified_files = list(garpos_layout.root.glob("*_rectified.csv"))
        rectified = rectified_files[0] if rectified_files else None
        if rectified is None or not rectified.exists():
            raise ValueError(
                f"Rectified shotdata for survey {survey_id} not found in "
                f"{garpos_layout.root}. Please run prepare_shotdata_garpos() first."
            )
        self.current_garpos_survey_dir = garpos_layout
        logger.set_dir(garpos_layout.logs)

    def set_inversion_params(self, parameters: dict | InversionParams):
        """Set inversion parameters for the GARPOS solver.

        Updates the inversion parameters by merging the supplied values into
        the current :attr:`garpos_fixed.inversion_params` instance.

        Parameters
        ----------
        parameters : dict or InversionParams
            Key-value pairs to apply to the inversion parameters, or a fully
            populated :class:`InversionParams` object.
        """

        self.garpos_fixed.inversion_params = validate_and_merge_config(
            base_class=self.garpos_fixed.inversion_params, override_config=parameters
        )

    # ------------------------------------------------------------------
    # Survey parsing and GARPOS data preparation
    # ------------------------------------------------------------------

    def prepare_shotdata_garpos(
        self,
        campaign_id: str | None = None,
        survey_id: str | None = None,
        custom_filters: dict | None = None,
        overwrite: bool = False,
    ) -> None:
        """Prepare shotdata for GARPOS processing for the active campaign.

        Parameters
        ----------
        campaign_id : str or None, optional
            Campaign to activate before processing. ``None`` uses the currently
            active campaign.
        survey_id : str or None, optional
            Survey to process. ``None`` processes all surveys in the campaign.
        custom_filters : dict or None, optional
            Override values for the survey filter configuration. ``None`` uses
            defaults derived from the survey type.
        overwrite : bool, optional
            If ``True``, regenerate output files even when they already exist.
            Default is ``False``.

        Raises
        ------
        ValueError
            If no campaign has been set, or if ``survey_id`` is not found in
            the campaign.
        """
        if campaign_id is not None:
            self.station_session.set_campaign(campaign_id=campaign_id)

        campaign_meta = self.station_session.campaign_meta
        if campaign_meta is None:
            raise ValueError("Campaign must be set before preparing GARPOS shotdata.")

        surveys_to_process = [
            s for s in campaign_meta.surveys if survey_id is None or s.id == survey_id
        ]
        if not surveys_to_process:
            raise ValueError(f"Survey {survey_id} not found in campaign {campaign_meta.name}.")

        for survey in surveys_to_process:
            self.station_session.set_survey(survey_id=survey.id)
            logger.info(f"Processing survey {survey.id}")
            self.prepare_single_garpos_survey(
                survey=survey,
                custom_filters=custom_filters,
                overwrite=overwrite,
            )

    def prepare_single_garpos_survey(
        self,
        survey: Survey,
        custom_filters: dict | None = None,
        overwrite: bool = False,
    ) -> None:
        """Prepare a single survey for GARPOS processing.

        Parameters
        ----------
        survey : Survey
            Survey metadata object describing the survey to process.
        custom_filters : dict or None, optional
            Override values for the survey filter configuration. ``None`` uses
            defaults derived from the survey type.
        overwrite : bool, optional
            If ``True``, regenerate output files even when they already exist.
            Default is ``False``.
        """

        site = self.station_session.site
        campaign_meta = self.station_session.campaign_meta
        assert site is not None and campaign_meta is not None

        survey_root = self.station_session.survey_dir
        campaign = self.station_session.ensure_campaign()
        tables = self.station_session.campaign_tables()

        shotdata_file_name = f"{survey.id}_{survey.type.value}_shotdata.csv".replace(" ", "")
        shotdata_path = survey_root / shotdata_file_name
        if not shotdata_path.exists():
            logger.warning(
                f"Shotdata file {shotdata_path} does not exist — skipping survey. "
                "Run parse_surveys first to generate shotdata CSVs."
            )
            return

        shot_data_raw = pd.read_csv(shotdata_path)
        if shot_data_raw.empty:
            logger.warning(
                f"No shot data found for survey {shotdata_path}, skipping shot data preparation."
            )
            return

        garpos_layout = self.prepare_garpos_survey()

        if not garpos_layout.settings_file.exists() or overwrite:
            GarposFixed()._to_datafile(garpos_layout.settings_file)

        filtered_path = shotdata_path.parent / f"{shotdata_path.stem}_filtered.csv"
        if filtered_path.exists():
            shot_data_filtered = pd.read_csv(filtered_path)
        else:
            shot_data_filtered = pd.DataFrame()

        if shot_data_filtered.empty or overwrite:
            filter_config = get_survey_filter_config(survey_type=survey.type)
            if custom_filters is not None:
                filter_config = validate_and_merge_config(
                    base_class=filter_config,
                    override_config=custom_filters,
                )
            shot_data_filtered = filter_shotdata(
                survey_type=survey.type,
                site=site,
                shot_data=shot_data_raw,
                kin_position=tables.kin_position,
                start_time=survey.start.replace(tzinfo=UTC),
                end_time=survey.end.replace(tzinfo=UTC),
                custom_filters=custom_filters,
            )
            if shot_data_filtered.empty:
                logger.warning(
                    f"No shot data remaining after filtering for survey "
                    f"{survey.id}, skipping survey."
                )
                return
            shot_data_filtered.to_csv(filtered_path)

        gp_transponders = GP_Transponders_from_benchmarks(
            coord_transformer=self._coord_transformer,
            survey=survey,
            site=site,
        )
        array_dpos_center = get_array_dpos_center(self._coord_transformer, gp_transponders)

        rectified_path = garpos_layout.root / f"{filtered_path.stem}_rectified.csv"
        if rectified_path.exists():
            shot_data_rectified = pd.read_csv(rectified_path)
        else:
            shot_data_rectified = pd.DataFrame()

        if shot_data_rectified.empty or overwrite:
            shot_data_rectified = prepare_shotdata_for_garpos(
                coord_transformer=self._coord_transformer,
                shodata_out_path=rectified_path,
                shot_data=shot_data_filtered,
                GPtransponders=gp_transponders,
            )
            if shot_data_rectified.empty:
                logger.warning(
                    f"No shot data remaining after rectification for survey "
                    f"{survey.id}, skipping survey."
                )
                return
            shot_data_rectified.to_csv(rectified_path)

        if not garpos_layout.svp_file.exists():
            if campaign.svp_file.exists():
                shutil.copy(campaign.svp_file, garpos_layout.svp_file)
            else:
                logger.warning(
                    f"No sound speed profile file found for campaign "
                    f"{campaign_meta.name}, GARPOS processing may fail."
                )

        if not garpos_layout.obs_file.exists() or overwrite:
            garpos_input = prepare_garpos_input_from_survey(
                shot_data_path=rectified_path,
                survey=survey,
                site=site,
                campaign=campaign_meta,
                ss_path=garpos_layout.svp_file,
                array_dpos_center=array_dpos_center,
                num_of_shots=len(shot_data_rectified),
                GPtransponders=gp_transponders,
            )
            site_config_update: GarposSiteConfig = get_garpos_site_config(survey.type)
            garpos_input_configured: GarposInput = apply_survey_config(
                site_config_update, garpos_input
            )
            garpos_input_configured.to_datafile(garpos_layout.obs_file)

    def get_qc_surveys(
        self,
        shotdata: ShotDataTable,
        start: datetime | None = None,
        end: datetime | None = None,
        survey_id: str | None = None,
    ) -> list[Survey]:
        """Resolve which survey(s) to process for the QC pipeline.

        Resolution order:

        1. If `start`/`end` are given, return a single ad hoc :class:`Survey`
           spanning that window (requires `survey_id`, since there is no
           metadata name to fall back on).
        2. Else, if the active campaign's metadata defines real surveys,
           return those directly — one per survey, using each survey's own
           start/end/benchmarkIDs, the same as the SV3 pipeline.
        3. Else, fall back to a single synthetic :class:`Survey` spanning all
           available shotdata for the campaign year.

        Parameters
        ----------
        shotdata : ShotDataTable
            Shotdata dataset from which unique calendar dates are read
            (only used for the case-3 fallback).
        start : datetime or None, optional
            Start of an explicit, ad hoc processing window. Must be given
            together with `end`. Default is ``None``.
        end : datetime or None, optional
            End of an explicit, ad hoc processing window. Must be given
            together with `start`. Default is ``None``.
        survey_id : str or None, optional
            Identifier for the ad hoc survey created when `start`/`end` are
            given. Required in that case. Default is ``None``.

        Returns
        -------
        list of Survey
            The survey(s) to process. Returns an empty list when case 3 is
            reached and no matching shotdata dates exist.

        Raises
        ------
        ValueError
            If only one of `start`/`end` is given, or if `start`/`end` are
            given without `survey_id`.
        """
        if start is not None or end is not None:
            if start is None or end is None:
                raise ValueError("start and end must both be provided together.")
            if not survey_id:
                raise ValueError("survey_id is required when start/end are provided explicitly.")
            return [
                Survey(id=survey_id, type="unknown", start=start, end=end, benchmarkIDs=[]),
            ]

        campaign_meta = self.station_session.campaign_meta
        if campaign_meta is not None and campaign_meta.surveys:
            return list(campaign_meta.surveys)

        # No surveys defined in metadata — fall back to the full campaign data window.
        surveys: list[Survey] = []
        dates: list[np.datetime64] = shotdata.get_unique_dates().tolist()
        if not dates:
            logger.warning("No shotdata dates found to build a QC survey window.")
            return surveys

        campaign_name = self.station_session.scope.campaign
        if campaign_name is None:
            return surveys
        current_year = int(campaign_name.split("_")[0])
        filtered_dates = sorted(d for d in dates if d.year == current_year)
        if not filtered_dates:
            logger.warning(
                f"No shotdata dates found for campaign year {current_year} "
                "to build a QC survey window."
            )
            return surveys

        start_time = (
            pd.Timestamp(filtered_dates[0])
            .tz_localize("UTC")
            .to_pydatetime()
            .replace(hour=0, minute=0, second=0, microsecond=0)
        )
        last_date = pd.Timestamp(filtered_dates[-1]).tz_localize("UTC").to_pydatetime()
        end_time = datetime.combine(last_date.date(), time.max).replace(tzinfo=UTC)

        surveys.append(
            Survey(
                id=campaign_name,
                type="unknown",
                start=start_time,
                end=end_time,
                benchmarkIDs=[],
            )
        )
        return surveys

    def parse_surveys_qc(
        self,
        shotdata: ShotDataTable | None = None,
        override: bool = False,
        start: datetime | None = None,
        end: datetime | None = None,
        survey_id: str | None = None,
    ) -> list[GARPOSLayout] | None:
        """Parse QC survey(s) and produce GARPOS input files.

        Parameters
        ----------
        shotdata : ShotDataTable or None, optional
            Refined QC shotdata; by default the active campaign's ``QCPIN``
            Level 2 shotdata.
        override : bool, optional
            If ``True``, regenerate all intermediate files even when they
            already exist. Default is ``False``.
        start, end, survey_id : optional
            Forwarded to :meth:`get_qc_surveys` to process an explicit, ad hoc
            time window instead of the campaign's defined surveys (or the
            full-campaign fallback). See :meth:`get_qc_surveys` for details.

        Returns
        -------
        list of GARPOSLayout or None
            A layout object for each successfully prepared survey, or
            ``None`` if rectification fails for any survey.
        """

        site = self.station_session.site
        campaign_meta = self.station_session.campaign_meta
        assert site is not None
        campaign = self.station_session.ensure_campaign()

        garpos_layouts: list[GARPOSLayout] = []
        if shotdata is None:
            shotdata = self.station_session.campaign_tables("QCPIN").shotdata
        surveys_to_process: list[Survey] = self.get_qc_surveys(
            shotdata, start=start, end=end, survey_id=survey_id
        )

        for survey in surveys_to_process:
            survey_dir = campaign.qc / survey.id
            survey_dir.mkdir(parents=True, exist_ok=True)

            shotdata_file_name = f"{survey.id}_{survey.type.value}_shotdata.csv".replace(" ", "")
            shotdata_dest = survey_dir / shotdata_file_name

            if not shotdata_dest.exists() or shotdata_dest.stat().st_size == 0 or override:
                df = shotdata.read_df(start=survey.start, end=survey.end)
                if df.empty:
                    logger.warning(
                        f"No shot data found for survey {survey.id} from "
                        f"{survey.start} to {survey.end}, skipping survey."
                    )
                    continue
                df.to_csv(shotdata_dest)
            else:
                df = pd.read_csv(shotdata_dest)

            garpos_layout = GARPOSLayout.for_survey(survey_dir)
            for d in garpos_layout.standard_dirs:
                d.mkdir(parents=True, exist_ok=True)

            if not garpos_layout.svp_file.exists() and campaign.svp_file.exists():
                shutil.copy(campaign.svp_file, garpos_layout.svp_file)

            if not garpos_layout.settings_file.exists() or override:
                GarposFixed()._to_datafile(garpos_layout.settings_file)

            rectified_path = garpos_layout.root / f"{shotdata_dest.stem}_rectified.csv"

            # Computed unconditionally: both are needed below regardless of whether
            # rectification actually re-runs this pass, and are cheap (geometry only,
            # no I/O) — unlike shotdata_rectified they don't need a cached-read path.
            gp_transponders = GP_Transponders_from_benchmarks(
                coord_transformer=self._coord_transformer,
                survey=survey,
                site=site,
                is_qc=True,
            )
            array_dpos_center = get_array_dpos_center(self._coord_transformer, gp_transponders)

            if not rectified_path.exists() or override:
                if rectified_path.exists():
                    shotdata_rectified = pd.read_csv(rectified_path)
                else:
                    shotdata_rectified = pd.DataFrame()

                if shotdata_rectified.empty or override:
                    shotdata_rectified = prepare_shotdata_for_garpos(
                        coord_transformer=self._coord_transformer,
                        shodata_out_path=rectified_path,
                        shot_data=df,
                        GPtransponders=gp_transponders,
                    )
                    if shotdata_rectified.empty:
                        logger.warning(
                            f"No shot data remaining after rectification for "
                            f"survey {survey.id}, skipping survey."
                        )
                        return None
                    shotdata_rectified.to_csv(rectified_path)
            else:
                shotdata_rectified = pd.read_csv(rectified_path)

            if not garpos_layout.obs_file.exists() or override:
                garpos_input = prepare_garpos_input_from_survey(
                    shot_data_path=rectified_path,
                    survey=survey,
                    site=site,
                    campaign=campaign_meta,
                    ss_path=garpos_layout.svp_file,
                    array_dpos_center=array_dpos_center,
                    num_of_shots=len(shotdata_rectified),
                    GPtransponders=gp_transponders,
                )
                site_config_update: GarposSiteConfig = get_garpos_site_config(survey.type)
                garpos_input_configured: GarposInput = apply_survey_config(
                    site_config_update, garpos_input
                )
                garpos_input_configured.to_datafile(garpos_layout.obs_file)

            garpos_layouts.append(garpos_layout)

        return garpos_layouts

    def _run_garpos(
        self,
        obsfile_path: Path,
        results_dir: Path,
        custom_settings: dict | InversionParams | None = None,
        run_id: int | str = 0,
        override: bool = False,
    ) -> Path:
        """Invoke the GARPOS solver for a single observation file."""

        garpos_fixed_params = self.garpos_fixed.model_copy()
        if custom_settings is not None:
            garpos_fixed_params.inversion_params = validate_and_merge_config(
                base_class=garpos_fixed_params.inversion_params,
                override_config=custom_settings,
            )

        # If a GARPOS_PATH source install is in use, fill in the Fortran lib
        # paths the inversion needs. The pip-installed `garpos` package
        # provides these internally, so missing values are not necessarily
        # an error here — surface them only if the inversion actually fails.
        if not garpos_fixed_params.lib_directory or not garpos_fixed_params.lib_raytrace:
            lib_paths = get_lib_paths()
            if lib_paths is not None:
                garpos_fixed_params.lib_directory, garpos_fixed_params.lib_raytrace = lib_paths

        garpos_input = GarposInput.from_datafile(obsfile_path)
        results_suffix = f"{garpos_input.survey_id}_{run_id}"
        results_path = results_dir / f"{results_suffix}-res.dat"

        if results_path.exists() and not override:
            print(f"Results already exist for {results_path!s}")
            return None
        logger.info(
            f"Running GARPOS model for {garpos_input.site_name}, {garpos_input.survey_id}. Run ID: {run_id}"
        )
        input_path = results_dir / f"_{run_id}_observation.ini"
        fixed_path = results_dir / f"_{run_id}_settings.ini"

        # A period of degraded GNSS tracking (too few satellites for a
        # well-determined fix) can leave a subset of shots with antenna
        # heights off by hundreds to thousands of meters. GARPOS's own
        # ray tracer rejects these with an unrecoverable sys.exit() deep in
        # a multiprocessing worker, which SystemExit-escapes Pool's
        # exception handling and hangs the pool forever instead of
        # surfacing an error. Drop them before they ever reach the solver.
        filtered_shot_data_path, n_dropped = drop_implausible_antenna_heights(
            garpos_input.shot_data, results_dir / f"_{run_id}_shotdata.csv"
        )
        if n_dropped:
            garpos_input.shot_data = filtered_shot_data_path
            garpos_input.n_shot -= n_dropped

        garpos_fixed_params._to_datafile(fixed_path)
        garpos_input.to_datafile(input_path)

        rf = get_drive_garpos()(
            str(input_path),
            str(fixed_path),
            str(results_dir) + "/",
            f"{garpos_input.survey_id}_{run_id}",
            13,
        )
        return rf

    def _run_garpos_survey_dir(
        self,
        garpos_survey_dir: GARPOSLayout,
        custom_settings: dict | InversionParams | None = None,
        run_id: int | str = 0,
        iterations: int = 1,
        override: bool = False,
    ) -> None:
        """Run the GARPOS model for a specific survey layout directory."""
        logger.debug(
            f"Running GARPOS model for survey {garpos_survey_dir.root.parent.name}. Run ID: {run_id}"
        )

        results_dir_main = garpos_survey_dir.results
        results_dir = results_dir_main / f"run_{run_id}"
        if results_dir.exists() and override:
            # Remove existing results directory if override is True
            try:
                shutil.rmtree(results_dir)
            except OSError as e:
                raise OSError(
                    f"Failed to remove existing results directory {results_dir}: {e}"
                ) from e

        elif results_dir.exists() and not override:
            logger.info(
                f"Results directory {results_dir} already exists. Use override=True to overwrite existing results."
            )
            return
        results_dir.mkdir(parents=True, exist_ok=True)

        obsfile_path = garpos_survey_dir.obs_file

        if not obsfile_path.exists():
            raise ValueError(f"Observation file not found at {obsfile_path}")

        initialInput = GarposInput.from_datafile(obsfile_path)

        for i in range(iterations):
            logger.info(
                f"Iteration {i + 1} of {iterations} for survey {garpos_survey_dir.root.parent.name}"
            )

            # Preserve the user-supplied run_id in result filenames so outputs
            # in run_<run_id>/ are labeled consistently. For multi-iteration
            # runs, append the iteration index to avoid filename collisions.
            iteration_run_id = str(run_id) if iterations == 1 else f"{run_id}_{i}"

            obsfile_path = self._run_garpos(
                custom_settings=custom_settings,
                obsfile_path=obsfile_path,
                results_dir=results_dir,
                run_id=iteration_run_id,
                override=override,
            )
            if iterations > 1 and i < iterations - 1:
                iterationInput = GarposInput.from_datafile(obsfile_path)
                delta_position = iterationInput.delta_center_position.get_position()
                iterationInput.array_center_enu.east += delta_position[0]
                iterationInput.array_center_enu.north += delta_position[1]
                iterationInput.array_center_enu.up += delta_position[2]
                # zero out delta position for next iteration
                iterationInput.delta_center_position = initialInput.delta_center_position
                iterationInput.to_datafile(obsfile_path)
            # Add array delta center position to the array center enu

        results = GarposInput.from_datafile(obsfile_path)
        process_garpos_results(results)

    def _run_garpos_survey(
        self,
        survey_id: str,
        custom_settings: dict | InversionParams | None = None,
        run_id: int | str = 0,
        iterations: int = 1,
        override: bool = False,
    ) -> None:
        """Run the GARPOS model for a survey identified by its string ID."""
        logger.debug(f"Running GARPOS model for survey {survey_id}. Run ID: {run_id}")
        try:
            self.set_survey(survey_id=survey_id)
        except ValueError as e:
            logger.warning(f"Skipping survey {survey_id}: {e}")
            return
        self._run_garpos_survey_dir(
            garpos_survey_dir=self.current_garpos_survey_dir,
            custom_settings=custom_settings,
            run_id=run_id,
            iterations=iterations,
            override=override,
        )

    def run_garpos(
        self,
        survey_id: str | None = None,
        run_id: int | str = 0,
        iterations: int = 1,
        override: bool = False,
        custom_settings: dict | InversionParams | None = None,
        surveys: list[GARPOSLayout] | None = None,
    ) -> None:
        """Run the GARPOS inversion for specified surveys or all campaign surveys.

        Parameters
        ----------
        survey_id : str or None, optional
            Identifier of the survey to process. ``None`` processes every
            survey in the active campaign (ignored when ``surveys`` is given).
        run_id : int or str, optional
            Label for this inversion run. Default is ``0``.
        iterations : int, optional
            Number of sequential inversion iterations to perform. Default is
            ``1``.
        override : bool, optional
            If ``True``, remove and replace existing run directories. Default
            is ``False``.
        custom_settings : dict or InversionParams or None, optional
            Custom inversion settings to merge into the current configuration.
            ``None`` uses the settings stored on :attr:`garpos_fixed`.
        surveys : list of GARPOSLayout or None, optional
            Pre-resolved layout objects to run. When supplied, ``survey_id``
            is ignored and each layout is processed directly.
        """

        logger.info(f"Running GARPOS model. Run ID: {run_id}")
        if surveys is None:
            surveys_to_process = (
                [s.id for s in self.station_session.campaign_meta.surveys]
                if survey_id is None
                else [survey_id]
            )
        elif all(isinstance(s, GARPOSLayout) for s in surveys):
            for garpos_survey_dir in surveys:
                self._run_garpos_survey_dir(
                    garpos_survey_dir=garpos_survey_dir,
                    custom_settings=custom_settings,
                    run_id=run_id,
                    iterations=iterations,
                    override=override,
                )
            return

        for sid in surveys_to_process:
            logger.info(f"Running GARPOS model for survey {sid}. Run ID: {run_id}")
            self._run_garpos_survey(
                survey_id=sid,
                run_id=run_id,
                override=override,
                iterations=iterations,
                custom_settings=dict(custom_settings).get("inversion_params")
                if custom_settings
                else None,
            )

    def plot_shotdata_replies_per_transponder(
        self,
        savefig: bool = False,
        showfig: bool = True,
    ) -> None:
        """Plot shotdata reply percentages per transponder for the active campaign.

        Parameters
        ----------
        savefig : bool, optional
            If ``True``, save the figure as a PNG file in the campaign root.
            Default is ``False``.
        showfig : bool, optional
            If ``True``, display the figure interactively. Default is ``True``.
        """
        metadata_surveys = []
        site = self.station_session.site
        if site is not None:
            for campaign in site.campaigns:
                if campaign.name == self.station_session.scope.campaign:
                    metadata_surveys = campaign.surveys
                    break

        metadata_time_windows = {}
        shotdata_time_windows = {}
        shotdata_dfs = {}
        shotdata_filtered_dfs = {}
        survey_id_to_type = {s.id: s.type.value for s in metadata_surveys}
        campaign_meta = self.station_session.campaign_meta
        survey_names = sorted(s.id for s in campaign_meta.surveys) if campaign_meta else []
        for survey_name in survey_names:
            if survey_name in survey_id_to_type:
                for survey in metadata_surveys:
                    if survey.id == survey_name:
                        metadata_start = survey.start.replace(tzinfo=UTC)
                        metadata_end = survey.end.replace(tzinfo=UTC)
                        metadata_time_windows[survey_name] = (
                            metadata_start,
                            metadata_end,
                        )
                    continue
                try:
                    survey_root = self.station_session.ensure_campaign().root / survey_name
                    survey_type = survey_id_to_type[survey_name]
                    shotdata_filepath = (
                        survey_root / f"{survey_name}_{survey_type}_shotdata.csv".replace(" ", "")
                    )
                    shotdata_df = pd.read_csv(shotdata_filepath, sep=",", header=0, index_col=0)
                    shotdata_dfs[survey_name] = shotdata_df
                    # use utc
                    start = datetime.fromtimestamp(shotdata_df["pingTime"].iloc[0], tz=UTC)
                    end = datetime.fromtimestamp(shotdata_df["pingTime"].iloc[-1], tz=UTC)
                    shotdata_time_windows[survey_name] = (start, end)

                    shotdata_filtered_filepath = (
                        survey_root / f"{shotdata_filepath.stem}_filtered.csv"
                    )
                    shotdata_filtered_df = pd.read_csv(
                        shotdata_filtered_filepath, sep=",", header=0, index_col=0
                    )
                    shotdata_filtered_dfs[survey_name] = shotdata_filtered_df

                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Skipping survey {survey_name}: {e}")

        self._plot_shotdata_replies_per_transponder(
            shotdata_dfs=shotdata_dfs,
            shotdata_filtered_dfs=shotdata_filtered_dfs,
            metadata_time_windows=metadata_time_windows,
            metadata_surveys=metadata_surveys,
            savefig=savefig,
            showfig=showfig,
        )

    def plot_shotdata_replies_per_transponder_qc(
        self,
        shotdata: ShotDataTable | None = None,
        savefig: bool = False,
        showfig: bool = True,
        start: datetime | None = None,
        end: datetime | None = None,
        survey_id: str | None = None,
    ) -> None:
        """Plot shotdata reply percentages per transponder for the QC pipeline.

        QC survey directories live outside the SV3 campaign/survey directory
        structure (see `parse_surveys_qc`), so shotdata is read directly from
        the QC survey directories (`campaign.qc / survey.id`) rather than from
        `campaign_meta.surveys`. "Filtered" here is the rectified shotdata CSV
        (the closest QC analog to SV3's `_filtered.csv`, since QC doesn't have
        a separate pre-rectification filtering step).

        Parameters
        ----------
        shotdata : ShotDataTable or None, optional
            Refined QC shotdata, as passed to `parse_surveys_qc`; by default
            the active campaign's ``QCPIN`` Level 2 shotdata.
        savefig : bool, optional
            If ``True``, save the figure as a PNG file in the campaign root.
            Default is ``False``.
        showfig : bool, optional
            If ``True``, display the figure interactively. Default is ``True``.
        start, end, survey_id : optional
            Forwarded to :meth:`get_qc_surveys` to plot an explicit, ad hoc
            time window instead of the campaign's defined surveys (or the
            full-campaign fallback).
        """
        campaign = self.station_session.ensure_campaign()
        if shotdata is None:
            shotdata = self.station_session.campaign_tables("QCPIN").shotdata
        surveys = self.get_qc_surveys(shotdata, start=start, end=end, survey_id=survey_id)

        metadata_time_windows = {}
        shotdata_dfs = {}
        shotdata_filtered_dfs = {}
        for survey in surveys:
            try:
                survey_dir = campaign.qc / survey.id
                shotdata_file_name = f"{survey.id}_{survey.type.value}_shotdata.csv".replace(
                    " ", ""
                )
                shotdata_filepath = survey_dir / shotdata_file_name
                shotdata_df = pd.read_csv(shotdata_filepath, sep=",", header=0, index_col=0)
                shotdata_dfs[survey.id] = shotdata_df
                metadata_time_windows[survey.id] = (
                    survey.start.replace(tzinfo=UTC),
                    survey.end.replace(tzinfo=UTC),
                )

                garpos_layout = GARPOSLayout.for_survey(survey_dir)
                rectified_files = list(garpos_layout.root.glob("*_rectified.csv"))
                if not rectified_files:
                    continue
                shotdata_filtered_df = pd.read_csv(
                    rectified_files[0], sep=",", header=0, index_col=0
                ).rename(columns={"MT": "transponderID", "ST": "pingTime"})
                shotdata_filtered_dfs[survey.id] = shotdata_filtered_df

            except Exception as e:  # noqa: BLE001
                logger.warning(f"Skipping survey {survey.id}: {e}")

        self._plot_shotdata_replies_per_transponder(
            shotdata_dfs=shotdata_dfs,
            shotdata_filtered_dfs=shotdata_filtered_dfs,
            metadata_time_windows=metadata_time_windows,
            metadata_surveys=surveys,
            savefig=savefig,
            showfig=showfig,
        )

    def _plot_shotdata_replies_per_transponder(
        self,
        shotdata_dfs: dict,
        shotdata_filtered_dfs: dict,
        metadata_time_windows: dict,
        metadata_surveys: list,
        savefig: bool = False,
        showfig: bool = True,
    ) -> None:
        """Render the shotdata-reply-percentage figure shared by the SV3 and QC callers."""
        fig, axs = plt.subplots(3, 1, figsize=(20, 15), sharex=False)
        for i, (survey_name, shotdata_df) in enumerate(shotdata_dfs.items()):
            try:
                unique_ids = shotdata_df["transponderID"].unique()
                for j, transponder_id in enumerate(unique_ids):
                    df = shotdata_df[shotdata_df["transponderID"] == transponder_id]
                    filtered_df = shotdata_filtered_dfs[survey_name][
                        shotdata_filtered_dfs[survey_name]["transponderID"] == transponder_id
                    ]
                    # # Resample the data to 10 minute intervals and count replies
                    df = df.set_index(pd.to_datetime(df["pingTime"], unit="s"))
                    filtered_df = filtered_df.set_index(
                        pd.to_datetime(filtered_df["pingTime"], unit="s")
                    )
                    replies_per_bin = df["pingTime"].resample("10min").count()
                    filtered_replies_per_bin = filtered_df["pingTime"].resample("10min").count()
                    axs[j].scatter(
                        replies_per_bin.index,
                        replies_per_bin.values / 40 * 100,
                        label=f"{survey_name} - {transponder_id}",
                        s=10,
                        color="black",
                    )
                    axs[j].scatter(
                        filtered_replies_per_bin.index,
                        filtered_replies_per_bin.values / 40 * 100,
                        label=f"{survey_name} - {transponder_id} (Filtered)",
                        s=10,
                        color=colors[(i) % len(colors)],
                    )
                    total_pings = shotdata_df["pingTime"].nunique()
                    survey_midpoint = (
                        metadata_time_windows[survey_name][0]
                        + (
                            metadata_time_windows[survey_name][1]
                            - metadata_time_windows[survey_name][0]
                        )
                        / 2
                    )
                    axs[j].text(
                        survey_midpoint,
                        110,
                        f"{survey_name}\n{next((survey.type.value for survey in metadata_surveys if survey.id == survey_name), 'Unknown')}\ntotal pings: {total_pings}\ntotal replies: {replies_per_bin.sum()}\nfiltered replies: {filtered_replies_per_bin.sum()}\nfiltered reply %: {filtered_replies_per_bin.sum() / total_pings * 100:.2f}%",
                        fontsize=12,
                        ha="center",
                    )
                    axs[j].set_xlabel("Time")
                    axs[j].set_ylabel("% Expected replies per 10 min bin")
                    axs[j].set_ylim(0, 150)
                    axs[j].axvspan(
                        xmin=metadata_time_windows[survey_name][0],
                        xmax=metadata_time_windows[survey_name][1],
                        color=colors[(i) % len(colors)],
                        linestyle="--",
                        linewidth=1,
                        alpha=0.1,
                    )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Error processing {survey_name}: {e}")
        fig.suptitle(
            f"Shotdata Reply Percentages for {self.station_session.scope.station} {self.station_session.scope.campaign}"
        )
        axs[0].set_title(f"{self.station_session.scope.station} Transponder 5209")
        axs[1].set_title(f"{self.station_session.scope.station} Transponder 5210")
        axs[2].set_title(f"{self.station_session.scope.station} Transponder 5211")
        fig.tight_layout()
        if showfig:
            plt.show()

        fig_path = f"{self.station_session.ensure_campaign().root}/{self.station_session.scope.station}_{self.station_session.scope.campaign}_shotdata_replies.png"
        if savefig:
            logger.info(f"Saving figure to {fig_path}")
            plt.savefig(
                fig_path,
                dpi=300,
                bbox_inches="tight",
                pad_inches=0.1,
            )

    def plot_residuals_per_transponder_before_and_after(
        self,
        survey_id: str,
        run_id: int | str = 0,
        subplots: bool = True,
        point_size: float = 1,
        savefig: bool = False,
        showfig: bool = True,
        ymin: float | None = None,
        ymax: float | None = None,
    ):
        """Plot per-transponder range residuals before and after inversion.

        Parameters
        ----------
        survey_id : str
            Identifier of the survey whose residuals will be plotted.
        run_id : int or str, optional
            Run identifier selecting which result directory to read. Default is
            ``0``.
        subplots : bool, optional
            If ``True``, draw one subplot per transponder. If ``False``, overlay
            all transponders on a single axes (color = transponder, opacity =
            raw vs. unflagged). Default is ``True``.
        point_size : float, optional
            Marker size passed to ``scatter``. Default is ``1``.
        savefig : bool, optional
            If ``True``, save the figure as a PNG file. Default is ``False``.
        showfig : bool, optional
            If ``True``, display the figure interactively. Default is ``True``.
        ymin : float or None, optional
            Lower y-axis limit for the residual plots. ``None`` leaves that
            bound auto-scaled. Default is ``None``.
        ymax : float or None, optional
            Upper y-axis limit for the residual plots. ``None`` leaves that
            bound auto-scaled. Default is ``None``.
        """
        surveys_to_process = []
        for survey in self.station_session.campaign_meta.surveys:
            if survey.id == survey_id or survey_id is None:
                surveys_to_process.append((survey.id, survey.type.value))

        for sid, _ in surveys_to_process:
            try:
                self.set_survey(sid)
                self._plot_residuals_per_transponder_before_and_after(
                    survey_id=sid,
                    run_id=run_id,
                    subplots=subplots,
                    point_size=point_size,
                    savefig=savefig,
                    showfig=showfig,
                    ymin=ymin,
                    ymax=ymax,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Skipping plotting for survey {sid}: {e}")
                continue

    def _plot_residuals_per_transponder_before_and_after(
        self,
        survey_id: str,
        run_id: int | str = 0,
        subplots: bool = True,
        point_size: float = 1,
        savefig: bool = False,
        showfig: bool = True,
        ymin: float | None = None,
        ymax: float | None = None,
    ):
        """Plot flagged vs unflagged residuals, optionally as one subplot per transponder."""
        results_dir: Path = self.current_garpos_survey_dir.results
        run_dir = results_dir / f"run_{run_id}"
        if not run_dir.exists():
            raise FileNotFoundError(f"Run directory {run_dir} does not exist.")

        garpos_results = GarposInput.from_datafile(self._load_results_file(run_dir))

        results_df_raw = pd.read_csv(garpos_results.shot_data)
        results_df_raw = ObservationData.validate(results_df_raw, lazy=True)
        results_df_raw["time"] = results_df_raw.ST.apply(
            lambda x: datetime.fromtimestamp(x, tz=UTC)
        )
        df_filter_2 = ~results_df_raw["flag"]
        results_df = results_df_raw[df_filter_2]
        unique_ids = results_df_raw["MT"].unique()
        transponder_colors = ["green", "orange", "blue"]

        fig_suptitle = (
            f"Residuals for {self.station_session.scope.station} {survey_id} (Run {run_id})"
        )
        if subplots:
            # make a plot with 3 subplots showing ResiRange vs time for each unique_id
            fig, axs = plt.subplots(3, 1, figsize=(20, 8), sharex=True)
            fig.suptitle(fig_suptitle)
            for i, unique_id in enumerate(unique_ids):
                transponder_df_raw = results_df_raw[results_df_raw["MT"] == unique_id].sort_values(
                    "time"
                )
                transponder_df = results_df[results_df["MT"] == unique_id].sort_values("time")
                axs[i].scatter(
                    transponder_df_raw["time"],
                    transponder_df_raw["ResiRange"],
                    s=point_size,
                    label=f"{unique_id}_raw {transponder_df_raw['time'].count()}",
                    color="blue",
                )
                percent_remaining = round(
                    transponder_df["time"].count() / transponder_df_raw["time"].count() * 100,
                    1,
                )
                axs[i].scatter(
                    transponder_df["time"],
                    transponder_df["ResiRange"],
                    s=point_size,
                    label=f"{unique_id}_unflagged {transponder_df['time'].count()} ({percent_remaining} %)",
                    color="orange",
                )
                axs[i].set_ylabel("Residual (m)")
                axs[i].legend(loc="upper right")
                axs[i].grid()
                axs[i].set_ylim(ymin, ymax)
            axs[-1].set_xlabel("Time")
            for ax in axs:
                ax.grid()
        else:
            # Overlay all transponders on one axes: color identifies the
            # transponder, opacity distinguishes raw (faded) from unflagged
            # (solid), since both dimensions can't be encoded via color alone.
            fig, ax = plt.subplots(figsize=(20, 8))
            fig.suptitle(fig_suptitle)
            for i, unique_id in enumerate(unique_ids):
                color = transponder_colors[i % len(transponder_colors)]
                transponder_df_raw = results_df_raw[results_df_raw["MT"] == unique_id].sort_values(
                    "time"
                )
                transponder_df = results_df[results_df["MT"] == unique_id].sort_values("time")
                ax.scatter(
                    transponder_df_raw["time"],
                    transponder_df_raw["ResiRange"],
                    s=point_size,
                    alpha=0.3,
                    label=f"{unique_id}_raw {transponder_df_raw['time'].count()}",
                    color=color,
                )
                percent_remaining = round(
                    transponder_df["time"].count() / transponder_df_raw["time"].count() * 100,
                    1,
                )
                ax.scatter(
                    transponder_df["time"],
                    transponder_df["ResiRange"],
                    s=point_size,
                    alpha=1.0,
                    label=f"{unique_id}_unflagged {transponder_df['time'].count()} ({percent_remaining} %)",
                    color=color,
                )
            ax.set_ylabel("Residual (m)")
            ax.set_xlabel("Time")
            ax.legend(loc="upper right")
            ax.grid()
            ax.set_ylim(ymin, ymax)
        plt.xticks(rotation=45)
        plt.tight_layout()
        fig_path = f"{self.current_garpos_survey_dir.results}/{self.station_session.scope.station}_{survey_id}_flagged_residuals.png"
        if savefig:
            logger.info(f"Saving figure to {fig_path}")
            plt.savefig(
                fig_path,
                dpi=300,
                bbox_inches="tight",
                pad_inches=0.1,
            )
        if showfig:
            plt.show()

    def plot_remaining_residuals_per_transponder(
        self,
        survey_id: str,
        run_id: int | str = 0,
        subplots: bool = True,
        point_size: float = 1,
        savefig: bool = False,
        showfig: bool = True,
        ymin: float | None = None,
        ymax: float | None = None,
    ) -> None:
        """Plot the remaining (unflagged) residuals for each transponder.

        Parameters
        ----------
        survey_id : str
            Identifier of the survey to plot results for.
        run_id : int or str, optional
            Run identifier selecting which result directory to read. Default is
            ``0``.
        subplots : bool, optional
            If ``True``, draw one subplot per transponder. If ``False``, overlay
            all transponders on a single axes. Default is ``True``.
        point_size : float, optional
            Marker size passed to ``scatter``. Default is ``1``.
        savefig : bool, optional
            If ``True``, save the figure as a PNG file. Default is ``False``.
        showfig : bool, optional
            If ``True``, display the figure interactively. Default is ``True``.
        ymin : float or None, optional
            Lower y-axis limit for the residual plots. ``None`` leaves that
            bound auto-scaled. Default is ``None``.
        ymax : float or None, optional
            Upper y-axis limit for the residual plots. ``None`` leaves that
            bound auto-scaled. Default is ``None``.
        """
        surveys_to_process = []
        for survey in self.station_session.campaign_meta.surveys:
            if survey.id == survey_id or survey_id is None:
                surveys_to_process.append((survey.id, survey.type.value))

        for sid, _ in surveys_to_process:
            try:
                self.set_survey(sid)
                self._plot_remaining_residuals_per_transponder(
                    survey_id=sid,
                    run_id=run_id,
                    subplots=subplots,
                    point_size=point_size,
                    savefig=savefig,
                    showfig=showfig,
                    ymin=ymin,
                    ymax=ymax,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Skipping plotting for survey {sid}: {e}")
                continue

    def _plot_remaining_residuals_per_transponder(
        self,
        survey_id: str,
        run_id: int | str = 0,
        subplots: bool = True,
        point_size: float = 1,
        savefig: bool = False,
        showfig: bool = True,
        ymin: float | None = None,
        ymax: float | None = None,
    ):
        """Render unflagged residuals for a single survey, optionally as subplots."""
        results_dir: Path = self.current_garpos_survey_dir.results
        run_dir = results_dir / f"run_{run_id}"
        if not run_dir.exists():
            raise FileNotFoundError(f"Run directory {run_dir} does not exist.")

        garpos_results = GarposInput.from_datafile(self._load_results_file(run_dir))

        results_df_raw = pd.read_csv(garpos_results.shot_data)
        results_df_raw = ObservationData.validate(results_df_raw, lazy=True)
        results_df_raw["time"] = results_df_raw.ST.apply(
            lambda x: datetime.fromtimestamp(x, tz=UTC)
        )
        df_filter_2 = ~results_df_raw["flag"]
        results_df = results_df_raw[df_filter_2]
        unique_ids = results_df_raw["MT"].unique()
        transponder_colors = ["green", "orange", "blue"]
        if subplots:
            # make a plot with 3 subplots showing ResiRange vs time for each unique_id
            fig, axs = plt.subplots(3, 1, figsize=(20, 8), sharex=True)
            fig.suptitle(
                f"Residuals for {self.station_session.scope.station} {survey_id} (Run {run_id})"
            )
            for i, unique_id in enumerate(unique_ids):
                transponder_df = results_df[results_df["MT"] == unique_id].sort_values("time")
                axs[i].scatter(
                    transponder_df["time"],
                    transponder_df["ResiRange"],
                    s=point_size,
                    label=f"{unique_id}_unflagged {transponder_df['time'].count()}",
                    color=transponder_colors[i],
                )
                axs[i].set_ylabel("Residual (m)")
                axs[i].legend(loc="upper right")
                axs[i].grid()
                axs[i].set_ylim(ymin, ymax)
            axs[-1].set_xlabel("Time")
            plt.xticks(rotation=45)
            # add gridlines
            for ax in axs:
                ax.grid()
        else:
            fig, ax = plt.subplots(figsize=(20, 8))
            for i, unique_id in enumerate(unique_ids):
                transponder_df = results_df[results_df["MT"] == unique_id].sort_values("time")
                ax.scatter(
                    transponder_df["time"],
                    transponder_df["ResiRange"],
                    s=point_size,
                    label=f"{unique_id}_unflagged {transponder_df['time'].count()}",
                    color=transponder_colors[i],
                )
            ax.set_ylabel("Residual (m)")
            ax.legend()
            ax.grid()
            ax.set_xlabel("Time")
            plt.xticks(rotation=45)
            # add gridlines
            ax.grid()
            ax.set_ylim(ymin, ymax)
        plt.tight_layout()
        fig_path = f"{self.current_garpos_survey_dir.results}/{self.station_session.scope.station}_{survey_id}_garpos_residuals.png"
        if savefig:
            logger.info(f"Saving figure to {fig_path}")
            plt.savefig(
                fig_path,
                dpi=300,
                bbox_inches="tight",
                pad_inches=0.1,
            )
        if showfig:
            plt.show()

    def plot_ts_results(
        self,
        survey_id: str | None = None,
        run_id: int | str = 0,
        res_filter: float = 10,
        savefig: bool = False,
        showfig: bool = True,
    ) -> None:
        """Plot time series results for a given survey.

        Parameters
        ----------
        survey_id : str or None, optional
            Identifier of the survey to plot. ``None`` plots all surveys in the
            active campaign. Default is ``None``.
        run_id : int or str, optional
            Run identifier selecting which result directory to read. Default is
            ``0``.
        res_filter : float, optional
            Maximum absolute residual value (metres) shown in the time-series
            and histogram panels. Default is ``10``.
        savefig : bool, optional
            If ``True``, save the figure as a PNG file in the run directory.
            Default is ``False``.
        showfig : bool, optional
            If ``True``, display the figure interactively. Default is ``True``.
        """
        surveys_to_process = []
        for survey in self.station_session.campaign_meta.surveys:
            if survey.id == survey_id or survey_id is None:
                surveys_to_process.append((survey.id, survey.type.value))

        for sid, survey_type in surveys_to_process:
            try:
                self.set_survey(sid)
                self._plot_ts_results(
                    survey_id=sid,
                    survey_type=survey_type,
                    run_id=run_id,
                    res_filter=res_filter,
                    savefig=savefig,
                    showfig=showfig,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Skipping plotting for survey {sid}: {e}")
                continue

    def _plot_ts_results(
        self,
        survey_id: str,
        survey_type: str | None = None,
        run_id: int | str = 0,
        res_filter: float = 10,
        savefig: bool = False,
        showfig: bool = True,
        results_dir: Path | None = None,
    ) -> None:
        """Render the full time-series results figure for a single survey."""

        results_dir: Path = (
            self.current_garpos_survey_dir.results if results_dir is None else results_dir
        )
        run_dir = results_dir / f"run_{run_id}"
        if not run_dir.exists():
            raise FileNotFoundError(f"Run directory {run_dir} does not exist.")

        try:
            garpos_results = GarposInput.from_datafile(self._load_results_file(run_dir))
        except FileNotFoundError as e:
            logger.warning(str(e))
            return

        array_enu = garpos_results.array_center_enu
        array_dpos = garpos_results.delta_center_position
        if array_enu is None or array_dpos is None:
            raise ValueError("Array center or delta position not found in GARPOS results.")

        # `array_center_enu`, as written to a results file, is already the array's
        # final converged centroid (mean of transponder positions after
        # `delta_center_position` is applied to each) — it does not need
        # `delta_center_position` added again.
        array_final_position = array_enu

        results_df_raw = pd.read_csv(garpos_results.shot_data)
        results_df_raw = ObservationData.validate(results_df_raw, lazy=True)
        results_df_raw["time"] = results_df_raw.ST.apply(
            lambda x: datetime.fromtimestamp(x, tz=UTC)
        )
        df_filter_1 = results_df_raw["ResiRange"].abs() < res_filter
        df_filter_2 = results_df_raw["flag"].eq(False)
        results_df = results_df_raw[df_filter_1 & df_filter_2]
        # Use raw IDs so we allocate plot space for every transponder present,
        # even if a transponder has no points after filtering.
        unique_ids = results_df_raw["MT"].unique()

        # Build a plot plan so we don't create empty (extra) subplots.
        # Always include the unfiltered plot when raw data exists; include the
        # filtered plot only when there are points after filtering.
        plot_plan: list[tuple[str, str]] = []
        for unique_id in unique_ids:
            df_raw_transponder = results_df_raw[results_df_raw["MT"] == unique_id]
            if not df_raw_transponder.empty:
                plot_plan.append((unique_id, "unfiltered"))
            df_filtered_transponder = results_df[results_df["MT"] == unique_id]
            if not df_filtered_transponder.empty:
                plot_plan.append((unique_id, "filtered"))

        # Number of time-series subplot rows (each entry in plot_plan is one row)
        total_rows = len(plot_plan)

        # Dynamic figure sizing:
        # - ~1 inch per time-series subplot row.
        # - fixed extra inches for map/box/hist panels, spacer, and top text.
        # Slightly > 1 inch per plot row to leave room for titles.
        ts_row_height_in = 1.2
        extra_height_in = 8.0
        spacer_rows = 2  # gap between last time-series x ticks and lower panels
        lower_panel_rows = 6  # box (3) + hist (3), map shares these rows on the right
        min_extra_rows = spacer_rows + lower_panel_rows
        extra_rows = max(int(np.ceil(extra_height_in / ts_row_height_in)), min_extra_rows)
        total_height = (total_rows + extra_rows) * ts_row_height_in

        plt.figure(figsize=(20, total_height))
        title = f"{self.station_session.scope.station}"
        if survey_type is not None:
            title += f" {survey_type}"
        title += f" Survey {survey_id} Results"
        plt.suptitle(title, x=0.6, y=0.96, fontsize=16)  # Move title higher up
        # GridSpec: with the figure height above, 1 row ~= 1 inch.
        gs = gridspec.GridSpec(total_rows + extra_rows, 16, hspace=1.35, wspace=0.35)

        # Adjust subplot parameters to add more space at the top
        plt.subplots_adjust(top=0.90, left=0.04, right=0.99, bottom=0.06)

        dpos_std = array_dpos.get_std_dev()
        dpos = array_dpos.get_position()
        figure_text = f"Array Final Position: East {array_final_position.east:.4f} m, North {array_final_position.north:.4f} m, Up {array_final_position.up:.4f} m\n"
        figure_text += f" Sig East {dpos_std[0]:.2f} m  Sig North {dpos_std[1]:.2f} m  Sig Up {dpos_std[2]:.2f} m \n"
        figure_text += f"Array Delta Position :  East {dpos[0]:.3f} m, North {dpos[1]:.3f} m, Up {dpos[2]:.3f} m \n"
        for _, transponder in enumerate(garpos_results.transponders):
            try:
                # Per GARPOS's own internal position formula (sta0 = MT_dPos +
                # dCentPos), a transponder's `position_enu` alone is not yet its
                # final position — the shared array correction must be added.
                tsp_pos = transponder.position_enu.get_position()
                dpos = [
                    tsp_pos[0] + array_dpos.east,
                    tsp_pos[1] + array_dpos.north,
                    tsp_pos[2] + array_dpos.up,
                ]
                figure_text += f"TSP {transponder.id} : East {dpos[0]:.3f} m, North {dpos[1]:.3f} m, Up {dpos[2]:.3f} m \n"
            except ValueError:
                figure_text += f"TSP {transponder.id} : No results found\n"

        print(figure_text)

        lower_start = total_rows + spacer_rows

        """
            Plot the waveglider track and transponder positions
            """
        # Make the ENU track plot larger: more columns and a bit more height.
        ax3 = plt.subplot(gs[lower_start : (lower_start + 6), 9:])
        ax3.set_aspect("equal", "box")
        ax3.set_xlabel("East (m)")
        ax3.set_ylabel("North (m)", labelpad=-1)
        colormap_times = results_df_raw.ST.to_numpy()
        colormap_times_scaled = (colormap_times - colormap_times.min()) / 3600
        norm = Normalize(
            vmin=0,
            vmax=(colormap_times.max() - colormap_times.min()) / 3600,
        )
        sc = ax3.scatter(
            results_df_raw["ant_e0"],
            results_df_raw["ant_n0"],
            c=colormap_times_scaled,
            cmap="viridis",
            label="Vessel",
            norm=norm,
            alpha=0.25,
        )
        ax3.scatter(0, 0, label="Origin", color="magenta", s=100)

        """
        Plot the time series of residuals - separate plot for each transponder
        """

        # Color mapping per transponder ID
        id_colors = {uid: colors[idx % len(colors)] for idx, uid in enumerate(unique_ids)}

        # Plot separate unfiltered/filtered plots based on plot_plan
        shared_ax = None
        for row_idx, (unique_id, kind) in enumerate(plot_plan):
            if shared_ax is None:
                ax_ts = plt.subplot(gs[row_idx : row_idx + 1, 1:14])
                shared_ax = ax_ts
            else:
                ax_ts = plt.subplot(gs[row_idx : row_idx + 1, 1:14], sharex=shared_ax)

            if kind == "unfiltered":
                df_ts = results_df_raw[results_df_raw["MT"] == unique_id].sort_values("time")
                title_ts = f"Transponder {unique_id} - Unfiltered Data"
                label_ts = f"{unique_id} Unfiltered"
            else:
                df_ts = results_df[results_df["MT"] == unique_id].sort_values("time")
                title_ts = f"Transponder {unique_id} - Filtered Data (|residuals| < {res_filter}m, flag=False)"
                label_ts = f"{unique_id} Filtered"

            # ax_ts.plot(
            #     df_ts["time"],
            #     df_ts["ResiRange"].abs(),
            #     label=label_ts,
            #     color=id_colors.get(unique_id, "black"),
            #     linewidth=1,
            #     alpha=0.85,
            # )
            ax_ts.scatter(
                df_ts["time"],
                df_ts["ResiRange"].abs(),
                label=label_ts,
                c=id_colors.get(unique_id, "black"),
                linewidths=3,
            )
            ax_ts.set_title(title_ts, fontsize=11, pad=6)
            ax_ts.legend(loc="upper right")
            ax_ts.grid(True, alpha=0.3)

            # Hide datetime ticks on all but the bottom-most time-series plot
            if row_idx < (len(plot_plan) - 1):
                ax_ts.tick_params(
                    axis="x",
                    which="both",
                    bottom=False,
                    top=False,
                    labelbottom=False,
                    labeltop=False,
                )
            else:
                ax_ts.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d %H"))
                ax_ts.xaxis.set_major_locator(mdates.HourLocator(interval=6))
                ax_ts.set_xlabel("Time - Month / Day / Hour")
                plt.setp(ax_ts.xaxis.get_majorticklabels(), rotation=45, ha="right")

        # Create a y-label subplot on the left side
        ax_ylabel = plt.subplot(gs[:total_rows, 0])
        ax_ylabel.text(
            0.5,
            0.5,
            "Range-Residuals (m)",
            rotation=90,
            va="center",
            ha="center",
            fontsize=14,
            weight="bold",
            transform=ax_ylabel.transAxes,
        )
        ax_ylabel.axis("off")  # Hide the axes

        for transponder in garpos_results.transponders:
            try:
                idx = unique_ids.tolist().index(transponder.id)
                ax3.scatter(
                    transponder.position_enu.east,
                    transponder.position_enu.north,
                    label=f"{transponder.id}",
                    color=colors[idx % len(colors)],
                    s=100,
                )
            except ValueError as e:
                logger.warning(
                    f"Transponder {transponder.id} not found in results, skipping plotting. {e}"
                )
        plt.colorbar(sc, label="Time (hr)", norm=norm)
        ax3.legend()

        """
            Plot the residual range boxplot and histogram
            """
        ax2 = plt.subplot(gs[lower_start : (lower_start + 3), :9])
        resiRange = results_df_raw["ResiRange"].abs()

        resiRange_np = resiRange.to_numpy()
        resiRange_filter = np.abs(resiRange_np) < 50
        resiRange = resiRange[resiRange_filter]
        max_value = resiRange.max()
        flier_props = {"marker": ".", "markerfacecolor": "r", "markersize": 5, "alpha": 0.25}
        ax2.boxplot(resiRange.to_numpy(), vert=False, flierprops=flier_props)
        # keep axis plot limit slightly larger than max value for visibility
        ax2.set_xlim(0, max_value * 1.1)
        median = resiRange.median()
        q1 = resiRange.quantile(0.25)
        q3 = resiRange.quantile(0.75)
        ax2.text(
            0.5,
            1.2,
            f"Median: {median:.2f} , IQR 1: {q1:.2f}, IQR 3: {q3:.2f}",
            fontsize=10,
            verticalalignment="center",
            horizontalalignment="center",
        )
        ax2.set_xlabel("Residual Range (m)", labelpad=-1)
        ax2.yaxis.set_visible(False)
        ax2.set_title("Box Plot of Residual Range Values")
        bins = np.arange(0, res_filter, 0.05)
        counts, bins = np.histogram(resiRange_np, bins=bins, density=True)
        ax4 = plt.subplot(gs[(lower_start + 3) : (lower_start + 6), :9])
        ax4.sharex(ax2)
        ax4.hist(bins[:-1], bins, weights=counts, edgecolor="black")
        ax4.axvline(median, color="blue", linestyle="-", label=f"Median: {median:.3f}")
        ax4.set_xlabel("Residual Range (m)", labelpad=-1)
        ax4.set_ylabel("Frequency")
        ax4.set_title(f"Histogram of Residual Range Values, within {res_filter:.1f} meters")
        ax4.legend()
        # add figure text
        plt.gcf().text(0.02, 0.98, figure_text, fontsize=9, ha="left", va="top")

        # Avoid tight_layout() here; it tends to compress the GridSpec time-series
        # area when there are only a few transponders.

        if showfig:
            plt.show()
        fig_path = run_dir / f"_{run_id}_results.png"

        if savefig:
            logger.info(f"Saving figure to {fig_path}")
            plt.savefig(
                fig_path,
                dpi=300,
                bbox_inches="tight",
                pad_inches=0.1,
            )

    _GNATSS_FORMAT_COLUMNS = (
        "survey_id",
        "id",
        "x",
        "y",
        "z",
        "sigma_x",
        "sigma_y",
        "sigma_z",
        "latitude",
        "longitude",
        "height_msl",
        "del_e",
        "del_n",
        "del_u",
        "sigma_e",
        "sigma_n",
        "sigma_u",
    )

    def _gnatss_format_for_layout(
        self, garpos_survey_dir: GARPOSLayout, run_id: int | str = 0
    ) -> pd.DataFrame:
        """Convert a single resolved survey layout's GARPOS results into GNATSS-style format."""
        run_dir = garpos_survey_dir.results / f"run_{run_id}"
        if not run_dir.exists():
            raise FileNotFoundError(f"Run directory {run_dir} does not exist.")

        garpos_results = GarposInput.from_datafile(self._load_results_file(run_dir))
        df = garpos_results_to_gnatss_format(garpos_results, self._coord_transformer)
        df.insert(0, "survey_id", garpos_survey_dir.root.parent.name)
        return df

    def _concat_gnatss_frames(self, survey_frames: list[pd.DataFrame]) -> pd.DataFrame:
        if not survey_frames:
            return pd.DataFrame(columns=self._GNATSS_FORMAT_COLUMNS)
        return pd.concat(survey_frames, ignore_index=True)

    def to_gnatss_format(
        self,
        survey_id: str | None = None,
        run_id: int | str = 0,
    ) -> pd.DataFrame:
        """Recast GARPOS results into a GNATSS-style comparison table (SV3 pipeline).

        Converts each survey's local-ENU GARPOS output (array center + per-transponder
        positions, relative to the site's array-center origin) into absolute ECEF XYZ
        and geodetic lat/lon/Hgt.msl, matching GNATSS's reported format so results from
        the two tools can be compared directly. See `garpos_results_to_gnatss_format`
        for the conversion details and caveats (in particular, `del_e/del_n/del_u` rely
        on an assumption about the results file preserving the a priori position).

        Uses the active campaign's real surveys (`campaign_meta.surveys`). For the
        QC pipeline, use `to_gnatss_format_qc` instead.

        Parameters
        ----------
        survey_id : str or None, optional
            Identifier of the survey to convert. ``None`` converts all surveys in the
            active campaign. Default is ``None``.
        run_id : int or str, optional
            Run identifier selecting which result directory to read. Default is ``0``.

        Returns
        -------
        pd.DataFrame
            One row per transponder plus one ``"ARRAY"`` row, per survey, with columns
            ``survey_id, id, x, y, z, sigma_x, sigma_y, sigma_z, latitude, longitude,
            height_msl, del_e, del_n, del_u, sigma_e, sigma_n, sigma_u``.
        """
        if self._coord_transformer is None:
            raise ValueError("No coordinate transformer available; site center is not set.")

        surveys_to_process = [
            survey.id
            for survey in self.station_session.campaign_meta.surveys
            if survey.id == survey_id or survey_id is None
        ]

        survey_frames = []
        for sid in surveys_to_process:
            try:
                self.set_survey(sid)
                survey_frames.append(
                    self._gnatss_format_for_layout(self.current_garpos_survey_dir, run_id=run_id)
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Skipping GNATSS-format conversion for survey {sid}: {e}")
                continue

        return self._concat_gnatss_frames(survey_frames)

    def to_gnatss_format_qc(
        self,
        surveys: list[GARPOSLayout],
        run_id: int | str = 0,
    ) -> pd.DataFrame:
        """Recast QC-pipeline GARPOS results into a GNATSS-style comparison table.

        QC survey directories live outside the SV3 campaign/survey directory structure
        (see `parse_surveys_qc`), so they're addressed directly by their resolved
        `GARPOSLayout` objects rather than by survey id + `set_survey`. Pass the same
        list returned by `parse_surveys_qc(...)`.

        Parameters
        ----------
        surveys : list of GARPOSLayout
            Resolved QC survey layouts, e.g. from `parse_surveys_qc(...)`.
        run_id : int or str, optional
            Run identifier selecting which result directory to read. Default is ``0``.

        Returns
        -------
        pd.DataFrame
            One row per transponder plus one ``"ARRAY"`` row, per survey, with columns
            ``survey_id, id, x, y, z, sigma_x, sigma_y, sigma_z, latitude, longitude,
            height_msl, del_e, del_n, del_u, sigma_e, sigma_n, sigma_u``.
        """
        if self._coord_transformer is None:
            raise ValueError("No coordinate transformer available; site center is not set.")

        survey_frames = []
        for garpos_survey_dir in surveys:
            survey_id = garpos_survey_dir.root.parent.name
            try:
                survey_frames.append(
                    self._gnatss_format_for_layout(garpos_survey_dir, run_id=run_id)
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Skipping GNATSS-format conversion for survey {survey_id}: {e}")
                continue

        return self._concat_gnatss_frames(survey_frames)

    def print_gnatss_format(
        self,
        df: pd.DataFrame,
        survey_id: str | None = None,
        station: str | None = None,
    ) -> None:
        """Print a `to_gnatss_format`/`to_gnatss_format_qc` result in GNATSS's own
        text layout. See `functions.print_gnatss_format` for the exact format and
        the sigma-approximation caveats.

        Parameters
        ----------
        df : pd.DataFrame
            Result of `to_gnatss_format` or `to_gnatss_format_qc`. If it contains
            more than one distinct `survey_id`, `survey_id` must be given to select
            which one to print.
        survey_id : str or None, optional
            Which survey's rows to print. Required if `df` covers multiple surveys.
        station : str or None, optional
            Station name for each block's label (`"{station}-{n}"`). Defaults to
            the active session's station.
        """
        if survey_id is not None:
            df = df[df["survey_id"] == survey_id]
        elif df["survey_id"].nunique() > 1:
            raise ValueError(
                "df contains multiple surveys; pass survey_id to select which one to print."
            )
        station = station or self.station_session.scope.station
        print_gnatss_format(df, station)
