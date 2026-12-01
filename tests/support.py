"""测试辅助：在临时 SQLite 库上起真实 HTTP 服务，并提供 JSON 请求封装。"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

# python -I 下 cwd 不会进 sys.path，显式加入仓库根目录
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from contract_switch.http_app import build_server  # noqa: E402


class HttpFixture:
    def __init__(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmpdir.name) / "test.db")
        # 银行 JSON 演示文件也放进临时目录，避免污染工程
        self.bank_dir = str(Path(self.tmpdir.name) / "bank")
        self.httpd = build_server(
            self.db_path, "127.0.0.1", 0, bank_dir=self.bank_dir)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.tmpdir.cleanup()

    def request(self, method: str, path: str, body=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def get(self, path: str):
        return self.request("GET", path)

    def post(self, path: str, body=None):
        return self.request("POST", path, body or {})

    def patch(self, path: str, body):
        return self.request("PATCH", path, body)

    def delete(self, path: str):
        return self.request("DELETE", path)

    # 常用种子：P-1 在 S1/S2 重号；明细 D3 孤儿（引用不存在的 PX）
    def seed_typical(self):
        return self.post("/admin/seed", {
            "partners": [
                {"store": "S1", "partner_no": "P-1", "name": "甲店A"},
                {"store": "S2", "partner_no": "P-1", "name": "乙店A"},
                {"store": "S1", "partner_no": "P-2", "name": "甲店B"},
            ],
            "details": [
                {"store": "S1", "partner_no": "P-1", "title": "正常明细"},
                {"store": "S2", "partner_no": "PX", "title": "孤儿明细"},
            ],
        })

    def start_trial(self):
        return self.post("/admin/trial/start")

    def go_formal(self, partners, details):
        """种子一份无违规数据并一路切到 FORMAL，返回 (partners, details)。"""
        status, body = self.post("/admin/seed",
                                 {"partners": partners, "details": details})
        assert status == 200, body
        status, body = self.start_trial()
        assert status == 200, body
        status, body = self.post("/admin/activate")
        assert status == 200, body
        return partners, details

    def formal_two_payees(self):
        """常用财务夹具：S1 下两个本店合作方 P1/P2，明细 1..4。

        明细 -> 引用：1->P1, 2->P1, 3->P1, 4->P2；合作方/明细均为自增 id。
        """
        return self.go_formal(
            partners=[
                {"store": "S1", "partner_no": "P1", "name": "甲A"},
                {"store": "S1", "partner_no": "P2", "name": "甲B"},
            ],
            details=[
                {"store": "S1", "partner_no": "P1", "title": "d1"},
                {"store": "S1", "partner_no": "P1", "title": "d2"},
                {"store": "S1", "partner_no": "P1", "title": "d3"},
                {"store": "S1", "partner_no": "P2", "title": "d4"},
            ])
