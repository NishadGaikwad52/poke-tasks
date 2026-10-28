import json
import shutil
import unittest
import uuid
from pathlib import Path

from app import Config, Database, MCPServer


class FakeGoogle:
    def __init__(self):
        self.lists = [{"id": "list-1", "title": "My tasks", "updated": "2026-01-01T00:00:00Z"}]
        self.tasks = []
        self.create_calls = 0
        self.fail_create = False
        self.exchange_calls = []

    def list_task_lists(self):
        return self.lists

    def list_tasks(self, list_id):
        return [task for task in self.tasks if task["list_id"] == list_id]

    def find_task_by_marker(self, list_id, marker):
        return next((task for task in self.list_tasks(list_id) if marker in task.get("notes", "")), None)

    def create_task(self, list_id, task):
        self.create_calls += 1
        if self.fail_create:
            self.fail_create = False
            raise RuntimeError("simulated outage")
        remote = {"id": f"google-{len(self.tasks) + 1}", "title": task["title"], "notes": task.get("notes", ""), "status": task.get("status", "needsAction"), "updated": "2026-01-02T00:00:00Z", "list_id": list_id}
        self.tasks.append(remote)
        return remote

    def update_task(self, list_id, task):
        remote = next(item for item in self.tasks if item["id"] == task["google_id"])
        remote.update({"title": task["title"], "notes": task["notes"], "status": task["status"], "updated": "2026-01-03T00:00:00Z"})
        return remote

    def delete_task(self, list_id, task_id):
        self.tasks[:] = [item for item in self.tasks if item["id"] != task_id]

    def exchange_code(self, code):
        self.exchange_calls.append(code)
        return {"scope": "https://www.googleapis.com/auth/tasks", "has_refresh_token": True}


class AppTests(unittest.TestCase):
    def setUp(self):
        self.tmp_path = Path.cwd() / f".test-tmp-{uuid.uuid4().hex}"
        self.tmp_path.mkdir()
        self.db = Database(str(self.tmp_path / "tasks.db"))
        self.google = FakeGoogle()
        config = Config("secret-token", "client", "secret", "https://example.com/callback", None, str(self.tmp_path / "tasks.db"), 10000)
        self.app = MCPServer(config, self.db, self.google)
        self.app._sync_remote()

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.tmp_path)

    def rpc(self, method, params=None, request_id=1):
        return self.app.handle("POST", "/mcp", {"Authorization": "Bearer secret-token"}, json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}).encode())

    def call(self, name, args):
        status, _, body = self.rpc("tools/call", {"name": name, "arguments": args})
        self.assertEqual(status, 200)
        response = json.loads(body)
        self.assertNotIn("error", response)
        self.assertFalse(response["result"].get("isError"), response)
        return response["result"]["structuredContent"]

    def test_health_and_unauthorized_mcp_are_json(self):
        status, headers, body = self.app.handle("GET", "/healthz", {}, b"")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        status, headers, body = self.app.handle("HEAD", "/healthz", {}, b"")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        status, headers, body = self.app.handle("POST", "/mcp", {}, b"{}")
        self.assertEqual(status, 401)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(json.loads(body)["error"], "unauthorized")

    def test_initialize_and_tool_list(self):
        status, _, body = self.rpc("initialize", {"protocolVersion": "2025-06-18"})
        response = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(response["result"]["protocolVersion"], "2025-06-18")
        _, _, body = self.rpc("tools/list")
        names = [tool["name"] for tool in json.loads(body)["result"]["tools"]]
        self.assertEqual(names, ["list_task_lists", "list_tasks", "create_task", "update_task", "complete_task", "reopen_task", "delete_task", "sync_tasks"])

    def test_task_crud_and_completed_hidden(self):
        created = self.call("create_task", {"task_list_id": "list-1", "title": "Buy milk"})
        task_id = created["task"]["id"]
        self.assertTrue(created["task"]["google_id"])
        updated = self.call("update_task", {"task_id": task_id, "title": "Buy oat milk"})
        self.assertEqual(updated["task"]["title"], "Buy oat milk")
        self.call("complete_task", {"task_id": task_id})
        active = self.call("list_tasks", {"task_list_id": "list-1"})
        self.assertEqual(active["tasks"], [])
        all_tasks = self.call("list_tasks", {"task_list_id": "list-1", "include_completed": True})
        self.assertEqual(all_tasks["tasks"][0]["status"], "completed")
        self.call("reopen_task", {"task_id": task_id})
        self.assertEqual(len(self.call("list_tasks", {"task_list_id": "list-1"})["tasks"]), 1)
        self.call("delete_task", {"task_id": task_id})
        self.assertEqual(self.call("list_tasks", {"task_list_id": "list-1", "include_completed": True})["tasks"], [])

    def test_offline_queue_and_retry(self):
        self.google.fail_create = True
        result = self.call("create_task", {"task_list_id": "list-1", "title": "Offline task"})
        self.assertTrue(result["queued"])
        self.assertEqual(self.db.pending_count(), 1)
        synced = self.app._process_pending(force=True)
        self.assertEqual(synced["pending"], 0)
        self.assertEqual(self.google.create_calls, 2)

    def test_marker_prevents_duplicate_after_lost_response(self):
        task = self.db.create_local_task("list-1", {"title": "One only"})
        self.google.tasks.append({"id": "google-existing", "title": "One only", "notes": f"<!-- poke-tasks:{task['id']} -->", "status": "needsAction", "updated": "2026-01-02T00:00:00Z", "list_id": "list-1"})
        self.db.queue_op(task, "create")
        self.app._process_pending(force=True)
        self.assertEqual(len(self.google.tasks), 1)
        self.assertEqual(self.google.create_calls, 0)

    def test_oauth_callback_exchanges_code_without_logging_or_returning_it(self):
        self.db.save_oauth_state("state", 9999999999)
        status, headers, body = self.app.handle("GET", "/callback?state=state&code=super-secret-code", {}, b"")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertNotIn("super-secret-code", body.decode())
        self.assertEqual(self.google.exchange_calls, ["super-secret-code"])


if __name__ == "__main__":
    unittest.main()
