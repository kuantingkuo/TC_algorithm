# TC algorithm

Detect tropical cyclone candidates, construct IRT objects and tracks, and filter
tracks to produce TC counts and lifetime statistics. The detection method originates
from Section 2.3 of [Kuo et al. (2023)](https://doi.org/10.1029/2022EA002681), and
tracking is adapted from [Iterative Rain Cell Tracking](https://github.com/christophermoseley/iterative_raincell_tracking).

Both global regular-grid CESM hybrid-level (`cesm_hybrid`, default) and
pressure-level (`pressure_levels`) inputs are supported, running locally or via Slurm.

## Quick start (step by step)

### 1. Install the Python environment

Create the `forge` conda environment from [envs/environment.yaml](envs/environment.yaml)
(or update an existing `forge` environment):

```bash
conda env create -f envs/environment.yaml
# Or update an existing environment:
# conda env update -n forge -f envs/environment.yaml
```

> Make sure a Fortran compiler (`gfortran` / `ifort` / `ifx`) and matching
> NetCDF-Fortran (`nf-config`) are available—either via HPC modules or by
> installing `gfortran` and `netcdf-fortran` from `conda-forge`.

### 2. Create your local configuration

Copy [configs/user.example.yaml](configs/user.example.yaml) to gitignored
`config.local.yaml` and fill in your paths, compiler/modules, and (for HPC)
Slurm settings:

```bash
cp configs/user.example.yaml config.local.yaml
```

Minimal example (`config.local.yaml`):

```yaml
case_path: /path/to/archive              # expects <case_path>/<case>/atm/hist/<case>.cam.h1.*.nc
output_path: /path/to/TC_output
cases:
  - MyCaseName

runtime:
  env_manager: conda
  env_name: forge
  # env_executable: /path/to/miniconda/bin/conda   # recommended on Slurm compute nodes
  cpus: 16
  compiler: gfortran                      # or ifort / ifx
  # module_purge: true
  # load_modules: [your-compiler-module, netcdf-fortran]

scheduler:
  backend: local                          # change to slurm for HPC batch jobs
  # account: YOUR_ACCOUNT
  # partition: YOUR_PARTITION
  # time: '02:00:00'
  # memory: 64G
```

### 3. Verify environment and input files

```bash
./run.sh doctor          # checks Python packages, Fortran/NetCDF link + roundtrip, writable paths
./run.sh inspect-input   # checks input files, grid, variables, units, and 1-hour continuity
```

### 4. Run the workflow

- **Local execution** (`scheduler.backend: local`):
  ```bash
  ./run.sh run
  ```
- **Slurm execution** (`scheduler.backend: slurm`):
  ```bash
  # Option A: generate job.sh first, inspect it, then submit manually
  ./run.sh prepare
  sbatch /path/to/output/submissions/<id>/job.sh

  # Option B: prepare and submit in one step (auto-removes the submission dir if sbatch fails)
  ./run.sh run --submit
  ```
- **Combining site + experiment + user configs** (note: `--site <name>` does not
  auto-load `config.local.yaml`, so pass `--user-config` explicitly):
  ```bash
  ./run.sh prepare --site forerunner1 \
    --experiment configs/experiments/taiesm_talim_f1.yaml \
    --user-config /path/to/my-user.yaml
  ```

### 5. Resume runs or clean old submissions

```bash
./run.sh execute --run /path/to/output/<case>   # resume an interrupted run from completed stages
./run.sh clean --dry-run                        # preview inactive output_path/submissions/* dirs
./run.sh clean --unused-only                    # delete only submissions without .out/.err logs
./run.sh clean                                  # delete all inactive submissions (keeps active jobs & all case results)
```

Use `--unique` or `--run-id <name>` with `prepare` / `run` to keep multiple runs
for the same case side by side.

## Command reference

Run `./run.sh --help` for an overview, or `./run.sh <command> --help` for all
flags of a subcommand:

| Command | Purpose |
| :--- | :--- |
| `./run.sh doctor` | Check Python imports, Fortran compiler & NetCDF-Fortran roundtrip, and writable paths |
| `./run.sh inspect-input` | Validate input files, grid geometry, variable units, and continuous time sampling |
| `./run.sh prepare` | Freeze config/input manifest and generate `job.sh` without running |
| `./run.sh run [--submit]` | Prepare and run locally, or submit to Slurm (`--submit`) |
| `./run.sh execute --run <dir>` | Execute or resume a frozen prepared run directory |
| `./run.sh clean [--dry-run]` | Remove inactive `output_path/submissions/*` dirs (never touches active jobs or case outputs) |

`./run.sh` isolates Python from inherited HPC `PYTHONPATH` / `PYTHONHOME` and
auto-detects `conda`, `mamba`, `micromamba`, or `python3`. Override the launcher
explicitly with `TC_PYTHON`, `TC_ENV_MANAGER`, `TC_ENV_EXE`, `TC_ENV_NAME`, or
`TC_ENV_PREFIX`.

## Outputs

Results are written directly under `output_path/<case>/[<initialization>/][<run_id>/]`:

- `<case>.TC.nc`: intermediate detection features and candidate mask.
- `irt_objects_*`, `irt_tracks_*`, `irt_tracklinks_output.txt`: IRT objects and tracks.
- `irt_parameters.nml`: runtime Fortran namelist used for tracking.
- `TC.nc`: final lifetime-filtered TC IDs.
- `TC.txt`: total TC count and mean lifetime.
- `work/`: frozen configuration, input manifest/report, run metadata, and stage receipts.
- `logs/`: per-stage logs (`build`, `detect`, `track`, `lifetime`).

Intermediate `preproc` and `tracking` directories are removed automatically after
successful completion.

## Pipeline & methodology notes

The pipeline runs four stages: `build` (isolated, toolchain-cached Fortran build
shared across grids/time lengths via runtime `irt_parameters.nml`), `detect`
(time-parallel feature computation), `track` (sequential IRT object/track
construction), and `lifetime` (duration and SST/TS filtering).

Detection neighbourhoods are radial rather than rectangular latitude/longitude
boxes. The historical 3°, 5°, and 7° full widths use one approximate tropical
conversion of 110 km per degree for both coordinates, giving great-circle
diameters of about 330, 550, and 770 km at a representative latitude of 15°.

See [docs/PORTABILITY.md](docs/PORTABILITY.md) for configuration precedence,
HPC deployment, Slurm arrays, `$SLURM_TMPDIR`, `pressure_levels` datasets, and
resume behavior.

## Validation

```bash
conda run -n forge python -m pytest -q tests
```

Set `TC_FORTRAN_TEST_CONFIG=/path/to/config.local.yaml` to also run the
real-compiler Fortran integration tests. Consult [docs/VALIDATION.md](docs/VALIDATION.md)
for historical regression evidence.

## References

- Kuo, K., C. Wu, and W. Chen (2023), Effects of the Horizontal Scales of the
  Cloud-Resolving Model on Tropical Cyclones in the Superparameterized Community
  Atmosphere Model. *Earth and Space Science*, 10,
  [doi:10.1029/2022EA002681](https://doi.org/10.1029/2022EA002681).
- Moseley, C., O. Henneberg, and J. O. Haerter (2019), A Statistical Model for
  Isolated Convective Precipitation Events. *JAMES*, 11, 360–375,
  [doi:10.1029/2018MS001383](https://doi.org/10.1029/2018MS001383).
- Oouchi, K., et al. (2006), Tropical Cyclone Climatology in a Global-Warming Climate
  as Simulated in a 20 km-Mesh Global Atmospheric Model. *JMSJ*, 84, 259–276,
  [doi:10.2151/jmsj.84.259](https://doi.org/10.2151/jmsj.84.259).
