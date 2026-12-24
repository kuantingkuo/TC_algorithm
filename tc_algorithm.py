import xarray as xr
import numpy as np
from utils import (
    load_config, StepTimer, vertical_slice_bounds, vintp,
    latpad, uvlatpad, great_circle_footprint,
)
from tc_detection import TC_detect
import json
import os
from pathlib import Path
import argparse
import multiprocessing
import shutil
from concurrent.futures import ProcessPoolExecutor
from windspharm.standard import VectorWind

DETECTION_PADDING_DEG = 3.5

def irt_params(h0):
    """
    Extract parameters from the dataset and return them as a dictionary.
    """
    nx = len(h0.lon)
    ny = len(h0.lat)
    nt = len(h0.time)
    lat_first = h0.lat[0].values
    lat_last = h0.lat[-1].values
    lat_inc = np.abs(h0.lat[1].values - lat_first)
    lon_inc = np.abs(h0.lon[1].values - h0.lon[0].values)
    lpole = ((lat_first-lat_inc < -90.) or (lat_first+lat_inc > 90.)) and ((lat_last-lat_inc < -90.) or (lat_last+lat_inc > 90.))

    return {
        "domainsize_x": nx,
        "domainsize_y": ny,
        "time_steps": nt,
        "lat_first": lat_first,
        "lat_inc": lat_inc,
        "lon_inc": lon_inc,
        "lpole": lpole
    }

def update_irt_parameters(fortran_file, params):
    """
    Update the Fortran file with the new parameter values.

    Parameters:
        fortran_file (str): Path to the Fortran file.
        params (dict): Dictionary containing parameter values.
    """
    with open(fortran_file, "r") as file:
        lines = file.readlines()

    # Replace parameter values in the Fortran file
    updated_lines = []
    for line in lines:
        if "INTEGER, PARAMETER    :: domainsize_x" in line:
            updated_lines.append(f"INTEGER, PARAMETER    :: domainsize_x = {params['domainsize_x']}\n")
        elif "INTEGER, PARAMETER    :: domainsize_y" in line:
            updated_lines.append(f"INTEGER, PARAMETER    :: domainsize_y = {params['domainsize_y']}\n")
        elif "INTEGER, PARAMETER    :: time_steps" in line:
            updated_lines.append(f"INTEGER, PARAMETER    :: time_steps = {params['time_steps']}\n")
        elif "REAL, PARAMETER       :: lat_first" in line:
            updated_lines.append(f"REAL, PARAMETER       :: lat_first = {params['lat_first']:.7f}\n")
        elif "REAL, PARAMETER       :: lat_inc" in line:
            updated_lines.append(f"REAL, PARAMETER       :: lat_inc = {params['lat_inc']:.9f}\n")
        elif "REAL, PARAMETER       :: lon_inc" in line:
            updated_lines.append(f"REAL, PARAMETER       :: lon_inc = {params['lon_inc']:.7f}\n")
        elif "LOGICAL, PARAMETER    :: lpole" in line:
            updated_lines.append(f"LOGICAL, PARAMETER    :: lpole = {'.TRUE.' if params['lpole'] else '.FALSE.'}\n")
        else:
            updated_lines.append(line)

    # Write the updated lines back to the Fortran file
    with open(fortran_file, "w") as file:
        file.writelines(updated_lines)


def write_irt_namelist(namelist_path, params):
    """Write runtime grid/time parameters as a Fortran namelist for IRT binaries."""
    lpole_str = '.TRUE.' if bool(params['lpole']) else '.FALSE.'
    content = (
        "&irt_params\n"
        f"  domainsize_x = {int(params['domainsize_x'])},\n"
        f"  domainsize_y = {int(params['domainsize_y'])},\n"
        f"  time_steps = {int(params['time_steps'])},\n"
        f"  lat_first = {float(params['lat_first']):.7f},\n"
        f"  lat_inc = {float(params['lat_inc']):.9f},\n"
        f"  lon_inc = {float(params['lon_inc']):.7f},\n"
        f"  lpole = {lpole_str}\n"
        "/\n"
    )
    Path(namelist_path).write_text(content)


