"""Safe handling of user-uploaded text files and saved outputs."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ALLOWED_EXTENSIONS = (".sql", ".txt", ".md", ".log", ".csv", ".json", ".yaml", ".yml", ".py")
OUTPUT_CATEGORIES = ("documentation", "generated_sql", "rca_reports", "test_cases")


class FileServiceError(ValueError):
    error_category = "input"


@dataclass(frozen=True)
class UploadedText:
    filename: str
    text: str
    size_bytes: int
    encoding: str


def safe_filename(name: str) -> str:
    """Strip any directory part and unsafe characters."""
    base = re.split(r"[\\/]", name or "")[-1]
    base = re.sub(r"[^A-Za-z0-9._\-]", "_", base).lstrip(".")
    return base[:120] or "file"


class FileService:
    def __init__(self, max_upload_mb: int = 5, outputs_dir=None):
        self.max_bytes = int(max_upload_mb) * 1024 * 1024
        self.outputs_dir = Path(outputs_dir) if outputs_dir else None

    def read_upload(self, filename: str, data: bytes) -> UploadedText:
        name = safe_filename(filename)
        ext = Path(name).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise FileServiceError(
                f"File type '{ext or 'none'}' is not allowed. Allowed: {', '.join(ALLOWED_EXTENSIONS)}")
        if len(data) > self.max_bytes:
            raise FileServiceError(
                f"File is {len(data) / 1048576:.1f} MB; limit is {self.max_bytes // 1048576} MB.")
        if b"\x00" in data:
            raise FileServiceError("File looks binary (contains NUL bytes); only text files are accepted.")
        for enc in ("utf-8-sig", "cp1252"):
            try:
                return UploadedText(name, data.decode(enc), len(data), enc)
            except UnicodeDecodeError:
                continue
        raise FileServiceError("Could not decode file as UTF-8 or Windows-1252 text.")

    def save_output(self, category: str, filename: str, content: str) -> Path:
        if self.outputs_dir is None:
            raise FileServiceError("No outputs directory configured.")
        if category not in OUTPUT_CATEGORIES:
            raise FileServiceError(f"Unknown output category: {category!r}")
        target_dir = self.outputs_dir / category
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = target_dir / f"{stamp}_{safe_filename(filename)}"
        resolved = path.resolve()
        if target_dir.resolve() not in resolved.parents:
            raise FileServiceError("Invalid output path.")
        path.write_text(content, encoding="utf-8")
        return path
