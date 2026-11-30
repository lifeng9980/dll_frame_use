cmake_minimum_required(VERSION 3.20)

project(ir_app_metric_plugins LANGUAGES CXX)

# The App plugin loads the installed SDK only: no IR_station link, no DLL copy and no
# Recipe dependency. IRSDK::IR_analysis is the same imported target used by the SDK package.
find_package(IRSDK CONFIG REQUIRED)

add_library(ir_rfpn_tn MODULE rfpn_tn.cpp)
target_compile_features(ir_rfpn_tn PRIVATE cxx_std_17)
target_link_libraries(ir_rfpn_tn PRIVATE IRSDK::IR_analysis)
set_target_properties(ir_rfpn_tn PROPERTIES
    PREFIX ""
    OUTPUT_NAME "ir_rfpn_tn"
    CXX_EXTENSIONS OFF
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/bin"
    RUNTIME_OUTPUT_DIRECTORY_RELEASE "${CMAKE_BINARY_DIR}/bin"
    LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/bin"
    LIBRARY_OUTPUT_DIRECTORY_RELEASE "${CMAKE_BINARY_DIR}/bin"
)

if(MSVC)
    target_compile_options(ir_rfpn_tn PRIVATE /W4 /permissive- /EHsc)
endif()
