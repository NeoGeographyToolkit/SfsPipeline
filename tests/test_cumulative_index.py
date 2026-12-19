"""Tests of make-index, check-index, sfs-cover, and update-db on a tiny
made-up cumindex, fetched from a local web server. Run in the
SfsPipeline environment, from the top folder of the repository, with:

    python -m unittest discover tests

unittest does not collect the plain test functions of
tests/test_ground_azimuth.py; run that file with pytest, or as a
script:

    python tests/test_ground_azimuth.py
"""
import contextlib
import hashlib
import http.server
import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from functools import partial
from pathlib import Path

import duckdb
import geopandas as gp
import pyproj
import shapely
from shapely.affinity import translate

from sfs.cumulative_index_archive import EDR_FOLDER, check, fetch_cumindex
from sfs.utils import get_embedded_provenance

# Oleg's independent azimuth, beside this file
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ground_azimuth import angle_error, reference_azimuth  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

# the columns that prep-index reads, with a value for each. It finds NAC images by the fifth column
COLUMNS = {
    "VOLUME_ID": '"LROLRC_0001"', "FILE_SPECIFICATION_NAME": None, "INSTRUMENT_HOST_ID": '"LRO"', "INSTRUMENT_ID": '"LROC"',
    "ORIGINAL_PRODUCT_ID": '"nacl0001"', "PRODUCT_ID": None, "TARGET_NAME": '" MOON"', "ORBIT_NUMBER": "72", "SLEW_ANGLE": None,
    "START_TIME": '" 2009-07-06 04:25:26.254"', "SCALED_PIXEL_WIDTH": "1.0", "SCALED_PIXEL_HEIGHT": "1.0", "RESOLUTION": "1.5",
    "EMISSION_ANGLE": "1.7", "INCIDENCE_ANGLE": None, "PHASE_ANGLE": "90.5", "NORTH_AZIMUTH": "10.5", "SUB_SOLAR_AZIMUTH": "20.5",
    "SUB_SOLAR_LATITUDE": "-1.5", "SUB_SOLAR_LONGITUDE": "90.5", "SUB_SPACECRAFT_LATITUDE": "-89.0", "SUB_SPACECRAFT_LONGITUDE": "45.5",
    "SOLAR_DISTANCE": "152181683.9", "SOLAR_LONGITUDE": "157.2", "CENTER_LATITUDE": "-89.5", "CENTER_LONGITUDE": "45.5",
    "UPPER_RIGHT_LATITUDE": "-89.1", "UPPER_RIGHT_LONGITUDE": "50.5", "LOWER_RIGHT_LATITUDE": "-89.9", "LOWER_RIGHT_LONGITUDE": "50.5",
    "LOWER_LEFT_LATITUDE": "-89.9", "LOWER_LEFT_LONGITUDE": "40.5", "UPPER_LEFT_LATITUDE": "-89.1", "UPPER_LEFT_LONGITUDE": "40.5",
    "TARGET_CENTER_DISTANCE": "1780.4",
}
# product ID, slew angle, incidence angle, and optionally center latitude. No image has an incidence between 87 and 89
IMAGES = [("M3RE", "0.1", "90.5"), ("M1LE", "-20.1", "85.5"), ("M2LE", "15.1", "86.5")]
# south polar stereographic, in meters, around latitude -89.5 and longitude 45.5
POLYGON = "POLYGON((10000 10000, 11000 10000, 11000 11000, 10000 11000, 10000 10000))"


def make_table(volume: str, images: list[tuple] = IMAGES) -> bytes:
    records = []
    # after the incidence, an image may give its center latitude, or a
    # dict of other columns
    for pid, slew, incidence, *more in images:
        values = {
            "VOLUME_ID": f'"{volume}"', "FILE_SPECIFICATION_NAME": f'" LRO-L-LROC-2-EDR-V1.0/{volume}/DATA/{pid}.IMG"',
            "PRODUCT_ID": f'" {pid}"', "SLEW_ANGLE": slew, "INCIDENCE_ANGLE": incidence,
        } | ({"CENTER_LATITUDE": more[0]} if more and isinstance(more[0], str) else {}) | (more[-1] if more and isinstance(more[-1], dict) else {})
        records.append(",".join((COLUMNS | values).values()).ljust(700) + "\r\n")
    return "".join(records).encode()


