set(CMDMODULE_PREFIX cmd_)

set(CMDMODULE_ROOT_DIR ${CMAKE_CURRENT_SOURCE_DIR})

cpack_add_component_group(
  CommandModules
  DISPLAY_NAME "Command Modules"
  DESCRIPTION "Command Modules to install."
  EXPANDED # Expand the group by default in the installer UI
)

function(command_module)
  cmake_parse_arguments(
    CMD
    "RUST" # options
    "NAME;PLATFORM;PACKAGE" # one-value keywords
    "SRCS;LIBS;DEFS" # multi-value keywords
    ${ARGN})

  # ---------- validation / feature gates ----------
  if(NOT CMD_SRCS OR NOT CMD_NAME)
    message(FATAL_ERROR "SRCS and NAME must be specified")
  endif()

  # 1. Rust support gate
  if(CMD_RUST AND NOT TGBOTCPP_RUST_MODULES)
    message(STATUS "Command ${CMD_NAME} disabled (no Rust support)")
    return()
  endif()

  # 1. Platform gate  (extend as needed)
  if(CMD_PLATFORM STREQUAL "Unix" AND NOT UNIX)
    message(STATUS "Command ${CMD_NAME} disabled (not Unix)")
    return()
  elseif(CMD_PLATFORM STREQUAL "Linux" AND NOT (LINUX OR ANDROID))
    message(STATUS "Command ${CMD_NAME} disabled (not Linux)")
    return()
  elseif(CMD_PLATFORM AND NOT CMD_PLATFORM MATCHES "(Unix|Linux)")
    message(WARNING "Unknown platform selector: ${CMD_PLATFORM}")
  endif()

  # 1. Optional external package gate
  if(CMD_PACKAGE)
    find_package(${CMD_PACKAGE})
    if(NOT ${CMD_PACKAGE}_FOUND)
      message(STATUS "Package '${CMD_PACKAGE}' not found – disable ${CMD_NAME}")
      return()
    endif()
  endif()

  # ---------- assemble the real target ----------
  set(libname ${CMDMODULE_PREFIX}${CMD_NAME})

  add_library(${libname} SHARED ${CMD_SRCS})

  tgbot_common_target(${libname})

  target_link_libraries(${libname} PRIVATE ${CMD_LIBS} fmt::fmt-header-only absl::log)
  target_include_directories(${libname} PRIVATE 
    $<TARGET_PROPERTY:TgBot,INTERFACE_INCLUDE_DIRECTORIES>
    $<TARGET_PROPERTY:Random,INTERFACE_INCLUDE_DIRECTORIES>)
  target_compile_definitions(${libname} PRIVATE ${CMD_DEFS})

  # force the Unix-style “lib” prefix even on Windows
  set_target_properties(${libname} PROPERTIES PREFIX "lib")

  # Hide symbols by default
  set_target_properties(${libname} PROPERTIES
    CXX_VISIBILITY_PRESET        hidden
    VISIBILITY_INLINES_HIDDEN    YES)

  # override the default output directory just for this kind of module
  set_target_properties(
    ${libname}
    PROPERTIES LIBRARY_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/lib/glider-modules
               RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/lib/glider-modules)

  # ---------- CPack component ----------
  cpack_add_component(
    Command_${CMD_NAME}
    DISPLAY_NAME "${CMD_NAME}"
    DESCRIPTION "Install command ${CMD_NAME}."
    GROUP "CommandModules")

  install(
    TARGETS ${libname}
    DESTINATION lib/glider-modules
    COMPONENT Command_${CMD_NAME})
endfunction()

function(multi_command_module)
  cmake_parse_arguments(
    TGBOT_MULTI_CMDMODULE
    "" # Options
    "PLATFORM" # One-value keywords
    "SRCS;LIBS;PROVIDES" # Multiple-value keywords
    ${ARGN})
  if(NOT TGBOT_MULTI_CMDMODULE_PROVIDES)
    message(FATAL_ERROR "Must specify modules provided by this source")
  endif()
  foreach(module ${TGBOT_MULTI_CMDMODULE_PROVIDES})
    # Forward the arguments
    command_module(
      NAME
      ${module}
      SRCS
      ${TGBOT_MULTI_CMDMODULE_SRCS}
      LIBS
      ${TGBOT_MULTI_CMDMODULE_LIBS}
      PLATFORM
      ${TGBOT_MULTI_CMDMODULE_PLATFORM})
  endforeach()
endfunction()

add_subdirectory(support)
add_subdirectory(compiler)

multi_command_module(
  PROVIDES
  alive
  start
  SRCS
  alive.cpp
  LIBS
  DBImpl
  Utils)

multi_command_module(
  PROVIDES
  bash
  ubash
  SRCS
  bash_impl.cpp
  LIBS
  Compiler CompilerPaths)