def prepare_irt_build(params, config, case_out_dir):
    from tcflow.build import prepare
    return prepare(params, config or {}, case_out_dir)


def pre(ds, config=None):
    lev_units = str(ds.lev.attrs.get('units', '')).strip() if 'lev' in ds.coords else ''
    min_lev = 20000.0 if lev_units in ('Pa', 'pa') else 200.0
    return ds.sel(lev=slice(min_lev, None))

## Sequential rechunking removed (always parallel path)

# -------------------------------
# Parallel per-time feature + detection helpers
# -------------------------------
def _compute_features_time_batch_from_dataset(ds_batch, invert_vorticity_SH, adapter='cesm_hybrid'):
    """Process a pre-sliced dataset (contiguous batch of time steps).

    ds_batch : xr.Dataset with time subset.
    Returns xr.Dataset concatenated over its time dimension (preserved).
    """
    from tcflow.inputs import lev_in_pa
    # Debug print: summarize batch time coverage
    try:
        n_times = ds_batch.sizes.get('time', 'NA')
        times = ds_batch.time.values
        if len(times) > 0:
            print(f"[parallel-batch] processing {n_times} time steps: {times[0]} -> {times[-1]}")
        else:
            print("[parallel-batch] received empty time batch")
    except Exception as e:
        print(f"[parallel-batch] debug print failed: {e}")
    out_list = []
    # Determine latitude orientation once (True if need to reverse to descending before windspharm)
    reverse_lat = False
    try:
        if ds_batch.sizes.get('lat', 0) > 1:
            reverse_lat = bool(ds_batch.lat[-1].values > ds_batch.lat[0].values)
    except Exception:
        reverse_lat = False
    # Detect precomputed 850 hPa winds (expected dims: time, lat, lon)
    has_pre850 = ('U850' in ds_batch.data_vars) and ('V850' in ds_batch.data_vars)
    if has_pre850:
        pre_U850 = ds_batch['U850'].transpose('time','lat','lon')
        pre_V850 = ds_batch['V850'].transpose('time','lat','lon')
    # Detect precomputed sea-level pressure PSL
    has_psl = 'PSL' in ds_batch.data_vars
    is_plev = (adapter == 'pressure_levels') or ('hyam' not in ds_batch.data_vars and 'lev' in ds_batch.coords)
    # Iterate each time step inside the batch to reuse existing per-time logic
    for local_t in range(ds_batch.sizes['time']):
        dsi = ds_batch.isel(time=local_t).expand_dims('time')
        dlat = float(abs(dsi.lat[1] - dsi.lat[0]))
        dlon = float(abs(dsi.lon[1] - dsi.lon[0]))
        pad_rows = great_circle_footprint(dlat, dlon, 7.0).shape[0] // 2
        if is_plev:
            plev_pa = lev_in_pa(dsi.lev)
            pres_np = np.broadcast_to(
                plev_pa[None, :, None, None],
                (1, dsi.sizes['lev'], dsi.sizes['lat'], dsi.sizes['lon']),
            ).astype(np.float32, copy=False)
            pres_t = None
        else:
            pres_t = (dsi.hyam * dsi.P0 + dsi.hybm * dsi.PS).transpose('time', 'lev', 'lat', 'lon')
            pres_np = pres_t.values
        # Derive inclusive vertical slice bounds for 300 hPa (Python slice needs k2 + 1)
        k1_300, k2_300 = vertical_slice_bounds(pres_np, 30000., lev_len=len(dsi.lev), axis=1)
        U_300_slice = dsi.U.isel(lev=slice(k1_300, k2_300 + 1))
        V_300_slice = dsi.V.isel(lev=slice(k1_300, k2_300 + 1))
        U_300_np = U_300_slice.transpose('time','lev','lat','lon').values
        V_300_np = V_300_slice.transpose('time','lev','lat','lon').values
        u300 = vintp(U_300_np, pres_np[:, k1_300:k2_300 + 1, :, :], [30000.]); u300 = np.squeeze(u300, axis=1)
        v300 = vintp(V_300_np, pres_np[:, k1_300:k2_300 + 1, :, :], [30000.]); v300 = np.squeeze(v300, axis=1)
        if has_pre850:
            # Use provided 850 hPa winds directly (no vertical interpolation)
            u850_level = pre_U850.isel(time=local_t).values  # (lat, lon)
            v850_level = pre_V850.isel(time=local_t).values
            u850 = u850_level[None, ...]
            v850 = v850_level[None, ...]
            if reverse_lat:
                u850_level = u850_level[::-1, :]
                v850_level = v850_level[::-1, :]
            w = VectorWind(u850_level, v850_level)
            vort850 = w.vorticity().astype(np.float32)[None, ...]
            if reverse_lat:
                vort850 = vort850[:, ::-1, :]
        else:
            # Derive inclusive vertical slice bounds for 850 hPa (Python slice needs k2 + 1)
            k1_850, k2_850 = vertical_slice_bounds(pres_np, 85000., lev_len=len(dsi.lev), axis=1)
            U_850_slice = dsi.U.isel(lev=slice(k1_850, k2_850 + 1))
            V_850_slice = dsi.V.isel(lev=slice(k1_850, k2_850 + 1))
            # Retain original dtypes; only vort and slp will be explicitly cast to float32
            U_850_np = U_850_slice.transpose('time','lev','lat','lon').values
            V_850_np = V_850_slice.transpose('time','lev','lat','lon').values
            # Prepare (lat, lon, lev) ordering for winds to feed windspharm (level axis last originally)
            U_for_vort = U_850_np[0].transpose(1,2,0)
            V_for_vort = V_850_np[0].transpose(1,2,0)
            if reverse_lat:
                U_for_vort = U_for_vort[::-1, :, :]
                V_for_vort = V_for_vort[::-1, :, :]
            w = VectorWind(U_for_vort, V_for_vort)
            vort = w.vorticity().astype(np.float32)  # (lat, lon, lev)
            if reverse_lat:
                vort = vort[::-1, :, :]
            vort = vort.transpose(2,0,1)[np.newaxis, ...]  # (time=1, lev, lat, lon)
            vort850 = vintp(vort, pres_np[:, k1_850:k2_850 + 1, :, :], [85000.]); vort850 = np.squeeze(vort850, axis=1)
            u850 = vintp(U_850_np, pres_np[:, k1_850:k2_850 + 1, :, :], [85000.]); u850 = np.squeeze(u850, axis=1)
            v850 = vintp(V_850_np, pres_np[:, k1_850:k2_850 + 1, :, :], [85000.]); v850 = np.squeeze(v850, axis=1)
        if has_psl:
            slp = dsi.PSL
        else:
            T = dsi.T.isel(lev=-1) if 'lev' in dsi.T.dims else dsi.T
            Q = dsi.Q.isel(lev=-1) if 'lev' in dsi.Q.dims else dsi.Q
            Z = dsi.Z3.isel(lev=-1) if 'lev' in dsi.Z3.dims else dsi.Z3
            T_v = T * (1 + 0.608 * Q)
            g = 9.80616; Cp = 1004.64; Rd = 287.04
            P1 = pres_t.isel(lev=-1)
            slp = ((g * Z) / (Cp * T_v) + 1.0) ** (Cp / Rd) * P1
            slp = slp.astype(np.float32).rename('PSL')  # keep float32 cast for SLP
        ps = dsi.PS
        coords = dict(time=dsi.time, lat=dsi.lat, lon=dsi.lon)
        vort_da = xr.DataArray(vort850, coords=coords, dims=('time','lat','lon'), name='vorticity')
        if invert_vorticity_SH:
            Smask = (vort_da.lat < 0).broadcast_like(vort_da)
            vort_da = xr.where(Smask, -vort_da, vort_da)
        u850_da = xr.DataArray(u850, coords=coords, dims=('time','lat','lon'))
        v850_da = xr.DataArray(v850, coords=coords, dims=('time','lat','lon'))
        u300_da = xr.DataArray(u300, coords=coords, dims=('time','lat','lon'))
        v300_da = xr.DataArray(v300, coords=coords, dims=('time','lat','lon'))
        slp_da = slp.transpose('time','lat','lon')
        ps_da = ps.transpose('time','lat','lon')
        ds_out = TC_detect(
            latpad(vort_da, dlat, DETECTION_PADDING_DEG, pad_rows=pad_rows),
            uvlatpad(u850_da, dlat, DETECTION_PADDING_DEG, pad_rows=pad_rows),
            uvlatpad(u300_da, dlat, DETECTION_PADDING_DEG, pad_rows=pad_rows),
            uvlatpad(v850_da, dlat, DETECTION_PADDING_DEG, pad_rows=pad_rows),
            uvlatpad(v300_da, dlat, DETECTION_PADDING_DEG, pad_rows=pad_rows),
            latpad(slp_da, dlat, DETECTION_PADDING_DEG, pad_rows=pad_rows),
            latpad(ps_da, dlat, DETECTION_PADDING_DEG, pad_rows=pad_rows), dlat, dlon
        )
        out_list.append(ds_out)
    return xr.concat(out_list, dim='time')