def add_volume(archive: Path, volume: str, images: list[tuple] = IMAGES):
    """Add a volume with its index to the archive folder, and to the folder's listing"""
    folder = archive / EDR_FOLDER / volume / "INDEX"
    folder.mkdir(parents=True)
    table = make_table(volume, images)
    columns = "".join(f"  OBJECT = COLUMN\n    NAME = {_}\n  END_OBJECT = COLUMN\n" for _ in COLUMNS)
    (folder / "CUMINDEX.TAB").write_bytes(table)
    (folder / "CUMINDEX.LBL").write_text(
        f'PDS_VERSION_ID = PDS3\nRECORD_BYTES = {len(table) // len(images)}\nFILE_RECORDS = {len(images)}\n'
        f'MD5_CHECKSUM = "{hashlib.md5(table).hexdigest()}"\nOBJECT = INDEX_TABLE\n{columns}END_OBJECT = INDEX_TABLE\nEND\n'
    )
    # http.server ignores the query of the listing's address and answers with index.html
    folders = "".join(f"<CommonPrefixes><Prefix>{EDR_FOLDER}{_.name}/</Prefix></CommonPrefixes>" for _ in (archive / EDR_FOLDER).iterdir())
    (archive / "index.html").write_text(f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{folders}</ListBucketResult>')


class Handler(http.server.SimpleHTTPRequestHandler):
    """Serve a folder. With ranges, answer Range requests for tables, and cut each other answer for a table after 1000 bytes"""
    ranges = False
    requested = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        if not (self.ranges and self.path.endswith(".TAB")):
            return super().do_GET()
        table = Path(self.translate_path(self.path)).read_bytes()
        start = int(self.headers.get("Range", "bytes=0-").removeprefix("bytes=").removesuffix("-"))
        self.requested.append(start)
        self.send_response(206 if start else 200)
        self.send_header("Content-Length", str(len(table) - start))
        self.end_headers()
        self.wfile.write(table[start:] if start else table[:1000])


class TestCumulativeIndex(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.archive = Path(tmp.name) / "archive"
        self.lbl = Path(tmp.name) / "site" / "CUMINDEX.LBL"
        self.tab = self.lbl.with_suffix(".TAB")
        self.lbl.parent.mkdir()
        add_volume(self.archive, "LROLRC_0001A")
        add_volume(self.archive, "LROLRC_0001B")
        self.served = self.archive / EDR_FOLDER / "LROLRC_0001B" / "INDEX" / "CUMINDEX.TAB"
        self.part = self.tab.with_name("CUMINDEX.TAB.LROLRC_0001B.part")
        self.handler = type("TestHandler", (Handler,), {"requested": []})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), partial(self.handler, directory=str(self.archive)))
        self.url = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def call(self, function, *args) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            function(*args)
        return out.getvalue()

    def run_tool(self, module: str, *args, status: int = 0) -> str:
        env = os.environ | {"PYTHONPATH": str(REPO), "MPLBACKEND": "Agg"}
        res = subprocess.run([sys.executable, "-m", module, *args], cwd=self.lbl.parent, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(res.returncode, status, res.stdout)
        return res.stdout

    def test_fetch_takes_the_newest_volume_once(self):
        self.call(fetch_cumindex, self.lbl, self.url)
        self.assertEqual(self.tab.read_bytes(), self.served.read_bytes())
        self.assertEqual(sorted(_.name for _ in self.lbl.parent.iterdir()), ["CUMINDEX.LBL", "CUMINDEX.TAB"])
        self.assertIn("nothing to fetch", self.call(fetch_cumindex, self.lbl, self.url))

    def test_fetch_resumes_after_an_interruption(self):
        self.handler.ranges = True
        self.call(fetch_cumindex, self.lbl, self.url)
        self.assertEqual(self.handler.requested, [0, 1000])
        self.assertEqual(self.tab.read_bytes(), self.served.read_bytes())

    def test_fetch_restarts_when_the_server_cannot_resume(self):
        self.part.write_bytes(b"x" * 1000)
        self.call(fetch_cumindex, self.lbl, self.url)
        self.assertEqual(self.tab.read_bytes(), self.served.read_bytes())

    def test_fetch_rejects_a_wrong_checksum(self):
        table = self.served.read_bytes()
        self.served.write_bytes(table.replace(b"M3RE", b"M4RE"))
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            self.call(fetch_cumindex, self.lbl, self.url)
        self.assertEqual(list(self.lbl.parent.iterdir()), [])

    def test_build_check_and_cover(self):
        out = self.lbl.parent / "out"
        self.run_tool("sfs.resources.process", str(self.lbl), "--out_dir", str(out), "--fetch", "--archive", self.url)
        names = ["lroc_cumulative.parquet", "lroc_cumulative_north_polar.parquet", "lroc_cumulative_south_polar.parquet"]
        self.assertEqual(sorted(_.name for _ in out.iterdir()), names)
        south = str(out / names[2])
        self.assertIn('"volume":"LROLRC_0001B"', get_embedded_provenance(south))

        self.assertTrue(self.call(check, south, self.url).startswith("current"))
        add_volume(self.archive, "LROLRC_0002A")
        self.assertRegex(self.call(check, south, self.url), "^stale: .*LROLRC_0001B.*LROLRC_0002A")

        # without -g, and with images in the incidence bins 85 and 90 but none in between
        cover = ["-d", south, "-p", POLYGON, "-t", "test", "--output-products", "lists/products.txt", "--output-urls", "lists/urls.txt"]
        self.assertNotIn("drops", self.run_tool("sfs.new_sfs_cover", *cover))
        self.assertEqual((self.lbl.parent / "lists/products.txt").read_text(), "M1LE\nM2LE\nM3RE\n")
        first_url = (self.lbl.parent / "lists/urls.txt").read_text().splitlines()[0]
        self.assertEqual(first_url, "https://pds.lroc.im-ldi.com/data/LRO-L-LROC-2-EDR-V1.0/LROLRC_0001B/DATA/M1LE.IMG")

        # the slew filter applies to both sides
        stdout = self.run_tool("sfs.new_sfs_cover", *cover, "--max-slew", "10", "--max-incidence", "86", "-g", "cover.gpkg")
        self.assertIn("--max-slew 10.0 drops 2 of the 3 images", stdout)
        self.assertIn("--max-incidence 86.0 drops 2 of the 3 images", stdout)
        self.assertIn("together drop 3", stdout)
        self.assertEqual((self.lbl.parent / "lists/products.txt").read_text(), "")

    def test_cover_against_independent_computations(self):
        # corners from longitude w to e and latitude -89.1 to -89.9,
        # each image with its own sub-solar longitude (0 to 360, as in
        # cumindex) and filter values
        def image(pid, slew, incidence, w, e, sub_solar_longitude, emission="1.7", resolution="1.5"):
            corners = {f"{v}_{h}_LONGITUDE": str(e if h == "RIGHT" else w) for v in ("UPPER", "LOWER") for h in ("RIGHT", "LEFT")}
            corners |= {f"{v}_{h}_LATITUDE": "-89.1" if v == "UPPER" else "-89.9" for v in ("UPPER", "LOWER") for h in ("RIGHT", "LEFT")}
            return pid, slew, incidence, corners | {
                "SUB_SOLAR_LONGITUDE": sub_solar_longitude, "EMISSION_ANGLE": emission, "RESOLUTION": resolution}
        images = [
            image("M10LE", "0.1", "85.0", 40.5, 50.5, "90.5"),
            # partly over the polygon, with the incidence at the limit
            image("M11LE", "-9.0", "86.0", 46.0, 56.0, "190.0"),
            image("M12RE", "0.5", "86.5", 40.5, 50.5, "359.5"),
            image("M13RE", "0.0", "80.0", 40.5, 50.5, "0.5", emission="25.0"),
            image("M14LE", "0.0", "80.0", 40.5, 50.5, "270.0", resolution="6.0"),
            image("M15LE", "-12.0", "80.0", 40.5, 50.5, "10.0"),
            # far from the polygon
            image("M16LE", "0.0", "80.0", 220.0, 230.0, "10.0"),
        ]
        add_volume(self.archive, "LROLRC_0002A", images)
        out = self.lbl.parent / "out"
        self.run_tool("sfs.resources.process", str(self.lbl), "--out_dir", str(out), "--fetch", "--archive", self.url)
        south = str(out / "lroc_cumulative_south_polar.parquet")

        # the reference: each footprint's corners projected with pyproj,
        # areas and the centroid from shapely, the azimuth from the
        # vector formula of test_ground_azimuth.py
        to_polar = pyproj.Transformer.from_crs("IAU_2015:30100", "IAU_2015:30135", always_xy=True)
        roi = shapely.from_wkt(POLYGON)
        center_lon, center_lat = to_polar.transform(roi.centroid.x, roi.centroid.y, direction="INVERSE")
        expected = {}
        for pid, slew, incidence, columns in images:
            corners = [(columns[f"{_}_LONGITUDE"], columns[f"{_}_LATITUDE"]) for _ in ("LOWER_RIGHT", "UPPER_RIGHT", "UPPER_LEFT", "LOWER_LEFT")]
            footprint = shapely.Polygon([to_polar.transform(float(lon), float(lat)) for lon, lat in corners])
            if footprint.intersects(roi):
                expected[pid] = {
                    "fraction": footprint.intersection(roi).area / roi.area,
                    "azimuth": float(reference_azimuth(center_lat, center_lon, float(COLUMNS["SUB_SOLAR_LATITUDE"]), float(columns["SUB_SOLAR_LONGITUDE"]))),
                    "incidence": float(incidence), "emission": float(columns["EMISSION_ANGLE"]),
                    "resolution": float(columns["RESOLUTION"]), "slew": abs(float(slew)),
                }
        self.assertEqual(sorted(expected), ["M10LE", "M11LE", "M12RE", "M13RE", "M14LE", "M15LE"])
        self.assertTrue(0.05 < expected["M11LE"]["fraction"] < 0.95, expected["M11LE"])

        self.run_tool("sfs.new_sfs_cover", "-d", south, "-p", POLYGON, "-t", "all", "-o", "all.csv")
        found = gp.pd.read_csv(self.lbl.parent / "all.csv").set_index("PRODUCT_ID")
        self.assertEqual(sorted(found.index), sorted(expected))
        for pid, want in expected.items():
            self.assertAlmostEqual(found.loc[pid, "fraction_area"], want["fraction"], delta=1e-6, msg=pid)
            self.assertLess(angle_error(found.loc[pid, "ROI_SUB_SOLAR_GROUND_AZIMUTH"], want["azimuth"]), 1e-5, pid)

        limits = {"incidence": 86.0, "emission": 20.0, "resolution": 5.0, "slew": 10.0}
        min_fraction = 0.9
        options = ["--max-incidence", "86", "--max-emission", "20", "--max-resolution", "5", "--max-slew", "10", "--min-area-fraction", "0.9"]
        stdout = self.run_tool("sfs.new_sfs_cover", "-d", south, "-p", POLYGON, "-t", "filtered", "--output-products", "products.txt", *options)
        fails = {pid: {name for name, limit in limits.items() if want[name] > limit} | ({"fraction"} if want["fraction"] < min_fraction else set())
                 for pid, want in expected.items()}
        for option, name in (("--max-incidence 86.0", "incidence"), ("--max-emission 20.0", "emission"), ("--max-resolution 5.0", "resolution"),
                             ("--max-slew 10.0", "slew"), ("--min-area-fraction 0.9", "fraction")):
            self.assertIn(f"{option} drops {sum(name in _ for _ in fails.values())} of the {len(expected)} images", stdout)
        kept = sorted(pid for pid, failed in fails.items() if not failed)
        self.assertEqual(kept, ["M10LE"])
        self.assertEqual((self.lbl.parent / "products.txt").read_text(), "".join(f"{_}\n" for _ in kept))

    def test_images_without_a_center_get_no_azimuth(self):
        # cumindex writes 999.99 where an image has no center
        add_volume(self.archive, "LROLRC_0002A", [*IMAGES, ("M4LE", "0.1", "999.99", "999.99")])
        out = self.lbl.parent / "out"
        self.run_tool("sfs.resources.process", str(self.lbl), "--out_dir", str(out), "--fetch", "--archive", self.url)
        rows = duckdb.sql(
            f"SELECT PRODUCT_ID, SUB_SOLAR_GROUND_AZIMUTH, SUB_SPACECRAFT_GROUND_AZIMUTH FROM '{out / 'lroc_cumulative.parquet'}' ORDER BY PRODUCT_ID"
        ).fetchall()
        self.assertEqual([_[0] for _ in rows], ["M1LE", "M2LE", "M3RE", "M4LE"])
        self.assertEqual(rows[3][1:], (None, None))
        self.assertTrue(all(isinstance(_, float) for row in rows[:3] for _ in row[1:]))

    def test_a_leftover_build_folder_stops_the_build_until_clean(self):
        out = self.lbl.parent / "out"
        leftover = out / ".make-index-old"
        leftover.mkdir(parents=True)
        build = ["sfs.resources.process", str(self.lbl), "--out_dir", str(out), "--fetch", "--archive", self.url]
        stdout = self.run_tool(*build, status=1)
        self.assertIn("still running, or be still wanted", stdout)
        self.assertIn("--clean", stdout)
        self.assertFalse(self.tab.exists())
        self.run_tool(*build, "--clean")
        self.assertFalse(leftover.exists())
        self.assertTrue((out / "lroc_cumulative.parquet").exists())
        leftover.mkdir()
        self.assertIn("Leftover build folder", self.call(check, str(out / "lroc_cumulative.parquet"), self.url))

    def test_a_stop_signal_ends_the_command_and_removes_the_build_folder(self):
        # what make-index does around each command, with a command that runs until it is stopped
        script = (
            "import sys, tempfile\n"
            "from sfs.resources import process\n"
            "process._catch_stops()\n"
            "with tempfile.TemporaryDirectory(prefix='.make-index-', dir=sys.argv[1]) as work:\n"
            "    process._run('sh', '-c', 'sleep 60 & echo $! > \"$0\"/sleep.pid; wait', sys.argv[1])\n"
        )
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(signal=signum.name):
                folder = Path(tempfile.mkdtemp(dir=self.lbl.parent))
                pid_file = folder / "sleep.pid"
                proc = subprocess.Popen([sys.executable, "-c", script, str(folder)], env=os.environ | {"PYTHONPATH": str(REPO)})
                self.addCleanup(proc.kill)
                for _ in range(300):
                    if pid_file.exists() and pid_file.read_text().strip():
                        break
                    time.sleep(0.1)
                # the command's own child, which only a signal to its whole group ends
                sleep = int(pid_file.read_text())
                self.assertEqual(len(list(folder.glob(".make-index-*"))), 1)
                proc.send_signal(signum)
                self.assertEqual(proc.wait(timeout=30), 128 + signum)
                self.assertEqual(list(folder.glob(".make-index-*")), [])
                for _ in range(50):
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(sleep, 0)
                        time.sleep(0.1)
                        continue
                    break
                with self.assertRaises(ProcessLookupError):
                    os.kill(sleep, 0)

    def test_a_hangup_that_nohup_ignores_stays_ignored(self):
        script = (
            "import sys, tempfile\n"
            "from sfs.resources import process\n"
            "process._catch_stops()\n"
            "with tempfile.TemporaryDirectory(prefix='.make-index-', dir=sys.argv[1]) as work:\n"
            "    process._run('sh', '-c', 'sleep 60 & echo $! > \"$0\"/sleep.pid; wait', sys.argv[1])\n"
        )
        folder = Path(tempfile.mkdtemp(dir=self.lbl.parent))
        pid_file = folder / "sleep.pid"
        # start it as nohup does, with SIGHUP ignored
        proc = subprocess.Popen([sys.executable, "-c", script, str(folder)], env=os.environ | {"PYTHONPATH": str(REPO)},
                                preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
        self.addCleanup(proc.kill)
        for _ in range(300):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            time.sleep(0.1)
        sleep = int(pid_file.read_text())
        proc.send_signal(signal.SIGHUP)
        time.sleep(1)
        self.assertIsNone(proc.poll())
        os.kill(sleep, 0)
        self.assertEqual(len(list(folder.glob(".make-index-*"))), 1)
        # other stop signals still end it and remove the build folder
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=30), 128 + signal.SIGTERM)
        self.assertEqual(list(folder.glob(".make-index-*")), [])

    def test_update_fetches_and_builds_only_when_stale(self):
        out = self.lbl.parent / "out"
        update = ["sfs.resources.process", str(self.lbl), "--out_dir", str(out), "--update", "--archive", self.url]
        self.run_tool(*update)
        south = out / "lroc_cumulative_south_polar.parquet"
        built = south.stat().st_mtime_ns
        self.assertIn("nothing to build", self.run_tool(*update))
        self.assertEqual(south.stat().st_mtime_ns, built)
        add_volume(self.archive, "LROLRC_0002A")
        self.assertIn("Fetched the cumulative index of volume LROLRC_0002A", self.run_tool(*update))
        self.assertEqual(self.tab.read_bytes(), (self.archive / EDR_FOLDER / "LROLRC_0002A" / "INDEX" / "CUMINDEX.TAB").read_bytes())
        self.assertIn('"volume":"LROLRC_0002A"', get_embedded_provenance(str(south)))
        self.assertEqual(sorted(_.name for _ in self.lbl.parent.iterdir()), ["CUMINDEX.LBL", "CUMINDEX.TAB", "out"])

    def test_update_downloads_nothing_when_the_parquet_files_are_current(self):
        out = self.lbl.parent / "out"
        update = ["sfs.resources.process", str(self.lbl), "--out_dir", str(out), "--update", "--archive", self.url]
        self.run_tool(*update)
        # the cumindex deleted to save space, as the Parquet files do
        # not need it
        self.tab.unlink()
        self.lbl.unlink()
        self.handler.ranges = True
        self.assertIn("nothing to build", self.run_tool(*update))
        self.assertEqual(self.handler.requested, [])
        self.assertFalse(self.tab.exists())

    def test_check_exits_with_0_when_current_1_when_stale_and_2_on_an_error(self):
        out = self.lbl.parent / "out"
        self.run_tool("sfs.resources.process", str(self.lbl), "--out_dir", str(out), "--fetch", "--archive", self.url)
        south = str(out / "lroc_cumulative_south_polar.parquet")
        check_index = ["sfs.cumulative_index_archive", south, "--archive", self.url]
        self.assertTrue(self.run_tool(*check_index, status=0).startswith("current"))
        add_volume(self.archive, "LROLRC_0002A")
        self.assertTrue(self.run_tool(*check_index, status=1).startswith("stale"))
        self.assertIn("Error:", self.run_tool("sfs.cumulative_index_archive", south, "--archive", f"{self.url}/missing", status=2))
        # a Parquet file that make-index did not write
        plain = self.lbl.parent / "plain.parquet"
        duckdb.sql(f"COPY (SELECT 1 AS a) TO '{plain}' (FORMAT parquet)")
        self.assertIn("no provenance from make-index", self.run_tool("sfs.cumulative_index_archive", str(plain), "--archive", self.url, status=2))

    def test_fetch_replaces_a_table_without_its_label_and_old_partial_tables(self):
        # an older table, whose label was deleted, and a partial table of a volume that is not the newest
        self.tab.write_bytes(make_table("LROLRC_0001A"))
        old_part = self.tab.with_name("CUMINDEX.TAB.LROLRC_0001A.part")
        old_part.write_bytes(b"x" * 1000)
        self.call(fetch_cumindex, self.lbl, self.url)
        self.assertEqual(self.tab.read_bytes(), self.served.read_bytes())
        self.assertEqual(sorted(_.name for _ in self.lbl.parent.iterdir()), ["CUMINDEX.LBL", "CUMINDEX.TAB"])

    def test_update_keeps_the_newest_table_beside_an_older_label(self):
        # what a stop between the two renames of a fetch leaves
        self.call(fetch_cumindex, self.lbl, self.url)
        add_volume(self.archive, "LROLRC_0002A")
        newest = self.archive / EDR_FOLDER / "LROLRC_0002A" / "INDEX"
        self.tab.write_bytes((newest / "CUMINDEX.TAB").read_bytes())
        self.handler.ranges = True
        self.assertIn("LROLRC_0002A", self.call(fetch_cumindex, self.lbl, self.url, True))
        self.assertEqual(self.handler.requested, [])
        self.assertEqual(self.lbl.read_bytes(), (newest / "CUMINDEX.LBL").read_bytes())

    def test_update_keeps_the_old_cumindex_when_the_new_one_is_corrupt(self):
        self.call(fetch_cumindex, self.lbl, self.url)
        old = (self.lbl.read_bytes(), self.tab.read_bytes())
        add_volume(self.archive, "LROLRC_0002A")
        served = self.archive / EDR_FOLDER / "LROLRC_0002A" / "INDEX" / "CUMINDEX.TAB"
        served.write_bytes(served.read_bytes().replace(b"M3RE", b"M4RE"))
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            self.call(fetch_cumindex, self.lbl, self.url, True)
        self.assertEqual((self.lbl.read_bytes(), self.tab.read_bytes()), old)

    def test_update_db_replaces_the_footprints_of_sfs_cover_output(self):
        out = self.lbl.parent / "out"
        self.run_tool("sfs.resources.process", str(self.lbl), "--out_dir", str(out), "--fetch", "--archive", self.url)
        south = str(out / "lroc_cumulative_south_polar.parquet")
        self.run_tool("sfs.new_sfs_cover", "-d", south, "-p", POLYGON, "-t", "test", "-g", "cover.gpkg")
        cover = gp.read_file(self.lbl.parent / "cover.gpkg")
        # new footprints for two of the three images, each its old
        # one moved 100 m east, named the way that map-projected
        # images are
        moved = {pid: translate(cover.geometry[cover.PRODUCT_ID == pid].iloc[0], 100, 0) for pid in ("M1LE", "M3RE")}
        footprints = gp.GeoDataFrame({"location": ["/maps/M1LE.map.tif", "M3RE.cub"]}, geometry=list(moved.values()), crs=cover.crs)
        footprints.to_file(self.lbl.parent / "footprints.geojson", driver="GeoJSON")
        # a GeoPackage, whose reads give a fid column, and a GeoJSON
        # file, whose reads give none
        cover.to_file(self.lbl.parent / "cover.geojson", driver="GeoJSON")
        for db in ("cover.gpkg", "cover.geojson"):
            with self.subTest(db=db):
                self.run_tool("sfs.update_db_from_footprints", db, f"updated-{db}.gpkg", "footprints.geojson")
                source = gp.read_file(self.lbl.parent / db)
                updated = gp.read_file(self.lbl.parent / f"updated-{db}.gpkg")
                self.assertEqual(sorted(updated.PRODUCT_ID), ["M1LE", "M3RE"])
                # the input's columns, each once
                self.assertEqual(sorted(updated.columns), sorted(source.columns))
                for pid, footprint in moved.items():
                    old, new = source[source.PRODUCT_ID == pid].iloc[0], updated[updated.PRODUCT_ID == pid].iloc[0]
                    self.assertTrue(new.geometry.equals_exact(footprint, 1e-6), pid)
                    # GeoJSON reads give the bbox struct as a dict, the
                    # GeoPackage that DuckDB writes holds it as text
                    columns = source.columns.drop(["geometry"] + (["geometry_bbox"] if db.endswith(".geojson") else []))
                    self.assertEqual(old[columns].to_dict(), new[columns].to_dict())


if __name__ == "__main__":
    unittest.main()
