"""Open the SFG Iceberg catalog the pipelines read and write.

Rows are read and written through the ``sfg`` binary
(``earthscope_sfg_tools.sfg.Sfg``), which owns the table definitions; table
*metadata* (which streams and days a table holds) is read with pyiceberg,
which answers from the partition manifests without scanning rows.

Two backends:

* :func:`local_catalog` — a SQLite catalog with table data in a local
  warehouse directory (``sfg.yaml`` and ``catalog.db`` live there).
* :func:`glue_catalog` — AWS Glue, table data in S3. Credentials follow the
  standard AWS resolution chain (env vars, ``AWS_PROFILE``, instance role).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import pyarrow as pa
from earthscope_sfg_tools.catalog.reader import open_catalog
from earthscope_sfg_tools.sfg import Catalog, Sfg


@dataclass
class SFGCatalog:
    """An SFG catalog: an ``sfg`` client for rows, pyiceberg for metadata.

    Attributes
    ----------
    client : Sfg
        ``sfg`` client on the catalog.
    warehouse : str
        Local warehouse directory or ``s3://`` URI.
    kind : {"sql", "glue"}
        Catalog backend, as :func:`earthscope_sfg_tools.catalog.reader.open_catalog` names it.
    region : str or None
        AWS region of a Glue catalog.
    """

    client: Sfg
    warehouse: str
    kind: Literal["sql", "glue"] = "sql"
    region: str | None = None
    _iceberg: object | None = field(default=None, init=False, repr=False)

    def partitions(self, database: str, table: str) -> pa.Table:
        """The ``inspect.partitions()`` rows of *database.table*; empty if it does not exist."""
        from pyiceberg.exceptions import NoSuchNamespaceError, NoSuchTableError

        if self._iceberg is None:
            try:
                self._iceberg = open_catalog(self.warehouse, type=self.kind, region=self.region)
            except FileNotFoundError:  # nothing ingested yet
                return pa.table({})
        try:
            return self._iceberg.load_table((database, table)).inspect.partitions()
        except (NoSuchTableError, NoSuchNamespaceError):
            return pa.table({})


def local_catalog(warehouse: Path | str) -> SFGCatalog:
    """A local SQLite-backed catalog in *warehouse* (created if missing)."""
    warehouse = Path(warehouse).expanduser().resolve()
    return SFGCatalog(Sfg(catalog=Catalog.local(warehouse)), str(warehouse))


def glue_catalog(
    config: Path | str,
    warehouse: str,
    *,
    region: str | None = None,
    catalog_id: str | None = None,
    name: str = "glue",
) -> SFGCatalog:
    """An AWS Glue catalog, configured in the YAML file *config*.

    Parameters
    ----------
    config : Path or str
        Where to write the ``sfg`` catalog configuration.
    warehouse : str
        S3 URI new tables are written under, e.g. ``"s3://bucket/iceberg"``.
    region : str or None, optional
        AWS region, by default the AWS-resolved region.
    catalog_id : str or None, optional
        Glue catalog id (AWS account id) when the catalog lives in another
        account.
    name : str, optional
        Name of the catalog in the configuration file.
    """
    lines = [f"default: {name}", "catalogs:", f"  {name}:", "    type: glue"]
    lines.append(f"    warehouse: {json.dumps(warehouse)}")
    if region:
        lines.append(f"    region: {json.dumps(region)}")
    if catalog_id:
        lines.append(f"    catalog_id: {json.dumps(catalog_id)}")
    config = Path(config).expanduser()
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("\n".join(lines) + "\n")
    return SFGCatalog(Sfg(catalog=Catalog(config, name)), warehouse, "glue", region)
