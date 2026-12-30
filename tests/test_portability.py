from copy import deepcopy
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import numpy as np
import pytest
import xarray as xr
from tcflow.config import ROOT, resolve, write
from tcflow.__main__ import check_python_dependencies, execution_targets
from tcflow.build import ordered_link_flags, toolchain
from tcflow.inputs import discover, open_input, validate, file_manifest
from tcflow.workflow import prepare, generate_job, execute
from tc_algorithm import detection_worker_count


@pytest.fixture
def dataset(tmp_path):
    time = np.array(['2001-01-01T00', '2001-01-01T01'], dtype='datetime64[h]')
    coords = dict(time=time, lev=[300., 850.], lat=np.linspace(-90, 90, 91), lon=np.arange(0, 360, 2.))
    ds = xr.Dataset(coords=coords)
    for name, value, units in [('U', 1., 'm/s'), ('V', 2., 'm/s'), ('T', 280., 'K'),
                                ('Q', .01, 'kg/kg'), ('Z3', 100., 'm')]:
        ds[name] = xr.DataArray(np.full((2, 2, 91, 180), value, dtype='float32'),
                               dims=('time','lev','lat','lon'), attrs={'units': units})
    for name, value, units in [('PS', 100000., 'Pa'), ('TS', 300., 'K')]:
        ds[name] = xr.DataArray(np.full((2,91,180), value, dtype='float32'),
                               dims=('time','lat','lon'), attrs={'units': units})
    ds['P0'] = xr.DataArray(100000., attrs={'units': 'Pa'})
    ds['hyam'] = xr.DataArray([.3, .85], dims='lev')
    ds['hybm'] = xr.DataArray([0., 0.], dims='lev')
    source = tmp_path / 'original.nc'
    ds.to_netcdf(source)
    path = tmp_path / 'config.yaml'
    write(path, dict(case='sample', output_path=str(tmp_path / 'out'),
                     dataset={'atmosphere': str(source)}, runtime={'cpus': 2}))
    return ds, resolve([path])


def test_renamed_split_input_matches_original(dataset, tmp_path):
    ds, cfg = dataset
    reference = validate(cfg, 'sample')
    renamed = ds.rename(lat='latitude', lon='longitude', U='eastward_wind')
    files = []
    for name in renamed.data_vars:
        path = tmp_path / (name + '.nc')
        renamed[[name]].to_netcdf(path)
        files.append(str(path))
    other = deepcopy(cfg)
    other['dataset'].update(atmosphere=files, rename={'latitude':'lat', 'longitude':'lon', 'eastward_wind':'U'})
    split_report = validate(other, 'sample')
    assert reference.pop('input_files') == {'atmosphere': 1, 'sst': 1}
    assert split_report.pop('input_files') == {'atmosphere': len(files), 'sst': len(files)}
    assert split_report == reference
    with open_input(cfg, 'sample', decode_cf=True) as a, open_input(other, 'sample', decode_cf=True) as b:
        xr.testing.assert_equal(a, b)


@pytest.mark.parametrize('mutation, match', [
    ('hourly', 'hourly'), ('units', 'units'), ('latitude', 'ascending'),
    ('longitude', 'global coverage'), ('level', 'toward the surface'), ('missing', 'Missing CESM')])
def test_reject_incompatible_science_input(dataset, tmp_path, mutation, match):
    ds, cfg = dataset
    if mutation == 'hourly':
        ds = ds.assign_coords(time=ds.time.values + np.array([0, 2], dtype='timedelta64[h]'))
    elif mutation == 'units':
        ds.PS.attrs['units'] = 'hPa'
    elif mutation == 'latitude':
        ds = ds.isel(lat=slice(None, None, -1))
    elif mutation == 'longitude':
        ds = ds.isel(lon=slice(0, 80))
    elif mutation == 'level':
        ds = ds.isel(lev=slice(None, None, -1))
    else:
        ds = ds.drop_vars('U')
    path = tmp_path / 'changed.nc'
    ds.to_netcdf(path)
    cfg['dataset']['atmosphere'] = str(path)
    with pytest.raises(ValueError, match=match):
        validate(cfg, 'sample')


def test_hourly_validation_reports_target_and_first_gap(dataset, tmp_path):
    ds, cfg = dataset
    ds = ds.assign_coords(time=np.array(
        ['2001-01-01T00', '2001-01-01T03'], dtype='datetime64[h]'
    ))
    path = tmp_path / 'three-hourly.nc'
    ds.to_netcdf(path)
    cfg['dataset']['atmosphere'] = str(path)
    cfg['initialization'] = 'hist.0907'
    with pytest.raises(
        ValueError,
        match=r'case=sample, initialization=hist\.0907.*3h x1.*3 hours',
    ):
        validate(cfg, 'sample')


def test_separate_sst_requires_exact_time(dataset, tmp_path):
    ds, cfg = dataset
    sst = ds[['TS']].assign_coords(time=ds.time.values + np.timedelta64(1, 'h'))
    path = tmp_path / 'sst.nc'
    sst.to_netcdf(path)
    cfg['dataset']['sst'] = str(path)
    with pytest.raises(ValueError, match='SST time'):
        validate(cfg, 'sample')


