from __future__ import annotations

import zipfile
from datetime import UTC, date, datetime, timedelta

import pandas as pd
from tests.helpers import FakeFrame, FakePolygon

import next_pass.nisar_pass as nisar_pass


def test_filter_grouped_rows_preserves_dataframe_when_first_row_is_removed():
    grouped = pd.DataFrame([{"track": 1}, {"track": 2}])

    result = nisar_pass._filter_grouped_rows(
        grouped,
        lambda row: None if row["track"] == 1 else row,
    )

    assert isinstance(result, pd.DataFrame)
    assert result.to_dict("records") == [{"track": 2}]


def test_filter_grouped_rows_preserves_empty_dataframe():
    grouped = pd.DataFrame([{"track": 1}, {"track": 2}])

    result = nisar_pass._filter_grouped_rows(grouped, lambda row: None)

    assert isinstance(result, pd.DataFrame)
    assert result.empty
    assert list(result.columns) == ["track"]


class DownloadResponse:
    def __init__(self, chunks):
        self.chunks = chunks

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        assert chunk_size == 1024 * 1024
        yield from self.chunks


def test_download_nisar_plan_publishes_completed_download(monkeypatch, tmp_path):
    output = tmp_path / "plan.kmz"
    response = DownloadResponse([b"complete", b"-plan"])
    monkeypatch.setattr(nisar_pass.requests, "get", lambda *args, **kwargs: response)

    result = nisar_pass.download_nisar_plan("https://example.test/plan.kmz", output)

    assert result == output
    assert output.read_bytes() == b"complete-plan"
    assert list(tmp_path.glob("*.tmp")) == []


def test_download_nisar_plan_removes_partial_download(monkeypatch, tmp_path):
    output = tmp_path / "plan.kmz"

    def chunks():
        yield b"partial"
        raise nisar_pass.requests.ConnectionError("connection lost")

    response = DownloadResponse(chunks())
    monkeypatch.setattr(nisar_pass.requests, "get", lambda *args, **kwargs: response)

    try:
        nisar_pass.download_nisar_plan("https://example.test/plan.kmz", output)
    except nisar_pass.requests.ConnectionError:
        pass
    else:
        raise AssertionError("interrupted download should propagate")

    assert not output.exists()
    assert list(tmp_path.iterdir()) == []


def test_parse_nisar_description_extracts_products_and_attributes():
    html = """
    <table>
      <tr><th>track</th><td>145</td></tr>
      <tr><th>frame</th><td>17</td></tr>
      <tr><th>passDirection</th><td>Ascending</td></tr>
      <tr><th>2026-03-20</th><td>S_37</td></tr>
      <tr><th>2026-03-25</th><td>S_75</td></tr>
    </table>
    """

    products, attrs = nisar_pass.parse_nisar_description(html)

    assert attrs == {"track": "145", "frame": "17", "passDirection": "Ascending"}
    assert products[0][0] == datetime(2026, 3, 20, tzinfo=UTC)
    assert products[1][1] == "S_75"


def test_iter_nisar_placemarks_reads_track_and_frame_from_name(tmp_path):
    kmz_path = tmp_path / "plan.kmz"
    doc_kml = """
    <kml xmlns="http://www.opengis.net/kml/2.2">
      <Placemark>
        <name>T145_F017</name>
        <description><![CDATA[
          <table>
            <tr><th>passDirection</th><td>Descending</td></tr>
            <tr><th>2026-03-20</th><td>S_37</td></tr>
          </table>
        ]]></description>
        <Polygon>
          <outerBoundaryIs>
            <LinearRing>
              <coordinates>0,0 1,0 1,1 0,0</coordinates>
            </LinearRing>
          </outerBoundaryIs>
        </Polygon>
      </Placemark>
    </kml>
    """
    with zipfile.ZipFile(kmz_path, "w") as archive:
        archive.writestr("doc.kml", doc_kml)

    records = list(nisar_pass.iter_nisar_placemarks(kmz_path))

    assert len(records) == 1
    assert records[0]["track"] == 145
    assert records[0]["frame"] == 17
    assert records[0]["pass_direction"] == "Descending"


