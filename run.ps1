# Market Microstructure Ingestion Engine
#
# This repo is built and tested in WSL/Linux (see INTRODUCTION.md "Build").
# There is no prebuilt Windows executable here; the old
#   .\Release\ws_ingestion.exe
# entry point has been removed.
#
# From WSL:
#   cmake -S hardware -B hardware/build -DCMAKE_BUILD_TYPE=Release
#   cmake --build hardware/build --parallel 2
#   ctest --test-dir hardware/build --output-on-failure
Write-Host "Use WSL/Linux to build and test. See INTRODUCTION.md for the full build instructions."