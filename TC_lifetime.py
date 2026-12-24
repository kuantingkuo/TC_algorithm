import argparse
import os
from time import ctime
import numba
import numpy as np
import xarray as xr
from utils import load_config, StepTimer

SST_THRESHOLD_K = 299.15  # SST warm threshold (K)
_GRADS_MONTHS = ('JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN',
                 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC')


def get_sections(fil):
    """Yield track sections separated by lines starting with '*'."""
    star_line = None
    block = []
    with open(fil) as f:
        for line in f:
            if line.lstrip().startswith('*'):
                # Emit previous section (if it has content beyond the star)
                if star_line is not None and block:
                    yield [star_line] + block
                star_line = line
                block = []
            else:
                if star_line is not None:  # Only collect after first '*'
                    block.append(line)
        # Final section
        if star_line is not None and block:
            yield [star_line] + block


class _LazyTimeSliceCache:
    """On-demand 2D time-slice cache to avoid persisting full 3D SST/mask arrays."""

    def __init__(self, data_array):
        self._da = data_array
        self.shape = tuple(data_array.shape)
        self._cache = {}

    def __getitem__(self, key):
        t, y, x = key
        t = int(t)
        if t not in self._cache:
            self._cache[t] = np.asarray(self._da.isel(time=t).values)
        return self._cache[t][int(y), int(x)]


def lifetime(sec, sst, ocean_mask=None, min_steps=36):
    """Return (TCid, lifetime) if storm has life>=min_steps and first ocean point over warm SST; else (0,0)."""
    header = sec[1].split()
    life = int(header[2])
    if life < min_steps:
        return 0, 0
    TCid = int(header[0])
    if hasattr(sst, 'shape') and len(sst.shape) >= 3:
        nx = sst.shape[-1]
        ny = sst.shape[-2]
    else:
        raise ValueError("SST input must have at least 3 dims")
    first_ocean_point = None
    for parts in (line.split() for line in sec[2:]):
        if len(parts) < 16:
            continue
        # Preserves legacy 1-based Fortran cell_timestep indexing into sst.
        t = int(parts[1])
        x = int(np.round(float(parts[14]))) - 1
        y = int(np.round(float(parts[15]))) - 1
        x %= nx
        if t < 0 or t >= sst.shape[0] or y < 0 or y >= ny:
            raise ValueError("Track line index out of bounds")
        if ocean_mask is not None:
            is_ocean = ocean_mask[t, y, x]
            if hasattr(is_ocean, 'compute'):
                is_ocean = is_ocean.compute()
            if not bool(is_ocean):
                continue
        first_ocean_point = (t, y, x)
        break

    if first_ocean_point is None:
        return 0, 0

    t, y, x = first_ocean_point
    val = sst[t, y, x]
    if hasattr(val, 'compute'):
        val = val.compute()
    if val >= SST_THRESHOLD_K:
        return TCid, life
    return 0, 0


@numba.njit(parallel=True)
def write_tc(TCid, TCnew, mask):
    TCnew[mask == TCid] = TCid
    return TCnew


@numba.njit(parallel=True)
def filter_tc_mask(accepted_ids, mask):
    """Retain only accepted TC IDs in a single parallel pass over the 1D mask."""
    out = np.zeros(mask.shape, dtype=np.float32)
    n_ids = accepted_ids.shape[0]
    if n_ids == 0:
        return out
    for idx in numba.prange(mask.shape[0]):
        val = mask[idx]
        if val > 0.0:
            for k in range(n_ids):
                if val == accepted_ids[k]:
                    out[idx] = val
                    break
    return out


def _format_grads_start_time(t0):
    """Format GrADS start timestamp with fixed English month abbreviations."""
    hour = int(t0.dt.hour.values)
    minute = int(t0.dt.minute.values)
    day = int(t0.dt.day.values)
    month = int(t0.dt.month.values)
    year = int(t0.dt.year.values)
    return f'{hour:02d}:{minute:02d}Z{day:02d}{_GRADS_MONTHS[month - 1]}{year:04d}'


def _format_grads_tstep(interval_hours):
    hours = float(interval_hours)
    if hours.is_integer():
        return f'{int(hours)}hr'
    minutes = hours * 60.0
    if minutes.is_integer():
        return f'{int(minutes)}mn'
    return f'{hours:g}hr'


def main(case, sstfils, path, config=None):
    timer = StepTimer(enabled=True)
    nTC = 0
    life_all = 0
    warning_msgs = []
    print(ctime(), 'open SST files:', sstfils)
    if config is None:
        sstnc = xr.open_mfdataset(sstfils, data_vars='all')
        interval_hours = 1.0
        min_lifetime_hours = 36.0
    else:
        from tcflow.inputs import open_input
        sstnc = open_input(config, case, 'sst', decode_cf=True)
        interval_hours = float(config.get('dataset', {}).get('expected_interval_hours', 1))
        min_lifetime_hours = float(config.get('min_lifetime_hours', 36))
    min_steps = int(np.ceil(min_lifetime_hours / interval_hours))
    timer.mark('open_sst_mfdataset')

    if 'SST' in sstnc.data_vars:
        sst = sstnc.SST
        var_timer_tag = 'select_SST'
        ocean_mask = None
    elif 'TS' in sstnc.data_vars:
        sst = sstnc.TS
        var_timer_tag = 'select_TS'
        ocean_mask = None
        if 'LANDFRAC' in sstnc.data_vars:
            ocean_mask = sstnc.LANDFRAC <= 0.9
            timer.mark('select_LANDFRAC_mask')
        elif 'OCEANFRAC' in sstnc.data_vars:
            ocean_mask = sstnc.OCEANFRAC >= 0.1
            timer.mark('select_OCEANFRAC_mask')
        elif 'PS' in sstnc.data_vars and 'PSL' in sstnc.data_vars:
            ocean_mask = (sstnc.PSL - sstnc.PS) <= 100.0
            timer.mark('select_PSL_PS_mask')
        else:
            warning_msgs.append('Ocean mask not applied: missing LANDFRAC/OCEANFRAC and PS/PSL for TS.')
    else:
        raise ValueError('No SST or TS variable found in the dataset.')
    timer.mark(var_timer_tag)

    for msg in warning_msgs:
        print(f'[WARN] {msg}', flush=True)

    nx = len(sst.lon)
    ny = len(sst.lat)
    maskfile = f'{path}/irt_tracks_mask.dat'
    mask = np.fromfile(maskfile, dtype=np.float32)
    timer.mark('read_mask_binary')
    print(ctime(), 'read tracking txt file...')
    txtfile = f'{path}/irt_tracks_output.txt'
    txt = list(get_sections(txtfile))
    timer.mark('parse_tracking_sections')

    sst_reader = _LazyTimeSliceCache(sst)
    mask_reader = None if ocean_mask is None else _LazyTimeSliceCache(ocean_mask)
    accepted_ids = []
    for sec in txt:
        TCid, life = lifetime(list(sec), sst_reader, mask_reader, min_steps=min_steps)
        if TCid > 0:
            nTC += 1
            life_all += life
            accepted_ids.append(TCid)
    if accepted_ids:
        TCnew = filter_tc_mask(np.asarray(accepted_ids, dtype=np.float32), mask)
    else:
        TCnew = np.zeros(mask.shape, dtype=np.float32)
    timer.mark('iterate_sections')

    if TCnew.size != sstnc.sizes['time'] * ny * nx:
        raise ValueError('Track mask size does not match SST time/latitude/longitude')
    TCnew = TCnew.reshape((-1, ny, nx))
    tsize = TCnew.shape[0]
    TC = xr.DataArray(
        data=TCnew,
        dims=['time', 'lat', 'lon'],
        coords=dict(
            time=sstnc.time[:tsize],
            lat=sstnc.lat,
            lon=sstnc.lon,
        ),
        name='TC',
        attrs=dict(
            units='#',
            long_name='TC ID',
        ),
    )
    timer.mark('assemble_TC_da')
    if warning_msgs:
        TC.attrs['warning'] = '; '.join(warning_msgs)
    TC.to_netcdf(f'{path}/TC.nc', engine='h5netcdf')
    timer.mark('write_TC_nc')
    with open(f'{path}/TC.txt', 'w') as f:
        f.write('Total TCs = ' + str(nTC) + '\n')
        if nTC > 0:
            f.write('Life-Time average = ' + str(life_all / nTC) + '\n')
        else:
            f.write('Life-Time average = 0\n')
    timer.mark('write_summary_txt')

    ctl_path = f'{path}/irt_tracks_mask.ctl'
    t_start = _format_grads_start_time(TC.time[0])
    t_step = _format_grads_tstep(interval_hours)
    calendar = sstnc.time.encoding.get('calendar', 'standard')
    calendar_option = 'OPTIONS 365_day_calendar\n' if calendar in ('noleap', '365_day') else ''
    lev_val = float(np.ravel(sstnc['lev'].values)[-1]) if 'lev' in sstnc else 0.0
    ctl = f"""DSET ^irt_tracks_mask.dat
{calendar_option}UNDEF -9.99e8
XDEF {nx} LINEAR {TC.lon[0].values} {(TC.lon[1]-TC.lon[0]).values}
YDEF {ny} LINEAR {TC.lat[0].values} {(TC.lat[1]-TC.lat[0]).values}
ZDEF 1 levels {lev_val}
TDEF {tsize} LINEAR {t_start} {t_step}
VARS 1
obj 0 t,y,x TC-like object ID
ENDVARS
"""
    with open(ctl_path, 'w') as f:
        f.write(ctl)
    timer.mark('write_ctl')
    sstnc.close()
    return


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='TC lifetime filtering')
    parser.add_argument('--case', dest='case', default=None, help='Case name override')
    args = parser.parse_args()

    config = load_config()
    case = args.case or os.environ.get('TC_CASE') or config.get('case')
    if case is None and isinstance(config.get('cases'), list) and len(config['cases']) == 1:
        case = config['cases'][0]
    if case is None:
        raise ValueError("Missing required 'case' or single-entry 'cases' key in config")
    output_path = config['output_path']
    print(ctime(), case)
    main(case, None, f'{output_path}/{case}', config=config)