# Top-level worker wrapper for multiprocessing: opens a single pre-extracted NetCDF
# (written by main process) so workers never contend on multi-file mfdataset opens.
def _worker_time_batch(args):
    time_indices, preproc_path, preproc_format, invert_flag, adapter = args
    if preproc_format == 'zarr':
        ds = xr.open_zarr(preproc_path, decode_cf=False, consolidated=False)
    else:
        ds = xr.open_dataset(preproc_path, decode_cf=False)
    try:
        sub = ds.isel(time=time_indices)
        result = _compute_features_time_batch_from_dataset(sub, invert_flag, adapter=adapter)
    finally:
        if hasattr(ds, 'close'):
            ds.close()
    return result

def run_parallel_detection(meta_ds, preproc_path, preproc_format, invert_vorticity_SH, cpus, adapter='cesm_hybrid'):
    """Batched detection reading from a single pre-extracted NetCDF/Zarr store.

    Each worker opens preproc_path (written by the main process before spawning) and processes
    a slice of time indices. All worker I/O goes to one optimised file, eliminating
    concurrent multi-file mfdataset open overhead.
    """
    time_len = meta_ds.sizes['time']
    if cpus is None or cpus < 1:
        cpus = os.cpu_count() or 1
    workers = min(cpus, time_len)
    print(f"Parallel detection (pre-extracted {preproc_format}): {time_len} time steps across {workers} workers")
    indices = list(range(time_len))
    batches = [b for b in np.array_split(indices, workers) if len(b) > 0]
    # Close the shared dataset before spawning to minimize inherited open handles
    try:
        meta_ds.close()
    except Exception:
        pass
    work_items = [(batch.tolist(), preproc_path, preproc_format, invert_vorticity_SH, adapter) for batch in batches]
    ds_list = []
    # Zarr and numerical libraries may already own threads after preprocessing.
    # Spawn clean workers rather than inheriting locks/event loops through fork.
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context('spawn')) as ex:
        for ds_part in ex.map(_worker_time_batch, work_items):
            ds_list.append(ds_part)
    combined = xr.concat(ds_list, dim='time')
    if combined.sizes['time'] > 1:
        times = combined.time.values
        if not bool(np.all(times[1:] >= times[:-1])):
            combined = combined.sortby('time')
    return combined


