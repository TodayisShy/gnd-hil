cmake_minimum_required(VERSION 3.20)
project(stm32h743_phase1 C ASM)

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)

add_executable(app
    Core/Src/hil_mailbox.c
    Core/Src/main.c
    Core/Startup/startup_stm32h743.s
)
target_include_directories(app PRIVATE Core/Inc)
target_link_libraries(app PRIVATE gcc)
target_link_options(app PRIVATE
    "-T${CMAKE_CURRENT_SOURCE_DIR}/STM32H743VGTX_FLASH.ld"
)
set_target_properties(app PROPERTIES SUFFIX ".elf")

add_custom_command(TARGET app POST_BUILD
    COMMAND "${CMAKE_OBJCOPY}" -O ihex "$<TARGET_FILE:app>" "${CMAKE_CURRENT_BINARY_DIR}/app.hex"
    COMMAND "${CMAKE_OBJCOPY}" -O binary "$<TARGET_FILE:app>" "${CMAKE_CURRENT_BINARY_DIR}/app.bin"
    VERBATIM
)
