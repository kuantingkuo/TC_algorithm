"""Compiler-aware, atomic IRT builds outside the source tree."""
import errno
import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import tempfile
from .config import ROOT
from .locking import portable_lock

BINARIES = [
    'irt_objects_release.x',
    'irt_advection_field_release.x',
    'irt_tracks_release.x',
    'irt_trackmask_release.x',
    'irt_tracklinks_release.x',
]

FORTRAN_SOURCES = (
    'irt_parameters.f90',
    'irt_tools.f90',
    'irt_objects_release.f90',
    'irt_advection_field_release.f90',
    'irt_tracks_release.f90',
    'irt_trackmask_release.f90',
    'irt_tracklinks_release_shao.f90',
)


def module_setup(runtime):
    lines = ['set -euo pipefail']
    if runtime.get('load_modules') or runtime.get('module_use') or runtime.get('module_purge'):
        # Prevent Environment Modules / Lmod from invoking an interactive pager
        # or writing banners to stdout where toolchain probes read flags.
        lines.append('export MODULES_PAGER=cat PAGER=cat')
        init = runtime.get('module_init')
        if init:
            lines.append('source ' + shlex.quote(init) + ' >&2')
        lines += [
            'if ! type module >/dev/null 2>&1; then',
            '  if [ -f /etc/profile.d/modules.sh ]; then source /etc/profile.d/modules.sh >&2; fi',
            'fi',
            'type module >/dev/null 2>&1 || { echo "module command unavailable" >&2; exit 1; }',
        ]
        if runtime.get('module_purge'):
            lines.append('module purge >&2')
        if runtime.get('module_use'):
            lines.append('module use ' + shlex.quote(runtime['module_use']) + ' >&2')
        for module in runtime.get('load_modules', []):
            lines.append('module load ' + shlex.quote(module) + ' >&2')
    return '\n'.join(lines) + '\n'


def shell(runtime, command, cwd=None, extra_env=None):
    env = os.environ.copy()
    if not runtime.get('hdf5_file_locking', False):
        env.setdefault('HDF5_USE_FILE_LOCKING', 'FALSE')
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        ['bash', '-c', module_setup(runtime) + command],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        raise RuntimeError(
            f'Fortran environment/command failed:\n{command}\n{result.stdout}\n{result.stderr}'
        )
    return result.stdout.strip()


def ordered_link_flags(*groups):
    """Place all library search paths before libraries, preserving link order."""
    search_paths = []
    libraries = []
    for group in groups:
        tokens = list(group)
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token == '-L' and index + 1 < len(tokens):
                token = '-L' + tokens[index + 1]
                index += 1
            if token.startswith('-L'):
                if token not in search_paths:
                    search_paths.append(token)
            else:
                libraries.append(token)
            index += 1
    return search_paths + libraries


def default_compiler_flags(compiler):
    name = Path(compiler).name
    if name == 'gfortran' or name.endswith('-gfortran'):
        return ['-O2', '-ffree-line-length-none']
    if name in ('ifort', 'ifx'):
        return ['-O2', '-free', '-heap-arrays', '10']
    if name in ('flang', 'flang-new'):
        return ['-O2', '-ffree-form']
    if name in ('nvfortran', 'pgfortran'):
        return ['-O2', '-Mfree']
    if name == 'ftn':
        return ['-O2']
    raise ValueError(f'Set compiler_flags explicitly for {compiler}')


def _probe_compiler_version(runtime, fc):
    last_error = None
    for flag in ('--version', '-V', '-v'):
        try:
            return shell(runtime, shlex.join([fc, flag]))
        except RuntimeError as exc:
            last_error = exc
    raise last_error


