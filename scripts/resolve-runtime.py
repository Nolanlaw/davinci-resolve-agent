"""Minimal access to the already-running Windows Resolve Studio and local media tools."""
import os
from pathlib import Path
import shutil
import sys


def require(value, operation):
    if not value:
        raise RuntimeError(f"Resolve failed: {operation}")
    return value


def setup():
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    program_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    install = Path(os.environ.get("RESOLVE_INSTALL_DIR",
                                  str(program_files / "Blackmagic Design/DaVinci Resolve")))
    library = Path(os.environ.get("RESOLVE_SCRIPT_LIB", str(install / "fusionscript.dll")))
    modules = [
        program_data / "Blackmagic Design/DaVinci Resolve/Support/Developer/Scripting/Modules",
        install / "Developer/Scripting/Modules",
    ]
    if os.environ.get("RESOLVE_SCRIPT_API"):
        modules.insert(0, Path(os.environ["RESOLVE_SCRIPT_API"]) / "Modules")
    if not library.is_file():
        raise RuntimeError("Set RESOLVE_INSTALL_DIR or RESOLVE_SCRIPT_LIB to your Resolve installation")
    os.environ["RESOLVE_SCRIPT_LIB"] = str(library)
    for folder in modules:
        if (folder / "DaVinciResolveScript.py").is_file() and str(folder) not in sys.path:
            sys.path.insert(0, str(folder))


def tool(name):
    configured = os.environ.get("FFMPEG_BIN")
    if configured:
        candidate = Path(configured) / (name + ".exe")
        if candidate.is_file():
            return str(candidate)
    return require(shutil.which(name), f"find {name} in PATH or FFMPEG_BIN")
