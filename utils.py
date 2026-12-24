from functools import lru_cache
from time import perf_counter

import numba
import numpy as np
from scipy import ndimage
import xarray as xr
import yaml

EARTH_RADIUS_KM = 6371.22
TROPICAL_REFERENCE_LATITUDE_DEG = 15.0
TROPICAL_KM_PER_DEGREE = 110.0

class StepTimer:
    """Lightweight step timer for coarse profiling.

    Example:
        timer = StepTimer()
        ... code ...
        timer.mark("after load")
    """
    __slots__ = ("_last", "enabled")
    def __init__(self, enabled: bool = True):
        self._last = perf_counter()
        self.enabled = enabled
    def mark(self, label: str):
        if not self.enabled:
            return 0.0
        now = perf_counter()
        dt = now - self._last
        print(f"[TIMER] {label}: {dt:8.3f}s")
        self._last = now
        return dt

class time_block:
    """Context manager to time a code block.

    Usage:
        with time_block("compute vort"):
            ...
    """
    def __init__(self, label: str, enabled: bool = True):
        self.label = label
        self.enabled = enabled
    def __enter__(self):
        if self.enabled:
            self._start = perf_counter()
        return self
    def __exit__(self, exc_type, exc, tb):
        if self.enabled:
            dt = perf_counter() - self._start
            print(f"[TIMER] {self.label}: {dt:8.3f}s")
        return False

def time_func(func):
    """Decorator to time a function call (simple wall clock)."""
    def wrapper(*args, **kwargs):
        start = perf_counter()
        try:
            return func(*args, **kwargs)
        finally:
            dt = perf_counter() - start
            print(f"[TIMER] {func.__name__}: {dt:8.3f}s")
    return wrapper

@numba.njit
def haversine(lato, lono, lat, lon):
    distance = np.empty((len(lat), len(lon)))
    At = 6371.22
    Theta1 = np.deg2rad(lono)
    Phi1 = np.deg2rad(90. - lato)
    for j in range(len(lat)):
        for i in range(len(lon)):
            Theta2 = np.deg2rad(lon[i])
            Phi2 = np.deg2rad(90. - lat[j])
            temp = np.cos(Phi1) * np.cos(Phi2) + np.cos(Theta1 - Theta2) * np.sin(Phi1) * np.sin(Phi2)
            temp = np.minimum(temp, 1.)
            temp = np.maximum(temp, -1.)
            Alpha = np.arccos(temp)
            distance[j, i] = Alpha * At
    return distance

@numba.njit(parallel=True)
def _vintp_multi(var, pres, plevs):
    """Original multi-level interpolation using np.interp inside loops.

    Parameters
    ----------
    var : 4D array (time, lev, lat, lon)
    pres : 4D array (time, lev, lat, lon) ascending in lev
    plevs : 1D array of target pressures (ascending)
    """
    s = var.shape  # time, lev, lat, lon
    out = np.empty((s[0], len(plevs), s[2], s[3]), dtype=var.dtype)
    for t in numba.prange(s[0]):
        for j in range(s[2]):
            for i in range(s[3]):
                out[t, :, j, i] = np.interp(plevs, pres[t, :, j, i], var[t, :, j, i])
    return out

@numba.njit(parallel=True)
def _vintp_single(var, pres, plev):
    """Specialized fast path for a single pressure level.

    Performs manual linear interpolation to avoid np.interp overhead per column.

    Returns
    -------
    out : 3D array (time, lat, lon)
    """
    s = var.shape  # time, lev, lat, lon
    out = np.empty((s[0], s[2], s[3]), dtype=var.dtype)
    for t in numba.prange(s[0]):
        for j in range(s[2]):
            for i in range(s[3]):
                pcol = pres[t, :, j, i]
                vcol = var[t, :, j, i]
                # Bounds check
                if plev <= pcol[0]:
                    out[t, j, i] = vcol[0]
                    continue
                if plev >= pcol[-1]:
                    out[t, j, i] = vcol[-1]
                    continue
                # Binary search index (manual searchsorted)
                lo = 0
                hi = pcol.shape[0] - 1
                while hi - lo > 1:
                    mid = (hi + lo) // 2
                    if pcol[mid] <= plev:
                        lo = mid
                    else:
                        hi = mid
                p1 = pcol[lo]
                p2 = pcol[hi]
                v1 = vcol[lo]
                v2 = vcol[hi]
                w = (plev - p1) / (p2 - p1)
                out[t, j, i] = v1 + w * (v2 - v1)
    return out

