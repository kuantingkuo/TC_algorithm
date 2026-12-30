import argparse
import importlib
import json
import os
from pathlib import Path
import re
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


def configuration(args, require_cases=True):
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
    cases = list(getattr(args, 'case', None) or [])
    if getattr(args, 'cases', None):
        cases.extend(c.strip() for c in args.cases.split(',') if c.strip())
    if cases:
        overrides['cases'] = cases
    initializations = list(getattr(args, 'initialization', None) or [])
    if getattr(args, 'initializations', None):
        initializations.extend(
            value.strip() for value in args.initializations.split(',') if value.strip()
        )
    if initializations:
        overrides['initializations'] = initializations
    if getattr(args, 'cpus', None) is not None:
        overrides['runtime']['cpus'] = args.cpus
    if getattr(args, 'detection_workers', None) is not None:
        overrides['runtime']['detection_workers'] = args.detection_workers
    if getattr(args, 'preproc_format', None) is not None:
        overrides['runtime']['preproc_format'] = args.preproc_format
    if getattr(args, 'compiler', None) is not None:
        overrides['runtime']['compiler'] = args.compiler
    if getattr(args, 'scratch_root', None) is not None:
        overrides['runtime']['scratch_root'] = args.scratch_root
    for key in ('account', 'partition', 'time', 'memory', 'backend', 'qos'):
        value = getattr(args, key, None)
        if value is not None:
            overrides['scheduler'][key] = value
    if getattr(args, 'array_limit', None) is not None:
        overrides['scheduler']['array_limit'] = args.array_limit
    if getattr(args, 'case_path', None):
        overrides['case_path'] = args.case_path
    if getattr(args, 'output_path', None):
        overrides['output_path'] = args.output_path
    if getattr(args, 'time_range', None):
        overrides['time_range'] = list(args.time_range)
    return resolve(paths, overrides, require_cases=require_cases)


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
    prog = os.environ.get('TC_PROG') or 'tcflow'
    parser = argparse.ArgumentParser(
        prog=prog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            'Portable tropical cyclone detection, IRT tracking, and lifetime workflow.\n'
            'Supports CESM hybrid-level (cesm_hybrid) and pressure-level (pressure_levels) inputs.'
        ),
        epilog=(
            'Typical workflow:\n'
            f'  1. Copy configs/user.example.yaml to config.local.yaml and fill paths/compiler/account\n'
            f'  2. {prog} doctor                 Check Python env, Fortran/NetCDF toolchain, and paths\n'
            f'  3. {prog} inspect-input          Validate input files, grid, units, and time intervals\n'
            f'  4. {prog} prepare                Freeze config/inputs and generate job.sh\n'
            f'  5. {prog} run [--submit]         Execute locally, or submit to Slurm with --submit\n'
            f'  6. {prog} clean --dry-run        Preview/remove inactive output_path/submissions/* dirs\n'
            '\n'
            'Configuration precedence (lowest -> highest):\n'
            '  config.yaml -> --site -> config.local.yaml (default local only) ->\n'
            '  --dataset -> --experiment -> --user-config -> CLI flags\n'
            '\n'
            'Launcher environment variables (for run.sh):\n'
            '  TC_PYTHON, TC_ENV_MANAGER, TC_ENV_EXE, TC_ENV_NAME, TC_ENV_PREFIX\n'
            '\n'
            f'Run "{prog} <command> --help" for detailed options of a specific command.'
        ),
    )
    commands = parser.add_subparsers(dest='command', metavar='<command>', required=True)
    subcommand_help = {
        'doctor': (
            'Check Python packages, Fortran/NetCDF build & roundtrip, and writable paths',
            'Validate the configured Python environment, compile/run Fortran binary and\n'
            'h5netcdf->NetCDF-Fortran probes, and verify writable output/cache directories.',
        ),
        'inspect-input': (
            'Validate input NetCDF files (grid, variables, units, time continuity)',
            'Discover and validate atmosphere/SST inputs for each configured target\n'
            'without modifying files or submitting jobs.',
        ),
        'prepare': (
            'Freeze run config/inputs and generate job.sh without executing',
            'Validate inputs, snapshot config/manifest under output_path/<case>/work/,\n'
            'and generate an executable or Slurm job.sh under output_path/submissions/.',
        ),
        'run': (
            'Prepare and execute locally, or submit to Slurm with --submit',
            'Run prepare + generate job.sh, then execute locally (backend=local)\n'
            'or submit via sbatch (requires backend=slurm and --submit).',
        ),
    }
    for name in ('doctor', 'inspect-input', 'prepare', 'run'):
        summary, desc = subcommand_help[name]
        p = commands.add_parser(
            name,
            help=summary,
            description=desc,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        cfg_group = p.add_argument_group('configuration')
        cfg_group.add_argument('--config', default=None,
                               help='Base config YAML (default: config.yaml or $CONFIG_FILE)')
        cfg_group.add_argument('--site', default='local',
                               help='Site profile name in configs/sites/ or YAML path (default: local)')
        cfg_group.add_argument('--dataset',
                               help='Dataset adapter YAML (e.g. configs/datasets/cesm_native.yaml)')
        cfg_group.add_argument('--experiment',
                               help='Experiment YAML (e.g. configs/experiments/talim.yaml)')
        cfg_group.add_argument('--user-config',
                               help='User override YAML (paths, modules, compiler, Slurm account)')

        tgt_group = p.add_argument_group('targets & paths')
        tgt_group.add_argument('--case-path',
                               help='Root directory containing input case folders')
        tgt_group.add_argument('--output-path',
                               help='Root output directory for results, logs, and submissions')
        tgt_group.add_argument('--case', action='append',
                               help='Case name to process (repeatable)')
        tgt_group.add_argument('--cases',
                               help='Comma-separated list of case names')
        tgt_group.add_argument('--initialization', action='append',
                               help='Hindcast initialization name (repeatable)')
        tgt_group.add_argument('--initializations',
                               help='Comma-separated list of initialization names')
        tgt_group.add_argument('--time-range', nargs=2, metavar=('START', 'END'),
                               help='Inclusive ISO timestamp slice, e.g. 2017-09-07T00:00:00 2017-09-17T00:00:00')

        rt_group = p.add_argument_group('runtime')
        rt_group.add_argument('--cpus', type=int,
                              help='Total CPUs to allocate and allow for parallel stages')
        rt_group.add_argument('--detection-workers',
                              help="Parallel detection worker count or 'auto'")
        rt_group.add_argument('--preproc-format', choices=['netcdf', 'zarr'],
                              help='Temporary pre-extracted file format (default: netcdf)')
        rt_group.add_argument('--compiler',
                              help='Fortran compiler executable (e.g. gfortran, ifort, ifx)')
        rt_group.add_argument('--scratch-root',
                              help='Scratch root for temporary preproc/tracking dirs (supports $SLURM_TMPDIR)')

        sched_group = p.add_argument_group('scheduler')
        sched_group.add_argument('--backend', choices=['local', 'slurm'],
                                 help='Execution backend: local or slurm')
        sched_group.add_argument('--account',
                                 help='Slurm project/account name (or auto)')
        sched_group.add_argument('--partition',
                                 help='Slurm partition/queue name (or auto)')
        sched_group.add_argument('--qos',
                                 help='Slurm QOS name')
        sched_group.add_argument('--time',
                                 help='Slurm wall-clock limit (e.g. 01:00:00, 08:00:00)')
        sched_group.add_argument('--memory',
                                 help='Slurm memory request (e.g. 64G)')
        sched_group.add_argument('--array-limit', type=int,
                                 help='Max concurrent tasks for multi-target Slurm job arrays')

        if name in ('prepare', 'run'):
            exec_group = p.add_argument_group('submission & run directory')
            exec_group.add_argument('--run-id',
                                    help='Optional subdirectory name under output_path/<case>/')
            exec_group.add_argument('--unique', action='store_true',
                                    help='Append a timestamp+random suffix to keep runs side by side')
            exec_group.add_argument('--submit', action='store_true',
                                    help='Submit generated job.sh immediately via sbatch (requires --backend slurm)')

    p = commands.add_parser(
        'execute',
        help='Run or resume a frozen prepared run directory',
        description='Execute (or resume from stage receipts) a prepared run directory or batch entry.',
    )
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument('--run', help='Path to a prepared run directory (output_path/<case>/...)')
    group.add_argument('--batch', help='Path to a submissions/<id>/runs.json batch file')
    p.add_argument('--index', type=int, default=0,
                   help='0-based index into --batch runs.json (default: 0)')

    p = commands.add_parser(
        'clean',
        help='Remove inactive output_path/submissions/* directories safely',
        description=(
            'Remove inactive submission directories under output_path/submissions/.\n'
            'Never deletes running/pending Slurm jobs, active work/run.lock runs, or case outputs.'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument('--config', default=None,
                   help='Base config YAML (default: config.yaml or $CONFIG_FILE)')
    p.add_argument('--site', default='local',
                   help='Site profile name in configs/sites/ or YAML path (default: local)')
    p.add_argument('--dataset', help='Dataset adapter YAML')
    p.add_argument('--experiment', help='Experiment YAML')
    p.add_argument('--user-config', help='User override YAML')
    p.add_argument('--output-path',
                   help='Root output directory containing submissions/ (overrides config)')
    p.add_argument('--backend', choices=['local', 'slurm'],
                   help='Backend mode; slurm requires squeue on PATH to verify active jobs')
    p.add_argument('--dry-run', action='store_true',
                   help='Preview what would be removed without deleting anything')
    p.add_argument('--unused-only', action='store_true',
                   help='Only remove submissions without Slurm .out/.err logs')
    p.add_argument('--keep-latest', type=int, default=0,
                   help='Keep the N newest inactive submission directories (default: 0)')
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
    if args.command == 'clean':
        from .workflow import clean_submissions
        cfg = configuration(args, require_cases=False)
        report = clean_submissions(
            cfg['output_path'],
            dry_run=args.dry_run,
            unused_only=args.unused_only,
            keep_latest=args.keep_latest,
            require_slurm_check=(cfg['scheduler']['backend'] == 'slurm'),
        )
        prefix = '[dry-run] Would remove' if report['dry_run'] else 'Removed'
        for item in report['removed']:
            tag = 'logged' if item['had_logs'] else 'unused'
            print(f"{prefix} ({tag}): {item['path']}", flush=True)
        for item in report['kept']:
            print(f"Kept ({item['reason']}): {item['path']}", flush=True)
        summary_verb = 'Would remove' if report['dry_run'] else 'Removed'
        print(
            f"{summary_verb} {len(report['removed'])} submission(s), "
            f"kept {len(report['kept'])} in {report['submissions_dir']}",
            flush=True,
        )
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
        from .workflow import prepare, generate_job, save_json, _slurm_required_missing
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
            try:
                result = subprocess.run(
                    ['sbatch', '--parsable', str(script)],
                    check=True,
                    text=True,
                    capture_output=True,
                )
            except (subprocess.CalledProcessError, OSError) as exc:
                if isinstance(exc, subprocess.CalledProcessError):
                    if exc.stdout:
                        print(exc.stdout, end='', file=sys.stderr)
                    if exc.stderr:
                        print(exc.stderr, end='', file=sys.stderr)
                shutil.rmtree(script.parent, ignore_errors=True)
                print(f'Removed failed submission directory: {script.parent}', file=sys.stderr)
                raise
            if result.stderr:
                print(result.stderr, end='', file=sys.stderr)
            lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            job_id = lines[-1].split(';', 1)[0].strip() if lines else ''
            if re.fullmatch(r'[0-9]+(?:_[0-9]+)?', job_id):
                save_json(script.parent / 'submission.json', {
                    'slurm_job_id': job_id,
                    'script': str(script),
                })
                print(f'Submitted batch job {job_id}', flush=True)
            elif result.stdout:
                print(result.stdout, end='', flush=True)
        elif args.command == 'run':
            # Honor the configured Python environment in local and batch execution alike.
            subprocess.run(['bash', str(script)], check=True)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, RuntimeError, FileNotFoundError, FileExistsError, subprocess.CalledProcessError) as error:
        print(f'ERROR: {error}', file=sys.stderr)
        sys.exit(1)
