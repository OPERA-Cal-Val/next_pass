from pathlib import Path

VIEWER_HTML = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "next_pass"
    / "viewer_assets"
    / "index.html"
)


def test_wkb_decoder_consumes_iso_and_ewkb_extra_dimensions():
    source = VIEWER_HTML.read_text(encoding="utf-8")

    assert "rawType & 0x80000000" in source
    assert "rawType & 0x40000000" in source
    assert "rawType & 0x20000000" in source
    assert "type -= 1000; hasZ = true" in source
    assert "if (hasZ) f64()" in source
    assert "if (hasM) f64()" in source


def test_viewer_serves_station_list_next_to_schedule(tmp_path):
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    from next_pass.viewer import make_handler

    data = tmp_path / "upcoming_passes.parquet"
    data.write_bytes(b"")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(data))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/data/noaa_stations.json"
    try:
        try:
            urllib.request.urlopen(url)
            raise AssertionError("expected 404 without a station file")
        except urllib.error.HTTPError as err:
            assert err.code == 404

        (tmp_path / "noaa_stations.json").write_text(
            '{"stations": []}', encoding="utf-8"
        )
        assert urllib.request.urlopen(url).read() == b'{"stations": []}'
    finally:
        server.shutdown()


def test_cloud_overlay_is_limited_to_optical_passes():
    source = VIEWER_HTML.read_text(encoding="utf-8")

    assert "const c = optical ? cloudFor(r) : null;" in source
    assert "!OPTICAL.has(r.sensor)) return null;" in source
    assert "archive-api.open-meteo.com/v1/archive" in source
    assert 'parts.push("cloud=1")' in source
