"""草稿箱登记失败时的恢复指引。"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "脚本" / "p4j_登记草稿箱.py"


class TestDraftRegistrationMismatch(unittest.TestCase):
    def test_mismatched_files_give_complete_recovery_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "同名旧稿"
            draft.mkdir()
            (draft / "draft_info.json").write_bytes(b"{}")
            (draft / "draft_content.json").write_bytes(b'{"changed":true}')
            (draft / "draft_meta_info.json").write_bytes(b"{}")

            default = draft.parent / "root_meta_info.json"
            custom = Path(tmp) / "单独的索引 目录" / "root_meta_info.json"
            for index, args in [(default, []), (custom, ["--root-meta", str(custom)])]:
                with self.subTest(index=index):
                    result = subprocess.run(
                        [sys.executable, "-X", "utf8", str(SCRIPT), str(draft), *args],
                        capture_output=True, text=True, encoding="utf-8",
                    )
                    self.assertNotEqual(result.returncode, 0)
                    steps = (
                        "字节不一致",
                        f"移到备份位置，腾出原目录 {draft.resolve()}",
                        f"本次使用的索引 {index.resolve()}",
                        f"all_draft_store 中核对 draft_fold_path 是否指向原目录 {draft.resolve()}",
                        "或核对 draft_id 是否与备份草稿的 draft_meta_info.json 一致",
                        "只清理与本次失败草稿匹配的条目，保留其他同名草稿",
                        "生成明文新稿",
                        "单期：",
                        'pipeline.py finalize "<原工作目录>" jianying',
                        "多期：",
                        '合并草稿.py "<原日期文件夹>" --only',
                        "自动登记",
                        "新稿须使用索引中唯一的目录名",
                        "同步更新新稿 draft_meta_info.json 中的 draft_name、draft_fold_path 和 draft_json_file",
                        "若新稿验收通过但尚未登记",
                        "重新登记",
                        f'--root-meta "{index.resolve()}"',
                    )
                    positions = [result.stderr.index(step) for step in steps]
                    self.assertEqual(positions, sorted(positions))

    def test_unique_directory_registers_after_same_name_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            draft = root / "本期草稿"
            old_entry = {
                "draft_name": draft.name,
                "draft_fold_path": (root / "其他项目" / draft.name).as_posix(),
                "draft_id": "existing-id",
            }
            index = root / "root_meta_info.json"
            index.write_text(json.dumps({"all_draft_store": [old_entry], "draft_ids": 1}), encoding="utf-8")
            original_index = index.read_bytes()

            draft.mkdir()
            for filename in ("draft_info.json", "draft_content.json"):
                (draft / filename).write_bytes(b"{}")
            meta = {"draft_id": "new-id", "tm_draft_create": 1, "tm_draft_modified": 1, "tm_duration": 1}

            def register(directory):
                meta.update(
                    draft_name=directory.name,
                    draft_fold_path=directory.as_posix(),
                    draft_json_file=directory.as_posix() + "\\draft_info.json",
                )
                (directory / "draft_meta_info.json").write_text(json.dumps(meta), encoding="utf-8")
                return subprocess.run(
                    [sys.executable, "-X", "utf8", str(SCRIPT), str(directory), "--root-meta", str(index)],
                    capture_output=True, text=True, encoding="utf-8",
                )

            conflict = register(draft)
            self.assertNotEqual(conflict.returncode, 0)
            self.assertIn("草稿箱已有同名不同 ID 项，拒绝覆盖", conflict.stderr)
            self.assertEqual(index.read_bytes(), original_index)

            renamed = draft.rename(root / "本期草稿_恢复版")
            success = register(renamed)
            self.assertEqual(success.returncode, 0, success.stderr)
            payload = json.loads(index.read_text(encoding="utf-8"))
            self.assertEqual(payload["draft_ids"], 2)
            preserved, added = payload["all_draft_store"]
            self.assertEqual(preserved, old_entry)
            for key in ("draft_name", "draft_id", "draft_fold_path", "draft_json_file"):
                self.assertEqual(added[key], meta[key])


if __name__ == "__main__":
    unittest.main()