def test_cli_overrides_all_stages(tmp_path):
    path = tmp_path / 'config.yaml'
    write(path, dict(cases=['a'], output_path=str(tmp_path), runtime={'cpus': 10}))
    cfg = resolve([path], {'runtime': {'cpus': 3}, 'scheduler': {'account': 'mine'}})
    assert cfg['runtime']['cpus'] == 3
    assert cfg['scheduler']['account'] == 'mine'


def test_netcdf_fortran_and_c_link_flags_are_combined(monkeypatch):
    responses = {
        'command -v ifort': '/compiler/bin/ifort',
        'ifort --version': 'ifort test version',
        'nf-config --all': 'NetCDF-Fortran test configuration',
        'nf-config --fflags': '-I/netcdf-fortran/include',
        'nf-config --flibs': '-L/netcdf-fortran/lib -lnetcdff -lnetcdf',
        'command -v nc-config': '/netcdf-c/bin/nc-config',
        'nc-config --all': 'NetCDF-C test configuration',
        'nc-config --libs': '-L/netcdf-c/lib -lnetcdf -lm',
    }

    def shell(runtime, command, cwd=None):
        return responses[command]

    monkeypatch.setattr('tcflow.build.shell', shell)
    result = toolchain({'compiler': 'ifort', 'compiler_flags': '-O2'})
    assert result['libraries'] == [
        '-L/netcdf-fortran/lib', '-L/netcdf-c/lib',
        '-lnetcdff', '-lnetcdf', '-lnetcdf', '-lm',
    ]
    assert result['nc_config_path'] == '/netcdf-c/bin/nc-config'


def test_link_search_paths_precede_libraries():
    assert ordered_link_flags(
        ['-L/fortran', '-lnetcdff', '-lnetcdf'],
        ['-L', '/c', '-lnetcdf', '-lm'],
    ) == ['-L/fortran', '-L/c', '-lnetcdff', '-lnetcdf', '-lnetcdf', '-lm']


def test_run_collision_and_input_mutation(dataset):
    ds, cfg = dataset
    run = prepare(cfg, 'sample', 'frozen')
    # Overwriting an existing run is now allowed (no FileExistsError).
    second = prepare(cfg, 'sample', 'frozen')
    assert second == run
    source = Path(cfg['dataset']['atmosphere'])
    stat = source.stat()
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
    with pytest.raises(RuntimeError, match='Input size/mtime'):
        execute(run)


def test_config_mutation_rejected(dataset):
    _, cfg = dataset
    run = prepare(cfg, 'sample')
    with (run / 'work' / 'resolved_config.yaml').open('a') as stream:
        stream.write('\n# modified\n')
    with pytest.raises(RuntimeError, match='Configuration or source changed'):
        execute(run)


def test_slurm_script_array_and_quoting(dataset, tmp_path):
    _, cfg = dataset
    cfg['scheduler'].update(backend='slurm', account='project123', partition='cpu', array_limit=2)
    script = generate_job(cfg, [tmp_path / 'run one', tmp_path / 'run two'])
    text = script.read_text()
    subprocess.run(['bash', '-n', str(script)], check=True)
    assert '#SBATCH --array=0-1%2' in text
    assert '#SBATCH --ntasks=1' in text
    assert '#SBATCH --cpus-per-task=2' in text
    assert 'conda run --no-capture-output -n forge python' in text
    assert 'unset PYTHONHOME' in text
    assert 'export PYTHONNOUSERSITE=1' in text
    assert f'export PYTHONPATH={ROOT}' in text
    assert 'SLURM_ARRAY_TASK_ID' in text
    assert json.loads((script.parent / 'runs.json').read_text())[0].endswith('run one')


def test_slurm_requires_real_allocation_settings(dataset):
    _, cfg = dataset
    cfg['scheduler']['backend'] = 'slurm'
    with pytest.raises(ValueError, match='account'):
        generate_job(cfg, [])


def test_slurm_cannot_run_on_login_node(dataset, monkeypatch):
    _, cfg = dataset
    cfg['scheduler'].update(backend='slurm', account='project', partition='cpu')
    run = prepare(cfg, 'sample')
    monkeypatch.delenv('SLURM_JOB_ID', raising=False)
    with pytest.raises(RuntimeError, match='requires a Slurm allocation'):
        execute(run)


def test_slurm_workers_cannot_exceed_allocation(dataset, monkeypatch):
    _, cfg = dataset
    run = prepare(cfg, 'sample')
    monkeypatch.setenv('SLURM_JOB_ID', '123')
    monkeypatch.setenv('SLURM_CPUS_PER_TASK', '1')
    with pytest.raises(RuntimeError, match='exceeds Slurm allocation'):
        execute(run)


