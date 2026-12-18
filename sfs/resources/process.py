from pathlib import Path
from xml.sax.saxutils import escape
import json
import os
import sys
import tempfile
import fire
import pvl
import sh
from sfs.cumulative_index_archive import ARCHIVE, fetch_cumindex

# Get the directory of the current file
current_dir = os.path.dirname(os.path.abspath(__file__))

def run(lbl_path: str = "CUMINDEX.LBL", out_dir: str | None = None, fetch: bool = False, archive: str = ARCHIVE):
  """Build the geoparquet files of the LROC cumulative index.

  Parameters:
      lbl_path: the index's label, with its .TAB file beside it.
      out_dir: folder for the Parquet files (default: the label's folder).
      fetch: download the label and the table from the archive if they are missing.
      archive: address of the PDS archive.
  """
  lbl = Path(lbl_path).expanduser()
  tab = lbl.with_suffix(".TAB")
  out = lbl.parent if out_dir is None else Path(str(out_dir)).expanduser()
  if fetch:
    fetch_cumindex(lbl, archive)
  print("Gathering Provenance...")
  # gather provenance info
  provenance = sh.Command("provenance")(str(tab)).rstrip() if tab.is_file() else sh.Command("provenance")().rstrip()
  # print out info
  print(f"Provenance: {provenance}")
  if tab.is_file() and json.loads(provenance)["md5sum"] != pvl.load(lbl)["MD5_CHECKSUM"]:
    sys.exit(f"Error: {tab} does not match the MD5_CHECKSUM in {lbl}. Delete both files and fetch them again.")
  out.mkdir(parents=True, exist_ok=True)
  # build in a temporary folder, so that an interrupted build leaves no partial files, then move the results
  with tempfile.TemporaryDirectory(prefix=".make-index-", dir=out) as work:
    index = f"{work}/lroc_cumulative.parquet"
    # preprocess the index file into a flatgeobuf file we make in duckdb (which can't write geoparquet well yet)
    print(f"preprocessing the cumulative index to the flatgeobuf file in {work}")
    sh.time("prep-index", str(lbl), "--out_dir", work, _out=sys.stdout, _err=sys.stderr)
    # convert the FlatGeoBuf file created from duckdb to parquet so we can remove it and save space
    print("creating the parquet files...")
    sh.time("ogr2ogr", "-progress", "-f", "parquet", index, f"{work}/lroc_cumulative_index_all.fgb", "-lco", "ROW_GROUP_SIZE=131072", "-lco", "COMPRESSION=ZSTD", "-lco", "SORT_BY_BBOX=YES", "-mo", f"PROVENANCE={provenance}", _out=sys.stdout, _err=sys.stderr)
    for pole in ("north", "south"):
      vrt = Path(f"{current_dir}/lroc_cumulative_{pole}_polar.xml").read_text().format(parquet=escape(index))
      sh.time("ogr2ogr", "-f", "parquet", f"{work}/lroc_cumulative_{pole}_polar.parquet", vrt, "-lco", "ROW_GROUP_SIZE=8192", "-lco", "COMPRESSION=ZSTD", "-lco", "SORT_BY_BBOX=YES", "-mo", f"PROVENANCE={provenance}", _out=sys.stdout, _err=sys.stderr)
    for parquet in sorted(Path(work).glob("*.parquet")):
      os.replace(parquet, out / parquet.name)
      print(f"created {out / parquet.name}")
  print("Done!")

def main():
  fire.Fire(run)

if __name__ == "__main__":
  main()
