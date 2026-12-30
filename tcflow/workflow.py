"""Frozen runs, Slurm submission, stage receipts and safe retries."""
from datetime import datetime, timezone
import getpass
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import uuid
from .config import ROOT, safe_name, write, load, has_unexpanded_envvar, resolve_runtime_dir
from .inputs import file_manifest, validate
from .build import FORTRAN_SOURCES, module_setup
from .locking import LockBusyError, _is_same_host_dead, portable_lock

CORE_PYTHON_FILES = ('tc_algorithm.py', 'tc_detection.py', 'TC_lifetime.py', 'utils.py')
_TERMINAL_SLURM_STATES = frozenset({
    'BOOT_FAIL',
    'CANCELLED',
    'COMPLETED',
    'DEADLINE',
    'FAILED',
    'NODE_FAIL',
    'OUT_OF_MEMORY',
    'PREEMPTED',
    'TIMEOUT',
})


def digest(path):
    hasher = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def source_signature():
    files = sorted(
        [ROOT / name for name in CORE_PYTHON_FILES]
        + list((ROOT / 'tcflow').glob('*.py'))
        + [ROOT / 'tracking' / 'tracking2' / name for name in FORTRAN_SOURCES]
    )
    return {str(p.relative_to(ROOT)): digest(p) for p in files}


def save_json(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True))
    temporary.replace(path)


def package_versions():
    versions = {}
    for package in ('numpy', 'xarray', 'numba', 'windspharm', 'netCDF4', 'h5netcdf', 'zarr', 'dask', 'PyYAML'):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    return versions


def _python_version_short(version_str=None):
    if version_str is None:
        return platform.python_version()
    return str(version_str).split()[0]


def prepare(cfg, case, run_id=None, initialization=None, unique=False):
    from copy import deepcopy
    cfg = deepcopy(cfg)
    if initialization is not None:
        cfg['initialization'] = safe_name(initialization)
    initialization = cfg.get('initialization')
    cfg['initializations'] = [initialization] if initialization else []
    run_dir = Path(cfg['output_path']) / case
    if initialization:
        run_dir = run_dir / safe_name(initialization)
    # Only add a run_id sub-directory when explicitly requested.
    if unique:
        run_id = safe_name(
            run_id or datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
            + '-' + uuid.uuid4().hex[:8]
        )
        run_dir = run_dir / run_id
    elif run_id:
        run_id = safe_name(run_id)
        run_dir = run_dir / run_id
    manifest = file_manifest(cfg, case)
    # Freeze absolute discovery patterns as well as their resolved file list.
    for kind in ('atmosphere', 'sst'):
        cfg['dataset'][kind] = [entry['path'] for entry in manifest[kind]]
    report = validate(cfg, case)
    cfg['case'], cfg['cases'] = case, [case]
    cfg['_input_manifest'] = manifest
    cfg['_run_dir'] = str(run_dir)
    # Results go directly into run_dir (no nested results/ subdirectory).
    cfg['output_path'] = str(run_dir)
    work = run_dir / 'work'
    raw_scratch_root = cfg['runtime'].get('scratch_root')
    if raw_scratch_root:
        scratch_leaf = '-'.join(p for p in ('tc', case, initialization, run_id) if p)
        if has_unexpanded_envvar(raw_scratch_root):
            scratch_str = os.path.join(str(raw_scratch_root), scratch_leaf)
        else:
            scratch_str = str(Path(raw_scratch_root) / scratch_leaf)
    else:
        scratch_str = str(work)
    cfg['_work_dir'] = scratch_str
    cfg['runtime']['preproc_tmp_dir'] = os.path.join(scratch_str, 'preproc')
    (run_dir / 'logs').mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    # Clear stale stage receipts and local preproc artifacts when re-preparing
    # into an existing run directory so changed settings never reuse old outputs.
    for stale_receipt in work.glob('*.done.json'):
        stale_receipt.unlink(missing_ok=True)
    stale_preproc = work / 'preproc'
    if stale_preproc.is_dir():
        shutil.rmtree(stale_preproc)
    write(work / 'resolved_config.yaml', cfg)
    save_json(work / 'input_manifest.json', manifest)
    save_json(work / 'input_report.json', report)
    versions = package_versions()
    save_json(work / 'run_metadata.json', {
        'config_sha256': digest(work / 'resolved_config.yaml'),
        'sources': source_signature(),
        'prepared_python': sys.executable,
        'prepared_packages': versions,
        'prepared_python_version': _python_version_short(),
        'created_utc': datetime.now(timezone.utc).isoformat(),
    })
    return run_dir


