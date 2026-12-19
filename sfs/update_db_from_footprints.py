import json 
import fire
import geopandas as gp
from pathlib import Path
import duckdb


def run(
    db_path: str,
    db_out_path: str,
    footprint_geojson_collection: str
    ):
    """
    Given a geodatabase (presumably gpkg file)
    and either a singular geojson or multiple geojson files
    update the geometries in the geodatabase to those from the geojson file(s)
    based on the location parameter in the geojson and product id in the geodatabase
    
    write the updated geodatabase to a new file
    """
    con = duckdb.connect(config = {'threads': 4})
    con.sql('SET enable_progress_bar = true;')
    con.sql('SET memory_limit = "4GB";')
    con.install_extension("spatial")
    con.load_extension("spatial")
    # DuckDB 2 refuses to write the GeoPackage with an SRS unless this
    # is set, true keeps longitude first
    con.execute("SET geometry_always_xy = true")
    # load the geojson
    con.sql(f"""
    CREATE TEMP TABLE 
            ov 
    AS SELECT 
            split_part(parse_filename(O.location, true),'.',1) as PRODUCT_ID, 
            ST_MakeValid(geom) as geom 
    FROM 
            ST_READ("{footprint_geojson_collection}") O; 
    """)
    # perform the join; drop the feature IDs that ST_READ gives (fid
    # for a GeoPackage, OGC_FID for GeoJSON), which GDAL refuses to
    # write beside the new ones; only df's columns are kept, so that
    # the product ID appears once
    con.sql(
    f"""
    CREATE TEMP TABLE 
        df 
    AS SELECT 
        * 
    FROM 
        ST_READ("{db_path}"); 
    CREATE TEMP TABLE 
        merged 
    AS SELECT 
        d.*, 
        ov.geom 
    FROM 
        (SELECT COLUMNS(lambda c: c NOT IN ('geom', 'fid', 'OGC_FID')) FROM df) d 
    JOIN 
        ov 
    ON d.PRODUCT_ID == ov.PRODUCT_ID; 
    COPY 
        merged 
    TO 
        "{db_out_path}" 
    WITH (FORMAT GDAL, DRIVER 'GPKG', SRS 'IAU:30135');
    """
    )


# main
def main():
    fire.Fire(run)

if __name__ == '__main__':
    main()