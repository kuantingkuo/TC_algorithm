import argparse
import importlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from copy import deepcopy
from .config import ROOT, resolve, has_unexpanded_envvar


REQUIRED_MODULES = (
    'yaml',
    'numpy',
    'scipy',
    'xarray',
    'numba',
    'windspharm.standard',
    'netCDF4',
    'h5netcdf',
    'dask',
)


def check_python_dependencies(cfg):
    modules = REQUIRED_MODULES
    if cfg['runtime']['preproc_format'] == 'zarr':
        modules += ('zarr',)
    for module in modules:
        try:
            importlib.import_module(module)
        except ModuleNotFoundError as error:
            missing = error.name or module
            environment = cfg['runtime'].get('env_name') or cfg['runtime'].get('env_prefix') or 'forge'
            if module == 'zarr' or missing in ('zarr', 'numcodecs'):
                raise RuntimeError(
                    f"Python module {missing!r} is required because "
                    "runtime.preproc_format is 'zarr', but it is unavailable in "
                    f"{sys.executable}. Install zarr and numcodecs in environment "
                    f"{environment!r}, or explicitly set runtime.preproc_format: netcdf."
                ) from None
            raise RuntimeError(
                f"Python module {missing!r}, required by {module!r}, is unavailable "
                f"in {sys.executable}. Install the project environment from "
                "envs/environment.yaml and rerun doctor."
            ) from None


