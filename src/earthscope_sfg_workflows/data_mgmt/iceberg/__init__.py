"""SFG Iceberg catalog access for the workflows.

See :mod:`.store` for the per-campaign datasets the pipelines use and
:mod:`.frames` for how catalog tables map to the pipelines' DataFrames.
"""

from .catalog import SFGCatalog, glue_catalog, local_catalog
from .store import CampaignTables, IMUPositionTable, KinPositionTable, ShotDataTable

__all__ = [
    "CampaignTables",
    "IMUPositionTable",
    "KinPositionTable",
    "SFGCatalog",
    "ShotDataTable",
    "glue_catalog",
    "local_catalog",
]
