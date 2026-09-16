import numpy as np
import xarray as xr

from utils import great_circle_footprint, rolling_stat


def _array(values):
    return xr.DataArray(
        values,
        dims=('time', 'lat', 'lon'),
        coords={
            'time': np.arange(values.shape[0]),
            'lat': np.arange(values.shape[1], dtype=float),
            'lon': np.arange(values.shape[2], dtype=float),
        },
    )


def test_great_circle_footprint_replaces_square_degree_box():
    footprint = great_circle_footprint(1.0, 1.0, 5.0)
    cy, cx = np.array(footprint.shape) // 2

    # A 5 degree historical width is a 275 km radius. Points two degrees
    # north or east remain inside, while the two-by-two-degree corner does not.
    assert footprint[cy + 2, cx]
    assert footprint[cy, cx + 2]
    assert not footprint[cy + 2, cx + 2]
    np.testing.assert_array_equal(footprint, footprint[::-1, ::-1])


def test_great_circle_footprint_is_cached():
    assert great_circle_footprint(0.5, 0.625, 7.0) is great_circle_footprint(
        0.5, 0.625, 7.0
    )


def test_rolling_stat_uses_radial_distance_and_wraps_longitude():
    diagonal = np.zeros((1, 9, 12), dtype=np.float32)
    diagonal[0, 6, 6] = 100.0
    diagonal_result = rolling_stat(
        _array(diagonal), 1.0, 1.0, diameter_deg=5.0, stat='max'
    )
    assert diagonal_result.values[0, 4, 4] == 0.0

    cardinal = np.zeros_like(diagonal)
    cardinal[0, 4, 6] = 100.0
    cardinal_result = rolling_stat(
        _array(cardinal), 1.0, 1.0, diameter_deg=5.0, stat='max'
    )
    assert cardinal_result.values[0, 4, 4] == 100.0

    cyclic = np.zeros_like(diagonal)
    cyclic[0, 4, -1] = 50.0
    cyclic_result = rolling_stat(
        _array(cyclic), 1.0, 1.0, diameter_deg=3.0, stat='max'
    )
    assert cyclic_result.values[0, 4, 0] == 50.0


def test_rolling_stat_preserves_nan_aware_statistics():
    values = np.full((1, 9, 12), np.nan, dtype=np.float32)
    values[0, 4, 4] = 21.0
    arr = _array(values)

    for stat in ('min', 'max', 'mean'):
        result = rolling_stat(
            arr, 1.0, 1.0, diameter_deg=5.0, stat=stat
        )
        assert result.dtype == np.float32
        assert result.values[0, 4, 4] == 21.0
        assert np.isnan(result.values[0, 8, 9])


def test_dask_and_numpy_rolling_statistics_match():
    import dask.array as da

    rng = np.random.default_rng(4)
    values = rng.normal(size=(2, 9, 12)).astype(np.float32)
    values[0, 3, 5] = np.nan
    eager = _array(values)
    chunked = eager.copy(data=da.from_array(values, chunks=(1, 3, 4)))

    for stat in ('min', 'max', 'mean'):
        expected = rolling_stat(
            eager, 1.0, 1.0, diameter_deg=7.0, stat=stat
        )
        actual = rolling_stat(
            chunked, 1.0, 1.0, diameter_deg=7.0, stat=stat
        ).compute()
        xr.testing.assert_allclose(actual, expected)