def test_create_nisar_collection_plan_returns_empty_path_when_no_rows(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(nisar_pass, "SCRATCH_DIR", tmp_path)
    monkeypatch.setattr(
        nisar_pass,
        "download_nisar_plan",
        lambda url, output_path: tmp_path / "plan.kmz",
    )
    monkeypatch.setattr(nisar_pass, "iter_nisar_placemarks", lambda kmz_path: iter(()))

    result = nisar_pass.create_nisar_collection_plan()

    assert result == nisar_pass.Path()


def test_next_nisar_pass_handles_read_failures(monkeypatch):
    monkeypatch.setattr(
        nisar_pass,
        "create_nisar_collection_plan",
        lambda: (_ for _ in ()).throw(OSError("bad file")),
    )

    result = nisar_pass.next_nisar_pass(FakePolygon("aoi"), 13)

    assert result["next_collect_info"] == "Error reading NISAR plan file."


def test_next_nisar_pass_returns_no_collect_message(monkeypatch):
    end_date = datetime.now(UTC) + timedelta(days=4)
    monkeypatch.setattr(
        nisar_pass, "create_nisar_collection_plan", lambda: "nisar.geojson"
    )
    monkeypatch.setattr(
        nisar_pass.gpd,
        "read_file",
        lambda path: FakeFrame(
            [
                {
                    "begin_date": end_date,
                    "end_date": end_date,
                    "geometry": FakePolygon("geom"),
                }
            ]
        ),
    )
    monkeypatch.setattr(
        nisar_pass.pd, "to_datetime", lambda value, utc=True, errors=None: value
    )
    monkeypatch.setattr(
        nisar_pass, "find_intersecting_collects", lambda gdf, geometry: FakeFrame([])
    )

    result = nisar_pass.next_nisar_pass(FakePolygon("aoi"), 13)

    assert "No scheduled collects before" in result["next_collect_info"]


def test_next_nisar_pass_groups_by_best_overlap(monkeypatch):
    now = datetime.now(UTC)
    rows = FakeFrame(
        [
            {
                "begin_date": now,
                "end_date": now,
                "geometry": FakePolygon("g1"),
                "track": 12,
                "frame": 1,
                "pass_direction": "Ascending",
                "radar_mode": "S_37",
                "intersection_pct": 60.0,
            },
            {
                "begin_date": now + timedelta(days=1),
                "end_date": now + timedelta(days=1),
                "geometry": FakePolygon("g2"),
                "track": 12,
                "frame": 2,
                "pass_direction": "Ascending",
                "radar_mode": "S_75",
                "intersection_pct": 90.0,
            },
        ]
    )

    monkeypatch.setattr(
        nisar_pass, "create_nisar_collection_plan", lambda: "nisar.geojson"
    )
    monkeypatch.setattr(nisar_pass.gpd, "read_file", lambda path: rows.copy())
    monkeypatch.setattr(
        nisar_pass.pd, "to_datetime", lambda value, utc=True, errors=None: value
    )
    monkeypatch.setattr(
        nisar_pass, "find_intersecting_collects", lambda gdf, geometry: gdf
    )
    monkeypatch.setattr(nisar_pass, "format_collects", lambda grouped: "table")
    monkeypatch.setattr(
        nisar_pass,
        "build_collect_summaries",
        lambda grouped: ["summary"] * len(grouped.rows),
    )

    result = nisar_pass.next_nisar_pass(FakePolygon("aoi"), 13)

    assert result["next_collect_info"].startswith("table")
    assert "NISAR observation plan" in result["next_collect_info"]
    assert result["intersection_pct"] == [90.0]


# Real startET/endET values from the ROP358 plan.
LA_T13_F71 = (726072012.4724166, 726072048.21151)  # 2023-01-04 02:39:08 UTC
T69_F84 = (726408060.3561207, 726408095.8144083)  # 2023-01-07 23:59:56 UTC


def test_et_to_utc_converts_j2000_tdb_seconds():
    assert nisar_pass.et_to_utc(0.0) == datetime(
        2000, 1, 1, 11, 58, 55, 816000, tzinfo=UTC
    )
    start = nisar_pass.et_to_utc(LA_T13_F71[0])
    assert start.isoformat(timespec="seconds") == "2023-01-04T02:39:08+00:00"


def test_acquisition_window_keeps_plan_utc_date():
    """LA descending, plan date Nov 30: the real pass was ~02:41 UTC on Nov 30."""
    ref_start, ref_end = map(nisar_pass.et_to_utc, LA_T13_F71)

    begin, end = nisar_pass.acquisition_window(date(2026, 11, 30), ref_start, ref_end)

    assert begin.isoformat(timespec="seconds") == "2026-11-30T02:39:08+00:00"
    assert end.isoformat(timespec="seconds") == "2026-11-30T02:39:44+00:00"


def test_acquisition_window_frame_starting_before_midnight():
    """Frames starting just before 00:00 UTC are listed on the date the pass ends."""
    ref_start, ref_end = map(nisar_pass.et_to_utc, T69_F84)

    begin, end = nisar_pass.acquisition_window(date(2026, 11, 22), ref_start, ref_end)

    assert begin.isoformat(timespec="seconds") == "2026-11-21T23:59:56+00:00"
    assert end.isoformat(timespec="seconds") == "2026-11-22T00:00:31+00:00"


def test_iter_nisar_placemarks_attaches_plan_acquisition_times(tmp_path):
    kmz_path = tmp_path / "plan.kmz"
    doc_kml = f"""
    <kml xmlns="http://www.opengis.net/kml/2.2">
      <Placemark>
        <name>T13_F71</name>
        <description><![CDATA[
          <table>
            <tr><td>2026-11-30</td><td>L:SCI</td></tr>
            <tr><td>passDirection</td><td>Descending</td></tr>
            <tr><td>startET</td><td>{LA_T13_F71[0]}</td></tr>
            <tr><td>endET</td><td>{LA_T13_F71[1]}</td></tr>
          </table>
        ]]></description>
        <Polygon>
          <outerBoundaryIs>
            <LinearRing>
              <coordinates>0,0 1,0 1,1 0,0</coordinates>
            </LinearRing>
          </outerBoundaryIs>
        </Polygon>
      </Placemark>
    </kml>
    """
    with zipfile.ZipFile(kmz_path, "w") as archive:
        archive.writestr("doc.kml", doc_kml)

    [record] = nisar_pass.iter_nisar_placemarks(kmz_path)

    [(begin, end, mode)] = record["products"]
    assert begin.isoformat(timespec="seconds") == "2026-11-30T02:39:08+00:00"
    assert end.isoformat(timespec="seconds") == "2026-11-30T02:39:44+00:00"
    assert mode == "L:SCI"
