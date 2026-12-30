"""Run once while the image is built: puts DuckDB's TPC-H generator into the home folder of the user who runs the app."""

import duckdb

con = duckdb.connect()
con.execute("install tpch")
con.execute("load tpch")
con.execute("call dbgen(sf = 0.001)")
print(
    "TPC-H generator works:",
    con.execute("select count(*) from lineitem").fetchone()[0],
    "rows",
)