def detection_worker_count(meta_ds, runtime):
    """Choose a process count without changing the per-timestep calculation."""
    available_cpus = int(runtime.get('cpus') or (os.cpu_count() or 1))
    time_steps = int(meta_ds.sizes['time'])
    maximum = min(available_cpus, time_steps)
    configured = runtime.get('detection_workers', available_cpus)
    if configured != 'auto':
        return min(int(configured), maximum)
    horizontal_points = int(meta_ds.sizes['lat']) * int(meta_ds.sizes['lon'])
    point_budget = int(runtime.get('detection_parallel_point_budget', 25_000_000))
    workers = max(1, point_budget // horizontal_points)
    selected = min(workers, maximum)
    print(
        'Auto detection workers: '
        f'{meta_ds.sizes["lat"]}x{meta_ds.sizes["lon"]}={horizontal_points} '
        f'horizontal points, parallel point budget={point_budget}, '
        f'CPU/time cap={maximum}, selected={selected}',
        flush=True,
    )
    return selected

def _fast_temp_encoding(ds):
    encoding = {}
    for var_name in ds.data_vars:
        var = ds[var_name]
        if np.issubdtype(var.dtype, np.floating):
            encoding[var_name] = {
                'zlib': False,
                'complevel': 0,
                'shuffle': False,
                '_FillValue': None,
            }
        else:
            encoding[var_name] = {
                'zlib': False,
                'complevel': 0,
                'shuffle': False,
            }
    return encoding

def _sanitize_for_netcdf_write(ds):
    """Return a view of ds with safe attrs/encoding for NetCDF output.

    Prevents netCDF backends from trying to cast NaN fill values to integer dtypes.
    """
    ds_out = ds.copy(deep=False)
    encoding = {}
    for name, var in ds_out.variables.items():
        if name in ds_out.dims:
            continue
        if np.issubdtype(var.dtype, np.integer):
            for attr_name in ('_FillValue', 'missing_value'):
                if attr_name in var.attrs:
                    try:
                        attr_val = np.asarray(var.attrs[attr_name])
                        if np.issubdtype(attr_val.dtype, np.floating) and np.isnan(attr_val).any():
                            del var.attrs[attr_name]
                    except Exception:
                        pass
            encoding[name] = {'_FillValue': None}
    return ds_out, encoding

def _zarr_write_kwargs():
    kwargs = {'mode': 'w', 'consolidated': False}
    try:
        import zarr
        major = int(str(getattr(zarr, '__version__', '2')).split('.')[0])
        if major >= 3:
            kwargs['zarr_format'] = 2
    except Exception:
        pass
    return kwargs


def _select_preproc_dataset(meta, adapter='cesm_hybrid'):
    """Extract only variables (and lowest-level T/Q/Z3 when PSL is absent) needed for detection."""
    has_psl = 'PSL' in meta.data_vars
    base_vars = ['U', 'V', 'PS', 'U850', 'V850', 'PSL']
    if adapter != 'pressure_levels':
        base_vars.extend(['hyam', 'hybm', 'P0'])
    selected = {}
    for name in base_vars:
        if name in meta.data_vars:
            selected[name] = meta[name]
    if not has_psl:
        for name in ('T', 'Q', 'Z3'):
            if name in meta.data_vars:
                var = meta[name]
                selected[name] = var.isel(lev=-1, drop=True) if 'lev' in var.dims else var
    return xr.Dataset(selected, coords=meta.coords)


def main(casename, inpath, outpath, file_pattern, invert_vorticity_SH, config=None):
    timer = StepTimer()
    from tcflow.inputs import open_input, file_manifest
    effective_config = config or dict(case_path=inpath, file_pattern=file_pattern)
    adapter = effective_config.get('dataset', {}).get('adapter', 'cesm_hybrid')
    outfile = f'{outpath}/{casename}.TC.nc'
    print(f'output filename: {outfile}')
    print('Input files: configured atmosphere source')
    runtime_cfg = (config or {}).get('runtime') or {}
    if not runtime_cfg.get('hdf5_file_locking', False):
        os.environ.setdefault('HDF5_USE_FILE_LOCKING', 'FALSE')
    # Always compute IRT parameters & compile settings once (not part of parallel work)
    meta = pre(open_input(effective_config, casename, decode_cf=False), effective_config)
    params = irt_params(meta); timer.mark('extract_params')
    build_dir = effective_config.get('_build_dir') or prepare_irt_build(params, effective_config, outpath)
    print(f'Using IRT build dir: {build_dir}')
    timer.mark('prepare_irt_build')
    dlat = float(params['lat_inc']); dlon = float(params['lon_inc'])
    if dlat >= 3. or dlon >= 3.:
        raise ValueError(f"Resolution too coarse: lat_inc={dlat}°, lon_inc={dlon}° (threshold=3°).")

    # Pre-extract needed variables to a single file/store so workers avoid concurrent
    # mfdataset opens on the original source files (eliminates I/O contention).
    preproc_format = str(runtime_cfg.get('preproc_format', 'netcdf')).strip().lower()
    if preproc_format not in ('netcdf', 'zarr'):
        raise ValueError(f"Unsupported runtime.preproc_format='{preproc_format}'. Use 'netcdf' or 'zarr'.")
    preproc_tmp_dir = runtime_cfg.get('preproc_tmp_dir') or os.environ.get('SLURM_TMPDIR') or outpath
    os.makedirs(preproc_tmp_dir, exist_ok=True)
    if preproc_format == 'zarr':
        preproc_path = os.path.join(preproc_tmp_dir, f'{casename}_preproc_tmp.zarr')
        preproc_exists = os.path.isdir(preproc_path)
    else:
        preproc_path = os.path.join(preproc_tmp_dir, f'{casename}_preproc_tmp.nc')
        preproc_exists = os.path.isfile(preproc_path)
    manifest_path = preproc_path + '.manifest.json'
    expected_manifest = {
        'case': casename,
        'adapter': adapter,
        'format': preproc_format,
        'time_range': effective_config.get('time_range'),
        'atmosphere': effective_config.get('_input_manifest', {}).get('atmosphere')
        or file_manifest(effective_config, casename)['atmosphere'],
    }
    reuse_ok = False
    if preproc_exists and os.path.isfile(manifest_path):
        try:
            reuse_ok = json.loads(Path(manifest_path).read_text()) == expected_manifest
        except (OSError, ValueError):
            reuse_ok = False
    if reuse_ok:
        print(f"Reusing verified pre-extracted {preproc_format}: {preproc_path}")
    else:
        if preproc_exists:
            if os.path.isdir(preproc_path):
                shutil.rmtree(preproc_path)
            else:
                os.unlink(preproc_path)
        print(f"Pre-extracting variables to {preproc_path} ({preproc_format}) ...")
        ds_pre = _select_preproc_dataset(meta, adapter=adapter)
        # Publish only a fully written store; failed writes are never reused.
        import uuid
        partial_path = preproc_path + '.partial-' + uuid.uuid4().hex
        try:
            if preproc_format == 'zarr':
                ds_pre = ds_pre.chunk({'time': 1})
                ds_pre.to_zarr(partial_path, **_zarr_write_kwargs())
            else:
                ds_pre.to_netcdf(partial_path, engine='h5netcdf', encoding=_fast_temp_encoding(ds_pre))
            os.replace(partial_path, preproc_path)
            Path(manifest_path).write_text(json.dumps(expected_manifest, sort_keys=True))
        finally:
            if os.path.isdir(partial_path):
                shutil.rmtree(partial_path)
            elif os.path.isfile(partial_path):
                os.unlink(partial_path)
        print('Pre-extraction done.')
    timer.mark('preextract')

    print('Running time-parallel detection path (only mode)...')
    ds = run_parallel_detection(
        meta, preproc_path, preproc_format, invert_vorticity_SH,
        detection_worker_count(meta, runtime_cfg), adapter=adapter,
    )
    meta.close()
    timer.mark('TC_detect_parallel')
    print(ds)
    return ds

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TC detection driver")
    parser.add_argument("--case", dest="case", default=None, help="Case name override")
    args = parser.parse_args()

    config = load_config() # Default: config.yaml
    case = args.case or os.environ.get('TC_CASE') or config.get('case')
    if case is None and isinstance(config.get('cases'), list) and len(config['cases']) == 1:
        case = config['cases'][0]
    if case is None:
        raise ValueError("Missing required 'case' or single-entry 'cases' key in config")
    case_path = config['case_path']
    output_path = config['output_path']
    file_pattern = config['file_pattern']
    invert_vorticity_SH = config.get('invert_vorticity_SH', True)  # Default to True

    os.makedirs(f"{output_path}/{case}", exist_ok=True)
    ds = main(case, case_path, f'{output_path}/{case}', file_pattern, invert_vorticity_SH, config=config)
    print("Output...")
    ds_to_write, output_encoding = _sanitize_for_netcdf_write(ds)
    ds_to_write.to_netcdf(
        f"{output_path}/{case}/{case}.TC.nc",
        engine='h5netcdf',
        encoding=output_encoding,
    )
    ds.close()