def test_launcher_ignores_inherited_python_paths(dataset, tmp_path):
    _, cfg = dataset
    config = tmp_path / 'launcher.yaml'
    write(config, cfg)
    poison = tmp_path / 'python-3.10-site-packages'
    (poison / 'numpy').mkdir(parents=True)
    (poison / 'numpy' / '__init__.py').write_text(
        "raise RuntimeError('inherited PYTHONPATH was used')\n"
    )
    commands = tmp_path / 'commands'
    commands.mkdir()
    conda = commands / 'conda'
    conda.write_text(
        '#!/bin/bash\n'
        'set -eu\n'
        '[ "${PYTHONHOME+x}" != x ] || exit 91\n'
        '[ "${PYTHONNOUSERSITE:-}" = 1 ] || exit 92\n'
        f'[ "${{PYTHONPATH:-}}" = {shlex.quote(str(ROOT))} ] || exit 93\n'
        'shift 5\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n'
    )
    conda.chmod(0o755)
    environment = os.environ.copy()
    environment['PYTHONPATH'] = str(poison)
    environment['PYTHONHOME'] = str(tmp_path / 'wrong-python-home')
    environment['PATH'] = str(commands) + os.pathsep + environment['PATH']
    result = subprocess.run(
        ['bash', str(ROOT / 'run.sh'), 'inspect-input', '--config', str(config)],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'inherited PYTHONPATH was used' not in result.stdout + result.stderr


def test_doctor_explains_missing_optional_zarr(dataset, monkeypatch):
    _, cfg = dataset
    cfg['runtime']['preproc_format'] = 'zarr'

    def import_module(name):
        if name == 'zarr':
            raise ModuleNotFoundError("No module named 'zarr'", name='zarr')
        return object()

    monkeypatch.setattr('tcflow.__main__.importlib.import_module', import_module)
    with pytest.raises(RuntimeError, match='preproc_format.*zarr.*netcdf'):
        check_python_dependencies(cfg)


def test_netcdf_preprocessing_does_not_require_zarr(dataset, monkeypatch):
    _, cfg = dataset
    cfg['runtime']['preproc_format'] = 'netcdf'
    imported = []
    monkeypatch.setattr(
        'tcflow.__main__.importlib.import_module',
        lambda name: imported.append(name),
    )
    check_python_dependencies(cfg)
    assert 'zarr' not in imported


def test_hpc_profiles_select_netcdf_preprocessing(dataset, tmp_path):
    _, cfg = dataset
    cfg['runtime']['preproc_format'] = 'zarr'
    for site in ('forerunner1', 'taiwania3'):
        result = resolve(
            [ROOT / 'config.yaml', ROOT / 'configs' / 'sites' / f'{site}.yaml'],
            {'cases': ['sample'], 'output_path': str(tmp_path)},
        )
        assert result['runtime']['preproc_format'] == 'netcdf'


def test_f1_hindcasts_expand_to_independent_targets(tmp_path):
    cfg = resolve(
        [
            ROOT / 'config.yaml',
            ROOT / 'configs' / 'sites' / 'forerunner1.yaml',
            ROOT / 'configs' / 'experiments' / 'taiesm_talim_f1.yaml',
        ],
        {'output_path': str(tmp_path), 'scheduler': {'account': 'TEST_PROJ'}},
    )
    targets = execution_targets(cfg)
    assert len(targets) == 12
    assert ('f02.F2000.Tai-Talim.CAPT.hi01', 'hist.0907') in targets
    assert ('f02.F2000.Tai-Talim-UP.CAPT.hi11', 'hist.0912') in targets
    assert cfg['dataset']['atmosphere'] == (
        '{root}/{case}/atm/{initialization}/{case}.cam.h1.*.nc'
    )
    assert cfg['runtime']['cpus'] == 112
    assert cfg['runtime']['detection_workers'] == 'auto'
    assert cfg['runtime']['detection_parallel_point_budget'] == 25_000_000
    assert cfg['scheduler']['backend'] == 'slurm'
    assert cfg['scheduler']['account'] == 'TEST_PROJ'
    assert cfg['scheduler']['partition'] == 'ct112'
    assert cfg['scheduler']['qos'] == 'normal'
    assert cfg['scheduler']['time'] == '08:00:00'
    assert cfg['scheduler']['memory'] == '450G'
    assert cfg['scheduler']['array_limit'] == 1
    script = generate_job(cfg, [tmp_path / f'run-{i}' for i in range(len(targets))])
    job = script.read_text()
    assert '#SBATCH --partition=ct112' in job
    assert '#SBATCH --qos=normal' in job
    assert '#SBATCH --array=0-11%1' in job
    assert '#SBATCH --cpus-per-task=112' in job
    assert '#SBATCH --mem=450G' in job


def test_detection_workers_scale_with_horizontal_grid():
    runtime = {
        'cpus': 112,
        'detection_workers': 'auto',
        'detection_parallel_point_budget': 25_000_000,
    }
    f1 = xr.Dataset(coords={
        'time': np.arange(168), 'lat': np.arange(768), 'lon': np.arange(1152),
    })
    lower_resolution = xr.Dataset(coords={
        'time': np.arange(168), 'lat': np.arange(384), 'lon': np.arange(576),
    })
    higher_resolution = xr.Dataset(coords={
        'time': np.arange(168), 'lat': np.arange(1536), 'lon': np.arange(2304),
    })
    assert detection_worker_count(f1, runtime) == 28
    assert detection_worker_count(lower_resolution, runtime) == 112
    assert detection_worker_count(higher_resolution, runtime) == 7


@pytest.mark.parametrize('workers', [0, -1, True, 1.5, 'many', 113])
def test_detection_worker_setting_is_validated(dataset, tmp_path, workers):
    _, cfg = dataset
    cfg['runtime'].update(cpus=112, detection_workers=workers)
    path = tmp_path / 'bad-workers.yaml'
    write(path, cfg)
    with pytest.raises(ValueError, match='detection_workers'):
        resolve([path])


def test_hindcast_initializations_have_isolated_run_directories(dataset):
    _, cfg = dataset
    first = prepare(cfg, 'sample', 'same-run-id', 'hist.0907')
    second = prepare(cfg, 'sample', 'same-run-id', 'hist.0908')
    assert first == Path(cfg['output_path']) / 'sample' / 'hist.0907' / 'same-run-id'
    assert second == Path(cfg['output_path']) / 'sample' / 'hist.0908' / 'same-run-id'
    assert first != second
    assert resolve([first / 'work' / 'resolved_config.yaml'])['initializations'] == ['hist.0907']
    assert (first / 'work' / 'input_report.json').read_text().find('hist.0907') >= 0


def test_hindcast_uses_first_seven_sorted_files(tmp_path):
    directory = tmp_path / 'sample' / 'atm' / 'hist.0907'
    directory.mkdir(parents=True)
    for day in ('07', '08', '09', '10', '11', '12', '13', '14', '19'):
        (directory / f'sample.cam.h1.2017-09-{day}-00000.nc').touch()
    cfg = {
        'case_path': str(tmp_path),
        'initialization': 'hist.0907',
        'dataset': {
            'atmosphere': '{root}/{case}/atm/{initialization}/{case}.cam.h1.*.nc',
            'first_files': 7,
        },
    }
    selected = discover(cfg, 'sample')
    assert len(selected) == 7
    assert selected[0].endswith('2017-09-07-00000.nc')
    assert selected[-1].endswith('2017-09-13-00000.nc')
    assert not any('2017-09-14' in path or '2017-09-19' in path for path in selected)


def test_hindcast_file_limit_rejects_incomplete_input(tmp_path):
    source = tmp_path / 'only-one.nc'
    source.touch()
    cfg = {
        'initialization': 'hist.0907',
        'dataset': {'atmosphere': str(source), 'first_files': 7},
    }
    with pytest.raises(FileNotFoundError, match='requires 7.*only 1'):
        discover(cfg, 'sample')


@pytest.mark.parametrize('value', [0, -1, True, 1.5, None])
def test_cpu_count_is_not_silently_coerced(dataset, tmp_path, value):
    _, cfg = dataset
    path = tmp_path / 'bad.yaml'
    cfg['runtime']['cpus'] = value
    write(path, cfg)
    with pytest.raises(ValueError, match='positive integer'):
        resolve([path])


def test_site_clears_legacy_account_and_singular_case_overrides(dataset, tmp_path):
    _, cfg = dataset
    cfg['runtime']['account'] = 'local-project'
    base = tmp_path / 'base.yaml'
    site = tmp_path / 'site.yaml'
    write(base, cfg)
    write(site, {'case': 'new-case', 'scheduler': {'account': None}})
    result = resolve([base, site])
    assert result['cases'] == ['new-case']
    assert result['scheduler']['account'] is None


def test_environment_change_blocks_resume(dataset, monkeypatch):
    _, cfg = dataset
    run = prepare(cfg, 'sample')
    monkeypatch.setattr('tcflow.workflow.package_versions', lambda: {'numpy': 'different'})
    with pytest.raises(RuntimeError, match='Python environment changed'):
        execute(run)


def test_lifetime_preserves_36_step_and_sst_threshold():
    from TC_lifetime import lifetime
    sst = np.full((48, 2, 2), 299.15)
    record = ['0'] * 16
    record[1], record[14], record[15] = '0', '1', '1'
    section = ['*', '7 0 36 0 0', ' '.join(record)]
    assert lifetime(section, sst) == (7, 36)
    assert lifetime(['*', '7 0 35 0 0', ' '.join(record)], sst) == (0, 0)
    assert lifetime(section, sst - .01) == (0, 0)
    assert lifetime(section, sst, np.zeros(sst.shape, dtype=bool)) == (0, 0)


def test_empty_detection_writes_zero_tc_count(dataset, tmp_path, monkeypatch):
    from tcflow.tracking import run
    from TC_lifetime import main
    ds, cfg = dataset
    cfg['case'] = 'sample'
    out = tmp_path / 'direct_out'
    cfg['output_path'] = str(out)
    out.mkdir(parents=True, exist_ok=True)
    build = tmp_path / 'build'
    build.mkdir()
    (build / 'irt_parameters.f90').write_text('! test fixture')
    (out / '.irt_build_dir').write_text(str(build))
    ds[['TS']].rename(TS='TC').assign(TC=xr.zeros_like(ds.TS)).to_netcdf(out / 'sample.TC.nc')
    monkeypatch.setattr('tcflow.tracking.ready', lambda path: True)
    run(cfg)
    main('sample', None, str(out), config=cfg)
    assert (out / 'TC.txt').read_text() == 'Total TCs = 0\nLife-Time average = 0\n'
    with xr.open_dataset(out / 'TC.nc') as result:
        assert not result.TC.values.any()
    assert '365_day_calendar' not in (out / 'irt_tracks_mask.ctl').read_text()


def test_scratch_root_isolates_initializations_and_tracking_symlink(dataset, tmp_path, monkeypatch):
    from tcflow.tracking import run as track_run
    ds, cfg = dataset
    scratch = tmp_path / 'scratch'
    cfg['runtime']['scratch_root'] = str(scratch)
    run_a = prepare(cfg, 'sample', initialization='hist.0907')
    run_b = prepare(cfg, 'sample', initialization='hist.0908')
    cfg_a = resolve([run_a / 'work' / 'resolved_config.yaml'])
    cfg_b = resolve([run_b / 'work' / 'resolved_config.yaml'])
    assert cfg_a['_work_dir'] != cfg_b['_work_dir']
    assert 'hist.0907' in cfg_a['_work_dir']
    assert 'hist.0908' in cfg_b['_work_dir']
    # Verify tracking symlink resolves to run_a's TC.nc even under separate scratch_root.
    build_dir = tmp_path / 'build'
    build_dir.mkdir()
    (run_a / '.irt_build_dir').write_text(str(build_dir))
    ds[['TS']].rename(TS='TC').assign(TC=xr.zeros_like(ds.TS)).to_netcdf(run_a / 'sample.TC.nc')
    monkeypatch.setattr('tcflow.tracking.ready', lambda path: True)
    track_run(cfg_a)
    assert (run_a / 'irt_objects_mask.dat').is_file()


def test_runtime_scratch_envvar_preserved_and_resolved(dataset, tmp_path, monkeypatch):
    from tcflow.config import resolve_runtime_dir
    _, cfg = dataset
    monkeypatch.delenv('TC_TEST_SLURM_TMPDIR', raising=False)
    path = tmp_path / 'cfg.yaml'
    cfg['runtime']['scratch_root'] = '$TC_TEST_SLURM_TMPDIR'
    write(path, cfg)
    resolved = resolve([path])
    assert resolved['runtime']['scratch_root'] == '$TC_TEST_SLURM_TMPDIR'
    run = prepare(resolved, 'sample')
    frozen = resolve([run / 'work' / 'resolved_config.yaml'])
    assert frozen['_work_dir'].startswith('$TC_TEST_SLURM_TMPDIR')
    with pytest.raises(RuntimeError, match='unset'):
        resolve_runtime_dir(frozen['_work_dir'])
    monkeypatch.setenv('TC_TEST_SLURM_TMPDIR', str(tmp_path / 'node_nvme'))
    expanded = resolve_runtime_dir(frozen['_work_dir'])
    assert expanded.startswith(str((tmp_path / 'node_nvme').resolve()))


def test_reprepare_clears_stale_receipts_and_preproc(dataset):
    _, cfg = dataset
    run = prepare(cfg, 'sample')
    receipt = run / 'work' / 'detect.done.json'
    receipt.write_text('{"sample.TC.nc": "old"}')
    stale_preproc = run / 'work' / 'preproc' / 'sample_preproc_tmp.nc'
    stale_preproc.parent.mkdir(parents=True, exist_ok=True)
    stale_preproc.write_text('stale')
    prepare(cfg, 'sample')
    assert not receipt.exists()
    assert not stale_preproc.exists()


def test_vertical_slice_includes_bottom_level():
    from tc_algorithm import _compute_features_time_batch_from_dataset
    time = np.array(['2001-01-01T00'], dtype='datetime64[h]')
    lat = np.linspace(-90, 90, 91)
    lon = np.arange(0, 360, 2.0)
    u = np.zeros((1, 2, 91, 180), dtype=np.float32)
    v = np.zeros((1, 2, 91, 180), dtype=np.float32)
    u[:, 0, :, :] = 5.0   # 300 hPa
    u[:, 1, :, :] = 20.0  # 850 hPa (bottom level)
    ds = xr.Dataset(
        data_vars={
            'U': (('time', 'lev', 'lat', 'lon'), u),
            'V': (('time', 'lev', 'lat', 'lon'), v),
            'PS': (('time', 'lat', 'lon'), np.full((1, 91, 180), 100000.0, dtype=np.float32)),
            'PSL': (('time', 'lat', 'lon'), np.full((1, 91, 180), 100000.0, dtype=np.float32)),
            'hyam': (('lev',), np.array([0.3, 0.85], dtype=np.float32)),
            'hybm': (('lev',), np.array([0.0, 0.0], dtype=np.float32)),
            'P0': ((), np.float32(100000.0)),
        },
        coords={'time': time, 'lev': [300.0, 850.0], 'lat': lat, 'lon': lon},
    )
    out = _compute_features_time_batch_from_dataset(ds, invert_vorticity_SH=True)
    # Previously slice(k1_850, k2_850) dropped level 1 and returned 5.0 instead of 20.0!
    assert np.allclose(out['V850'].values, 20.0, atol=1e-4)
    assert np.allclose(out['V300'].values, 5.0, atol=1e-4)


def test_pressure_levels_descending_lat_and_6hourly(tmp_path):
    time = np.array(['2001-01-01T00', '2001-01-01T06', '2001-01-01T12'], dtype='datetime64[h]')
    coords = dict(time=time, lev=[300.0, 850.0], lat=np.linspace(90, -90, 91), lon=np.arange(0, 360, 2.0))
    ds = xr.Dataset(coords=coords)
    ds['lev'].attrs['units'] = 'hPa'
    for name, val, units in [('U', 10.0, 'm s-1'), ('V', 0.0, 'm s-1')]:
        ds[name] = xr.DataArray(np.full((3, 2, 91, 180), val, dtype='float32'),
                                dims=('time', 'lev', 'lat', 'lon'), attrs={'units': units})
    for name, val, units in [('PS', 100000.0, 'Pa'), ('PSL', 100000.0, 'Pa'), ('SST', 300.0, 'K')]:
        ds[name] = xr.DataArray(np.full((3, 91, 180), val, dtype='float32'),
                                dims=('time', 'lat', 'lon'), attrs={'units': units})
    src = tmp_path / 'era5.nc'
    ds.to_netcdf(src)
    cfg_file = tmp_path / 'cfg.yaml'
    write(cfg_file, {
        'case': 'era5',
        'output_path': str(tmp_path / 'out'),
        'dataset': {
            'adapter': 'pressure_levels',
            'atmosphere': str(src),
            'allow_descending_lat': True,
            'expected_interval_hours': 6,
        },
        'min_lifetime_hours': 36,
    })
    cfg = resolve([cfg_file])
    report = validate(cfg, 'era5')
    assert report['adapter'] == 'pressure_levels'
    assert report['interval_hours'] == 6
    with open_input(cfg, 'era5', decode_cf=True) as opened:
        assert opened.lat.values[0] == -90.0 and opened.lat.values[-1] == 90.0


def test_psl_present_does_not_require_t_q_z3(dataset, tmp_path):
    ds, cfg = dataset
    ds = ds.drop_vars(['T', 'Q', 'Z3'])
    ds['PSL'] = xr.DataArray(np.full((2, 91, 180), 100000.0, dtype='float32'),
                             dims=('time', 'lat', 'lon'), attrs={'units': 'Pa'})
    src = tmp_path / 'with_psl.nc'
    ds.to_netcdf(src)
    cfg['dataset']['atmosphere'] = str(src)
    report = validate(cfg, 'sample')
    assert 'PSL' in report['variables']


def test_slurm_flexible_options_and_extra_sbatch(dataset, tmp_path):
    _, cfg = dataset
    cfg['scheduler'].update(
        backend='slurm',
        require_account=False,
        require_partition=False,
        account=None,
        partition=None,
        memory=None,
        extra_sbatch=['--exclusive', '--constraint=avx512'],
    )
    script = generate_job(cfg, [tmp_path / 'run1'])
    text = script.read_text()
    subprocess.run(['bash', '-n', str(script)], check=True)
    assert '--account=' not in text
    assert '--partition=' not in text
    assert '--mem=' not in text
    assert '#SBATCH --exclusive' in text
    assert '#SBATCH --constraint=avx512' in text
    assert 'export HDF5_USE_FILE_LOCKING=FALSE' in text


def test_build_compiler_defaults_and_module_redirection():
    from tcflow.build import default_compiler_flags, module_setup
    assert '-mcmodel=large' not in default_compiler_flags('gfortran')
    assert '-O2' in default_compiler_flags('flang')
    assert '-O2' in default_compiler_flags('ifx')
    assert '-O2' in default_compiler_flags('nvfortran')
    setup = module_setup({'module_purge': True, 'load_modules': ['foo']})
    assert 'MODULES_PAGER=cat' in setup
    assert 'module load foo >&2' in setup


def test_portable_lock_blocks_and_recovers_dead_local_pid(tmp_path):
    from tcflow.locking import LockBusyError, portable_lock
    lock_file = tmp_path / 'test.lock'
    with portable_lock(lock_file, blocking=False):
        with pytest.raises(LockBusyError):
            with portable_lock(lock_file, blocking=False):
                pass
    assert not lock_file.exists()
    # Simulate a stale lock from a dead PID on the same host.
    import socket
    lock_file.write_text(json.dumps({'pid': 99999999, 'hostname': socket.gethostname()}))
    with portable_lock(lock_file, blocking=False) as acquired:
        assert acquired is True
    assert not lock_file.exists()


def test_source_signature_ignores_unrelated_root_py_files(tmp_path):
    from tcflow.workflow import source_signature
    sig = source_signature()
    assert 'tc_algorithm.py' in sig
    assert 'tracking/tracking2/irt_tracklinks_release_shao.f90' in sig
    assert 'tracking/tracking2/irt_tracklinks_release.f90' not in sig


def test_run_sh_supports_tc_python_override(dataset, tmp_path):
    _, cfg = dataset
    config = tmp_path / 'launcher.yaml'
    write(config, cfg)
    env = os.environ.copy()
    env['TC_PYTHON'] = sys.executable
    result = subprocess.run(
        ['bash', str(ROOT / 'run.sh'), 'inspect-input', '--config', str(config)],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_lifetime_single_pass_filter_and_english_ctl(tmp_path):
    from TC_lifetime import filter_tc_mask, _format_grads_start_time, _format_grads_tstep
    mask = np.array([0, 1, 2, 3, 2, 0, 5], dtype=np.float32)
    filtered = filter_tc_mask(np.array([2, 5], dtype=np.float32), mask)
    np.testing.assert_array_equal(filtered, np.array([0, 0, 2, 0, 2, 0, 5], dtype=np.float32))
    t0 = xr.DataArray(np.datetime64('2017-09-03T06:00'))
    assert _format_grads_start_time(t0) == '06:00Z03SEP2017'
    assert _format_grads_tstep(6) == '6hr'
    assert _format_grads_tstep(1) == '1hr'


def test_clean_submissions_preserves_active_slurm_and_locks(tmp_path, monkeypatch):
    import socket
    from tcflow.workflow import clean_submissions

    out = tmp_path / 'out'
    subs = out / 'submissions'

    def make_sub(name, mtime, *, runs=None, with_log=False, job_id=None, recognized=True):
        d = subs / name
        d.mkdir(parents=True)
        if recognized:
            (d / 'job.sh').write_text('#!/bin/bash\n')
            (d / 'runs.json').write_text(json.dumps(runs or []))
        if with_log:
            (d / '999_0.out').write_text('done\n')
        if job_id is not None:
            (d / 'submission.json').write_text(json.dumps({'slurm_job_id': job_id}))
        for p in list(d.iterdir()) + [d]:
            os.utime(p, (mtime, mtime))
        return d

    run_live = out / 'case_live'
    (run_live / 'work').mkdir(parents=True)
    (run_live / 'work' / 'run.lock').write_text(json.dumps({
        'pid': os.getpid(),
        'hostname': socket.gethostname(),
    }))

    run_dead = out / 'case_dead'
    (run_dead / 'work').mkdir(parents=True)
    (run_dead / 'work' / 'run.lock').write_text(json.dumps({
        'pid': 99999999,
        'hostname': socket.gethostname(),
    }))

    sub_active_cmd = make_sub('sub_active_cmd', 100)
    sub_active_id = make_sub('sub_active_id', 200, job_id='424242')
    sub_active_lock = make_sub('sub_active_lock', 300, runs=[str(run_live)])
    sub_dead_lock = make_sub('sub_dead_lock', 400, runs=[str(run_dead)])
    sub_logged = make_sub('sub_logged', 500, with_log=True)
    sub_unused_new = make_sub('sub_unused_new', 600)
    sub_other = make_sub('sub_other', 700, recognized=False)

    monkeypatch.setattr('tcflow.workflow.shutil.which', lambda name: '/usr/bin/squeue' if name == 'squeue' else None)

    def fake_run(cmd, **kwargs):
        stdout = (
            f'111111|111111|RUNNING|{sub_active_cmd / "job.sh"}\n'
            f'424242|424242_0|PENDING|/some/other/path/job.sh\n'
            f'555555|555555|COMPLETED|{sub_logged / "job.sh"}\n'
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr='')

    monkeypatch.setattr('tcflow.workflow.subprocess.run', fake_run)

    # Dry-run deletes nothing.
    preview = clean_submissions(out, dry_run=True, unused_only=True)
    assert {item['name'] for item in preview['removed']} == {'sub_dead_lock', 'sub_unused_new'}
    kept_reasons = {item['name']: item['reason'] for item in preview['kept']}
    assert kept_reasons == {
        'sub_active_cmd': 'active_slurm_job',
        'sub_active_id': 'active_slurm_job',
        'sub_active_lock': 'active_run_lock',
        'sub_logged': 'has_logs',
        'sub_other': 'unrecognized_directory',
    }
    assert sub_dead_lock.exists() and sub_unused_new.exists()

    # unused_only + keep_latest=1 removes only sub_dead_lock (oldest unused) and keeps sub_unused_new.
    first = clean_submissions(out, dry_run=False, unused_only=True, keep_latest=1)
    assert [item['name'] for item in first['removed']] == ['sub_dead_lock']
    assert not sub_dead_lock.exists()
    assert sub_unused_new.exists() and sub_logged.exists()

    # Full clean removes remaining inactive submissions (logged + unused) but never active/unrecognized.
    second = clean_submissions(out, dry_run=False, unused_only=False, keep_latest=0)
    assert {item['name'] for item in second['removed']} == {'sub_logged', 'sub_unused_new'}
    assert not sub_logged.exists() and not sub_unused_new.exists()
    assert sub_active_cmd.exists() and sub_active_id.exists()
    assert sub_active_lock.exists() and sub_other.exists()


def test_clean_submissions_fails_safely_when_squeue_fails(tmp_path, monkeypatch):
    from tcflow.workflow import clean_submissions

    out = tmp_path / 'out'
    sub = out / 'submissions' / 'abc'
    sub.mkdir(parents=True)
    (sub / 'job.sh').write_text('#!/bin/bash\n')

    monkeypatch.setattr('tcflow.workflow.shutil.which', lambda name: '/usr/bin/squeue' if name == 'squeue' else None)
    monkeypatch.setattr(
        'tcflow.workflow.subprocess.run',
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, stdout='', stderr='slurmctld down'),
    )
    with pytest.raises(RuntimeError, match='Failed to query Slurm'):
        clean_submissions(out)
    assert sub.exists()

    monkeypatch.setattr('tcflow.workflow.shutil.which', lambda name: None)
    with pytest.raises(RuntimeError, match='squeue not found'):
        clean_submissions(out, require_slurm_check=True)
    assert sub.exists()


def test_submit_failure_rolls_back_and_success_records_job_id(dataset, tmp_path):
    _, cfg = dataset
    cfg['scheduler'].update(backend='slurm', account='proj', partition='cpu')
    cfg_path = tmp_path / 'slurm.yaml'
    write(cfg_path, cfg)

    commands = tmp_path / 'bin'
    commands.mkdir()
    sbatch = commands / 'sbatch'
    env = os.environ.copy()
    env['TC_PYTHON'] = sys.executable
    env['PATH'] = str(commands) + os.pathsep + env['PATH']

    # Failing sbatch should automatically remove its newly created submission directory.
    sbatch.write_text('#!/bin/bash\necho "bad time limit" >&2\nexit 1\n')
    sbatch.chmod(0o755)
    failed = subprocess.run(
        ['bash', str(ROOT / 'run.sh'), 'run', '--submit', '--config', str(cfg_path), '--backend', 'slurm'],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=60,
    )
    assert failed.returncode != 0
    assert 'Removed failed submission directory:' in failed.stderr
    subs_root = Path(cfg['output_path']) / 'submissions'
    assert list(subs_root.iterdir()) == []

    # Successful sbatch should record slurm_job_id in submission.json.
    sbatch.write_text('#!/bin/bash\necho "987654;taiwania3"\n')
    sbatch.chmod(0o755)
    ok = subprocess.run(
        ['bash', str(ROOT / 'run.sh'), 'run', '--submit', '--config', str(cfg_path), '--backend', 'slurm'],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=60,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert 'Submitted batch job 987654' in ok.stdout
    created = list(subs_root.iterdir())
    assert len(created) == 1
    meta = json.loads((created[0] / 'submission.json').read_text())
    assert meta['slurm_job_id'] == '987654'


def test_run_sh_clean_cli_without_cases(tmp_path):
    out = tmp_path / 'out'
    sub = out / 'submissions' / 'stale_sub'
    sub.mkdir(parents=True)
    (sub / 'job.sh').write_text('#!/bin/bash\n')
    (sub / 'runs.json').write_text('[]')

    env = os.environ.copy()
    env['TC_PYTHON'] = sys.executable
    dry = subprocess.run(
        [
            'bash', str(ROOT / 'run.sh'), 'clean',
            '--config', str(ROOT / 'config.yaml'),
            '--output-path', str(out), '--backend', 'local', '--dry-run',
        ],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=60,
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert 'Would remove 1 submission(s)' in dry.stdout
    assert sub.exists()

    real = subprocess.run(
        [
            'bash', str(ROOT / 'run.sh'), 'clean',
            '--config', str(ROOT / 'config.yaml'),
            '--output-path', str(out), '--backend', 'local',
        ],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=60,
    )
    assert real.returncode == 0, real.stdout + real.stderr
    assert 'Removed 1 submission(s)' in real.stdout
    assert not sub.exists()


def test_run_sh_help_lists_all_subcommands():
    env = os.environ.copy()
    env['TC_PYTHON'] = sys.executable
    top = subprocess.run(
        ['bash', str(ROOT / 'run.sh'), '--help'],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=60,
    )
    assert top.returncode == 0, top.stdout + top.stderr
    for cmd in ('doctor', 'inspect-input', 'prepare', 'run', 'execute', 'clean'):
        assert cmd in top.stdout
    assert 'Typical workflow:' in top.stdout

    sub = subprocess.run(
        ['bash', str(ROOT / 'run.sh'), 'help', 'clean'],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=60,
    )
    assert sub.returncode == 0, sub.stdout + sub.stderr
    assert '--unused-only' in sub.stdout
    assert '--keep-latest' in sub.stdout
