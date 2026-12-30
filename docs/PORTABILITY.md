# Portable execution and deployment

The workflow supports global regular latitude/longitude grids with either
`cesm_hybrid` (CESM/CAM hybrid levels) or `pressure_levels` (e.g. ERA5/CMIP6
pressure-level files) adapters. It does not silently regrid, fill missing data,
or convert units.

## Configuration

The merge order is built-in defaults, `--config` (`config.yaml` by default),
`--site` (`local` by default), optional gitignored `config.local.yaml` (only
for default local invocations without `--config`/`CONFIG_FILE`/`--user-config`),
`--dataset`, `--experiment`, `--user-config`, then CLI overrides.

- Tracked `config.yaml` contains machine-neutral defaults only.
- Put personal paths, compiler modules, and accounts in gitignored `config.local.yaml`
  or a `--user-config` file (see `configs/user.example.yaml`).
- Site profiles (`configs/sites/forerunner1.yaml`, `configs/sites/taiwania3.yaml`)
  contain machine/scheduler settings only; experiment definitions live under
  `configs/experiments/` (e.g. `taiesm_talim_f1.yaml`).

Environment variables (`$VAR`, `${VAR}`) and `~` are expanded in paths. For
`runtime.scratch_root`, compute-node variables such as `$SLURM_TMPDIR` that are
unset on login nodes are preserved at preparation time and expanded at execution
time on the compute node.

## Python launcher and environment isolation

`run.sh` unsets `PYTHONHOME`, sets `PYTHONNOUSERSITE=1`, and sets `PYTHONPATH`
to the repository root. It selects Python in this order:

1. `TC_PYTHON=/abs/path/to/python`
2. `TC_ENV_MANAGER` (`conda`, `mamba`, `micromamba`, `none`) with optional
   `TC_ENV_EXE`, `TC_ENV_NAME`, or `TC_ENV_PREFIX`
3. Auto-detection: `conda` -> `mamba` -> `micromamba` -> `python3` -> `python`

In `runtime`, `env_manager` supports `conda`, `mamba`, `micromamba` (with either
`env_name` or `env_prefix`), or `none` (requiring explicit `python_executable`).
`doctor` checks imports inside the configured target `runtime` Python, compiles
and runs a Fortran direct-access binary roundtrip probe, and verifies that
Fortran `nf90_open`/`nf90_get_var` can read an `h5netcdf`-written file.

## Input layouts and adapters

- `dataset.adapter: cesm_hybrid` (default): requires `U`, `V`, `PS`, `hyam`,
  `hybm`, `P0`, plus `T`, `Q`, `Z3` only when `PSL` is absent.
- `dataset.adapter: pressure_levels`: requires `U`, `V`, `PS`, `PSL` with
  ascending pressure `lev` (in `hPa`/`mb` or `Pa`) bracketing 300 and 850 hPa
  (or `U850`/`V850` provided).
- `dataset.allow_descending_lat: true`: flips descending latitude grids (e.g.
  `+90 -> -90`) to ascending on load for both atmosphere and SST.
- `dataset.expected_interval_hours`: defaults to `1`. Setting e.g. `6` validates
  6-hourly sampling and scales `min_lifetime_hours` (default `36`) to 6 steps.
- `dataset.first_files`: limits sorted file matches to the first N files.

## Fortran builds, dynamic memory, and locking

All five IRT Fortran binaries allocate grid, cell, track, and link arrays
dynamically (`ALLOCATABLE`) and read `domainsize_x`, `domainsize_y`,
`time_steps`, `lat_first`, `lat_inc`, `lon_inc`, and `lpole` at runtime from
`irt_parameters.nml`. As a result:

- Compiled binaries are cached per `(sources, compiler, flags, NetCDF, platform)`
  and reused across different grids and time lengths without recompiling.
- Default compiler flags use `-O2` (no `-mcmodel=large` required), supporting
  `gfortran`, `ifort`, `ifx`, `flang`, `flang-new`, `nvfortran`, and `ftn` on
  both x86_64 and ARM64/macOS.
- All Fortran I/O and bounds errors terminate with `ERROR STOP 1` (non-zero exit).
- Build cache and run locks use atomic `O_CREAT | O_EXCL` lockfiles
  (`tcflow/locking.py`), avoiding `fcntl.flock` issues on Lustre/GPFS/NFSv3.
- `runtime.hdf5_file_locking` defaults to `false` (`HDF5_USE_FILE_LOCKING=FALSE`)
  to prevent multi-worker HDF5 read lock errors on shared HPC filesystems.

## Run layout and Slurm options

Each run writes directly into `output/<case>/[<initialization>/][<run_id>/]`:

```text
output/<case>/[<initialization>/][<run_id>/]
  <case>.TC.nc
  irt_parameters.nml
  irt_objects_mask.dat
  irt_objects_output.txt
  irt_tracks_mask.dat
  irt_tracks_output.txt
  irt_tracklinks_output.txt
  irt_tracks_mask.ctl
  TC.nc
  TC.txt
  logs/{build,detect,track,lifetime}.log
  work/
    resolved_config.yaml
    input_manifest.json
    input_report.json
    run_metadata.json
    *.done.json
```

Re-running `prepare` into the same directory clears stale `work/*.done.json`
receipts and local `work/preproc/` artifacts. Use `--unique` or `--run-id` to
keep separate runs. Intermediate `preproc` and `tracking` directories are
removed automatically after successful completion. Failed `run --submit`
invocations automatically remove their newly created `submissions/<uuid>/`
directory; to prune older inactive submission directories (while skipping any
running/pending Slurm jobs and active `work/run.lock` files), run
`bash run.sh clean` (`--dry-run`, `--unused-only`, `--keep-latest N`).

Slurm options in `scheduler`:
- `require_account: false` / `require_partition: false` (or `account: auto` /
  `partition: auto`) allow omitting `--account` / `--partition` on clusters that
  use defaults.
- `memory: null` omits `#SBATCH --mem`.
- `extra_sbatch: [...]` appends arbitrary `#SBATCH` directives (e.g.
  `--exclusive`, `--constraint=avx512`, `--mem-per-cpu=4G`).

## Official cluster references

- [Forerunner 1 manual](https://man.twcc.ai/@f1-manual/manual)
- [Taiwania 3 manual](https://man.twcc.ai/@twnia3/rJM5qk3Aw)
