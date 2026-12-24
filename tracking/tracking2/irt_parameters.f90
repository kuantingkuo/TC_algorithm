MODULE irt_parameters
USE, INTRINSIC :: ISO_FORTRAN_ENV, ONLY: ERROR_UNIT
IMPLICIT NONE

! Runtime-configurable grid and time parameters (overridden by irt_parameters.nml)
INTEGER :: domainsize_x = 288
INTEGER :: domainsize_y = 192

LOGICAL, PARAMETER    :: llonlatgrid = .TRUE.
REAL, PARAMETER       :: unit_area = 10000. ! in 1degx1deg -> about 10000.km2
! only used if llonlatgrid=.TRUE., otherwise set to arbitrary value:
REAL    :: lat_first = -90.0000000
REAL    :: lat_inc = 0.942408377
REAL    :: lon_inc = 1.2500000

LOGICAL, PARAMETER    :: lperiodic_x = .TRUE.
LOGICAL, PARAMETER    :: lperiodic_y = .FALSE.
LOGICAL :: lpole = .TRUE.

INTEGER, PARAMETER    :: n_fields = 0   ! number of additional averaging

! bins of coarse velocity field
INTEGER :: time_steps = 241
INTEGER, PARAMETER    :: nt_bins = 24         ! 24 hours
INTEGER, PARAMETER    :: nx_bins = 1
INTEGER, PARAMETER    :: ny_bins = 1

REAL, PARAMETER       :: threshold = 0.5          ! for intensity
REAL, PARAMETER       :: minimum_size = 1.       ! events smaller than that will be sorted out

REAL, PARAMETER       :: termination_sensitivity=1.     ! Choose value between 0.0 and 1.0

REAL, PARAMETER       :: max_velocity = 10.   ! adjust accordingly
                                              ! velocities>max_velocity will be ignored to remove outliers
! define a minimal number of cells required for a coarse grained coordinate to be evaluated
! if there are less, missing value will be assigned to that coarse cell
INTEGER, PARAMETER    :: min_cells = 1

INTEGER :: max_no_of_cells = 500000   ! optional runtime hint; arrays are dynamically allocated
INTEGER :: max_no_of_tracks = 100000  ! optional runtime hint; arrays are dynamically allocated
INTEGER :: max_length_of_track = 3000 ! optional runtime hint; arrays are dynamically allocated

REAL, PARAMETER       :: miss=-9.99e8           ! value<miss ==> missing_value

CONTAINS

SUBROUTINE load_irt_parameters(filename)
  CHARACTER(len=*), INTENT(IN), OPTIONAL :: filename
  CHARACTER(len=256) :: nml_file
  LOGICAL :: exists
  INTEGER :: unit_no, ios

  NAMELIST /irt_params/ domainsize_x, domainsize_y, time_steps, &
                        lat_first, lat_inc, lon_inc, lpole, &
                        max_no_of_cells, max_no_of_tracks, max_length_of_track

  IF (PRESENT(filename)) THEN
    nml_file = filename
  ELSE
    nml_file = 'irt_parameters.nml'
  ENDIF

  INQUIRE(FILE=TRIM(nml_file), EXIST=exists)
  IF (exists) THEN
    OPEN(NEWUNIT=unit_no, FILE=TRIM(nml_file), STATUS='old', ACTION='read', IOSTAT=ios)
    IF (ios /= 0) THEN
      WRITE(ERROR_UNIT, '(A,A,A,I0)') 'ERROR: failed to open namelist ', TRIM(nml_file), ' (iostat=', ios, ')'
      ERROR STOP 1
    ENDIF
    READ(unit_no, NML=irt_params, IOSTAT=ios)
    IF (ios /= 0) THEN
      CLOSE(unit_no)
      WRITE(ERROR_UNIT, '(A,A,A,I0)') 'ERROR: failed to read &irt_params from ', TRIM(nml_file), ' (iostat=', ios, ')'
      ERROR STOP 1
    ENDIF
    CLOSE(unit_no)
  ENDIF

  IF (domainsize_x <= 0 .OR. domainsize_y <= 0 .OR. time_steps <= 0 .OR. &
      lat_inc <= 0.0 .OR. lon_inc <= 0.0) THEN
    WRITE(ERROR_UNIT, '(A)') 'ERROR: invalid grid/time parameters in irt_parameters'
    ERROR STOP 1
  ENDIF
END SUBROUTINE load_irt_parameters

END MODULE irt_parameters
