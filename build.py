"""Build a reproducible, flat AstrBot upload archive. Run from any directory."""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import yaml

ROOT = Path(__file__).resolve().parent
FILES = (
    "__init__.py",
    "main.py",
    "settings.py",
    "sources.py",
    "review.py",
    "store.py",
    "metadata.yaml",
    "_conf_schema.json",
    "requirements.txt",
    "README.md",
    "LICENSE",
)


def build():
    meta = yaml.safe_load((ROOT / "metadata.yaml").read_text(encoding="utf-8"))
    target = ROOT.parent / "packages" / f"{meta['name']}_{meta['version']}.zip"
    target.parent.mkdir(exist_ok=True)
    with ZipFile(target, "w") as archive:
        for name in FILES:
            info = ZipInfo(name)
            info.external_attr = 0o644 << 16
            archive.writestr(
                info, (ROOT / name).read_bytes(), compress_type=ZIP_DEFLATED
            )
    with ZipFile(target) as archive:
        if (
            archive.testzip()
            or tuple(archive.namelist()) != FILES
            or any(archive.read(name) != (ROOT / name).read_bytes() for name in FILES)
        ):
            raise RuntimeError("ZIP 内容不匹配")
    print(target)


if __name__ == "__main__":
    build()
