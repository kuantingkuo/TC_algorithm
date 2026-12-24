PROGRAM irt_trackslink
USE, INTRINSIC :: ISO_FORTRAN_ENV, ONLY: ERROR_UNIT
USE irt_parameters, ONLY: n_fields, load_irt_parameters

IMPLICIT NONE

INTEGER             :: j, ios, max_id2, max_track_id, link_id
INTEGER             :: trackID, status_beginning, status_end, cell_timestep, &
                       ID1, ID2, age1, age2, xfirst, xlast, yfirst, ylast, &
                       lfl, slfl, lbl, slbl
REAL                :: area, center_of_mass_x, center_of_mass_y, &
                       velocity_x, velocity_y, field_mmm(3*(n_fields+1))
INTEGER             :: first_timestep, track_length

INTEGER, ALLOCATABLE :: ID2toTrackID(:)
INTEGER, ALLOCATABLE :: TracksFBID2(:,:)

INTEGER             :: parent_track1, parent_track2
INTEGER             :: child_track1, child_track2

CHARACTER (len=90), PARAMETER :: input_filename2 = "irt_tracks_output.txt"
CHARACTER (len=90), PARAMETER :: output_filename = "irt_tracklinks_output.txt"

CALL load_irt_parameters()

PRINT *, SIZE(field_mmm)

! Pre-scan to size lookup tables dynamically (eliminates 2 GB static BSS buffer).
max_id2 = 1
max_track_id = 1
OPEN(20, FILE=TRIM(input_filename2), FORM='formatted', ACTION='read')
DO
  READ(20, *, IOSTAT=ios)
  IF (ios < 0) EXIT
  IF (ios > 0) THEN
    WRITE(ERROR_UNIT, '(A)') 'ERROR: failed reading track separator in irt_tracks_output.txt'
    ERROR STOP 1
  ENDIF
  READ(20, *, IOSTAT=ios) trackID, first_timestep, track_length, &
                          status_beginning, status_end
  IF (ios /= 0) THEN
    WRITE(ERROR_UNIT, '(A)') 'ERROR: failed reading track header in irt_tracks_output.txt'
    ERROR STOP 1
  ENDIF
  IF (trackID > max_track_id) max_track_id = trackID
  DO j = 1, track_length
    READ(20, *, IOSTAT=ios) trackID, cell_timestep, &
               ID1, ID2, age1, age2, area, field_mmm, &
               xfirst, xlast, yfirst, ylast, center_of_mass_x, center_of_mass_y, &
               velocity_x, velocity_y, lfl, slfl, lbl, slbl
    IF (ios /= 0) THEN
      WRITE(ERROR_UNIT, '(A)') 'ERROR: failed reading track body in irt_tracks_output.txt'
      ERROR STOP 1
    ENDIF
    IF (ID2 > max_id2) max_id2 = ID2
  ENDDO
ENDDO
REWIND(20)

ALLOCATE(ID2toTrackID(max_id2))
ALLOCATE(TracksFBID2(max_track_id, 4))
ID2toTrackID = 0
TracksFBID2 = 0

! Create ID2 to trackID table
DO
  READ(20, *, END=999)
  READ(20, *) trackID, first_timestep, track_length, &
              status_beginning, status_end
  IF (trackID < 1 .OR. trackID > max_track_id) THEN
    WRITE(ERROR_UNIT, '(A,I0)') 'ERROR: trackID out of bounds: ', trackID
    ERROR STOP 1
  ENDIF
  DO j = 1, track_length
    READ(20, *) trackID, cell_timestep, &
               ID1, ID2, age1, age2, area, field_mmm, &
               xfirst, xlast, yfirst, ylast, center_of_mass_x, center_of_mass_y, &
               velocity_x, velocity_y, lfl, slfl, lbl, slbl
    IF (ID2 < 1 .OR. ID2 > max_id2) THEN
      WRITE(ERROR_UNIT, '(A,I0)') 'ERROR: ID2 out of bounds: ', ID2
      ERROR STOP 1
    ENDIF
    IF (j == 1) TracksFBID2(trackID, 3:4) = (/ lbl, slbl /)
    ID2toTrackID(ID2) = trackID
  ENDDO
  TracksFBID2(trackID, 1:2) = (/ lfl, slfl /)
ENDDO
999 CONTINUE
CLOSE(20)

! Read and output trackslink_output
OPEN(20, FILE=TRIM(input_filename2), FORM='formatted', ACTION='read')
OPEN(30, FILE=TRIM(output_filename), FORM='formatted', ACTION='write', RECL=4096)
DO
  parent_track1 = 0
  parent_track2 = 0
  child_track1 = 0
  child_track2 = 0
  READ(20, *, END=888)
  READ(20, *) trackID, first_timestep, track_length, &
              status_beginning, status_end

  link_id = TracksFBID2(trackID, 3)
  IF (link_id > 0 .AND. link_id <= max_id2) parent_track1 = ID2toTrackID(link_id)
  link_id = TracksFBID2(trackID, 4)
  IF (link_id > 0 .AND. link_id <= max_id2) parent_track2 = ID2toTrackID(link_id)
  link_id = TracksFBID2(trackID, 1)
  IF (link_id > 0 .AND. link_id <= max_id2) child_track1 = ID2toTrackID(link_id)
  link_id = TracksFBID2(trackID, 2)
  IF (link_id > 0 .AND. link_id <= max_id2) child_track2 = ID2toTrackID(link_id)

  IF (TracksFBID2(trackID, 3) == -1) parent_track1 = -1
  IF (TracksFBID2(trackID, 4) == -1) parent_track2 = -1
  IF (TracksFBID2(trackID, 1) == -1) child_track1  = -1
  IF (TracksFBID2(trackID, 2) == -1) child_track2  = -1

  WRITE(30, *) '*'
  WRITE(30, *) trackID, first_timestep, track_length, &
               status_beginning, status_end, &
               parent_track1, parent_track2, &
               child_track1, child_track2

  IF (status_beginning == 0 .AND. parent_track1 /= 0) THEN
    WRITE(ERROR_UNIT, '(A)') 'ERROR: inconsistent track link (status_beginning=0 with parent_track1/=0)'
    WRITE(ERROR_UNIT, *) status_beginning, parent_track1, TracksFBID2(trackID, :)
    ERROR STOP 1
  ENDIF

  DO j = 1, track_length
    READ(20, *) trackID, cell_timestep, &
               ID1, ID2, age1, age2, area, field_mmm, &
               xfirst, xlast, yfirst, ylast, center_of_mass_x, center_of_mass_y, &
               velocity_x, velocity_y, lfl, slfl, lbl, slbl
    WRITE(30, *) trackID, cell_timestep, &
               ID1, ID2, age1, age2, area, field_mmm, &
               xfirst, xlast, yfirst, ylast, center_of_mass_x, center_of_mass_y, &
               velocity_x, velocity_y, lfl, slfl, lbl, slbl
  ENDDO
ENDDO
888 CONTINUE
CLOSE(20)
CLOSE(30)

END PROGRAM irt_trackslink