def check_target_runtime_python(cfg):
    """Verify dependencies inside the configured runtime Python environment."""
    from .workflow import python_command
    from .build import module_setup
    runtime = cfg['runtime']
    cmd = python_command(runtime)
    # If configured to run with the exact current executable and no python_modules,
    # check in-process (fast and monkeypatch-friendly).
    if not runtime.get('python_modules') and len(cmd) == 1 and Path(cmd[0]).resolve() == Path(sys.executable).resolve():
        check_python_dependencies(cfg)
        return sys.executable
    modules = list(REQUIRED_MODULES)
    if runtime['preproc_format'] == 'zarr':
        modules.append('zarr')
    probe = (
        'import importlib, sys; '
        f'mods = {modules!r}; '
        '[importlib.import_module(m) for m in mods]; '
        'print(sys.executable)'
    )
    script_lines = []
    if runtime.get('python_modules'):
        script_lines.append(module_setup(dict(runtime, load_modules=runtime['python_modules'])))
    else:
        script_lines.append('set -euo pipefail')
    script_lines += [
        'unset PYTHONHOME',
        'export PYTHONNOUSERSITE=1',
        'export PYTHONPATH=' + shlex.quote(str(ROOT)),
        shlex.join(cmd + ['-c', probe]),
    ]
    result = subprocess.run(
        ['bash', '-c', '\n'.join(script_lines)],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        raise RuntimeError(
            'Configured runtime Python environment check failed:\n'
            f'Command: {shlex.join(cmd)}\n{result.stdout}\n{result.stderr}'
        )
    return result.stdout.strip().splitlines()[-1]


def configuration(args):
    explicit_config = args.config is not None
    default_config = os.environ.get('CONFIG_FILE')
    paths = [args.config if explicit_config else (default_config or str(ROOT / 'config.yaml'))]
    if args.site:
        site = Path(args.site)
        paths.append(site if site.is_file() else ROOT / 'configs' / 'sites' / (args.site + '.yaml'))
    # Auto-layer gitignored config.local.yaml only for default local invocations.
    local_override = ROOT / 'config.local.yaml'
    if (not explicit_config and not default_config and args.site == 'local'
            and not args.user_config and local_override.is_file()):
        paths.append(str(local_override))
    paths.extend(p for p in (args.dataset, args.experiment, args.user_config) if p)
    overrides = {'runtime': {}, 'scheduler': {}}
    cases = args.case or []
    if args.cases:
        cases.extend(c.strip() for c in args.cases.split(',') if c.strip())
    if cases:
        overrides['cases'] = cases
    initializations = args.initialization or []
    if args.initializations:
        initializations.extend(
            value.strip() for value in args.initializations.split(',') if value.strip()
        )
    if initializations:
        overrides['initializations'] = initializations
    if args.cpus is not None:
        overrides['runtime']['cpus'] = args.cpus
    if args.detection_workers is not None:
        overrides['runtime']['detection_workers'] = args.detection_workers
    if args.preproc_format is not None:
        overrides['runtime']['preproc_format'] = args.preproc_format
    if args.compiler is not None:
        overrides['runtime']['compiler'] = args.compiler
    if args.scratch_root is not None:
        overrides['runtime']['scratch_root'] = args.scratch_root
    for key in ('account', 'partition', 'time', 'memory', 'backend', 'qos'):
        value = getattr(args, key, None)
        if value is not None:
            overrides['scheduler'][key] = value
    if args.array_limit is not None:
        overrides['scheduler']['array_limit'] = args.array_limit
    if args.case_path:
        overrides['case_path'] = args.case_path
    if args.output_path:
        overrides['output_path'] = args.output_path
    if args.time_range:
        overrides['time_range'] = list(args.time_range)
    return resolve(paths, overrides)


def execution_targets(cfg):
    """Return independent case/initialization combinations."""
    initializations = cfg.get('initializations') or [None]
    return [(case, initialization) for case in cfg['cases'] for initialization in initializations]


def target_config(cfg, initialization):
    scoped = deepcopy(cfg)
    if initialization is None:
        scoped.pop('initialization', None)
    else:
        scoped['initialization'] = initialization
    return scoped


def _check_writable(path_value, label):
    path = Path(path_value)
    parent = path
    while not parent.exists():
        if parent.parent == parent:
            break
        parent = parent.parent
    if not os.access(parent, os.W_OK):
        raise ValueError(f'Not writable ({label}): {path}')


def main():
    parser = argparse.ArgumentParser(description='Portable TC workflow (CESM & pressure-level support)')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('doctor', 'inspect-input', 'prepare', 'run'):
        p = commands.add_parser(name)
        p.add_argument('--config', default=None)
        p.add_argument('--site', default='local')
        p.add_argument('--dataset')
        p.add_argument('--experiment')
        p.add_argument('--user-config')
        p.add_argument('--case', action='append')
        p.add_argument('--cases')
        p.add_argument('--initialization', action='append')
        p.add_argument('--initializations')
        p.add_argument('--cpus', type=int)
        p.add_argument('--detection-workers')
        p.add_argument('--preproc-format', choices=['netcdf', 'zarr'])
        p.add_argument('--compiler')
        p.add_argument('--scratch-root')
        p.add_argument('--account')
        p.add_argument('--partition')
        p.add_argument('--qos')
        p.add_argument('--time')
        p.add_argument('--memory')
        p.add_argument('--array-limit', type=int)
        p.add_argument('--backend', choices=['local', 'slurm'])
        p.add_argument('--case-path')
        p.add_argument('--output-path')
        p.add_argument('--time-range', nargs=2, metavar=('START', 'END'))
        if name in ('prepare', 'run'):
            p.add_argument('--run-id')
            p.add_argument('--unique', action='store_true',
                           help='Append a timestamp+random suffix to the output directory')
            p.add_argument('--submit', action='store_true')
    p = commands.add_parser('execute', help='Run/resume a frozen prepared run')
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument('--run')
    group.add_argument('--batch')
    p.add_argument('--index', type=int, default=0)
    args = parser.parse_args()
    if args.command == 'execute':
        from .workflow import execute
        run = args.run
        if args.batch:
            runs = json.loads(Path(args.batch).read_text())
            if args.index < 0 or args.index >= len(runs):
                raise ValueError('Batch index out of range')
            run = runs[args.index]
        execute(run)
        return
    cfg = configuration(args)
    if args.command == 'inspect-input':
        from .inputs import validate
        reports = []
        for case, initialization in execution_targets(cfg):
            label = f'case={case}'
            if initialization:
                label += f', initialization={initialization}'
            print(f'Inspecting {label}', file=sys.stderr, flush=True)
            reports.append(validate(target_config(cfg, initialization), case))
        print(json.dumps(reports, indent=2))
    elif args.command == 'doctor':
        from .build import toolchain, binary_roundtrip, netcdf_roundtrip, shell
        from .workflow import _slurm_required_missing
        check_python_dependencies(cfg)
        target_python = check_target_runtime_python(cfg)
        tc = toolchain(cfg['runtime'])
        with tempfile.TemporaryDirectory(prefix='tc-doctor-') as directory:
            binary_roundtrip(directory, cfg['runtime'], tc)
            netcdf_roundtrip(directory, cfg['runtime'], tc)
            source = Path(directory) / 'nc_probe.f90'
            source.write_text('program probe\nuse netcdf\nimplicit none\nprint *, nf90_inq_libvers()\nend program\n')
            print(shell(
                cfg['runtime'],
                shlex.join([
                    tc['compiler'], *tc['flags'], *tc['includes'],
                    '-o', 'nc_probe.x', 'nc_probe.f90', *tc['libraries'],
                ]) + '\n./nc_probe.x',
                directory,
            ))
        print(json.dumps(tc, indent=2))
        print(
            f'Python: {sys.executable} (target: {target_python}); '
            'imports, NetCDF link/roundtrip and binary roundtrip passed'
        )
        _check_writable(cfg['output_path'], 'output_path')
        _check_writable(cfg['runtime']['irt_build_cache_root'], 'irt_build_cache_root')
        scratch_root = cfg['runtime'].get('scratch_root')
        if scratch_root and not has_unexpanded_envvar(scratch_root):
            _check_writable(scratch_root, 'scratch_root')
        if cfg['scheduler']['backend'] == 'slurm':
            missing = _slurm_required_missing(cfg['scheduler'])
            if missing:
                raise ValueError(
                    f'Set scheduler.{missing[0]}; target availability still needs checking on the cluster'
                )
            if not shutil.which('sbatch'):
                print('WARN: sbatch not found on PATH; run prepare/submit on a Slurm login node', file=sys.stderr)
    else:
        from .workflow import prepare, generate_job, _slurm_required_missing
        if cfg['scheduler']['backend'] == 'slurm':
            missing = _slurm_required_missing(cfg['scheduler'])
            if missing:
                raise ValueError(f'Set scheduler.{missing[0]} before preparing Slurm jobs')
        if args.submit and cfg['scheduler']['backend'] != 'slurm':
            raise ValueError('--submit requires --backend slurm')
        if args.command == 'run' and cfg['scheduler']['backend'] == 'slurm' and not args.submit:
            raise ValueError('Use prepare for Slurm script generation, or run --submit')
        runs = [
            prepare(cfg, case, args.run_id, initialization, unique=args.unique)
            for case, initialization in execution_targets(cfg)
        ]
        script = generate_job(cfg, runs)
        print(f'Job script: {script}', flush=True)
        for run in runs:
            print(f'Run: {run}', flush=True)
        if args.submit:
            subprocess.run(['sbatch', str(script)], check=True)
        elif args.command == 'run':
            # Honor the configured Python environment in local and batch execution alike.
            subprocess.run(['bash', str(script)], check=True)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, RuntimeError, FileNotFoundError, FileExistsError, subprocess.CalledProcessError) as error:
        print(f'ERROR: {error}', file=sys.stderr)
        sys.exit(1)