def python_command(runtime):
    manager = runtime.get('env_manager', 'conda')
    env_prefix = runtime.get('env_prefix')
    env_name = runtime.get('env_name')
    if manager in ('conda', 'mamba'):
        exe = runtime.get('env_executable') or manager
        selector = ['-p', env_prefix] if env_prefix else ['-n', env_name]
        return [exe, 'run', '--no-capture-output', *selector, 'python']
    if manager == 'micromamba':
        exe = runtime.get('env_executable') or 'micromamba'
        selector = ['-p', env_prefix] if env_prefix else ['-n', env_name]
        return [exe, 'run', *selector, 'python']
    if manager == 'none' and runtime.get('python_executable'):
        return [runtime['python_executable']]
    raise ValueError(
        'Set env_manager=conda/mamba/micromamba with env_name or env_prefix, '
        'or env_manager=none with python_executable'
    )


def _slurm_required_missing(scheduler):
    missing = []
    if scheduler.get('require_account', True) and not scheduler.get('account'):
        missing.append('account')
    if scheduler.get('require_partition', True) and not scheduler.get('partition'):
        missing.append('partition')
    return missing


def generate_job(cfg, runs):
    scheduler = cfg['scheduler']
    if scheduler['backend'] == 'slurm':
        missing = _slurm_required_missing(scheduler)
        if missing:
            raise ValueError(f'Set scheduler.{missing[0]} for Slurm; no example values are assumed')
    root = Path(cfg['output_path']) / 'submissions' / uuid.uuid4().hex
    root.mkdir(parents=True)
    save_json(root / 'runs.json', [str(r) for r in runs])
    lines = ['#!/bin/bash']

    def directive(key, value):
        value = str(value)
        if any(c.isspace() for c in value) or any(c in value for c in '\r\n'):
            raise ValueError(f'Slurm {key} cannot contain whitespace')
        lines.append(f'#SBATCH --{key}={value}')

    if scheduler['backend'] == 'slurm':
        directives = [
            ('job-name', scheduler.get('job_name', 'TC.pipeline')),
            ('nodes', 1),
            ('ntasks', 1),
            ('cpus-per-task', cfg['runtime']['cpus']),
        ]
        account = scheduler.get('account')
        if account and account != 'auto':
            directives.append(('account', account))
        partition = scheduler.get('partition')
        if partition and partition != 'auto':
            directives.append(('partition', partition))
        if scheduler.get('time'):
            directives.append(('time', scheduler['time']))
        if scheduler.get('memory'):
            directives.append(('mem', scheduler['memory']))
        directives.extend([
            ('output', root / '%A_%a.out'),
            ('error', root / '%A_%a.err'),
        ])
        for key, value in directives:
            directive(key, value)
        if scheduler.get('qos'):
            directive('qos', scheduler['qos'])
        if len(runs) > 1:
            limit = int(scheduler['array_limit'])
            if limit < 1:
                raise ValueError('scheduler.array_limit must be positive')
            directive('array', f'0-{len(runs)-1}%{limit}')
        for extra in scheduler.get('extra_sbatch', []):
            item = extra.strip()
            if not item:
                continue
            lines.append(item if item.startswith('#SBATCH') else f'#SBATCH {item}')
    lines += ['set -euo pipefail', 'cd ' + shlex.quote(str(ROOT))]
    runtime = cfg['runtime']
    if runtime.get('python_modules'):
        lines.append(module_setup(dict(runtime, load_modules=runtime['python_modules'])))
    # A compiler or application module may expose packages built for another
    # Python ABI. Apply this after module loading so the selected environment
    # sees only the repository plus its own site-packages.
    lines += [
        'unset PYTHONHOME',
        'export PYTHONNOUSERSITE=1',
        'export PYTHONPATH=' + shlex.quote(str(ROOT)),
    ]
    if not runtime.get('hdf5_file_locking', False):
        lines.append('export HDF5_USE_FILE_LOCKING=FALSE')
    cmd = shlex.join(python_command(runtime) + ['-m', 'tcflow', 'execute', '--batch', str(root / 'runs.json')])
    if scheduler['backend'] == 'slurm':
        lines.append('exec ' + cmd + ' --index "${SLURM_ARRAY_TASK_ID:-0}"')
    else:
        for index in range(len(runs)):
            lines.append(cmd + ' --index ' + str(index))
    script = root / 'job.sh'
    script.write_text('\n'.join(lines) + '\n')
    script.chmod(0o755)
    return script


