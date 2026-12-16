"""Integration tests for SV3Pipeline against a real local SFG Iceberg catalog.

These tests cover:
- KIN file → ``gnssa_l1.gnss_antenna_positions_ppp`` (``process_kin``, real ``sfg ingest``)
- L0 shotdata_pre + L1 PPP positions → L2 shotdata (``update_shotdata``)
- Raw-file ingests and RINEX export bookkeeping (``sfg`` calls mocked)
- Idempotency: each stage is a no-op when already complete
- Config injection: ``override=True`` forces re-processing
- Exception paths: ``NoKinFound``, ``NoDFOP00Found`` on empty catalogs

Fixture data lives in ``tests/fixtures/NCC1_2025_A_1126/`` and is a
lightweight (< 500 KB) sub-sample of a real NCC1 2025 campaign. Each test
gets a fresh warehouse in pytest ``tmp_path``.

Skipped automatically when the fixture directory is absent or the ``sfg``
binary cannot be found.
"""

from __future__ import annotations

import datetime
import shutil
from pathlib import Path

import pandas as pd
import pytest

FIXTURES = Path(__file__).parent / "fixtures" / "NCC1_2025_A_1126"

pytestmark = pytest.mark.skipif(
    not FIXTURES.exists(),
    reason="Fixture directory tests/fixtures/NCC1_2025_A_1126 not present",
)

try:
    from earthscope_sfg_tools.sfg import Sfg

    Sfg()
    _SFG = True
except Exception:  # noqa: BLE001 - no binary, or the package is missing
    _SFG = False

needs_sfg = pytest.mark.skipif(not _SFG, reason="sfg binary not available")


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

NETWORK = "cascadia-gorda"
STATION = "NCC1"
CAMPAIGN = "2025_A_1126"
DAY = datetime.datetime(2025, 9, 8, tzinfo=datetime.UTC)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_scope():
    from earthscope_sfg_workflows.data_mgmt.model import SFGScope

    return SFGScope(network=NETWORK, station=STATION, campaign=CAMPAIGN)


def _build_campaign_layout(base: Path):
    """Create a CampaignLayout rooted at *base*."""
    from upath import UPath

    from earthscope_sfg_workflows.data_mgmt.model import CampaignLayout

    layout = CampaignLayout.for_campaign(UPath(base))
    for d in layout.standard_dirs:
        d.mkdir(parents=True, exist_ok=True)
    return layout


def _make_tables(tmp_path: Path):
    from earthscope_sfg_workflows.data_mgmt.iceberg import CampaignTables, local_catalog

    return CampaignTables(local_catalog(tmp_path / "Iceberg"), _make_scope())


def _make_pipeline(tmp_path: Path, catalog, *, config=None):
    """Build an SV3Pipeline backed by *catalog* and a fresh local warehouse."""
    from earthscope_sfg_workflows.pipelines.sv3_pipeline import SV3Pipeline

    return SV3Pipeline(
        catalog=catalog,
        scope=_make_scope(),
        tables=_make_tables(tmp_path),
        campaign_layout=_build_campaign_layout(tmp_path / "campaign"),
        config=config,
    )


def _add_entry(catalog, kind, path: Path):
    """Catalog an asset of *kind* at *path* for the NCC1 scope."""
    from upath import UPath

    from earthscope_sfg_workflows.data_mgmt.model import AssetEntry

    return catalog.add(
        AssetEntry(
            kind=kind,
            scope=_make_scope(),
            local_path=UPath(path),
            timestamp_created=datetime.datetime.now(tz=datetime.UTC),
        )
    )


def _add_kin_entry(catalog, kin_file: Path):
    from earthscope_sfg_workflows.data_mgmt.model import AssetKind

    return _add_entry(catalog, AssetKind.KIN, kin_file)


def _add_novatel770_entry(catalog, fake_path: Path):
    from earthscope_sfg_workflows.data_mgmt.model import AssetKind

    return _add_entry(catalog, AssetKind.NOVATEL770, fake_path)


def _shotdata_pre_fixture() -> pd.DataFrame:
    """The fixture shotdata, as the pipeline reads it (GPS-second times)."""
    df = pd.read_parquet(FIXTURES / "shotdata_pre_sample.parquet")
    if "pingTime" not in df.columns:
        df = df.reset_index()
    for col in ("pingTime", "returnTime"):
        df[col] = pd.to_datetime(df[col]).astype("int64") / 1e9
    return df.assign(stream_edid=f"{NETWORK}.{STATION}.{CAMPAIGN}.DFOP00.INTG-RPLY")


