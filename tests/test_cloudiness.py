from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tests.helpers import FakePolygon

import next_pass.cloudiness as cloudiness


class FakeResponse:
    def __init__(self, payload, status_code=200, text="", content=b""):
        self._payload = payload
        self.status_code = status_code
        self.text = text
        self.headers = {}
        self.content = content
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            error = cloudiness.requests.exceptions.HTTPError("bad response")
            error.response = self
            raise error

    def json(self):
        return self._payload

    def iter_content(self, chunk_size):
        del chunk_size
        yield self.content

    def close(self):
        self.closed = True


def test_get_cloudiness_cleans_temp_file_on_http_error(monkeypatch, tmp_path):
    original_named_temporary_file = cloudiness.tempfile.NamedTemporaryFile
    response = FakeResponse({}, status_code=503)
    captured = {}

    def make_temp_file(*args, **kwargs):
        return original_named_temporary_file(*args, dir=tmp_path, **kwargs)

    def get(url, **kwargs):
        captured.update(url=url, **kwargs)
        return response

    monkeypatch.setattr(cloudiness.tempfile, "NamedTemporaryFile", make_temp_file)
    monkeypatch.setattr(cloudiness.requests, "get", get)

    assert cloudiness.get_cloudiness("https://example.test/cloud.tif") is None
    assert captured["timeout"] == cloudiness.CLOUD_RASTER_TIMEOUT
    assert response.closed is True
    assert list(tmp_path.iterdir()) == []


def test_get_cloudiness_cleans_temp_file_on_raster_error(monkeypatch, tmp_path):
    original_named_temporary_file = cloudiness.tempfile.NamedTemporaryFile
    response = FakeResponse({}, content=b"not-a-raster")

    def make_temp_file(*args, **kwargs):
        return original_named_temporary_file(*args, dir=tmp_path, **kwargs)

    monkeypatch.setattr(cloudiness.tempfile, "NamedTemporaryFile", make_temp_file)
    monkeypatch.setattr(cloudiness.requests, "get", lambda *args, **kwargs: response)
    monkeypatch.setattr(
        cloudiness.rasterio,
        "open",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("bad raster")),
    )

    assert cloudiness.get_cloudiness("https://example.test/cloud.tif") is None
    assert response.closed is True
    assert list(tmp_path.iterdir()) == []


def test_as_utc_datetime_normalizes_naive_and_aware_values():
    naive = cloudiness.as_utc_datetime("2026-03-23T10:00:00")
    aware = cloudiness.as_utc_datetime(datetime(2026, 3, 23, 10, 0, tzinfo=UTC))

    assert naive.tzinfo == UTC
    assert aware.tzinfo == UTC


def test_get_cloudiness_at_point_exact_and_nearest():
    session = type(
        "Session",
        (),
        {
            "get": lambda self, url, params=None, timeout=None: FakeResponse(
                {
                    "hourly": {
                        "time": ["2026-03-23T10:00", "2026-03-23T11:00"],
                        "cloudcover": [10, 70],
                    }
                }
            )
        },
    )()

    assert (
        cloudiness.get_cloudiness_at_point(1, 2, "2026-03-23T10:00", session=session)
        == 10
    )
    assert cloudiness.get_cloudiness_at_point(
        1,
        2,
        "2026-03-23T10:30",
        allow_nearest=True,
        session=session,
    ) in {10, 70}


def test_get_cloudiness_at_points_sets_api_limit_on_429():
    cloudiness.hit_api_limit = False

    session = type(
        "Session",
        (),
        {
            "get": lambda self, url, params=None, timeout=None: FakeResponse(
                {}, status_code=429, text='{"reason": "too many requests"}'
            )
        },
    )()

    result = cloudiness.get_cloudiness_at_points(
        [(1, 2), (3, 4)], "2026-03-23T10:00", session=session
    )

    assert result == [None, None]
    assert cloudiness.hit_api_limit is True

    cloudiness.hit_api_limit = False


