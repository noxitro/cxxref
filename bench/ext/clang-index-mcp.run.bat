@echo off
rem Launcher for clang_index_mcp (andreymedv) over stdio. Keeps cache and session.json under this folder.
rem The tool is expected next to this folder. CRI_BENCH_LLVM is passed from clang-index-mcp.json.
set "STATE=%~dp0"
set "TOOL=%~dp0..\clang_index_mcp"
set "LIBCLANG_PATH=%CRI_BENCH_LLVM%\bin\libclang.dll"
set "MCP_CACHE_BASE_DIR=%STATE%cache"
set "PATH=%CRI_BENCH_LLVM%\bin;%PATH%"
cd /d "%STATE%"
"%TOOL%\venv\Scripts\python.exe" -m clang_index_mcp
