! Standard Fortran 2003/2008 compatibility shim for common legacy Intel/POSIX calls.
! Link this file only when source calls cannot be cleanly rewritten in-place.
module kp_intel_compat
  use, intrinsic :: iso_fortran_env, only: int32, int64, real32, real64
  use, intrinsic :: iso_c_binding, only: c_int, c_char, c_null_char
  implicit none
  private
  public :: kp_iargc, kp_getarg, kp_getenvqq, kp_systemqq, kp_etime, kp_secnds

  interface
    function c_usleep(usec) bind(C, name="usleep")
      import :: c_int
      integer(c_int), value :: usec
      integer(c_int) :: c_usleep
    end function c_usleep
  end interface

contains

  integer function kp_iargc()
    kp_iargc = command_argument_count()
  end function kp_iargc

  subroutine kp_getarg(pos, val)
    integer, intent(in) :: pos
    character(len=*), intent(out) :: val
    call get_command_argument(pos, val)
  end subroutine kp_getarg

  integer function kp_getenvqq(name, val)
    character(len=*), intent(in) :: name
    character(len=*), intent(out) :: val
    integer :: length, status
    call get_environment_variable(name, val, length=length, status=status)
    if (status == 0) then
      kp_getenvqq = length
    else
      val = ''
      kp_getenvqq = 0
    end if
  end function kp_getenvqq

  logical function kp_systemqq(cmd)
    character(len=*), intent(in) :: cmd
    integer :: exitstat, cmdstat
    call execute_command_line(trim(cmd), wait=.true., exitstat=exitstat, cmdstat=cmdstat)
    kp_systemqq = (cmdstat == 0 .and. exitstat == 0)
  end function kp_systemqq

  real(real32) function kp_etime(tarray)
    real(real32), intent(out) :: tarray(2)
    real(real64) :: t
    call cpu_time(t)
    tarray(1) = real(t, real32)
    tarray(2) = 0.0_real32
    kp_etime = tarray(1)
  end function kp_etime

  real(real32) function kp_secnds(ref)
    real(real32), intent(in) :: ref
    integer(int64) :: cnt, rate, cmax
    call system_clock(cnt, rate, cmax)
    if (rate > 0_int64) then
      kp_secnds = real(cnt, real32) / real(rate, real32) - ref
    else
      kp_secnds = -ref
    end if
  end function kp_secnds

end module kp_intel_compat