class _FrameShotData:
    """In-memory stand-in for the Level 0 shotdata, which only raw files can write."""

    def __init__(self, df: pd.DataFrame) -> None:
        self.df = df

    def get_unique_dates(self):
        from earthscope_sfg_tools.datamodels.observationdata.constants import LEAP_SECONDS

        days = pd.to_datetime(self.df["pingTime"] - LEAP_SECONDS, unit="s")
        return days.dt.floor("D").unique().to_numpy().astype("datetime64[D]")

    def read_df(self, start, end=None):
        from earthscope_sfg_tools.datamodels.observationdata.constants import LEAP_SECONDS

        start = (
            pd.Timestamp(start, tz="UTC")
            if pd.Timestamp(start).tzinfo is None
            else pd.Timestamp(start)
        )
        end = (
            start + pd.Timedelta(days=1)
            if end is None
            else pd.Timestamp(end, tz="UTC")
            if pd.Timestamp(end).tzinfo is None
            else pd.Timestamp(end)
        )
        t = pd.to_datetime(self.df["pingTime"] - LEAP_SECONDS, unit="s", utc=True)
        return self.df[(t >= start) & (t < end)].reset_index(drop=True)


def _seed(pipeline) -> None:
    """Stand in the fixture shots for L0 and ingest the fixture KIN file into L1."""
    pipeline.tables.shotdata_pre = _FrameShotData(_shotdata_pre_fixture())
    pipeline.tables.ingest_kin([FIXTURES / "kin_2025251_ncc1.kin"])