def execute(run_dir):
    run_dir = Path(run_dir).resolve()
    work = run_dir / 'work'
    cfg_path = work / 'resolved_config.yaml'
    cfg = load(cfg_path)
    metadata = json.loads((work / 'run_metadata.json').read_text())
    if metadata['config_sha256'] != digest(cfg_path) or metadata['sources'] != source_signature():
        raise RuntimeError('Configuration or source changed since preparation; prepare a new run')
    if (metadata['prepared_packages'] != package_versions()
            or _python_version_short(metadata['prepared_python_version']) != _python_version_short()):
        raise RuntimeError('Python environment changed since preparation; prepare using the deployment environment')
    if file_manifest(cfg, cfg['case']) != cfg['_input_manifest']:
        raise RuntimeError('Input size/mtime changed since preparation; prepare a new run')
    cpus = cfg['runtime']['cpus']
    if os.environ.get('SLURM_JOB_ID'):
        allocated = os.environ.get('SLURM_CPUS_PER_TASK')
        if not allocated:
            if cfg['scheduler']['backend'] == 'slurm':
                raise RuntimeError('SLURM_CPUS_PER_TASK is missing; request --cpus-per-task')
            allocated = os.environ.get('SLURM_CPUS_ON_NODE') or os.environ.get('SLURM_NTASKS')
        if allocated and cpus > int(allocated):
            raise RuntimeError(f'Requested {cpus} workers exceeds Slurm allocation {allocated}')
    elif cfg['scheduler']['backend'] == 'slurm':
        raise RuntimeError('This run requires a Slurm allocation; submit its generated job.sh')
    # Resolve any compute-node scratch templates (e.g. $SLURM_TMPDIR) before running stages.
    resolved_work_dir = Path(resolve_runtime_dir(cfg.get('_work_dir') or str(work), label='_work_dir'))
    resolved_preproc_dir = Path(resolve_runtime_dir(
        cfg['runtime'].get('preproc_tmp_dir') or str(resolved_work_dir / 'preproc'),
        label='runtime.preproc_tmp_dir',
    ))
    try:
        lock_ctx = portable_lock(work / 'run.lock', blocking=False)
    except LockBusyError:
        raise RuntimeError(f'Run is already executing: {run_dir}') from None
    try:
        with lock_ctx:
            metadata.update(executed_python=sys.executable, slurm_job_id=os.environ.get('SLURM_JOB_ID'))
            save_json(work / 'run_metadata.json', metadata)
            out = Path(cfg['output_path'])
            expected = {
                'build': ['.irt_build_dir', '.irt_grid_signature', 'irt_parameters.nml'],
                'detect': [cfg['case'] + '.TC.nc'],
                'track': [
                    'irt_objects_mask.dat',
                    'irt_objects_output.txt',
                    'irt_tracks_mask.dat',
                    'irt_tracks_output.txt',
                    'irt_tracklinks_output.txt',
                ],
                'lifetime': ['TC.nc', 'TC.txt', 'irt_tracks_mask.ctl'],
            }
            redo = False
            for stage, names in expected.items():
                if metadata['sources'] != source_signature() or metadata['config_sha256'] != digest(cfg_path):
                    raise RuntimeError('Source or configuration changed during execution; prepare a new run')
                receipt = work / (stage + '.done.json')
                valid = False
                if receipt.exists() and not redo:
                    recorded = json.loads(receipt.read_text())
                    valid = all((out / n).is_file() and digest(out / n) == recorded.get(n) for n in names)
                    if valid and stage == 'build':
                        from .build import ready
                        valid = ready((out / '.irt_build_dir').read_text().strip())
                if valid:
                    print(f'[{stage}] verified completed output; skipping', flush=True)
                    continue
                redo = True
                # Invalidate downstream receipts before rerunning an earlier stage.
                for downstream in list(expected)[list(expected).index(stage):]:
                    (work / (downstream + '.done.json')).unlink(missing_ok=True)
                env = os.environ.copy()
                env.update(
                    TC_CONFIG=str(cfg_path),
                    TC_CPUS=str(cpus),
                    OMP_NUM_THREADS='1',
                    OPENBLAS_NUM_THREADS='1',
                    MKL_NUM_THREADS='1',
                    NUMBA_NUM_THREADS=str(cpus if stage == 'lifetime' else 1),
                )
                if not cfg['runtime'].get('hdf5_file_locking', False):
                    env.setdefault('HDF5_USE_FILE_LOCKING', 'FALSE')
                env.pop('PYTHONHOME', None)
                env['PYTHONNOUSERSITE'] = '1'
                env['PYTHONPATH'] = str(ROOT)
                print(f'[{stage}] running; log: {run_dir / "logs" / (stage + ".log")}', flush=True)
                with (run_dir / 'logs' / (stage + '.log')).open('a') as log:
                    result = subprocess.run(
                        [sys.executable, '-m', 'tcflow.stages', stage, '--config', str(cfg_path)],
                        cwd=ROOT,
                        env=env,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
                if result.returncode:
                    raise RuntimeError(f'{stage} failed (exit {result.returncode}); see {log.name}')
                if file_manifest(cfg, cfg['case']) != cfg['_input_manifest']:
                    raise RuntimeError('Input changed during execution; prepare a new run')
                save_json(receipt, {n: digest(out / n) for n in names})
            # Clean up intermediate working directories; results are already in run_dir.
            cleanup_dirs = [resolved_preproc_dir, resolved_work_dir / 'tracking']
            cleanup_dirs.extend(sorted(resolved_work_dir.glob('tracking.failed-*')))
            for d in cleanup_dirs:
                if d.is_dir():
                    shutil.rmtree(d)
                    print(f'Cleaned up: {d}', flush=True)
            print(f'Completed: {out}', flush=True)
    except LockBusyError:
        raise RuntimeError(f'Run is already executing: {run_dir}') from None


def active_slurm_submissions(user=None):
    """Query Slurm for active (running/pending/completing) jobs of the current user.

    Returns (active_job_ids, active_commands, slurm_checked). Raises RuntimeError if
    squeue is installed but fails, so clean never deletes active jobs on query errors.
    """
    squeue = shutil.which('squeue')
    if not squeue:
        return set(), set(), False
    owner = user or os.environ.get('USER') or getpass.getuser()
    result = subprocess.run(
        [squeue, '-u', owner, '-h', '-o', '%A|%i|%T|%o'],
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f'Failed to query Slurm via squeue: {detail}')
    active_job_ids = set()
    active_commands = set()
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split('|', 3)
        if len(parts) < 4:
            continue
        array_id, job_id, state, command = (p.strip() for p in parts)
        state_base = state.split()[0].rstrip('+').upper() if state else ''
        if state_base in _TERMINAL_SLURM_STATES:
            continue
        for token in (array_id, job_id, job_id.split('_', 1)[0]):
            if token:
                active_job_ids.add(token)
        if command:
            active_commands.add(command)
            try:
                active_commands.add(str(Path(command).expanduser().resolve()))
            except OSError:
                pass
    return active_job_ids, active_commands, True


def _submission_has_active_lock(sub_dir):
    runs_file = sub_dir / 'runs.json'
    if not runs_file.is_file():
        return False
    try:
        runs = json.loads(runs_file.read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(runs, list):
        return False
    for run_path in runs:
        if not isinstance(run_path, str):
            continue
        lock_path = Path(run_path) / 'work' / 'run.lock'
        if lock_path.exists() and not _is_same_host_dead(lock_path):
            return True
    return False


def _submission_has_logs(sub_dir):
    return any(
        child.is_file() and child.suffix in ('.out', '.err')
        for child in sub_dir.iterdir()
    )


def _submission_mtime_ns(sub_dir):
    newest = sub_dir.stat().st_mtime_ns
    for child in sub_dir.iterdir():
        try:
            newest = max(newest, child.stat().st_mtime_ns)
        except OSError:
            pass
    return newest


def clean_submissions(
    output_path,
    dry_run=False,
    unused_only=False,
    keep_latest=0,
    require_slurm_check=False,
    user=None,
):
    """Remove inactive submission directories under <output_path>/submissions/.

    Preserves any submission referenced by an active Slurm job or an active run.lock.
    Never modifies case result directories under <output_path>/<case>/.
    """
    if isinstance(keep_latest, bool) or not isinstance(keep_latest, int) or keep_latest < 0:
        raise ValueError('keep_latest must be a non-negative integer')
    submissions_root = (
        Path(os.path.expandvars(str(output_path))).expanduser().resolve() / 'submissions'
    )
    report = {
        'submissions_dir': str(submissions_root),
        'dry_run': bool(dry_run),
        'removed': [],
        'kept': [],
    }
    if not submissions_root.is_dir():
        return report

    active_job_ids, active_commands, slurm_checked = active_slurm_submissions(user=user)
    if require_slurm_check and not slurm_checked:
        raise RuntimeError(
            'squeue not found on PATH; run clean on a Slurm login node '
            'to safely verify active Slurm jobs'
        )

    entries = []
    for child in submissions_root.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        entries.append((_submission_mtime_ns(child), child.name, child))
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)

    eligible = []
    for _, _, sub_dir in entries:
        job_script = sub_dir / 'job.sh'
        runs_file = sub_dir / 'runs.json'
        if not job_script.is_file() and not runs_file.is_file():
            report['kept'].append({
                'path': str(sub_dir),
                'name': sub_dir.name,
                'reason': 'unrecognized_directory',
            })
            continue

        is_active_slurm = False
        if job_script.is_file():
            script_candidates = {str(job_script), str(job_script.resolve())}
            if script_candidates & active_commands:
                is_active_slurm = True
        meta_file = sub_dir / 'submission.json'
        if not is_active_slurm and meta_file.is_file():
            try:
                meta = json.loads(meta_file.read_text())
                recorded_id = str(meta.get('slurm_job_id', '')).strip()
                if recorded_id and (
                    recorded_id in active_job_ids
                    or recorded_id.split('_', 1)[0] in active_job_ids
                ):
                    is_active_slurm = True
            except (OSError, ValueError):
                pass
        if is_active_slurm:
            report['kept'].append({
                'path': str(sub_dir),
                'name': sub_dir.name,
                'reason': 'active_slurm_job',
            })
            continue

        if _submission_has_active_lock(sub_dir):
            report['kept'].append({
                'path': str(sub_dir),
                'name': sub_dir.name,
                'reason': 'active_run_lock',
            })
            continue

        has_logs = _submission_has_logs(sub_dir)
        if unused_only and has_logs:
            report['kept'].append({
                'path': str(sub_dir),
                'name': sub_dir.name,
                'reason': 'has_logs',
            })
            continue

        eligible.append((sub_dir, has_logs))

    for index, (sub_dir, has_logs) in enumerate(eligible):
        if index < keep_latest:
            report['kept'].append({
                'path': str(sub_dir),
                'name': sub_dir.name,
                'reason': 'keep_latest',
            })
            continue
        if not dry_run:
            shutil.rmtree(sub_dir)
        report['removed'].append({
            'path': str(sub_dir),
            'name': sub_dir.name,
            'had_logs': has_logs,
        })

    return report
