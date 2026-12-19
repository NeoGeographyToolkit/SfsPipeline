"""Fetch LROC's cumulative index from its PDS archive, and check whether a
Parquet file built from it is stale."""
import http.client
import json
import os
import shutil
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import fire
import pvl

from .get_current_provenance import compute_md5
from .utils import get_embedded_provenance

# the PDS cloud store, which lists its folders as an S3 bucket does
ARCHIVE = "https://pds.mcp.nasa.gov/data/store/img"
EDR_FOLDER = "lunar_reconnaissance_orbiter/pds4/lroc/lro-l-lroc-2-edr/"
# make-index builds in a folder with this prefix, inside its output folder
BUILD_FOLDER_PREFIX = ".make-index-"


def leftover_build_folders(folder: str | Path) -> list[Path]:
    """Return the build folders in folder, which only a stopped make-index leaves"""
    return sorted(_ for _ in Path(folder).glob(f"{BUILD_FOLDER_PREFIX}*") if _.is_dir())


def _open_url(url: str, start: int = 0):
    """Open a URL, from byte start on if the server can"""
    headers = {"User-Agent": "NASA-SfS-Analysis/1.0"}
    if start > 0:
        headers["Range"] = f"bytes={start}-"
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)


def _download(url: str, part: Path, size: int):
    """Download url to the file part until it holds size bytes, resuming what is there"""
    part.touch()
    for attempt in range(5):
        start = part.stat().st_size
        if start >= size:
            return
        print(f"Downloading {url} from byte {start} of {size}", flush=True)
        try:
            # status 206 means that the server sends only the rest, otherwise it sends the whole file
            with _open_url(url, start) as src, open(part, "ab" if src.status == 206 else "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
        except (OSError, http.client.HTTPException) as err:
            print(f"Attempt {attempt + 1} failed: {err}", flush=True)
            time.sleep(2 ** attempt)
    if part.stat().st_size < size:
        raise RuntimeError(f"{url} is incomplete after 5 attempts. Run the same command again to resume.")


def newest_volume(archive: str = ARCHIVE) -> str:
    """Return the name of the newest EDR volume in the archive, such as LROLRC_0068C"""
    with _open_url(f"{archive}/?list-type=2&delimiter=/&prefix={EDR_FOLDER}") as src:
        listing = ET.parse(src)
    folders = [Path(_.text).name for _ in listing.iterfind(".//{*}CommonPrefixes/{*}Prefix")]
    volumes = sorted(_ for _ in folders if _.startswith("LROLRC_"))
    if not volumes:
        raise RuntimeError(f"No LROLRC volumes are listed at {archive}")
    return volumes[-1]


def fetch_label(volume: str, archive: str = ARCHIVE) -> bytes:
    """Return the content of the volume's CUMINDEX.LBL (about 32 KB)"""
    with _open_url(f"{archive}/{EDR_FOLDER}{volume}/INDEX/CUMINDEX.LBL") as src:
        return src.read()


def read_provenance(parquet_path: str | Path) -> dict:
    """Read the provenance that make-index embedded in a Parquet file

    Returns {} for a file without it.
    """
    return json.loads(get_embedded_provenance(str(parquet_path)) or "{}")


def fetch_cumindex(lbl_path: str | Path, archive: str = ARCHIVE, update: bool = False) -> bool:
    """Download the newest volume's cumulative index, unless both files are there.

    The table (3.9 GB) goes to a .part file, which a later call resumes. It
    gets its final name only when its size and MD5 match the label, and only
    then replaces an older table.

    Parameters:
        lbl_path: where the label goes. The table goes beside it, as .TAB.
        archive: address of the PDS archive.
        update: also download it when both files are there but older than the newest volume.

    Returns:
        Whether it downloaded the cumulative index.

    Raises:
        RuntimeError: if the download stays incomplete or does not match the label.
    """
    lbl = Path(lbl_path).expanduser()
    tab = lbl.with_suffix(".TAB")
    replace = lbl.is_file() and tab.is_file()
    if replace and not update:
        print(f"{lbl} and {tab} are there already, nothing to fetch")
        return False
    lbl.parent.mkdir(parents=True, exist_ok=True)
    volume = newest_volume(archive)
    label_bytes = fetch_label(volume, archive)
    label = pvl.loads(label_bytes)
    size = label["RECORD_BYTES"] * label["FILE_RECORDS"]
    if replace and label["MD5_CHECKSUM"] == pvl.load(lbl)["MD5_CHECKSUM"] and tab.stat().st_size == size:
        print(f"{lbl} and {tab} are those of the newest volume, {volume}, nothing to fetch")
        return False
    # a table is kept if it is the newest one, also without its label
    # or beside an older label, which a stop between the renames below
    # leaves
    keep = tab.is_file() and tab.stat().st_size == size and compute_md5(tab) == label["MD5_CHECKSUM"]
    # with the volume in its name, a partial table is never resumed from another volume
    table = tab if keep else tab.with_name(f"{tab.name}.{volume}.part")
    if table != tab:
        _download(f"{archive}/{EDR_FOLDER}{volume}/INDEX/CUMINDEX.TAB", table, size)
    if table != tab and (table.stat().st_size != size or compute_md5(table) != label["MD5_CHECKSUM"]):
        table.unlink()
        raise RuntimeError(f"{table} does not match the size and MD5_CHECKSUM in the label of volume {volume}")
    # the table first, so that a stop in between leaves a label that
    # does not match it, which a later call with update replaces,
    # keeping the table
    os.replace(table, tab)
    lbl_part = lbl.with_name(f"{lbl.name}.part")
    lbl_part.write_bytes(label_bytes)
    os.replace(lbl_part, lbl)
    for stale in tab.parent.glob(f"{tab.name}.*.part"):
        stale.unlink()
    print(f"Fetched the cumulative index of volume {volume} to {lbl} and {tab}")
    return True


def check(parquet_path: str, archive: str = ARCHIVE) -> bool:
    """Say whether a Parquet file from make-index is current or stale.

    Only the newest volume's label is downloaded, not its table.

    Parameters:
        parquet_path: a Parquet file that make-index wrote.
        archive: address of the PDS archive.

    Returns:
        Whether the file is current.

    Raises:
        ValueError: if the file holds no provenance from make-index.
    """
    provenance = read_provenance(parquet_path)
    if "md5sum" not in provenance:
        raise ValueError(f"{parquet_path} holds no provenance from make-index, so its cumindex is unknown")
    newest = newest_volume(archive)
    is_current = provenance.get("md5sum") == pvl.loads(fetch_label(newest, archive))["MD5_CHECKSUM"]
    built_from = provenance.get("volume", "unknown (not recorded in the file)")
    print(f"{'current' if is_current else 'stale'}: {parquet_path} was built from volume {built_from}, the newest volume is {newest}")
    for folder in leftover_build_folders(Path(parquet_path).parent):
        print(f"Leftover build folder {folder}; see make-index.")
    return is_current


def check_command(parquet_path: str, archive: str = ARCHIVE):
    """Say whether a Parquet file from make-index is current or stale.

    Exit with status 0 when it is current, 1 when it is stale, and 2 on an
    error, such as an unreachable archive. Only the newest volume's label is
    downloaded, not its table.

    Parameters:
        parquet_path: a Parquet file that make-index wrote.
        archive: address of the PDS archive.
    """
    try:
        is_current = check(parquet_path, archive)
    except Exception as err:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(2)
    sys.exit(0 if is_current else 1)


def main():
    fire.Fire(check_command)


if __name__ == "__main__":
    main()
