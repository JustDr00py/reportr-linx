# PyInstaller spec: one-folder build of the reportr service for Windows.
# Run from the repository root:  pyinstaller deploy/windows/reportr.spec
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

root = Path(SPECPATH).parent.parent
package = root / "src" / "reportr"
datas = [
    (str(package / "web" / "templates"), "reportr/web/templates"),
    (str(package / "web" / "static"), "reportr/web/static"),
    (str(package / "db" / "migrations"), "reportr/db/migrations"),
]
datas += collect_data_files("asyncua")
datas += collect_data_files("matplotlib")
datas += collect_data_files("reportlab")
datas += collect_data_files("certifi")
datas += collect_data_files("tzdata")
hiddenimports = (
    collect_submodules("uvicorn") + collect_submodules("asyncua") + collect_submodules("psycopg")
    + collect_submodules("psycopg_binary") + collect_submodules("psycopg_pool")
    + collect_submodules("reportr") + ["argon2", "multipart", "itsdangerous", "aiosmtplib"]
)

a = Analysis([str(package / "__main__.py")], pathex=[str(root / "src")], datas=datas,
             hiddenimports=hiddenimports, excludes=["tkinter", "PySide6", "PyQt5", "PyQt6"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="reportr", console=True)
coll = COLLECT(exe, a.binaries, a.datas, name="reportr")