def toolchain(runtime):
    fc = runtime.get('compiler')
    if not fc:
        raise ValueError('Set runtime.compiler after checking the target machine')
    nf = runtime.get('nf_config', 'nf-config')
    compiler_path = shell(runtime, 'command -v ' + shlex.quote(fc))
    compiler_version = _probe_compiler_version(runtime, fc)
    nf_info = shell(runtime, shlex.join([nf, '--all']))
    include = shlex.split(shell(runtime, shlex.join([nf, '--fflags'])))
    nf_libraries = shlex.split(shell(runtime, shlex.join([nf, '--flibs'])))

    # Some packaged nf-config files include -lnetcdf but omit NetCDF-C's -L
    # directory. Add nc-config's link flags and move all search paths before
    # the libraries so the linker can resolve both netcdff and netcdf.
    nc = runtime.get('nc_config', 'nc-config')
    try:
        nc_path = shell(runtime, 'command -v ' + shlex.quote(nc))
    except RuntimeError:
        nc_path = None
        nc_info = None
        nc_libraries = []
    else:
        nc_info = shell(runtime, shlex.join([nc, '--all']))
        nc_libraries = shlex.split(shell(runtime, shlex.join([nc, '--libs'])))
    libraries = ordered_link_flags(nf_libraries, nc_libraries)
    flags = runtime.get('compiler_flags')
    if flags is None:
        flags = default_compiler_flags(fc)
    elif isinstance(flags, str):
        flags = shlex.split(flags)
    return dict(
        compiler=fc,
        compiler_path=compiler_path,
        compiler_version=compiler_version,
        flags=flags,
        includes=include,
        libraries=libraries,
        netcdf_fortran=nf_info,
        netcdf_c=nc_info,
        nc_config_path=nc_path,
        platform=platform.platform(),
        machine=platform.machine(),
        modules=runtime.get('load_modules', []),
    )


def binary_roundtrip(directory, runtime, tc):
    """Check the existing direct-access representation against NumPy float32."""
    import numpy as np
    directory = Path(directory)
    (directory / 'io_probe.f90').write_text('''program probe
implicit none
real :: a(3,2)
integer :: n
 a=reshape([1.,2.,3.,4.,5.,6.],shape(a))
 inquire(iolength=n) a
 open(10,file='io_probe.dat',form='unformatted',access='direct',recl=n,status='replace')
 write(10,rec=1) a
 close(10)
end program
''')
    command = [tc['compiler'], *tc['flags'], '-o', 'io_probe.x', 'io_probe.f90']
    shell(runtime, shlex.join(command) + '\n./io_probe.x', directory)
    values = np.fromfile(directory / 'io_probe.dat', dtype=np.float32)
    if not np.array_equal(values, np.arange(1, 7, dtype=np.float32)):
        raise RuntimeError('Fortran direct-access output is not compatible with NumPy float32')


def netcdf_roundtrip(directory, runtime, tc):
    """Verify Fortran NetCDF can read an h5netcdf-written uint8 TC file."""
    import numpy as np
    import xarray as xr
    directory = Path(directory)
    data = np.array([
        [[0, 1, 0, 1], [1, 0, 1, 0], [0, 1, 1, 0]],
        [[1, 1, 0, 0], [0, 0, 1, 1], [1, 0, 0, 1]],
    ], dtype=np.uint8)
    xr.Dataset({'TC': (('time', 'lat', 'lon'), data)}).to_netcdf(
        directory / 'nc_roundtrip.nc', engine='h5netcdf'
    )
    (directory / 'nc_roundtrip.f90').write_text('''program nc_roundtrip
use netcdf
implicit none
integer :: err, ncid, varid
real :: buf(4, 3)
err = nf90_open('nc_roundtrip.nc', NF90_NOWRITE, ncid)
if (err /= nf90_noerr) error stop 1
err = nf90_inq_varid(ncid, 'TC', varid)
if (err /= nf90_noerr) error stop 1
err = nf90_get_var(ncid, varid, buf, start=(/ 1, 1, 2 /), count=(/ 4, 3, 1 /))
if (err /= nf90_noerr) error stop 1
err = nf90_close(ncid)
if (err /= nf90_noerr) error stop 1
if (nint(buf(1, 1)) /= 1 .or. nint(buf(3, 2)) /= 1 .or. nint(buf(4, 3)) /= 1 .or. nint(buf(4, 1)) /= 0) then
  error stop 1
end if
print *, 'netcdf_roundtrip_ok'
end program
''')
    command = shlex.join([
        tc['compiler'], *tc['flags'], *tc['includes'],
        '-o', 'nc_roundtrip.x', 'nc_roundtrip.f90', *tc['libraries'],
    ])
    output = shell(runtime, command + '\n./nc_roundtrip.x', directory)
    if 'netcdf_roundtrip_ok' not in output:
        raise RuntimeError('Fortran NetCDF roundtrip probe did not succeed')