def vintp(var, pres, plevs):
    """Adaptive interface for vertical interpolation.

    If a single target level is requested, use a specialized fast path.
    Otherwise, fall back to the original multi-level interpolation.

    Parameters
    ----------
    var : ndarray (time, lev, lat, lon)
    pres : ndarray (time, lev, lat, lon)
    plevs : 1D ndarray of target pressures (ascending)
    """
    if isinstance(plevs, (list, tuple)):
        plevs = np.asarray(plevs, dtype=pres.dtype)
    if plevs.ndim != 1:
        raise ValueError("plevs must be 1D")
    if plevs.size == 1:
        single = _vintp_single(var, pres, plevs[0])
        return single[:, np.newaxis, :, :]
    return _vintp_multi(var, pres, plevs)

@lru_cache(maxsize=32)
def great_circle_footprint(dlat: float,
                           dlon: float,
                           diameter_deg: float) -> np.ndarray:
    """Return a reusable radial footprint for a tropical great-circle distance.

    The historical detection windows are specified as full widths in degrees.
    Convert that diameter with one approximate tropical scale (110 km/degree),
    shared by latitude and longitude, then use great-circle distance at 15 deg
    latitude to decide which grid-cell centres lie inside the radius.
    """
    dlat = abs(float(dlat))
    dlon = abs(float(dlon))
    diameter_deg = float(diameter_deg)
    if dlat <= 0.0 or dlon <= 0.0:
        raise ValueError("dlat and dlon must be positive")
    if diameter_deg <= 0.0:
        raise ValueError("diameter_deg must be positive")

    radius_km = 0.5 * diameter_deg * TROPICAL_KM_PER_DEGREE
    angular_radius_deg = np.rad2deg(radius_km / EARTH_RADIUS_KM)
    lat_half = int(np.ceil(angular_radius_deg / dlat))

    # Bound the required zonal offsets at the poleward edge of this small
    # tropical neighbourhood. The exact great-circle test below removes the
    # extra candidates introduced by this conservative bound.
    poleward_lat = TROPICAL_REFERENCE_LATITUDE_DEG + angular_radius_deg
    km_per_lon_degree = (
        np.deg2rad(1.0) * EARTH_RADIUS_KM
        * np.cos(np.deg2rad(poleward_lat))
    )
    lon_half = int(np.ceil(radius_km / (dlon * km_per_lon_degree)))

    lat_offsets = np.arange(-lat_half, lat_half + 1, dtype=np.float64) * dlat
    lon_offsets = np.arange(-lon_half, lon_half + 1, dtype=np.float64) * dlon
    # Put the representative tropical latitude at the midpoint of each
    # displacement. This keeps a fixed footprint symmetric while still using
    # spherical geometry rather than a rectangular degree box.
    lat0 = np.deg2rad(
        TROPICAL_REFERENCE_LATITUDE_DEG - lat_offsets[:, None] / 2.0
    )
    lat1 = np.deg2rad(
        TROPICAL_REFERENCE_LATITUDE_DEG + lat_offsets[:, None] / 2.0
    )
    delta_lat = lat1 - lat0
    delta_lon = np.deg2rad(lon_offsets[None, :])
    haversine_term = (
        np.sin(delta_lat / 2.0) ** 2
        + np.cos(lat0) * np.cos(lat1) * np.sin(delta_lon / 2.0) ** 2
    )
    distances_km = 2.0 * EARTH_RADIUS_KM * np.arcsin(
        np.sqrt(np.clip(haversine_term, 0.0, 1.0))
    )
    footprint = distances_km <= radius_km
    footprint.setflags(write=False)
    return footprint


