# CECE and CATChem as subdirectories of one CMake project, the way the
# weather model adds its components. This file is the part of the weather
# model's top-level CMakeLists.txt that surrounds its component blocks, and
# no more: the same lookups in the same order, its CATChem block, and what a
# CECE block will have to set.
#
#   CECE_DIR, CATCHEM_DIR  the two checkouts
#   WM_TREE_ORDER          the order of the two add_subdirectory calls
#
# What it leaves out of the weather model's top level: the compiler flags of
# its cmake/<suite>.cmake (among them -real-size 64 / -fdefault-real-8, which
# its components inherit), its other find_package calls, and the executable
# that links the components. So this tree configures and compiles the two
# models together; it links nothing that holds both and runs nothing.
cmake_minimum_required(VERSION 3.20)
project(wm_tree LANGUAGES C CXX Fortran)

set(WM_TREE_ORDER "CECE;CATCHEM" CACHE STRING "The order in which the two models are added")
foreach(_model IN LISTS WM_TREE_ORDER)
  if(NOT EXISTS "${${_model}_DIR}/CMakeLists.txt")
    message(
      FATAL_ERROR
      "${_model}_DIR ('${${_model}_DIR}') is not a checkout of the model: pass -D${_model}_DIR=<checkout>"
    )
  endif()
endforeach()

# --- The weather model's top level, before its component blocks -------------
# The next two lines are the weather model's own, as they are there, on
# purpose: one of the two variables unset appends /cmake in its build too, and
# this tree is to look for ESMF where the weather model does. A guard belongs
# in the weather model first.
list(APPEND CMAKE_MODULE_PATH $ENV{ESMF_ROOT}/cmake)
list(APPEND CMAKE_MODULE_PATH $ENV{esmf_ROOT}/cmake)
# The weather model appends ${CMAKE_SOURCE_DIR}/CMakeModules/Modules, a
# submodule this project does not have. NetCDF is what it finds through it
# before the components, and CATChem carries the same FindNetCDF.cmake (two
# words of a comment differ). That one file is copied into a directory of
# its own: appending CATChem's cmake/ would also put CATChem's FindESMF.cmake
# within reach of both models, where the weather model has ESMF's own.
configure_file(
  "${CATCHEM_DIR}/cmake/FindNetCDF.cmake"
  "${CMAKE_BINARY_DIR}/wm-tree-modules/FindNetCDF.cmake"
  COPYONLY
)
list(APPEND CMAKE_MODULE_PATH "${CMAKE_BINARY_DIR}/wm-tree-modules")

find_package(MPI REQUIRED)
find_package(NetCDF 4.7.4 REQUIRED C Fortran)
set(USE_ESMF_STATIC_LIBS ON)
find_package(ESMF 8.8.0 MODULE REQUIRED)

# --- The weather model's CATChem block, as it is on develop -----------------
set(CATCHEM_BUILD_NUOPC ON CACHE BOOL "Enable CATChem NUOPC cap for UFS integration" FORCE)
set(CATCHEM_TRACE_NUOPC OFF CACHE BOOL "Enable ESMF trace regions in the CATChem NUOPC cap" FORCE)
set(CATCHEM_BUILD_TESTING OFF CACHE BOOL "Enable CATChem testing framework" FORCE)

# --- What a CECE block will have to set: the NUOPC cap on, the tests off ----
set(ENABLE_ESMF ON CACHE BOOL "Build CECE's ESMF/NUOPC cap" FORCE)
set(CECE_BUILD_TESTING OFF CACHE BOOL "Build CECE's test stack" FORCE)

foreach(_model IN LISTS WM_TREE_ORDER)
  message(STATUS "wm-tree: adding ${_model} from ${${_model}_DIR}")
  add_subdirectory("${${_model}_DIR}" "${_model}")
endforeach()
