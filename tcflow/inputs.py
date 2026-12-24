"""Explicit CESM and pressure-level input contracts; no silent regridding or unit conversion."""
import glob
import os
from pathlib import Path
import numpy as np
import xarray as xr

_WIND_UNITS = {'m/s', 'm s-1', 'm s**-1'}
_PRES_UNITS = {'Pa', 'pa'}
_TEMP_UNITS = {'K', 'degK', 'kelvin'}
_Q_UNITS = {'kg/kg', 'kg kg-1', '1'}
_PLEV_HPA_UNITS = {'hPa', 'hpa', 'mb', 'millibar', 'millibars'}


def discover(cfg, case, kind='atmosphere'):
    dataset = cfg.get('dataset', {})
    spec = dataset.get(kind)
    if kind == 'sst' and spec is None:
        spec = dataset.get('atmosphere')
    if spec is None:
        spec = '{root}/{case}/atm/hist/{case}.' + cfg['file_pattern']
    if isinstance(spec, str):
        spec = [spec]
    if not isinstance(spec, list) or not spec:
        raise ValueError(f'dataset.{kind} must be a pattern or nonempty list')
    files = []
    initialization = cfg.get('initialization', '')
    for pattern in spec:
        expanded = os.path.expandvars(pattern.format(
            root=cfg.get('case_path', ''), case=case,
            initialization=initialization,
        ))
        matches = sorted(glob.glob(os.path.expanduser(expanded)))
        if not matches:
            raise FileNotFoundError(f'No {kind} files match {expanded}')
        files.extend(str(Path(p).resolve()) for p in matches)
    files = sorted(set(files))
    first_files = dataset.get('first_files')
    if first_files is not None:
        if len(files) < first_files:
            label = f'{case}/{initialization}' if initialization else case
            raise FileNotFoundError(
                f'{label}: dataset.first_files requires {first_files} {kind} files, '
                f'but only {len(files)} matched'
            )
        files = files[:first_files]
    return files


def file_manifest(cfg, case):
    manifest = {}
    for kind in ('atmosphere', 'sst'):
        manifest[kind] = [
            dict(path=p, size=Path(p).stat().st_size, mtime_ns=Path(p).stat().st_mtime_ns)
            for p in discover(cfg, case, kind)
        ]
    return manifest


def open_input(cfg, case, kind='atmosphere', decode_cf=False):
    frozen = cfg.get('_input_manifest', {}).get(kind)
    files = [item['path'] for item in frozen] if frozen else discover(cfg, case, kind)
    dataset = cfg.get('dataset', {})
    rename = dataset.get('rename', {})

    def preprocess(ds):
        return ds.rename({old: new for old, new in rename.items() if old in ds.variables or old in ds.dims})

    ds = xr.open_mfdataset(
        files,
        preprocess=preprocess,
        decode_cf=decode_cf,
        data_vars='all',
        join='exact',
        compat='no_conflicts',
    )
    if dataset.get('allow_descending_lat') and 'lat' in ds.coords and ds.sizes.get('lat', 0) > 1:
        lat_vals = ds.lat.values
        if lat_vals[-1] < lat_vals[0]:
            ds = ds.isel(lat=slice(None, None, -1))
    window = cfg.get('time_range')
    if window:
        # Select against decoded timestamps, retaining original raw representation for detection.
        decoded = ds if decode_cf else xr.decode_cf(ds[['time']])
        selection = decoded.sel(time=slice(window[0], window[1])).time
        keep = decoded.indexes['time'].get_indexer(selection.values)
        ds = ds.isel(time=keep)
    return ds


def lev_in_pa(lev_da):
    """Return vertical coordinate values in Pa for pressure-level datasets."""
    units = str(lev_da.attrs.get('units', '')).strip()
    values = np.asarray(lev_da.values, dtype=np.float64)
    if units in _PRES_UNITS:
        return values
    if units in _PLEV_HPA_UNITS or units == '':
        return values * 100.0
    raise ValueError(f'lev: unrecognized pressure units {units!r}; expected Pa or hPa/mb')