def _footprint_statistic(values: np.ndarray,
                         footprint: np.ndarray,
                         stat: str,
                         lon_cyclic: bool) -> np.ndarray:
    """Apply one spatial footprint without filtering any leading dimensions."""
    if not np.issubdtype(values.dtype, np.floating):
        values = values.astype(np.float64)
    lon_half = footprint.shape[1] // 2
    pad_width = [(0, 0)] * values.ndim
    pad_width[-1] = (lon_half, lon_half)
    padded = np.pad(values, pad_width, mode='wrap' if lon_cyclic else 'edge')
    kernel = footprint.reshape((1,) * (values.ndim - 2) + footprint.shape)
    valid = ~np.isnan(padded)

    if stat == 'max':
        result = ndimage.maximum_filter(
            np.where(valid, padded, -np.inf), footprint=kernel, mode='nearest'
        )
    elif stat == 'min':
        result = ndimage.minimum_filter(
            np.where(valid, padded, np.inf), footprint=kernel, mode='nearest'
        )
    elif stat == 'mean':
        weights = kernel.astype(np.int32)
        total = ndimage.convolve(
            np.where(valid, padded, 0.0), weights=weights, mode='nearest'
        )
        count = ndimage.convolve(
            valid.astype(np.int32), weights=weights, mode='nearest'
        )
        result = np.full_like(total, np.nan)
        np.divide(total, count, out=result, where=count > 0)
    else:
        raise ValueError(f"Unsupported stat '{stat}'")

    if stat != 'mean':
        result = np.where(
            ndimage.maximum_filter(valid, footprint=kernel, mode='nearest'),
            result,
            np.nan,
        )
    if lon_half:
        result = result[..., lon_half:-lon_half]
    return result

def rolling_stat(arr: xr.DataArray,
                 dlat: float,
                 dlon: float,
                 diameter_deg: float = 3.0,
                 stat: str = 'min',
                 lon_cyclic: bool = True) -> xr.DataArray:
    """Calculate a statistic inside a tropical great-circle footprint.

    Parameters
    ----------
    arr : xr.DataArray (dims must include 'lat','lon')
    dlat, dlon : grid spacing in degrees
    diameter_deg : historical full window width, converted at 110 km/degree
    stat : one of {'min','max','mean'} (nan-aware)
    lon_cyclic : if True, wrap lon when padding

    Returns
    -------
    xr.DataArray with the same dimensions and coordinates as the input.
    """
    if 'lat' not in arr.dims or 'lon' not in arr.dims:
        raise ValueError("Input array must have 'lat' and 'lon' dimensions")
    if stat not in {'min', 'max', 'mean'}:
        raise ValueError(f"Unsupported stat '{stat}'")
    footprint = great_circle_footprint(dlat, dlon, diameter_deg)
    output_dtype = arr.dtype if np.issubdtype(arr.dtype, np.floating) else np.float64
    out = xr.apply_ufunc(
        _footprint_statistic,
        arr,
        input_core_dims=[['lat', 'lon']],
        output_core_dims=[['lat', 'lon']],
        kwargs={
            'footprint': footprint,
            'stat': stat,
            'lon_cyclic': lon_cyclic,
        },
        dask='parallelized',
        output_dtypes=[output_dtype],
        dask_gufunc_kwargs={'allow_rechunk': True},
        keep_attrs=True,
    )
    return out.transpose(*arr.dims).assign_coords(lat=arr.lat, lon=arr.lon)