def prepare(params, cfg, case_out_dir):
    from tc_algorithm import write_irt_namelist
    runtime = cfg.get('runtime', {})
    tc = toolchain(runtime)
    source_dir = ROOT / 'tracking' / 'tracking2'
    sources = {
        name: hashlib.sha256((source_dir / name).read_bytes()).hexdigest()
        for name in FORTRAN_SOURCES
    }
    # Normalize numpy scalars before serializing runtime namelist.
    parameters = {k: v.item() if hasattr(v, 'item') else v for k, v in params.items()}
    # Compiled binaries read grid/time parameters at runtime from irt_parameters.nml,
    # so the build cache is shared across all grids and time lengths for a toolchain.
    metadata = dict(
        schema=2,
        toolchain=tc,
        sources=sources,
        builder_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    )
    signature = hashlib.sha256(json.dumps(metadata, sort_keys=True).encode()).hexdigest()
    root = Path(runtime.get('irt_build_cache_root', ROOT / 'tracking' / 'build_cache')).resolve()
    root.mkdir(parents=True, exist_ok=True)
    target = root / signature
    if not ready(target):
        with portable_lock(root / (signature + '.lock'), blocking=True, on_wait=lambda: ready(target)):
            if not ready(target):
                if target.exists():
                    raise RuntimeError(
                        f'Incomplete or corrupted build cache: {target}; inspect/remove it explicitly'
                    )
                temporary = Path(tempfile.mkdtemp(prefix=signature + '.tmp-', dir=root))
                try:
                    for name in sources:
                        shutil.copy2(source_dir / name, temporary / name)
                    binary_roundtrip(temporary, runtime, tc)
                    programs = {
                        BINARIES[0]: ['irt_parameters.f90', 'irt_tools.f90', 'irt_objects_release.f90'],
                        BINARIES[1]: ['irt_parameters.f90', 'irt_advection_field_release.f90'],
                        BINARIES[2]: ['irt_parameters.f90', 'irt_tracks_release.f90'],
                        BINARIES[3]: ['irt_parameters.f90', 'irt_trackmask_release.f90'],
                        BINARIES[4]: ['irt_parameters.f90', 'irt_tracklinks_release_shao.f90'],
                    }
                    logs = []
                    for binary, files in programs.items():
                        command = shlex.join([
                            tc['compiler'], *tc['flags'], *tc['includes'],
                            '-o', binary, *files, *tc['libraries'],
                        ])
                        logs.append(command + '\n' + shell(runtime, command, temporary))
                    (temporary / 'build.log').write_text('\n'.join(logs))
                    metadata['binary_sha256'] = {
                        b: hashlib.sha256((temporary / b).read_bytes()).hexdigest()
                        for b in BINARIES
                    }
                    (temporary / 'build.json').write_text(json.dumps(metadata, indent=2, sort_keys=True))
                    try:
                        temporary.rename(target)
                    except OSError as exc:
                        if exc.errno in (errno.ENOTEMPTY, errno.EEXIST) and ready(target):
                            shutil.rmtree(temporary)
                        else:
                            raise
                except BaseException:
                    if temporary.exists():
                        shutil.rmtree(temporary)
                    raise
    out = Path(case_out_dir)
    out.mkdir(parents=True, exist_ok=True)
    write_irt_namelist(out / 'irt_parameters.nml', parameters)
    (out / '.irt_build_dir').write_text(str(target) + '\n')
    (out / '.irt_grid_signature').write_text(signature + '\n')
    return str(target)


def ready(path):
    path = Path(path)
    if not (path / 'build.json').is_file():
        return False
    metadata = json.loads((path / 'build.json').read_text())
    return all(
        (path / b).is_file()
        and os.access(path / b, os.X_OK)
        and hashlib.sha256((path / b).read_bytes()).hexdigest() == metadata.get('binary_sha256', {}).get(b)
        for b in BINARIES
    )