def validate(cfg, case):
    dataset = cfg.get('dataset', {})
    adapter = dataset.get('adapter', 'cesm_hybrid')
    with open_input(cfg, case, decode_cf=True) as atmosphere, open_input(cfg, case, 'sst', True) as sst:
        for name in ('time', 'lat', 'lon', 'lev'):
            if name not in atmosphere.coords or atmosphere[name].ndim != 1:
                raise ValueError(f'Required 1D coordinate: {name}')
        if adapter == 'cesm_hybrid':
            required = ['U', 'V', 'PS', 'hyam', 'hybm', 'P0']
            if 'PSL' not in atmosphere:
                required.extend(['T', 'Q', 'Z3'])
            missing = [v for v in required if v not in atmosphere]
            if missing:
                raise ValueError(f'Missing CESM fields: {missing}')
            for name in ('U', 'V', 'T', 'Q', 'Z3'):
                if name in atmosphere and set(atmosphere[name].dims) != {'time', 'lev', 'lat', 'lon'}:
                    raise ValueError(f'{name}: expected time/lev/lat/lon dimensions')
            if not np.all(np.diff(atmosphere.lev.values) > 0):
                raise ValueError('CESM lev must increase toward the surface')
            lev_units = str(atmosphere.lev.attrs.get('units', '')).strip()
            min_lev = 20000.0 if lev_units in _PRES_UNITS else 200.0
            if atmosphere.sel(lev=slice(min_lev, None)).sizes['lev'] < 2:
                raise ValueError('Legacy lev >= 200 selection leaves fewer than two levels')
        elif adapter == 'pressure_levels':
            required = ['U', 'V', 'PS', 'PSL']
            missing = [v for v in required if v not in atmosphere]
            if missing:
                raise ValueError(f'Missing pressure-level fields: {missing}')
            for name in ('U', 'V'):
                if set(atmosphere[name].dims) != {'time', 'lev', 'lat', 'lon'}:
                    raise ValueError(f'{name}: expected time/lev/lat/lon dimensions')
            plev_pa = lev_in_pa(atmosphere.lev)
            if not np.all(np.diff(plev_pa) > 0):
                raise ValueError('pressure_levels lev must increase in pressure toward the surface')
            if plev_pa[0] > 30000.0 or plev_pa[-1] < 30000.0:
                raise ValueError('pressure_levels lev must bracket 300 hPa')
            if 'U850' not in atmosphere and (plev_pa[0] > 85000.0 or plev_pa[-1] < 85000.0):
                raise ValueError('pressure_levels lev must bracket 850 hPa (or provide U850/V850)')
        else:
            raise ValueError(f'Unsupported dataset.adapter: {adapter!r}')

        for name in ('PS', 'PSL', 'U850', 'V850'):
            if name in atmosphere and set(atmosphere[name].dims) != {'time', 'lat', 'lon'}:
                raise ValueError(f'{name}: expected time/lat/lon dimensions')
        if ('U850' in atmosphere) != ('V850' in atmosphere):
            raise ValueError('Provide U850 and V850 together, or neither')

        units = {
            'U': _WIND_UNITS,
            'V': _WIND_UNITS,
            'PS': _PRES_UNITS,
            'P0': _PRES_UNITS,
            'T': _TEMP_UNITS,
            'Q': _Q_UNITS,
            'Z3': {'m'},
            'PSL': _PRES_UNITS,
            'U850': _WIND_UNITS,
            'V850': _WIND_UNITS,
        }
        for name, allowed in units.items():
            if name in atmosphere and atmosphere[name].attrs.get('units') not in allowed:
                raise ValueError(f'{name}: units must be one of {sorted(allowed)}; explicit conversion needed')

        for name in ('lat', 'lon'):
            values = atmosphere[name].values
            delta = np.diff(values)
            if len(delta) == 0 or not np.all(delta > 0) or not np.allclose(delta, delta[0], rtol=1e-5, atol=1e-7):
                raise ValueError(f'{name}: current tracking requires an ascending regular grid')
            if delta[0] >= 3:
                raise ValueError(f'{name}: legacy resolution limit is < 3 degrees')
        lon, lat = atmosphere.lon.values, atmosphere.lat.values
        if not np.isclose(lon[-1] - lon[0] + lon[1] - lon[0], 360, atol=1e-4):
            raise ValueError('Current longitude-periodic algorithm requires global coverage without duplicate endpoint')
        if lat[0] < -90 or lat[-1] > 90 or lat[0] - (lat[1] - lat[0]) > -90 or lat[-1] + (lat[1] - lat[0]) < 90:
            raise ValueError('Current polar treatment requires a global latitude grid')

        times = atmosphere.time.values
        if len(times) < 2:
            raise ValueError('At least two timestamps required to verify time sampling')
        delta = np.diff(times)
        hours = np.array([
            d.total_seconds() / 3600 if hasattr(d, 'total_seconds') else d / np.timedelta64(1, 'h')
            for d in delta
        ])
        expected_hours = float(dataset.get('expected_interval_hours', 1))
        if not np.allclose(hours, expected_hours, rtol=0, atol=1e-8):
            bad = np.flatnonzero(~np.isclose(hours, expected_hours, rtol=0, atol=1e-8))
            first = int(bad[0])
            rounded, counts = np.unique(np.round(hours, 9), return_counts=True)
            distribution = ', '.join(
                f'{value:g}h x{count}' for value, count in zip(rounded[:10], counts[:10])
            )
            if len(rounded) > 10:
                distribution += ', ...'
            target = f'case={case}'
            if cfg.get('initialization'):
                target += f", initialization={cfg['initialization']}"
            if np.isclose(expected_hours, 1.0):
                raise ValueError(
                    'Legacy lifetime=36 counts hourly timesteps: expected continuous '
                    f'1-hour input for {target}; observed intervals [{distribution}]. '
                    f'First mismatch: {times[first]} -> {times[first + 1]} '
                    f'({hours[first]:g} hours).'
                )
            raise ValueError(
                f'Expected continuous {expected_hours:g}-hour input for {target}; '
                f'observed intervals [{distribution}]. '
                f'First mismatch: {times[first]} -> {times[first + 1]} '
                f'({hours[first]:g} hours).'
            )

        for name in ('time', 'lat', 'lon'):
            if name not in sst.coords or not atmosphere[name].equals(sst[name]):
                raise ValueError(f'SST {name} does not exactly match atmosphere; no positional alignment allowed')
        field = 'SST' if 'SST' in sst else 'TS' if 'TS' in sst else None
        if field is None or sst[field].attrs.get('units') not in _TEMP_UNITS:
            raise ValueError('SST or TS in Kelvin is required')
        if tuple(sst[field].dims) != ('time', 'lat', 'lon'):
            raise ValueError('SST/TS dimensions must be (time, lat, lon)')
        calendar = atmosphere.time.encoding.get('calendar', 'standard')
        if calendar not in ('noleap', '365_day', 'standard', 'gregorian', 'proleptic_gregorian'):
            raise ValueError(f'Calendar {calendar} needs explicit CTL support')
        interval_report = int(expected_hours) if expected_hours.is_integer() else expected_hours
        return {
            'case': case,
            'adapter': adapter,
            'sizes': dict(atmosphere.sizes),
            'calendar': calendar,
            'start': str(times[0]),
            'end': str(times[-1]),
            'interval_hours': interval_report,
            'input_files': {
                'atmosphere': len(discover(cfg, case, 'atmosphere')),
                'sst': len(discover(cfg, case, 'sst')),
            },
            'sst_field': field,
            'variables': sorted(atmosphere.data_vars),
            **({'initialization': cfg['initialization']} if cfg.get('initialization') else {}),
        }