command_module(
  NAME
  ibash
  SRCS
  ibash.cpp
  PLATFORM
  Unix)

multi_command_module(
  PROVIDES
  c
  cpp
  SRCS
  compilers_impl.cpp
  LIBS
  Compiler CompilerPaths)

command_module(
  NAME
  py
  SRCS
  compilers_impl.cpp
  LIBS
  Compiler CompilerPaths
  PACKAGE
  Python3)

command_module(NAME cmd SRCS cmd.cpp)

multi_command_module(
  PROVIDES
  database
  saveid
  SRCS
  database_impl.cpp
  LIBS
  DBImpl
  Random)

command_module(NAME decho SRCS decho.cpp)

command_module(NAME decide SRCS decide.cpp LIBS Random)

command_module(NAME delay SRCS delay.cpp)

command_module(NAME fileid SRCS fileid.cpp)

command_module(NAME flash SRCS flash.cpp LIBS Random)

command_module(NAME possibility SRCS possibility.cpp LIBS Random)

command_module(NAME randsticker SRCS randsticker.cpp LIBS Random)

command_module(
  NAME rotatepic
  SRCS rotatepic.cpp
  LIBS ImgProc $<$<PLATFORM_ID:Windows>:advapi32>)

command_module(NAME setowner SRCS setowner.cpp LIBS DBImpl AuthApi)

command_module(NAME spam SRCS spam.cpp)

command_module(
  NAME
  stringcalc
  SRCS
  stringCalc.cpp
  LIBS
  stringcalc
  RUST)

multi_command_module(PROVIDES up down SRCS updown.cpp)

command_module(NAME log SRCS log.cpp)

command_module(
  NAME q
  SRCS q.cpp
  LIBS QuoteRenderer Utils $<$<PLATFORM_ID:Windows>:advapi32>)

# dlfcn-win32 loads command modules with LOAD_WITH_ALTERED_SEARCH_PATH, so a
# project DLL used only by a command module must live beside that module. Stage
# QuoteRenderer before cmd_q links so vcpkg's app-local post-build scan can also
# discover and copy the renderer's runtime dependencies.
if(WIN32)
  set(cmd_q_runtime_dir "${CMAKE_BINARY_DIR}/lib/glider-modules")
  if(CMAKE_CONFIGURATION_TYPES)
    string(APPEND cmd_q_runtime_dir "/$<CONFIG>")
  endif()

  add_custom_target(
    stage_cmd_q_runtime
    COMMAND ${CMAKE_COMMAND} -E make_directory "${cmd_q_runtime_dir}"
    COMMAND ${CMAKE_COMMAND} -E copy_if_different
            "$<TARGET_FILE:QuoteRenderer>" "${cmd_q_runtime_dir}"
    DEPENDS QuoteRenderer
    VERBATIM)
  add_dependencies(cmd_q stage_cmd_q_runtime)

  install(
    FILES $<TARGET_FILE:QuoteRenderer>
    DESTINATION lib/glider-modules
    COMPONENT Command_q)
endif()

command_module(NAME ask SRCS ask.cpp LIBS CurlDownload Utils AuthApi)

# vcpkg's static OpenSSL is built with no-pinshared, while libcurl initializes
# it with the default process-exit cleanup handler.  The handler would outlive
# a normally dlclosed command image and jump into unmapped code at process
# exit.  Keep only the OpenSSL-bearing ask image resident on ELF; command
# unload/reload still switches execution to the loader's uniquely staged image.
target_link_options(cmd_ask PRIVATE
  $<$<PLATFORM_ID:Linux>:-Wl,-z,nodelete>)

if (TGBOTCPP_LUA_MODULES)
  file(GLOB LUA_SCRIPTS CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/*.lua")

  # delay/setowner already have native modules with the same command names;
  # installing both makes the winner depend on directory iteration order.
  # test.lua is a development fixture and must never become a production bot
  # command.
  list(REMOVE_ITEM LUA_SCRIPTS
    "${CMAKE_CURRENT_SOURCE_DIR}/delay.lua"
    "${CMAKE_CURRENT_SOURCE_DIR}/setowner.lua"
    "${CMAKE_CURRENT_SOURCE_DIR}/test.lua"
  )
  
  if(LUA_SCRIPTS)
    message(STATUS "Found Lua scripts: ${LUA_SCRIPTS}")
    install(
      FILES ${LUA_SCRIPTS}
      DESTINATION glider-modules
      COMPONENT CommandModules
    )
  else()
    message(WARNING "TGBOTCPP_LUA_MODULES enabled but no .lua files found in ${CMAKE_CURRENT_SOURCE_DIR}")
  endif()
endif()
