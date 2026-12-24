#!/bin/bash
# Manual build helper. The workflow uses tcflow.build for signed, atomic builds.
set -euo pipefail
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${BUILD_DIR:?Set BUILD_DIR to a separate build directory}"
FC="${FC:-gfortran}"
NF_CONFIG="${NF_CONFIG:-nf-config}"
NC_CONFIG="${NC_CONFIG:-nc-config}"
mkdir -p "$BUILD_DIR"
BUILD_DIR="$(cd "$BUILD_DIR" && pwd)"
[ "$BUILD_DIR" != "$SOURCE_DIR" ] || { echo 'BUILD_DIR must differ from source directory' >&2; exit 1; }
for src in irt_parameters.f90 irt_tools.f90 irt_objects_release.f90 \
           irt_advection_field_release.f90 irt_tracks_release.f90 \
           irt_trackmask_release.f90 irt_tracklinks_release_shao.f90; do
  cp "$SOURCE_DIR/$src" "$BUILD_DIR/"
done
cd "$BUILD_DIR"
if [ -z "${FFLAGS+x}" ]; then
  case "$(basename "$FC")" in
    gfortran|*-gfortran) FFLAGS='-O2 -ffree-line-length-none' ;;
    ifort|ifx) FFLAGS='-O2 -free -heap-arrays 10' ;;
    flang|flang-new) FFLAGS='-O2 -ffree-form' ;;
    nvfortran|pgfortran) FFLAGS='-O2 -Mfree' ;;
    ftn) FFLAGS='-O2' ;;
    *) echo "Set FFLAGS for this compiler: $FC" >&2; exit 1 ;;
  esac
fi
read -r -a FLAGS <<< "$FFLAGS"
read -r -a INCLUDES <<< "$("$NF_CONFIG" --fflags)"
read -r -a NF_LIBS <<< "$("$NF_CONFIG" --flibs)"
NC_LIBS=()
if command -v "$NC_CONFIG" >/dev/null 2>&1; then
  read -r -a NC_LIBS <<< "$("$NC_CONFIG" --libs)"
fi
SEARCH_PATHS=()
LINK_LIBS=()
for tok in "${NF_LIBS[@]}" "${NC_LIBS[@]}"; do
  if [[ "$tok" == -L* ]]; then
    SEARCH_PATHS+=("$tok")
  else
    LINK_LIBS+=("$tok")
  fi
done
LIBRARIES=("${SEARCH_PATHS[@]}" "${LINK_LIBS[@]}")
"$FC" "${FLAGS[@]}" "${INCLUDES[@]}" -o irt_objects_release.x irt_parameters.f90 irt_tools.f90 irt_objects_release.f90 "${LIBRARIES[@]}"
"$FC" "${FLAGS[@]}" "${INCLUDES[@]}" -o irt_advection_field_release.x irt_parameters.f90 irt_advection_field_release.f90 "${LIBRARIES[@]}"
"$FC" "${FLAGS[@]}" "${INCLUDES[@]}" -o irt_tracks_release.x irt_parameters.f90 irt_tracks_release.f90 "${LIBRARIES[@]}"
"$FC" "${FLAGS[@]}" "${INCLUDES[@]}" -o irt_trackmask_release.x irt_parameters.f90 irt_trackmask_release.f90 "${LIBRARIES[@]}"
"$FC" "${FLAGS[@]}" "${INCLUDES[@]}" -o irt_tracklinks_release.x irt_parameters.f90 irt_tracklinks_release_shao.f90 "${LIBRARIES[@]}"
echo "Built in $BUILD_DIR"