def _result(*, inputs=(), errors=()):
    """An ``sfg`` Result as a mocked call returns it."""
    from earthscope_sfg_tools.sfg import Result

    return Result.model_validate(
        {
            "command": "ingest",
            "status": "failed" if errors else "ok",
            "exit_code": 1 if errors else 0,
            "inputs": [{"path": str(p), "status": "ok"} for p in inputs],
            "errors": [{"stage": "parse", "message": m} for m in errors],
        }
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def catalog():
    """Fresh InMemoryAssetStore for each test."""
    from earthscope_sfg_workflows.data_mgmt.adapters.memory import InMemoryAssetStore

    return InMemoryAssetStore()


@pytest.fixture()
def pipeline(tmp_path, catalog):
    """SV3Pipeline with a fresh in-memory catalog and warehouse."""
    return _make_pipeline(tmp_path, catalog)


@pytest.fixture()
def seeded_pipeline(tmp_path, catalog):
    """Pipeline with shotdata_pre and PPP positions loaded from the fixtures."""
    p = _make_pipeline(tmp_path, catalog)
    _seed(p)
    return p


# ---------------------------------------------------------------------------
# Tests: process_kin
# ---------------------------------------------------------------------------


@needs_sfg
class TestProcessKin:
    """Tests for SV3Pipeline.process_kin()."""

    def test_writes_ppp_rows(self, pipeline, catalog):
        """KIN file from catalog → PPP table receives rows."""
        _add_kin_entry(catalog, FIXTURES / "kin_2025251_ncc1.kin")

        pipeline.process_kin()

        df = pipeline.tables.kin_position.read_df(
            start=DAY, end=DAY + datetime.timedelta(minutes=1)
        )
        assert len(df) > 0, "Expected kin_position rows after process_kin"

    def test_marks_entry_processed(self, pipeline, catalog):
        """process_kin marks the KIN catalog entry as processed."""
        entry = _add_kin_entry(catalog, FIXTURES / "kin_2025251_ncc1.kin")

        pipeline.process_kin()

        assert catalog.by_id(entry.id).is_processed, "KIN entry should be marked processed"

    def test_raises_no_kin_found_when_catalog_empty(self, pipeline):
        """process_kin raises NoKinFound when no KIN entries exist."""
        from earthscope_sfg_workflows.pipelines.exceptions import NoKinFound

        with pytest.raises(NoKinFound):
            pipeline.process_kin()

    def test_idempotent_second_run_skips(self, pipeline, catalog):
        """Second process_kin call skips because the entry is already processed."""
        from earthscope_sfg_workflows.pipelines.exceptions import NoKinFound

        _add_kin_entry(catalog, FIXTURES / "kin_2025251_ncc1.kin")
        pipeline.process_kin()

        with pytest.raises(NoKinFound):
            pipeline.process_kin()

    def test_override_replaces_rows(self, tmp_path, catalog):
        """override=True re-ingests processed KIN entries without duplicating rows."""
        from earthscope_sfg_workflows.pipelines.config import SV3PipelineConfig

        config = SV3PipelineConfig()
        config.kin_config.override = True
        p = _make_pipeline(tmp_path, catalog, config=config)
        _add_kin_entry(catalog, FIXTURES / "kin_2025251_ncc1.kin")

        p.process_kin()
        first = len(p.tables.kin_position.read_df(start=DAY))
        p.process_kin()

        assert len(p.tables.kin_position.read_df(start=DAY)) == first > 0

    def test_longitudes_in_range(self, pipeline, catalog):
        """Kin frames carry -180..180 longitudes (PRIDE writes 0..360)."""
        _add_kin_entry(catalog, FIXTURES / "kin_2025251_ncc1.kin")

        pipeline.process_kin()

        df = pipeline.tables.kin_position.read_df(start=DAY)
        assert len(df) > 0, "Need rows to check longitude"
        assert (df["longitude"].between(-180, 180)).all()


# ---------------------------------------------------------------------------
# Tests: update_shotdata
# ---------------------------------------------------------------------------


@needs_sfg
class TestUpdateShotdata:
    """Tests for SV3Pipeline.update_shotdata()."""

    def test_writes_final_shotdata(self, seeded_pipeline):
        """update_shotdata writes L2 shotdata given seeded inputs."""
        seeded_pipeline.update_shotdata()

        df = seeded_pipeline.tables.shotdata.read_df(
            start=DAY - datetime.timedelta(days=1), end=DAY + datetime.timedelta(days=6)
        )
        assert len(df) > 0, "Expected final shotdata rows after update_shotdata"

    def test_idempotent_second_run_skips(self, seeded_pipeline):
        """A second update_shotdata call does not change the L2 rows."""
        window = {
            "start": DAY - datetime.timedelta(days=1),
            "end": DAY + datetime.timedelta(days=6),
        }
        seeded_pipeline.update_shotdata()
        first = len(seeded_pipeline.tables.shotdata.read_df(**window))

        seeded_pipeline.update_shotdata()

        assert len(seeded_pipeline.tables.shotdata.read_df(**window)) == first

    def test_override_reruns_despite_merge_job(self, tmp_path, catalog):
        """override=True re-runs update_shotdata; rewriting replaces, not duplicates."""
        from earthscope_sfg_workflows.pipelines.config import SV3PipelineConfig

        config = SV3PipelineConfig()
        p = _make_pipeline(tmp_path, catalog, config=config)
        _seed(p)
        window = {
            "start": DAY - datetime.timedelta(days=1),
            "end": DAY + datetime.timedelta(days=6),
        }

        p.update_shotdata()
        assert len(catalog._merge_jobs) > 0, "Expected merge job after first update_shotdata"
        first = len(p.tables.shotdata.read_df(**window))

        config.position_update_config.override = True
        p.update_shotdata()

        assert len(p.tables.shotdata.read_df(**window)) == first

    def test_empty_catalog_returns_early(self, pipeline):
        """update_shotdata returns without error when nothing has been ingested."""
        pipeline.update_shotdata()  # must not raise


# ---------------------------------------------------------------------------
# Tests: process_dfop00
# ---------------------------------------------------------------------------


class TestProcessDFOP00:
    """Tests for SV3Pipeline.process_dfop00()."""

    @needs_sfg
    def test_raises_no_dfop00_when_catalog_empty(self, pipeline):
        """process_dfop00 raises NoDFOP00Found when no DFOP00 entries are cataloged."""
        from earthscope_sfg_workflows.pipelines.exceptions import NoDFOP00Found

        with pytest.raises(NoDFOP00Found):
            pipeline.process_dfop00()

    @needs_sfg
    def test_ingests_and_records_merge_job(self, tmp_path, catalog, pipeline):
        """DFOP00 files are ingested once and their merge job recorded."""
        from unittest.mock import patch

        from earthscope_sfg_workflows.data_mgmt.model import AssetKind

        dfop = tmp_path / "NCC1_2025_251.DFOP00.raw"
        dfop.touch()
        entry = _add_entry(catalog, AssetKind.DFOP00, dfop)

        with patch.object(
            type(pipeline.tables), "ingest_raw", return_value=_result(inputs=[dfop])
        ) as ingest:
            pipeline.process_dfop00()
            pipeline.process_dfop00()

        ingest.assert_called_once()
        assert catalog.is_merge_complete(
            parent_type=AssetKind.DFOP00.value,
            child_type=AssetKind.SFG_L0.value,
            parent_ids=[entry.id],
        )
        assert catalog.by_id(entry.id).is_processed


# ---------------------------------------------------------------------------
# Tests: catalog de-duplication (InMemoryAssetStore)
# ---------------------------------------------------------------------------


class TestCatalogDeduplication:
    """Tests for de-duplication behavior in the in-memory catalog."""

    def test_assets_to_process_excludes_processed(self, catalog):
        """assets_to_process omits entries already marked as processed."""
        from upath import UPath

        from earthscope_sfg_workflows.data_mgmt.model import AssetEntry, AssetKind

        scope = _make_scope()
        entry = catalog.add(
            AssetEntry(kind=AssetKind.KIN, scope=scope, local_path=UPath("/fake/a.kin"))
        )

        # Mark it processed
        catalog.mark_processed_bulk([entry.id])

        unprocessed = catalog.assets_to_process(
            kind=AssetKind.KIN,
            network=NETWORK,
            station=STATION,
            campaign=CAMPAIGN,
        )
        assert len(unprocessed) == 0, "Processed entry must not appear in assets_to_process"

    def test_assets_to_process_override_includes_processed(self, catalog):
        """assets_to_process with override=True returns all entries regardless of status."""
        from upath import UPath

        from earthscope_sfg_workflows.data_mgmt.model import AssetEntry, AssetKind

        scope = _make_scope()
        entry = catalog.add(
            AssetEntry(kind=AssetKind.KIN, scope=scope, local_path=UPath("/fake/b.kin"))
        )
        catalog.mark_processed_bulk([entry.id])

        all_entries = catalog.assets_to_process(
            kind=AssetKind.KIN,
            override=True,
            network=NETWORK,
            station=STATION,
            campaign=CAMPAIGN,
        )
        assert len(all_entries) == 1, "override=True must return processed entries too"

    def test_merge_job_is_idempotent(self, catalog):
        """Recording the same merge job twice does not create duplicate state."""
        sig = {"parent_type": "KIN", "child_type": "KINPOSITION", "parent_ids": [1, 2, 3]}

        catalog.add_merge_job(**sig)
        catalog.add_merge_job(**sig)  # same signature

        assert catalog.is_merge_complete(**sig), "Merge job should be recorded"
        assert len(catalog._merge_jobs) == 1, "Duplicate merge job must not be stored twice"

    def test_mark_processed_bulk_is_idempotent(self, catalog):
        """Calling mark_processed_bulk twice on the same ids is safe."""
        from upath import UPath

        from earthscope_sfg_workflows.data_mgmt.model import AssetEntry, AssetKind

        scope = _make_scope()
        entry = catalog.add(
            AssetEntry(kind=AssetKind.KIN, scope=scope, local_path=UPath("/fake/c.kin"))
        )

        catalog.mark_processed_bulk([entry.id])
        updated_count = catalog.mark_processed_bulk([entry.id])  # second call

        assert catalog.by_id(entry.id).is_processed
        assert updated_count == 1  # second call still touches that row

    def test_separate_scopes_are_independent(self, catalog):
        """Assets for different campaigns are isolated in assets_to_process."""
        from upath import UPath

        from earthscope_sfg_workflows.data_mgmt.model import AssetEntry, AssetKind, SFGScope

        scope_a = SFGScope(network=NETWORK, station=STATION, campaign="2025_A_1126")
        scope_b = SFGScope(network=NETWORK, station=STATION, campaign="2024_A_0101")

        catalog.add(AssetEntry(kind=AssetKind.KIN, scope=scope_a, local_path=UPath("/a.kin")))
        catalog.add(AssetEntry(kind=AssetKind.KIN, scope=scope_b, local_path=UPath("/b.kin")))

        results_a = catalog.assets_to_process(
            kind=AssetKind.KIN, network=NETWORK, station=STATION, campaign="2025_A_1126"
        )
        results_b = catalog.assets_to_process(
            kind=AssetKind.KIN, network=NETWORK, station=STATION, campaign="2024_A_0101"
        )

        assert len(results_a) == 1
        assert len(results_b) == 1
        assert results_a[0].scope.campaign != results_b[0].scope.campaign


# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Tests: frame round-trip (shotdata ↔ gnssa_community_standard)
# ---------------------------------------------------------------------------


class TestShotdataFrames:
    """The shotdata frame survives conversion to catalog rows and back."""

    def test_round_trip(self):
        from earthscope_sfg_workflows.data_mgmt.iceberg import frames

        df = _shotdata_pre_fixture()
        back = frames.community_to_shotdata(frames.shotdata_to_community(df))

        assert len(back) == len(df)
        expected = df.sort_values("pingTime", ignore_index=True)
        for col in ("pingTime", "returnTime", "tt", "east0", "north1", "head0"):
            pd.testing.assert_series_equal(back[col], expected[col], check_dtype=False, atol=1e-6)
        assert (back["transponderID"] == expected["transponderID"]).all()

    def test_catalog_times_are_utc(self):
        """Catalog transmit times are UTC: shotdata GPS seconds minus the leap seconds."""
        from earthscope_sfg_tools.datamodels.observationdata.constants import LEAP_SECONDS

        from earthscope_sfg_workflows.data_mgmt.iceberg import frames

        df = _shotdata_pre_fixture().head(1)
        t = frames.shotdata_to_community(df)["T_transmit"][0].as_py()
        assert t.timestamp() == pytest.approx(df["pingTime"].iloc[0] - LEAP_SECONDS)


# ---------------------------------------------------------------------------
# Helpers for the Novatel / RINEX tests
# ---------------------------------------------------------------------------

_RINEX_FIXTURE = FIXTURES / "NCC12510.25o"
_RINEX_NAME = "NCC100USA_R_20252510000_01D_01S_MO.rnx"


def _fake_export(rinex_dest: Path, names: tuple[str, ...] = (_RINEX_NAME,)):
    """A stand-in for ``CampaignTables.export_rinex`` that copies the fixture.

    The fixture is a real RINEX file, so ``rinex_get_time_range`` gives the
    catalog entries genuine timestamps.
    """

    def _export(out_dir, settings, **kwargs):
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        paths = []
        for name in names:
            dest = Path(out_dir) / name
            shutil.copy(_RINEX_FIXTURE, dest)
            paths.append(dest)
        return paths

    return _export


def _patch_tables(pipeline, **methods):
    """Patch CampaignTables methods on *pipeline*'s tables class."""
    from contextlib import ExitStack
    from unittest.mock import patch

    stack = ExitStack()
    mocks = {
        name: stack.enter_context(patch.object(type(pipeline.tables), name, **spec))
        for name, spec in methods.items()
    }
    return stack, mocks


# ---------------------------------------------------------------------------
# TestPreProcessNovatel
# ---------------------------------------------------------------------------


@needs_sfg
class TestPreProcessNovatel:
    """Tests for ``SV3Pipeline.pre_process_novatel`` (``sfg ingest`` mocked)."""

    def _nov(self, tmp_path, catalog):
        fake = tmp_path / "NOV770_fake.raw"
        fake.touch()
        return fake, _add_novatel770_entry(catalog, fake)

    def test_records_merge_job_after_processing(self, tmp_path, catalog):
        from earthscope_sfg_workflows.data_mgmt.model import AssetKind

        fake, entry = self._nov(tmp_path, catalog)
        pipeline = _make_pipeline(tmp_path, catalog)
        stack, mocks = _patch_tables(pipeline, ingest_raw={"return_value": _result(inputs=[fake])})
        with stack:
            pipeline.pre_process_novatel()

        mocks["ingest_raw"].assert_called_once()
        assert [str(p) for p in mocks["ingest_raw"].call_args.args[0]] == [str(fake)]
        assert catalog.is_merge_complete(
            parent_type=AssetKind.NOVATEL770.value,
            child_type=AssetKind.SFG_L0.value,
            parent_ids=[entry.id],
        )

    def test_idempotent_skips_when_merge_job_exists(self, tmp_path, catalog):
        fake, _ = self._nov(tmp_path, catalog)
        pipeline = _make_pipeline(tmp_path, catalog)
        stack, mocks = _patch_tables(pipeline, ingest_raw={"return_value": _result(inputs=[fake])})
        with stack:
            pipeline.pre_process_novatel()
            pipeline.pre_process_novatel()

        assert mocks["ingest_raw"].call_count == 1, "second run should skip the ingest"

    def test_override_reruns_despite_merge_job(self, tmp_path, catalog):
        from earthscope_sfg_workflows.pipelines.config import SV3PipelineConfig

        fake, _ = self._nov(tmp_path, catalog)
        config = SV3PipelineConfig()
        config.novatel_config.override = True
        pipeline = _make_pipeline(tmp_path, catalog, config=config)
        stack, mocks = _patch_tables(pipeline, ingest_raw={"return_value": _result(inputs=[fake])})
        with stack:
            pipeline.pre_process_novatel()
            pipeline.pre_process_novatel()

        assert mocks["ingest_raw"].call_count == 2

    def test_raises_no_novatel_when_catalog_empty(self, tmp_path, catalog):
        from earthscope_sfg_workflows.pipelines.exceptions import NoNovatelFound

        with pytest.raises(NoNovatelFound):
            _make_pipeline(tmp_path, catalog).pre_process_novatel()

    def test_sfg_error_is_handled_gracefully(self, tmp_path, catalog):
        """A failing ``sfg`` call is logged, not raised, and records no merge job."""
        from earthscope_sfg_tools.sfg import SfgError

        from earthscope_sfg_workflows.data_mgmt.model import AssetKind

        _, entry = self._nov(tmp_path, catalog)
        pipeline = _make_pipeline(tmp_path, catalog)
        stack, _ = _patch_tables(pipeline, ingest_raw={"side_effect": SfgError("binary exploded")})
        with stack:
            pipeline.pre_process_novatel()

        assert not catalog.is_merge_complete(
            parent_type=AssetKind.NOVATEL770.value,
            child_type=AssetKind.SFG_L0.value,
            parent_ids=[entry.id],
        )

    def test_no_ingested_files_records_no_merge_job(self, tmp_path, catalog):
        """When every file fails to parse, the set is left for a later run."""
        from earthscope_sfg_workflows.data_mgmt.model import AssetKind

        _, entry = self._nov(tmp_path, catalog)
        pipeline = _make_pipeline(tmp_path, catalog)
        stack, _ = _patch_tables(
            pipeline, ingest_raw={"return_value": _result(errors=["bad header"])}
        )
        with stack:
            pipeline.pre_process_novatel()

        assert not catalog.is_merge_complete(
            parent_type=AssetKind.NOVATEL770.value,
            child_type=AssetKind.SFG_L0.value,
            parent_ids=[entry.id],
        )


# ---------------------------------------------------------------------------
# TestGetRinexFiles
# ---------------------------------------------------------------------------


@needs_sfg
class TestGetRinexFiles:
    """Tests for ``SV3Pipeline.get_rinex_files`` (``sfg rinex export`` mocked)."""

    def _days(self):
        return {"return_value": [DAY.date()]}

    def test_creates_rinex_files_and_catalogs_them(self, tmp_path, catalog):
        from earthscope_sfg_workflows.data_mgmt.model import AssetKind

        pipeline = _make_pipeline(tmp_path, catalog)
        rinex_dest = pipeline._campaign_layout.rinex
        stack, _ = _patch_tables(
            pipeline,
            gnss_days=self._days(),
            export_rinex={"side_effect": _fake_export(rinex_dest)},
        )
        with stack:
            pipeline.get_rinex_files()

        entries = catalog.assets_for(
            kind=AssetKind.RINEX4, network=NETWORK, station=STATION, campaign=CAMPAIGN
        )
        assert len(entries) == 1
        assert entries[0].timestamp_data_start.date() == DAY.date()

    def test_writes_default_rinex_settings(self, tmp_path, catalog):
        """Without a rinex_metav2.json, one is written for the station."""
        import json

        pipeline = _make_pipeline(tmp_path, catalog)
        stack, _ = _patch_tables(
            pipeline,
            gnss_days=self._days(),
            export_rinex={"side_effect": _fake_export(pipeline._campaign_layout.rinex)},
        )
        with stack:
            pipeline.get_rinex_files()

        meta = json.loads(
            (pipeline._campaign_layout.metadata_dir / "rinex_metav2.json").read_text()
        )
        assert meta["marker_name"] == STATION

    def test_idempotent_skips_when_merge_job_exists(self, tmp_path, catalog):
        pipeline = _make_pipeline(tmp_path, catalog)
        stack, mocks = _patch_tables(
            pipeline,
            gnss_days=self._days(),
            export_rinex={"side_effect": _fake_export(pipeline._campaign_layout.rinex)},
        )
        with stack:
            pipeline.get_rinex_files()
            pipeline.get_rinex_files()

        assert mocks["export_rinex"].call_count == 1

    def test_override_reruns_and_reopens_entry(self, tmp_path, catalog):
        """override rewrites the day's file; its catalog entry is queued for PRIDE again."""
        import dataclasses

        from earthscope_sfg_workflows.data_mgmt.model import AssetKind
        from earthscope_sfg_workflows.pipelines.config import SV3PipelineConfig

        config = SV3PipelineConfig()
        config.rinex_config.override = True
        pipeline = _make_pipeline(tmp_path, catalog, config=config)
        stack, mocks = _patch_tables(
            pipeline,
            gnss_days=self._days(),
            export_rinex={"side_effect": _fake_export(pipeline._campaign_layout.rinex)},
        )
        with stack:
            pipeline.get_rinex_files()
            (entry,) = catalog.assets_for(kind=AssetKind.RINEX4)
            catalog.update(dataclasses.replace(entry, is_processed=True))
            pipeline.get_rinex_files()

        assert mocks["export_rinex"].call_count == 2
        (entry,) = catalog.assets_for(kind=AssetKind.RINEX4)
        assert not entry.is_processed

    def test_raises_no_rinex_built_on_sfg_error(self, tmp_path, catalog):
        from earthscope_sfg_tools.sfg import SfgError

        from earthscope_sfg_workflows.pipelines.exceptions import NoRinexBuilt

        pipeline = _make_pipeline(tmp_path, catalog)
        stack, _ = _patch_tables(
            pipeline, gnss_days=self._days(), export_rinex={"side_effect": SfgError("fatal")}
        )
        with stack, pytest.raises(NoRinexBuilt):
            pipeline.get_rinex_files()

    def test_raises_no_rinex_built_when_no_files_produced(self, tmp_path, catalog):
        from earthscope_sfg_workflows.pipelines.exceptions import NoRinexBuilt

        pipeline = _make_pipeline(tmp_path, catalog)
        stack, _ = _patch_tables(
            pipeline, gnss_days={"return_value": []}, export_rinex={"return_value": []}
        )
        with stack, pytest.raises(NoRinexBuilt):
            pipeline.get_rinex_files()


# ---------------------------------------------------------------------------
# TestProcessRinex
# ---------------------------------------------------------------------------


def _add_rinex4_entry(catalog, rinex_file: Path):
    """Catalog a RINEX4 asset entry for the NCC1 scope."""
    from upath import UPath

    from earthscope_sfg_workflows.data_mgmt.model import AssetEntry, AssetKind

    scope = _make_scope()
    entry = AssetEntry(
        kind=AssetKind.RINEX4,
        scope=scope,
        local_path=UPath(rinex_file),
        timestamp_created=datetime.datetime.now(tz=datetime.UTC),
    )
    return catalog.add(entry)


class TestProcessRinex:
    """Tests for ``SV3Pipeline.process_rinex`` (RINEX → PRIDE-PPP → KIN)."""

    def test_passes_configured_cli_config_to_pride_processor(self, tmp_path, catalog):
        """``PrideProcessor`` must be constructed with the user's configured
        ``PrideCLIConfig`` (``pride_config.cli``), not the class default —
        otherwise every user-set CLI flag is silently ignored.
        """
        from unittest.mock import MagicMock, patch

        from earthscope_sfg_workflows.pipelines.config import SV3PipelineConfig

        fake_rinex = tmp_path / "NCC1_2025_251_R_20252510000_01D_01S_MO.rnx"
        fake_rinex.write_text("dummy rinex content")
        _add_rinex4_entry(catalog, fake_rinex)

        config = SV3PipelineConfig()
        config.pride_config.cli.sample_frequency = 5
        config.pride_config.override_products_download = True
        pipeline = _make_pipeline(tmp_path, catalog, config=config)

        mock_processor = MagicMock()
        mock_processor.process_batch.return_value = []

        with patch(
            "earthscope_sfg_workflows.pipelines.sv3_pipeline.PrideProcessor",
            return_value=mock_processor,
        ) as mock_cls:
            pipeline.process_rinex()

        assert mock_cls.call_args.kwargs["cli_config"] is config.pride_config.cli
        assert mock_cls.call_args.kwargs["cli_config"].sample_frequency == 5
        assert mock_cls.call_args.kwargs["override_products_download"] is True


# ---------------------------------------------------------------------------
# TestRinexFixture — validates the RINEX text fixture used by the above tests
# ---------------------------------------------------------------------------


class TestRinexFixture:
    """Sanity checks on the real RINEX 2.11 fixture extracted from NCC1 DOY-251 data."""

    def test_fixture_exists(self):
        """The RINEX fixture file must be present in the repo."""
        assert _RINEX_FIXTURE.exists(), (
            f"RINEX fixture not found at {_RINEX_FIXTURE}. "
            "Re-run the fixture extraction script to regenerate it."
        )

    def test_rinex_get_time_range_parses_fixture(self):
        """``rinex_get_time_range`` returns the expected date from the fixture header."""
        from pride_ppp import rinex_get_time_range

        if not _RINEX_FIXTURE.exists():
            pytest.skip("RINEX fixture not present")

        start, end = rinex_get_time_range(_RINEX_FIXTURE)
        assert start.year == 2025
        assert start.month == 9
        assert start.day == 8
        assert start.hour == 0
        assert end >= start

    def test_fixture_has_header_and_epochs(self):
        """The fixture must contain a RINEX END OF HEADER and at least one epoch."""
        if not _RINEX_FIXTURE.exists():
            pytest.skip("RINEX fixture not present")

        text = _RINEX_FIXTURE.read_text()
        assert "END OF HEADER" in text, "Missing END OF HEADER"
        assert "TIME OF FIRST OBS" in text, "Missing TIME OF FIRST OBS"

        # Count epoch lines: RINEX 2 epoch lines start with " YY MM DD"
        header_done = False
        epoch_count = 0
        for line in text.splitlines():
            if "END OF HEADER" in line:
                header_done = True
                continue
            if header_done and line.startswith(" 25"):
                parts = line.split()
                try:
                    int(parts[0])
                    int(parts[1])
                    int(parts[2])
                    epoch_count += 1
                except (ValueError, IndexError):
                    pass

        assert epoch_count >= 5, f"Expected ≥5 epochs in fixture, got {epoch_count}"

    def test_fixture_glob_pattern_matches(self, tmp_path):
        """The ``.rnx`` glob matches ``sfg rinex export``'s RINEX 3 file naming."""

        dest = tmp_path / "NCC1_2025_251_R_20252510000_01D_01S_MO.rnx"
        shutil.copy(_RINEX_FIXTURE, dest)
        matches = list(tmp_path.glob("*.rnx"))
        assert len(matches) == 1, f"Expected 1 match, got {matches}"
        assert matches[0].name == dest.name


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# TestNovatel770ToRinexPipeline (combined flow)
# ---------------------------------------------------------------------------


@needs_sfg
class TestNovatel770ToRinexPipeline:
    """Novatel770 cataloged → ingested → RINEX generated (``sfg`` calls mocked)."""

    def test_full_flow_is_idempotent(self, tmp_path, catalog):
        from earthscope_sfg_workflows.data_mgmt.model import AssetKind

        fake = tmp_path / "NOV770_fake.raw"
        fake.touch()
        _add_novatel770_entry(catalog, fake)
        pipeline = _make_pipeline(tmp_path, catalog)
        stack, mocks = _patch_tables(
            pipeline,
            ingest_raw={"return_value": _result(inputs=[fake])},
            gnss_days={"return_value": [DAY.date()]},
            export_rinex={"side_effect": _fake_export(pipeline._campaign_layout.rinex)},
        )
        with stack:
            for _ in range(2):
                pipeline.pre_process_novatel()
                pipeline.get_rinex_files()

        assert mocks["ingest_raw"].call_count == 1
        assert mocks["export_rinex"].call_count == 1
        entries = catalog.assets_for(
            kind=AssetKind.RINEX4, network=NETWORK, station=STATION, campaign=CAMPAIGN
        )
        assert len(entries) == 1
        assert entries[0].timestamp_data_start.year == 2025
