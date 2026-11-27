"""Run the pinned Resolve compound tools and local recipes on one stdio server."""

from contextlib import redirect_stdout
import importlib
import logging
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
RESOLVE_ROOT = ROOT / "upstream" / "resolve"
DRPKIT_ROOT = ROOT / "upstream" / "drpkit"
VENV = ROOT / "runtime" / "resolve" / ".venv"
VENV_SITE = VENV / "Lib" / "site-packages"
DLL_HANDLES = {}


def configure_runtime():
    api = Path(os.environ.get(
        "RESOLVE_SCRIPT_API", "C:/ProgramData/Blackmagic Design/DaVinci Resolve/Support/Developer/Scripting",
    ))
    install = Path(os.environ.get("RESOLVE_INSTALL_DIR") or str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Blackmagic Design" / "DaVinci Resolve"))
    lib = Path(os.environ.get("RESOLVE_SCRIPT_LIB") or install / "fusionscript.dll")
    os.environ.setdefault("RESOLVE_SCRIPT_API", str(api))
    os.environ["RESOLVE_SCRIPT_LIB"] = str(lib)
    os.environ.setdefault("RESOLVE_MCP_LOG_FILE", "")

    extra_paths = (RESOLVE_ROOT, DRPKIT_ROOT, VENV_SITE, VENV_SITE / "win32", VENV_SITE / "win32" / "lib",
                   VENV_SITE / "pythonwin", api / "Modules", ROOT / "scripts", ROOT / "scripts" / "mcp")
    for entry in reversed(extra_paths):
        if entry.is_dir() and str(entry) not in sys.path:
            sys.path.insert(0, str(entry))

    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    for dll_dir in (lib.parent, VENV_SITE / "pywin32_system32"):
        if dll_dir.is_dir():
            directory = str(dll_dir)
            if hasattr(os, "add_dll_directory") and directory not in DLL_HANDLES:
                DLL_HANDLES[directory] = os.add_dll_directory(directory)
            if os.path.normcase(directory) not in map(os.path.normcase, path_entries):
                path_entries.insert(0, directory)
    os.environ["PATH"] = os.pathsep.join(path_entries)


def create_server():
    configure_runtime()
    with redirect_stdout(sys.stderr):
        upstream = importlib.import_module("src.server")
        from resolve_recipes import register_local_recipes

        def current_resolve():
            if upstream.resolve:
                return upstream.resolve
            # scriptapp attaches to an existing session. The upstream
            # get_resolve() path can also start the application.
            return upstream.dvr_script.scriptapp("Resolve") if upstream.dvr_script else None

        register_local_recipes(upstream.mcp, current_resolve)
    return upstream.mcp


def main():
    sys.dont_write_bytecode = True
    if os.name == "nt" and Path(sys.executable) == VENV / "Scripts" / "python.exe":
        configure_runtime()
        try:
            import _ctypes
            import pywintypes
        except ImportError as error:
            # Some Windows process contexts cannot load native extensions via
            # the venv redirector. Use its base interpreter with the same site.
            print(f"Resolve MCP virtual-environment DLL load failed: {error}; trying the base interpreter", file=sys.stderr)
            env = os.environ.copy()
            env.pop("__PYVENV_LAUNCHER__", None)
            env.pop("PYTHONHOME", None)
            return subprocess.call(
                [sys._base_executable, "-B", "-X", "utf8", str(Path(__file__).resolve())],
                cwd=ROOT, env=env,
            )
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    server = create_server()
    upstream = importlib.import_module("src.server")
    with redirect_stdout(sys.stderr):
        upstream._apply_persisted_envelope_mode()
        upstream._install_threaded_tool_dispatch(server)
    upstream.run_fastmcp_stdio(server)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
