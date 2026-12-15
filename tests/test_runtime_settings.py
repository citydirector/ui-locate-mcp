"""runtime.json 的位置：Python 只读状态目录（UI_LOCATE_HOME）下的那一份。

插件侧把设置页的选择写进默认状态目录，这里钉住读的一端：同一目录里的
modelDir / backend 生效，别的目录里的同名文件不被读。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ui_locate import config  # noqa: E402


class RuntimeSettingsLocation(unittest.TestCase):
    def test_reads_runtime_json_from_state_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "default"
            home.mkdir()
            (home / config.RUNTIME_FILE).write_text(
                json.dumps({"modelDir": "X:/m", "backend": "directml"}), encoding="utf-8"
            )
            env = {k: v for k, v in os.environ.items() if k not in ("UI_LOCATE_PROVIDER", "UI_LOCATE_MODEL_DIR")}
            env["UI_LOCATE_HOME"] = str(home)
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(config.runtime_settings(), {"modelDir": "X:/m", "backend": "directml"})
                self.assertEqual(config.provider(), "dml")
                self.assertEqual(config._default_model_dirs()[0], Path("X:/m"))

    def test_ignores_runtime_json_in_other_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "default"
            custom = Path(tmp) / "custom"
            home.mkdir()
            custom.mkdir()
            (custom / config.RUNTIME_FILE).write_text(json.dumps({"backend": "cpu"}), encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k != "UI_LOCATE_PROVIDER"}
            env["UI_LOCATE_HOME"] = str(home)
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(config.runtime_settings(), {})
                self.assertEqual(config.provider(), config.DEFAULT_PROVIDER)


if __name__ == "__main__":
    unittest.main()
