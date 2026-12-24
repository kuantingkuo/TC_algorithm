# TC algorithm

Detect tropical cyclone candidates, construct IRT objects and tracks, and filter
tracks to produce TC counts and lifetime statistics. The detection method originates
from Section 2.3 of [Kuo et al. (2023)](https://doi.org/10.1029/2022EA002681).
Tracking is adapted from [Iterative Rain Cell Tracking](https://github.com/christophermoseley/iterative_raincell_tracking).

The portable workflow runs the same scientific functions locally or in Slurm jobs.
Machine configuration, input layout, experiment settings, and user overrides are
kept separate. Both CESM hybrid-coordinate (`cesm_hybrid`) and pressure-level
(`pressure_levels`) global regular-grid inputs are supported.

## Quick start

Install dependencies from [environment.yaml](envs/environment.yaml) (or install
the package into an existing environment with `pip install -e .`). Machine-specific
paths, compiler modules, and accounts belong in a gitignored `config.local.yaml`
or `--user-config` file rather than tracked repository files.

```bash
# Validate the actual environment (including Python->Fortran NetCDF roundtrip) and inputs.
bash run.sh doctor
bash run.sh inspect-input

# Generate a job script without running the experiment.
bash run.sh prepare

# Execute locally.
bash run.sh run

# Configure an HPC target (site + experiment + user allocation/paths) and generate a Slurm script.
bash run.sh prepare --site forerunner1 \
  --experiment configs/experiments/taiesm_talim_f1.yaml \
  --user-config /path/to/my-f1.yaml
# Submit the job.sh path printed by the command.
```

`run.sh` isolates Python from `PYTHONPATH` and `PYTHONHOME` inherited from HPC
module stacks and auto-detects `conda`, `mamba`, `micromamba`, or `python3`. You
can override the launcher explicitly with `TC_PYTHON`, `TC_ENV_MANAGER`,
`TC_ENV_EXE`, `TC_ENV_NAME`, or `TC_ENV_PREFIX`.

The pipeline performs input validation, an isolated Fortran build (cached per
toolchain and shared across grids/time lengths via runtime `irt_parameters.nml`),
time-parallel detection, sequential object/track construction, then lifetime/SST
filtering. Intermediate `preproc` and `tracking` directories are cleaned up
automatically after successful completion.

Detection neighbourhoods are radial rather than rectangular latitude/longitude
boxes. The historical 3°, 5° and 7° full widths use one approximate tropical
conversion of 110 km per degree for both coordinates, giving great-circle
diameters of about 330, 550 and 770 km at a representative latitude of 15°.

Results are written directly under
`output_path/<case>/[<initialization>/][<run_id>/]`:

- `<case>.TC.nc`: intermediate detection features and candidate mask.
- `irt_objects_*`, `irt_tracks_*`, `irt_tracklinks_output.txt`: IRT objects and tracks.
- `irt_parameters.nml`: runtime Fortran namelist used for tracking.
- `TC.nc`: final lifetime-filtered TC IDs.
- `TC.txt`: total TC count and mean lifetime.
- `work/`: frozen configuration, input manifest/report, run metadata, and stage receipts.
- `logs/`: per-stage logs (`build`, `detect`, `track`, `lifetime`).

Resume a prepared run with `bash run.sh execute --run /path/to/run`. Use
`--unique` or `--run-id <name>` to keep multiple runs for the same case side by side.

See [docs/PORTABILITY.md](docs/PORTABILITY.md) for configuration precedence,
HPC deployment, Slurm arrays, `$SLURM_TMPDIR`, `pressure_levels` datasets, and
resume behavior.

## Validation

```bash
python -m pytest -q tests
```

Set `TC_FORTRAN_TEST_CONFIG=/path/to/local-compiler.yaml` to also run the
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
