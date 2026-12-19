from pathlib import Path
from xml.sax.saxutils import escape
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import fire
import pvl
import sh
from sfs.cumulative_index_archive import ARCHIVE, BUILD_FOLDER_PREFIX, fetch_cumindex, fetch_label, leftover_build_folders, newest_volume, read_provenance

# Get the directory of the current file
current_dir = os.path.dirname(os.path.abspath(__file__))

# the commands that are running, each in a process group of its own, and the signals that stopped make-index
_children: list[subprocess.Popen] = []
_stopped_by: list[int] = []
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def _run(*args: str):
  """Run a command in a process group of its own, so that _stop can end it with all its children"""
  # the command writes to the same output, so what this process printed goes first
  sys.stdout.flush()
  sys.stderr.flush()
  # a stop signal waits until the command is known, so that _stop can end it
  signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
  try:
    # the command must not inherit the blocked signals
    child = subprocess.Popen(args, start_new_session=True, preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_UNBLOCK, STOP_SIGNALS))
    _children.append(child)
  finally:
    signal.pthread_sigmask(signal.SIG_UNBLOCK, STOP_SIGNALS)
  try:
    returncode = child.wait()
  finally:
    _children.remove(child)
  if _stopped_by:
    _exit(_stopped_by[0])
  if returncode:
    raise subprocess.CalledProcessError(returncode, args)


def _exit(signum: int):
  """Exit, ignoring further stop signals, so that they cannot cut the removal of the build folder short"""
  for _ in STOP_SIGNALS:
    signal.signal(_, signal.SIG_IGN)
  raise SystemExit(128 + signum)


def _stop(signum, frame):
  """End the running commands, with SIGKILL from the second signal on. _run then exits, so that the build folder is removed"""
  _stopped_by.append(signum)
  if not _children:
    _exit(signum)
  for child in _children:
    with contextlib.suppress(ProcessLookupError):
      os.killpg(child.pid, signal.SIGTERM if len(_stopped_by) == 1 else signal.SIGKILL)


def _catch_stops():
  """Clean up on Ctrl-C, kill, and a closed terminal

  These reach only this process, as its commands run in groups of their
  own.
  """
  for signum in STOP_SIGNALS:
    # a signal that the caller ignores stays ignored, as nohup ignores
    # SIGHUP and a shell script's background job ignores SIGINT
    if signal.getsignal(signum) is not signal.SIG_IGN:
      signal.signal(signum, _stop)


def _age(folder: Path) -> str:
  """Say how long ago anything in folder last changed"""
  minutes = (time.time() - max(_.stat().st_mtime for _ in (folder, *folder.rglob("*")))) / 60
  return f"{minutes:.0f} minutes" if minutes < 120 else f"{minutes / 60:.1f} hours" if minutes < 2880 else f"{minutes / 1440:.1f} days"


PARQUET_FILES = ("lroc_cumulative.parquet", "lroc_cumulative_north_polar.parquet", "lroc_cumulative_south_polar.parquet")


def _built_from_newest(out: Path, archive: str) -> bool:
  """Say whether the Parquet files in out are from the newest cumindex"""
  if not all((out / _).is_file() for _ in PARQUET_FILES):
    return False
  md5 = pvl.loads(fetch_label(newest_volume(archive), archive))["MD5_CHECKSUM"]
  return all(read_provenance(out / _).get("md5sum") == md5 for _ in PARQUET_FILES)


def run(lbl_path: str = "CUMINDEX.LBL", out_dir: str | None = None, fetch: bool = False, archive: str = ARCHIVE, clean: bool = False, update: bool = False):
  """Build the geoparquet files of the LROC cumulative index.

  Parameters:
      lbl_path: the label of cumindex, with its .TAB file beside it.
      out_dir: folder for the Parquet files (default: the label's folder).
      fetch: download the label and the table from the archive if they are missing.
      archive: address of the PDS archive.
      clean: first remove the build folders that a stopped make-index left in the output folder.
      update: build only when the Parquet files are not built from
          the newest cumindex, after downloading it unless the label and
          table here are that one.
  """
  lbl = Path(lbl_path).expanduser()
  tab = lbl.with_suffix(".TAB")
  out = lbl.parent if out_dir is None else Path(str(out_dir)).expanduser()
  _catch_stops()
  leftovers = leftover_build_folders(out)
  if leftovers and not clean:
    folders = ", ".join(f"{_} (last changed {_age(_)} ago)" for _ in leftovers)
    sys.exit(f"Error: a stopped make-index left a build folder in {out}: {folders}. It may belong to a build that is still running, or be still wanted, such as for debugging. If neither, remove it with --clean.")
  for folder in leftovers:
    shutil.rmtree(folder)
    print(f"removed {folder}")
  # current Parquet files need no download, also where the table was
  # deleted to save space
  if update and _built_from_newest(out, archive):
    print(f"The Parquet files in {out} are built from the newest cumindex, nothing to build")
    return
  if fetch or update:
    fetch_cumindex(lbl, archive, update)
  print("Gathering Provenance...")
  # gather provenance info
  provenance = sh.Command("provenance")(str(tab)).rstrip() if tab.is_file() else sh.Command("provenance")().rstrip()
  # print out info
  print(f"Provenance: {provenance}")
  if tab.is_file() and json.loads(provenance)["md5sum"] != pvl.load(lbl)["MD5_CHECKSUM"]:
    sys.exit(f"Error: {tab} does not match the MD5_CHECKSUM in {lbl}. Delete both files and fetch them again.")
  out.mkdir(parents=True, exist_ok=True)
  # build in a temporary folder, so that an interrupted build leaves no partial files, then move the results
  with tempfile.TemporaryDirectory(prefix=BUILD_FOLDER_PREFIX, dir=out) as work:
    index = f"{work}/lroc_cumulative.parquet"
    # preprocess the index file into a flatgeobuf file we make in duckdb (which can't write geoparquet well yet)
    print(f"preprocessing the cumulative index to the flatgeobuf file in {work}")
    _run("time", "prep-index", str(lbl), "--out_dir", work)
    # convert the FlatGeoBuf file created from duckdb to parquet so we can remove it and save space
    print("creating the parquet files...")
    _run("time", "ogr2ogr", "-progress", "-f", "parquet", index, f"{work}/lroc_cumulative_index_all.fgb", "-lco", "ROW_GROUP_SIZE=131072", "-lco", "COMPRESSION=ZSTD", "-lco", "SORT_BY_BBOX=YES", "-mo", f"PROVENANCE={provenance}")
    for pole in ("north", "south"):
      vrt = Path(f"{current_dir}/lroc_cumulative_{pole}_polar.xml").read_text().format(parquet=escape(index))
      _run("time", "ogr2ogr", "-f", "parquet", f"{work}/lroc_cumulative_{pole}_polar.parquet", vrt, "-lco", "ROW_GROUP_SIZE=8192", "-lco", "COMPRESSION=ZSTD", "-lco", "SORT_BY_BBOX=YES", "-mo", f"PROVENANCE={provenance}")
    # all three files move, or none, as far as a stop signal goes
    signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    for parquet in sorted(Path(work).glob("*.parquet")):
      os.replace(parquet, out / parquet.name)
      print(f"created {out / parquet.name}")
    signal.pthread_sigmask(signal.SIG_UNBLOCK, STOP_SIGNALS)
  print("Done!")

def main():
  fire.Fire(run)

if __name__ == "__main__":
  main()
