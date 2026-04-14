from __future__ import annotations

from pathlib import Path

from codextui.models import AppData


class JsonStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.expanduser()
        self.path = self.data_dir / "data.json"

    def load(self) -> AppData:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            data = AppData()
            self.save(data)
            return data
        return AppData.model_validate_json(self.path.read_text(encoding="utf-8"))

    def save(self, data: AppData) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        tmp_path.write_text(data.model_dump_json(indent=2), encoding="utf-8")
        tmp_path.replace(self.path)
