! needs the sorted output and the objects mask file as input
! generate sorted output with:
! > LC_ALL=C sort -n -k2 irt_tracks_nohead_output.txt > irt_tracks_sorted.txt
! writes out a mask file with track id's

PROGRAM irt_trackmask

USE, INTRINSIC :: ISO_FORTRAN_ENV, ONLY: ERROR_UNIT
USE irt_parameters, ONLY: domainsize_x, domainsize_y, time_steps, load_irt_parameters

IMPLICIT NONE
INTEGER              :: ii, ij, it, lrec, max_cell_id, cid
INTEGER              :: time_step_event
INTEGER, ALLOCATABLE :: track_id(:)
INTEGER, ALLOCATABLE :: cell_id(:)
INTEGER, ALLOCATABLE :: cell_age1(:)
INTEGER, ALLOCATABLE :: cell_age2(:)
INTEGER, ALLOCATABLE :: status_beginning(:)
INTEGER, ALLOCATABLE :: status_end(:)
INTEGER, ALLOCATABLE :: track_length(:)
INTEGER, ALLOCATABLE :: cell_timestep(:)
REAL, ALLOCATABLE    :: in_field(:,:)
REAL, ALLOCATABLE    :: out_field(:,:)
INTEGER              :: readline(9), ind, read_status
LOGICAL              :: track_row_available

CHARACTER (len=90), PARAMETER   :: input_filename1 = "irt_objects_mask.dat"
CHARACTER (len=90), PARAMETER   :: input_filename2 = "irt_tracks_sorted.txt"
CHARACTER (len=90), PARAMETER   :: output_filename = "irt_tracks_mask.dat"

CALL load_irt_parameters()

ALLOCATE(in_field(domainsize_x, domainsize_y))
ALLOCATE(out_field(domainsize_x, domainsize_y))

INQUIRE(IOLENGTH=lrec) in_field
OPEN(10, FILE=TRIM(input_filename1), FORM='unformatted', ACTION='read', ACCESS='direct', RECL=lrec)
OPEN(20, FILE=TRIM(input_filename2), FORM='formatted', ACTION='read')
OPEN(30, FILE=TRIM(output_filename), FORM='unformatted', ACTION='write', ACCESS='direct', RECL=lrec)

! Pre-scan sorted track table to size per-timestep cell_id lookup dynamically.
max_cell_id = 1
DO
  READ(20, *, IOSTAT=read_status) readline(1:9)
  IF (read_status > 0) THEN
    WRITE(ERROR_UNIT, '(A)') 'ERROR: failed to read irt_tracks_sorted.txt'
    ERROR STOP 1
  ENDIF
  IF (read_status < 0) EXIT
  IF (readline(5) > max_cell_id) max_cell_id = readline(5)
ENDDO
REWIND(20)

ALLOCATE(track_id(max_cell_id))
ALLOCATE(cell_id(max_cell_id))
ALLOCATE(cell_age1(max_cell_id))
ALLOCATE(cell_age2(max_cell_id))
ALLOCATE(status_beginning(max_cell_id))
ALLOCATE(status_end(max_cell_id))
ALLOCATE(track_length(max_cell_id))
ALLOCATE(cell_timestep(max_cell_id))

! read the first line in sorted
READ(20, *, IOSTAT=read_status) readline(1:9)
IF (read_status > 0) THEN
  WRITE(ERROR_UNIT, '(A)') 'ERROR: failed to read irt_tracks_sorted.txt'
  ERROR STOP 1
ENDIF
! An EOF read leaves readline unchanged, so track its validity separately.
track_row_available = (read_status == 0)

track_id(:) = -2

DO it = 1, time_steps
  PRINT *, 'timestep: ', it
  READ(10, REC=it) in_field(:,:)

  ! reset and create the ID1 table for all variables,
  ! and the last readline is the first row in the next timestep
  DO
    IF (.NOT. track_row_available) EXIT
    IF (readline(2) > it) EXIT
    ind = readline(5)
    IF (ind < 1 .OR. ind > max_cell_id) THEN
      WRITE(ERROR_UNIT, '(A,I0)') 'ERROR: cell_id out of range in irt_tracks_sorted.txt: ', ind
      ERROR STOP 1
    ENDIF
    track_id(ind) = readline(1)
    time_step_event = readline(2)
    cell_age1(ind) = readline(3)
    cell_age2(ind) = readline(4)
    cell_id(ind)   = readline(5)
    status_beginning(ind) = readline(6)
    status_end(ind)       = readline(7)
    track_length(ind)     = readline(8)
    cell_timestep(ind)    = readline(9)
    READ(20, *, IOSTAT=read_status) readline(1:9)
    IF (read_status > 0) THEN
      WRITE(ERROR_UNIT, '(A)') 'ERROR: failed to read irt_tracks_sorted.txt'
      ERROR STOP 1
    ENDIF
    track_row_available = (read_status == 0)
  ENDDO

  ! remap the data to the out field
  out_field = 0.
  DO ij = 1, domainsize_y
    DO ii = 1, domainsize_x
      IF (in_field(ii, ij) > 0.) THEN
        cid = NINT(in_field(ii, ij))
        IF (cid >= 1 .AND. cid <= max_cell_id) THEN
          out_field(ii, ij) = track_id(cid)
        ELSE
          out_field(ii, ij) = -2.
        ENDIF
      ELSE IF (in_field(ii, ij) < 0.) THEN
        out_field(ii, ij) = -1.
      ENDIF
    ENDDO
  ENDDO

  ! write trackmask
  WRITE(30, REC=it) out_field(:,:)

  ! create new table for the next timestep
  track_id(:) = -2
  cell_age1(:) = -2
  cell_age2(:) = -2
  status_beginning(:) = -2
  status_end(:)       = -2
  track_length(:)     = -2
  cell_timestep(:)    = -2

  IF (track_row_available) THEN
    ind = readline(5)
    IF (ind < 1 .OR. ind > max_cell_id) THEN
      WRITE(ERROR_UNIT, '(A,I0)') 'ERROR: cell_id out of range in irt_tracks_sorted.txt: ', ind
      ERROR STOP 1
    ENDIF
    track_id(ind) = readline(1)
    time_step_event = readline(2)
    cell_age1(ind) = readline(3)
    cell_age2(ind) = readline(4)
    cell_id(ind)   = readline(5)
    status_beginning(ind) = readline(6)
    status_end(ind)       = readline(7)
    track_length(ind)     = readline(8)
    cell_timestep(ind)    = readline(9)
  ENDIF
ENDDO

CLOSE(10)
CLOSE(20)
CLOSE(30)

END PROGRAM irt_trackmask
