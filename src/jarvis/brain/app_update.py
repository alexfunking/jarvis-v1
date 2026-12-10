"""Remote updates of the Android app: the Brain serves the newest signed APK, the app pulls it.

`scripts/build_android.ps1 -Publish` builds the app and copies it to `data/app/jarvis.apk` with `data/app/version.json`
(versionCode, versionName, sha256, size). The app asks `GET /api/app/version` (token) when it opens and from the
widget's refresh, and downloads `GET /api/app/apk` (token) when the number is higher than its own. Android itself
asks the user to confirm every install, which no app can skip, so an update is a notification and one tap. The file
is checked against its recorded size and sha256 here before it is offered, so a half-copied build is never served.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Final

APK_NAME: Final = "jarvis.apk"
VERSION_NAME: Final = "version.json"
CHUNK: Final = 1 << 20


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def release(folder: Path) -> dict[str, object] | None:
    """The published release (versionCode, versionName, size, sha256, built), or None when there is none or the file
    does not match what was recorded."""
    apk = folder / APK_NAME
    try:
        info = json.loads((folder / VERSION_NAME).read_text(encoding="utf-8-sig"))
        code, size, digest = int(info["versionCode"]), int(info["size"]), str(info["sha256"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not apk.is_file() or apk.stat().st_size != size or sha256_of(apk) != digest:
        return None
    return {"versionCode": code, "versionName": str(info.get("versionName", "")), "size": size, "sha256": digest,
            "built": info.get("built")}


def apk_path(folder: Path) -> Path | None:
    return folder / APK_NAME if release(folder) is not None else None
