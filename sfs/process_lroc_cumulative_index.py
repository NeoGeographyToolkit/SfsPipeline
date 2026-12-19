from pathlib import Path
import fire
import duckdb
import numpy as np
import pvl
import pyarrow as pa
from .ground_azimuth import ground_azimuth_numpy as ground_azimuth

def run(lbl_path: str = 'CUMINDEX.LBL', out_dir: str | None = None):
    """Write lroc_cumulative_index_all.fgb to out_dir (default: the label's folder) from the label and its .TAB"""
    lbl_path: Path = Path(lbl_path).expanduser()
    db_path: Path = lbl_path.with_suffix('.TAB')
    out_dir: Path = lbl_path.parent if out_dir is None else Path(str(out_dir)).expanduser()
    if not lbl_path.exists():
        raise FileNotFoundError(f"Cumulative index label not found: {lbl_path}")
    if not db_path.exists():
        raise FileNotFoundError(f"Cumulative index table not found: {db_path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    ## load label and parse manually with pvl
    lbl = pvl.load(Path(lbl_path).expanduser())
    index = lbl['INDEX_TABLE']
    columns = [_ for _ in index if _[0] == 'COLUMN']
    # get the names as that's really all we need, duckdb parses the data well enough for datatypes at the moment
    # but we can always go back here and do more work with the label
    names = [c[1]['NAME'] for c in columns]

    print("Read metadata from cumulative label")
    # Connect to DuckDB. Past the memory limit, it spills to
    # temp_directory, so the build stays under 4 GB, even for a cumindex
    # twice as large as in 2026
    con = duckdb.connect(config = {'threads': 4, 'memory_limit': '2GB', 'temp_directory': str(out_dir / 'duckdb_spill')})
    con.install_extension("spatial")
    con.load_extension("spatial")
    # DuckDB 2 refuses to write FlatGeobuf with an SRS unless this is set, true keeps longitude first
    con.execute("SET geometry_always_xy = true")

    # Load the CSV without a header
    con.execute(f"""
        CREATE TEMP TABLE 
            raw 
        AS SELECT 
            * 
        FROM 
            read_csv_auto('{str(db_path)}', sep=',', header=false, quote='"')
        WHERE 
            column04
        ILIKE
            '%nac%'
    """)
    count = con.execute('SELECT COUNT(*) FROM raw;').fetchone()
    print(f'Loaded raw NAC only table with {count[0]} rows', flush=True)
    # Retrieve the schema and identify VARCHAR columns
    schema = con.execute("""
        SELECT 
            column_name, 
            data_type 
        FROM 
            information_schema.columns 
        WHERE 
            table_name = 'raw'
    """).fetchall()

    print('Got schema', flush=True)

    # Generate the SELECT query to trim all VARCHAR columns
    columns = [
        f"TRIM({col[0]}) AS {name}" if col[1] == "VARCHAR" else f"{col[0]} AS {name}" for col, name in zip(schema, names) if 'wac' not in name.lower()
    ]
    select_query = f"SELECT {', '.join(columns)} FROM raw WHERE TARGET_NAME ILIKE '%moon%'"

    # Create a cleaned table with trimmed columns
    con.execute(f"CREATE TEMP TABLE cleaned AS {select_query}")

    print('Created cleaned table', flush=True)

    # Convert 0-360 to -180 to 180 range for all longitudes
    longitude_columns = ['LOWER_RIGHT_LONGITUDE', 'UPPER_RIGHT_LONGITUDE', 'UPPER_LEFT_LONGITUDE', 'LOWER_LEFT_LONGITUDE', 'CENTER_LONGITUDE', 'SUB_SPACECRAFT_LONGITUDE', 'SUB_SOLAR_LONGITUDE']

    set_clauses = ", ".join(
        f"{col} = CASE WHEN {col} > 180 THEN {col} - 360 ELSE {col} END"
        for col in longitude_columns
    )

    # Complete UPDATE query
    update_query = f"UPDATE cleaned SET {set_clauses};"

    con.execute(update_query)

    print('Updated Longitudes to correct range')

    ### compute SubSpacecraft Ground Azimuth and SupSolar Ground Azimuth
    # Grab the columns we need from the current database
    # Note this is not the SUB_SOLAR_GROUND_AZIMUHTH to use really, we compute a ROI_SSGA later
    # only these columns go through memory, the rowid joins the result back to the table
    columns = con.execute("""
        SELECT 
            rowid AS row_id, CENTER_LATITUDE, CENTER_LONGITUDE, SUB_SOLAR_LATITUDE, SUB_SOLAR_LONGITUDE, SUB_SPACECRAFT_LATITUDE, SUB_SPACECRAFT_LONGITUDE 
        FROM cleaned
    """).fetchnumpy()
    # a missing coordinate becomes NaN, and so gets no azimuth below
    coords = {name: np.ma.filled(np.ma.asarray(values, dtype=float), np.nan) for name, values in columns.items() if name != "row_id"}
    # in slices, because the intermediate arrays in ground_azimuth take
    # several times the memory of its result. An image without a valid
    # center or point (cumindex writes 999.99 where it has none) gets no
    # azimuth: NaN, which becomes a missing value
    azimuths = {}
    for point in ("SUB_SOLAR", "SUB_SPACECRAFT"):
        result = np.empty(len(columns["row_id"]))
        for start in range(0, len(result), 250_000):
            part = slice(start, start + 250_000)
            lats = [coords[f"{_}_LATITUDE"][part] for _ in ("CENTER", point)]
            lons = [coords[f"{_}_LONGITUDE"][part] for _ in ("CENTER", point)]
            valid = np.logical_and.reduce([np.abs(_) <= 90.0 for _ in lats] + [np.abs(_) <= 180.0 for _ in lons])
            with np.errstate(all="ignore"):
                values = ground_azimuth(lats[0], lons[0], lats[1], lons[1])
            result[part] = np.where(valid, values, np.nan)
        azimuths[f"{point}_GROUND_AZIMUTH"] = pa.array(result, from_pandas=True)
    # DuckDB reads this table by its variable name in the query below
    ground_azimuths = pa.table({"row_id": np.ma.getdata(columns["row_id"]), **azimuths})
    del columns, coords, azimuths
    print('computed ground azimuth columns and made new table')

    # Add the WKT column, construct in CCW order from Lower Right so LR, UR, UL, LL, LR
    # optionally use ST_AsHEXWKB to make saving to parquet easier until geoparquet driver included in duckdb
    con.execute("""
        CREATE TEMP TABLE 
            lrocnac_all
        AS SELECT 
            PRODUCT_ID, VOLUME_ID, ORBIT_NUMBER, FILE_SPECIFICATION_NAME, START_TIME, EMISSION_ANGLE, INCIDENCE_ANGLE, PHASE_ANGLE, CENTER_LONGITUDE, CENTER_LATITUDE, NORTH_AZIMUTH, SUB_SOLAR_AZIMUTH, SUB_SOLAR_LATITUDE, SUB_SOLAR_LONGITUDE, SUB_SPACECRAFT_LATITUDE, SUB_SPACECRAFT_LONGITUDE, SOLAR_DISTANCE, SOLAR_LONGITUDE, SUB_SOLAR_GROUND_AZIMUTH, SUB_SPACECRAFT_GROUND_AZIMUTH, SCALED_PIXEL_WIDTH::DOUBLE as SCALED_PIXEL_WIDTH, SCALED_PIXEL_HEIGHT::DOUBLE as SCALED_PIXEL_HEIGHT, RESOLUTION::DOUBLE as RESOLUTION, TARGET_CENTER_DISTANCE::DOUBLE as TARGET_CENTER_DISTANCE, SLEW_ANGLE::DOUBLE as SLEW_ANGLE,
            ST_GeomFromText(
            'POLYGON((' || 
                LOWER_RIGHT_LONGITUDE || ' ' || LOWER_RIGHT_LATITUDE  || ', ' ||
                UPPER_RIGHT_LONGITUDE || ' ' || UPPER_RIGHT_LATITUDE  || ', ' ||
                UPPER_LEFT_LONGITUDE  || ' ' || UPPER_LEFT_LATITUDE   || ', ' ||
                LOWER_LEFT_LONGITUDE  || ' ' || LOWER_LEFT_LATITUDE   || ', ' ||
                LOWER_RIGHT_LONGITUDE || ' ' || LOWER_RIGHT_LATITUDE  || '))'
            ) AS GEOMETRY
        FROM cleaned JOIN ground_azimuths ON cleaned.rowid = ground_azimuths.row_id
    """)

    print('created lroc spatial table, starting to apply hilbert order', flush=True)


    con.execute("""
        CREATE TEMP TABLE
            lrocnac_all_ordered
        AS SELECT 
                * 
        FROM 
                lrocnac_all
        ORDER BY 
                ST_Hilbert(geometry, ST_Extent(ST_MakeEnvelope(-180, -90, 180, 90))) 
    """)

    print('saving hilbert ordered data to flatgeobuf', flush=True)

    # write the table to a geoparquet 
    # TODO look at other useful options in https://gdal.org/en/stable/drivers/vector/parquet.html
    con.execute(f"""
        COPY lrocnac_all_ordered TO '{out_dir / "lroc_cumulative_index_all.fgb"}'         
        WITH (FORMAT GDAL, DRIVER 'FlatGeobuf', SRS 'IAU_2015:30100');
    """)

    #print('saving hilbert ordered data to parquet', flush=True)
    # todo this is saving out WGS 84, and without a clear way to adjust SRS without using external call
    # con.execute("""
    #     COPY lrocnac_all_ordered TO '/tmp/lroc_cumulative_index_all.parquet' (FORMAT 'parquet', COMPRESSION 'zstd');
    # """)

    # Close the connection
    con.close()

    print('done!')

def main():
    fire.Fire(run)

if __name__ == "__main__":
    main()

