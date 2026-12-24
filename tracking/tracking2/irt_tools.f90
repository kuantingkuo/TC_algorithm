MODULE irt_tools
USE, INTRINSIC :: ISO_FORTRAN_ENV, ONLY: ERROR_UNIT
USE netcdf
USE irt_parameters, ONLY: domainsize_x, domainsize_y, time_steps
IMPLICIT NONE

CONTAINS

SUBROUTINE check_nc_err(err, context)
  INTEGER, INTENT(IN) :: err
  CHARACTER(len=*), INTENT(IN) :: context
  IF (err /= nf90_noerr) THEN
    WRITE(ERROR_UNIT, '(A,A,A,A)') 'ERROR: NetCDF ', TRIM(context), ': ', TRIM(nf90_strerror(err))
    ERROR STOP 1
  ENDIF
END SUBROUTINE check_nc_err

SUBROUTINE open_nc_input(fname, varname, ncid, varid)
  CHARACTER(*), INTENT(IN) :: fname
  CHARACTER(*), INTENT(IN) :: varname
  INTEGER, INTENT(OUT)     :: ncid, varid
  INTEGER                  :: err

  err = nf90_open(TRIM(fname), NF90_NOWRITE, ncid)
  CALL check_nc_err(err, 'open ' // TRIM(fname))

  err = nf90_inq_varid(ncid, TRIM(varname), varid)
  CALL check_nc_err(err, 'inq_varid ' // TRIM(varname))
END SUBROUTINE open_nc_input

SUBROUTINE read_nc_step(ncid, varid, itime, outdata)
  INTEGER, INTENT(IN)  :: ncid, varid, itime
  REAL, INTENT(OUT)    :: outdata(domainsize_x, domainsize_y)
  INTEGER              :: err

  err = nf90_get_var(ncid, varid, outdata, &
                     start=(/ 1, 1, itime /), &
                     count=(/ domainsize_x, domainsize_y, 1 /))
  CALL check_nc_err(err, 'get_var')
END SUBROUTINE read_nc_step

SUBROUTINE close_nc_input(ncid)
  INTEGER, INTENT(IN) :: ncid
  INTEGER             :: err

  err = nf90_close(ncid)
  CALL check_nc_err(err, 'close')
END SUBROUTINE close_nc_input

SUBROUTINE read_single_nc(fname, varname, itime, outdata)
  CHARACTER(*), INTENT(IN) :: fname
  CHARACTER(*), INTENT(IN) :: varname
  INTEGER, INTENT(IN)      :: itime
  REAL, INTENT(OUT)        :: outdata(domainsize_x, domainsize_y)
  INTEGER                  :: ncid, varid

  CALL open_nc_input(fname, varname, ncid, varid)
  CALL read_nc_step(ncid, varid, itime, outdata)
  CALL close_nc_input(ncid)
END SUBROUTINE read_single_nc

SUBROUTINE read_single_dat(fname, itime, outdata)
  CHARACTER(len=90), INTENT(IN) :: fname
  INTEGER, INTENT(IN)           :: itime
  REAL, INTENT(OUT)             :: outdata(domainsize_x, domainsize_y)
  INTEGER                       :: lrec

  INQUIRE(IOLENGTH=lrec) outdata
  OPEN(10, FILE=fname, FORM='unformatted', ACCESS='direct', RECL=lrec)
  READ(10, REC=itime) outdata
  CLOSE(10)
END SUBROUTINE read_single_dat

SUBROUTINE write_dat(file_id, itime, field)
  REAL, INTENT(IN)    :: field(domainsize_x, domainsize_y)
  INTEGER, INTENT(IN) :: file_id, itime

  WRITE(file_id, REC=itime) field
END SUBROUTINE write_dat

END MODULE irt_tools