def test_get_historical_cloudiness_at_points_returns_values():
    session = type(
        "Session",
        (),
        {
            "get": lambda self, url, params=None, timeout=None: FakeResponse(
                {
                    "hourly": {
                        "time": ["2026-03-20T10:00", "2026-03-20T11:00"],
                        "cloudcover": [12, 18],
                    }
                }
            )
        },
    )()

    result = cloudiness.get_historical_cloudiness_at_points(
        [(1, 2)],
        "2026-03-20T11:00",
        session=session,
    )

    assert result == [18]


def test_get_overpass_cloudiness_chooses_future_and_historical_backends(monkeypatch):
    cloudiness.hit_api_limit = False
    monkeypatch.setattr(
        cloudiness,
        "shape",
        lambda geojson: FakePolygon("aoi", area=10.0),
    )
    monkeypatch.setattr(
        cloudiness,
        "generate_grid_sample_points",
        lambda polygon, num_points=10: [type("P", (), {"x": 1, "y": 2})()],
    )
    monkeypatch.setattr(
        cloudiness, "generate_random_sample_points", lambda polygon, n=10: []
    )
    monkeypatch.setattr(
        cloudiness,
        "get_cloudiness_at_points",
        lambda points, target_iso, allow_nearest=False: [10],
    )
    monkeypatch.setattr(
        cloudiness,
        "get_historical_cloudiness_at_points",
        lambda points, target_iso, allow_nearest=False: [20],
    )

    future = cloudiness.get_overpass_cloudiness(
        {"type": "Polygon", "coordinates": []},
        datetime.now(UTC) + timedelta(days=1),
        sampling_method="grid",
    )
    past = cloudiness.get_overpass_cloudiness(
        {"type": "Polygon", "coordinates": []},
        datetime.now(UTC) - timedelta(days=1),
        sampling_method="grid",
    )

    assert future == 10
    assert past == 20


def test_make_get_cloudiness_for_row_respects_14_day_limit(monkeypatch):
    captured = []
    monkeypatch.setattr(
        cloudiness,
        "get_overpass_cloudiness",
        lambda polygon_geojson,
        target_datetime,
        num_samples,
        allow_nearest,
        sampling_method: (captured.append(num_samples) or 33.0),
    )

    get_for_row = cloudiness.make_get_cloudiness_for_row(FakePolygon("aoi"))
    row = type(
        "Row",
        (),
        {
            "begin_date": [
                datetime.now(UTC) + timedelta(days=2),
                datetime.now(UTC) + timedelta(days=20),
            ],
            "geometry": FakePolygon("collect"),
        },
    )()

    values = get_for_row(row)

    assert values[0] == 33.0
    assert values[1] is None
    assert captured[0] == 210


def test_get_cloudiness_reports_cloud_only_and_cloud_shadow(monkeypatch, tmp_path):
    import numpy as np

    original_named_temporary_file = cloudiness.tempfile.NamedTemporaryFile
    # 1 shadow, 2 snow, 4 cloud, 8 adjacent, 12 cloud+adjacent, 0 clear, 255 no data
    band = np.array([[1, 2, 4, 8], [12, 0, 0, 255]], dtype=np.uint8)

    class FakeRaster:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, index):
            assert index == 1
            return band

    monkeypatch.setattr(
        cloudiness.tempfile,
        "NamedTemporaryFile",
        lambda *a, **k: original_named_temporary_file(*a, dir=tmp_path, **k),
    )
    monkeypatch.setattr(
        cloudiness.requests, "get", lambda *a, **k: FakeResponse({}, content=b"x")
    )
    monkeypatch.setattr(cloudiness.rasterio, "open", lambda *a, **k: FakeRaster())

    cloud, area, cloud_shadow = cloudiness.get_cloudiness("https://example.test/c.tif")

    # 7 valid pixels: cloud bit on 4 and 12 -> 2/7; plus shadow 1 and adjacent 8 -> 4/7
    assert cloud == round(200 / 7, 2)
    assert cloud_shadow == round(400 / 7, 2)
    assert area == round(0.03 * 0.03 * 7, 2)