def _polar_mirror_pad(arr, dlat, pad_deg: float = 3.0, pad_rows: int = None, sign: float = 1.0):
    """Mirror polar rows across the poles, supporting NumPy and Dask arrays."""
    dlat = abs(float(dlat))
    deg_rows = int(pad_rows) if pad_rows is not None else int(np.ceil(pad_deg / dlat))
    if deg_rows <= 0:
        return arr
    shift = len(arr.lon) // 2
    lat_vals = np.asarray(arr.lat.values, dtype=np.float64)
    has_south_pole = abs(lat_vals[0] + 90.0) <= 0.25 * dlat
    has_north_pole = abs(lat_vals[-1] - 90.0) <= 0.25 * dlat
    south_indices = list(range(deg_rows, 0, -1)) if has_south_pole else list(range(deg_rows - 1, -1, -1))
    north_indices = list(range(-2, -deg_rows - 2, -1)) if has_north_pole else list(range(-1, -deg_rows - 1, -1))
    Spad = arr.isel(lat=south_indices).roll(lon=shift, roll_coords=False)
    Npad = arr.isel(lat=north_indices).roll(lon=shift, roll_coords=False)
    if sign != 1.0:
        Spad = sign * Spad
        Npad = sign * Npad
    south_lats = lat_vals[0] - dlat * np.arange(deg_rows, 0, -1, dtype=np.float64)
    north_lats = lat_vals[-1] + dlat * np.arange(1, deg_rows + 1, dtype=np.float64)
    Spad = Spad.assign_coords(lat=south_lats)
    Npad = Npad.assign_coords(lat=north_lats)
    return xr.concat([Spad, arr, Npad], dim='lat')


def latpad(arr, dlat, pad_deg: float = 3.0, pad_rows: int = None):
    """Add polar mirror padding for scalar fields.

    Parameters
    ----------
    arr : xr.DataArray with dims (..., lat, lon) where leading dim often 'time'
    dlat : latitude increment (deg)
    pad_deg : degrees of latitude to mirror (default 3)
    pad_rows : optional explicit number of latitude rows to pad on each side
    """
    return _polar_mirror_pad(arr, dlat, pad_deg=pad_deg, pad_rows=pad_rows, sign=1.0)


def uvlatpad(arr, dlat, pad_deg: float = 3.0, pad_rows: int = None):
    """Add polar mirror padding for vector wind components (sign inversion at poles).

    Parameters
    ----------
    arr : xr.DataArray (u or v) with dims (..., lat, lon)
    dlat : latitude increment (deg)
    pad_deg : degrees of latitude to mirror (default 3)
    pad_rows : optional explicit number of latitude rows to pad on each side
    """
    return _polar_mirror_pad(arr, dlat, pad_deg=pad_deg, pad_rows=pad_rows, sign=-1.0)

def first_nonzero(arr, axis, invalid_val=-999):  # numpy form
    mask = arr != 0
    return np.where(mask.any(axis=axis), mask.argmax(axis=axis), invalid_val)

def vertical_slice_bounds(pres: np.ndarray,
                          target_pressure: float,
                          lev_len: int,
                          axis: int = 1,
                          pad: int = 1,
                          invalid_val: int = -999):
    """Return inclusive (k1, k2) vertical index bounds bracketing target pressure.

    Finds first indices where pres >= target_pressure along given axis, expands
    by pad levels on each side, clips to [0, lev_len-1]. If no crossings, returns
    full range (0, lev_len-1).
    """
    k = first_nonzero(pres >= target_pressure, axis=axis, invalid_val=invalid_val)
    valid = k != invalid_val
    if not np.any(valid):  # Fallback: keep all levels
        return 0, lev_len - 1
    k_min = int(k[valid].min()) - pad
    k_max = int(k[valid].max()) + pad
    if k_min < 0:
        k_min = 0
    if k_max > lev_len - 1:
        k_max = lev_len - 1
    return k_min, k_max

def load_config(config_path=None):
    from tcflow.config import load
    return load(config_path)
