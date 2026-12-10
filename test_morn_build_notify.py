"""外部へ送信せずに MornBuildNotify を検査する。 python3 -m unittest"""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import morn_build_notify as notify

WEBHOOK = "https://discord.com/api/webhooks/12345678901234567/secret"
USER = "433012031512248320"


class Response:
    status = 200

    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class NotifyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "config.json"
        env = patch.dict(os.environ, {
            "MORN_BUILD_NOTIFY_WEBHOOK": WEBHOOK, "MORN_BUILD_NOTIFY_CONFIG": str(self.config),
            "GITHUB_OUTPUT": str(Path(self.temp.name) / "output"),
            "GITHUB_REPOSITORY": "org/repo", "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_SHA": "a" * 40,
        })
        env.start()
        self.addCleanup(env.stop)
        for key in ("MORN_BUILD_NOTIFY_MESSAGE_ID", "MORN_BUILD_NOTIFY_STATUS", "MORN_BUILD_NOTIFY_NEEDS",
                    "MORN_BUILD_NOTIFY_FIELDS", "MORN_BUILD_NOTIFY_SHA", "MORN_BUILD_NOTIFY_COMMIT_TITLE"):
            os.environ.pop(key, None)

    def send_all(self, *commands):
        calls = []

        def send(req, timeout):
            calls.append(req)
            return Response(b'{"id":"123456789012345678"}' if req.method == "POST" else b"{}")

        with patch.object(notify, "urlopen", side_effect=send):
            for command in commands:
                notify.main(command)
        return calls

    def test_start_update_finish_reuse_one_message(self):
        # Without the GitHub API the progress falls back to the plain text message.
        self.config.write_text(json.dumps({"name": "Game"}))
        os.environ["RUNNER_TEMP"] = self.temp.name
        unavailable = patch.object(notify, "gh", side_effect=OSError)
        unavailable.start()
        self.addCleanup(unavailable.stop)
        calls = self.send_all(["start"])
        os.environ["MORN_BUILD_NOTIFY_MESSAGE_ID"] = Path(os.environ["GITHUB_OUTPUT"]).read_text().strip().split("=")[1]
        with patch.object(notify, "build_payload", return_value={"embeds": [{"title": "完了"}]}):
            calls += self.send_all(["update", "Web", "書き出し中"], ["finish"])
        # update only hands its phase to tick, so only start and finish reach Discord here.
        self.assertEqual([c.method for c in calls], ["POST", "PATCH"])
        self.assertIn("wait=true", calls[0].full_url)
        self.assertIn("/messages/123456789012345678", calls[1].full_url)
        self.assertIn("Game ビルド進捗", json.loads(calls[0].data)["content"])
        self.assertEqual(notify.read_phase(), "Web 書き出し中")
        self.assertEqual(json.loads(calls[1].data),
                         {"embeds": [{"title": "完了"}], "content": "", "allowed_mentions": {"parse": []}})

    def test_finish_posts_mention_separately_when_editing(self):
        os.environ["MORN_BUILD_NOTIFY_MESSAGE_ID"] = "123456789012345678"
        mention = {"content": f"<@{USER}> 失敗", "allowed_mentions": {"parse": [], "users": [USER]}}
        with patch.object(notify, "build_payload", return_value={"embeds": [{"title": "失敗"}], "username": "bot", **mention}):
            calls = self.send_all(["finish"])
        self.assertEqual([c.method for c in calls], ["PATCH", "POST"])
        self.assertEqual(json.loads(calls[0].data),
                         {"embeds": [{"title": "失敗"}], "username": "bot", "content": "", "allowed_mentions": {"parse": []}})
        self.assertEqual(json.loads(calls[1].data), {**mention, "username": "bot"})

    def test_rerun_retracts_previous_failure_mention(self):
        os.environ["MORN_BUILD_NOTIFY_MESSAGE_ID"] = "123456789012345678"
        mention_path = Path(self.temp.name) / "cache" / "mention.txt"
        os.environ["MORN_BUILD_NOTIFY_MENTION_FILE"] = str(mention_path)
        self.addCleanup(os.environ.pop, "MORN_BUILD_NOTIFY_MENTION_FILE", None)
        mention = {"content": f"<@{USER}> 失敗", "allowed_mentions": {"parse": [], "users": [USER]}}
        # 失敗した試行: メンションを送り、そのIDを次の試行へ残す。
        with patch.object(notify, "build_payload", return_value={"embeds": [{"title": "失敗"}], **mention}):
            calls = self.send_all(["finish"])
        self.assertEqual([c.method for c in calls], ["PATCH", "POST"])
        self.assertIn("wait=true", calls[1].full_url)
        self.assertEqual(mention_path.read_text(), "123456789012345678")
        # 再実行で成功した試行: 前の失敗メンションを消し、新しいメンションは送らない。
        with patch.object(notify, "build_payload", return_value={"embeds": [{"title": "成功"}]}):
            calls = self.send_all(["finish"])
        self.assertEqual([c.method for c in calls], ["DELETE", "PATCH"])
        self.assertTrue(calls[0].full_url.endswith("/messages/123456789012345678"))
        self.assertIsNone(calls[0].data)
        self.assertFalse(mention_path.exists())

    def progress_jobs(self):
        return [{"id": 7, "name": "build", "status": "in_progress", "runner_name": "mac", "steps": [
            {"name": "Checkout", "status": "completed", "conclusion": "success",
             "started_at": "2026-10-01T00:00:00Z", "completed_at": "2026-10-01T00:00:05Z"},
            {"name": "Export", "status": "in_progress", "started_at": "2026-10-01T00:00:05Z"},
            {"name": "Upload", "status": "queued"}]}]

    def test_progress_uses_final_layout_with_running_bar(self):
        from datetime import datetime, timezone
        config = {"results": [{"name": "工程", "items": [
            {"label": "準備", "job": "build", "step": "Checkout"},
            {"label": "書き出し", "job": "build", "step": "Export"},
            {"label": "配置", "job": "build", "step": "Upload"}]}]}
        now = datetime(2026, 10, 1, 0, 0, 20, tzinfo=timezone.utc)
        payload = notify.progress_payload(config, self.progress_jobs(), {("build", "Export"): 30.0},
                                          "書き出し中", "[修正] を入れる", now)
        embed = payload["embeds"][0]
        self.assertEqual(embed["title"], "🔄 ビルド中（1/3）: org/repo")
        self.assertEqual(embed["description"], "書き出し中")
        self.assertEqual([f["name"] for f in embed["fields"]], ["コミット", "工程", "ログ"])
        self.assertIn("\\[修正\\]", embed["fields"][0]["value"])
        lines = embed["fields"][1]["value"].split("\n")
        self.assertEqual(lines[0], "✅ 準備：成功")
        self.assertEqual(lines[1], "▶️ 書き出し：▰▰▰▰▰▰▱▱▱▱▱▱ 50%")
        self.assertEqual(lines[2], "⬜ 配置：待機中")

    def test_bar_caps_and_flows_without_estimate(self):
        self.assertTrue(notify.bar(100, 10).endswith("95%"))
        first, later = notify.bar(0, None), notify.bar(notify.TICK_SECONDS, None)
        self.assertNotEqual(first.split()[0], later.split()[0])
        self.assertEqual(first.count("▰"), 1)

    def test_update_only_hands_the_phase_to_tick(self):
        os.environ["MORN_BUILD_NOTIFY_MESSAGE_ID"] = "123456789012345678"
        os.environ["RUNNER_TEMP"] = self.temp.name
        calls = self.send_all(["update", "Web", "書き出し中"])
        self.assertEqual(calls, [], "update must not spend the webhook rate limit")
        self.assertEqual(notify.read_phase(), "Web 書き出し中")

    def test_rate_limit_waits_and_retries_once(self):
        from urllib.error import HTTPError
        limited = HTTPError(WEBHOOK, 429, "Too Many Requests", {}, io.BytesIO(b'{"retry_after": 1.5}'))
        with patch.object(notify, "urlopen", side_effect=[limited, Response(b"{}")]) as send, \
                patch.object(notify.time, "sleep") as sleep:
            notify.request("PATCH", {}, message_id="123456789012345678")
        self.assertEqual(send.call_count, 2)
        sleep.assert_called_once_with(1.5)

    def test_tick_stops_when_own_job_completes(self):
        os.environ.update(MORN_BUILD_NOTIFY_MESSAGE_ID="123456789012345678", RUNNER_NAME="mac",
                          RUNNER_TEMP=self.temp.name)
        running, finished = self.progress_jobs(), self.progress_jobs()
        finished[0]["status"] = "completed"
        with patch.object(notify, "jobs", side_effect=[running, running, finished]), \
                patch.object(notify, "estimates", return_value={}), \
                patch.object(notify, "commit_info", return_value=("件名", "someone")), \
                patch.object(notify.time, "sleep"):
            calls = self.send_all(["tick"])
        self.assertEqual([c.method for c in calls], ["PATCH"], "An unchanged progress is not sent again")

    def test_finish_without_message_posts_new_one(self):
        with patch.object(notify, "build_payload", return_value={"embeds": []}):
            calls = self.send_all(["finish"])
        self.assertEqual(calls[0].method, "POST")

    def test_failures_are_nonfatal_and_hide_webhook(self):
        with patch.object(notify, "urlopen", side_effect=OSError(WEBHOOK)), \
                patch("sys.stderr", new_callable=io.StringIO) as stderr:
            notify.main(["start"])
        self.assertIn("::warning::", stderr.getvalue())
        self.assertNotIn("secret", stderr.getvalue())
        os.environ["MORN_BUILD_NOTIFY_WEBHOOK"] = "https://example.com/api/webhooks/1/x"
        with patch.object(notify, "urlopen") as send, patch("sys.stderr", new_callable=io.StringIO):
            notify.main(["start"])
        send.assert_not_called()

    def payload(self, status, run_jobs, log="", fields=""):
        self.config.write_text(json.dumps({
            "username": "bot", "titles": {"failure": "❌ 公開失敗"},
            "mentions": {"TsuyoshiNakami": USER, "*": "703992652391120911"},
            "results": [{"name": "Phase 1 ─ 検査", "items": [
                {"label": "準備", "job": "build", "step": "Checkout"},
                {"label": "保存", "job": "build", "step": "検査 / 保存"},
                {"label": "公開", "job": "publish"}]}],
        }))
        os.environ.update(MORN_BUILD_NOTIFY_STATUS=status, MORN_BUILD_NOTIFY_FIELDS=fields)
        with patch.object(notify, "jobs", return_value=run_jobs), patch.object(notify, "gh", return_value=log), \
                patch.object(notify, "commit_info", return_value=("[通知]を直す\n本文", "tsuyoshinakami")):
            return notify.build_payload(notify.load_config())

    def test_failure_payload_has_results_errors_and_mention(self):
        run_jobs = [{"id": 1, "name": "build", "status": "completed", "conclusion": "failure", "steps": [
                        {"name": "Checkout", "conclusion": "success"},
                        {"name": "検査 / 保存", "conclusion": "failure"}]},
                    {"id": 2, "name": "publish", "status": "completed", "conclusion": "skipped"}]
        log = ('2026-09-17T13:36:58Z     echo "::error::MornBuildNotify: mode は setup / start / finish のいずれかです"\n'
               "2026-09-17T13:36:59Z ##[error][save/a] 失敗(exit=1); 保存値が違います\n"
               "##[error][save/a] 失敗(exit=1); 保存値が違います\n"
               "##[error]Process completed with exit code 1.\n")
        payload = self.payload("failure", run_jobs, log,
                               "遊ぶ: [ここ](https://x)\\n7日で消える\n空: \n壊れた行")
        embed = payload["embeds"][0]
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        self.assertEqual((embed["title"], embed["color"]), ("❌ 公開失敗: org/repo", 15548997))
        self.assertEqual(fields["コミット"], "[\\[通知\\]を直す](https://github.com/org/repo/commit/" + "a" * 40 + ")")
        self.assertEqual(fields["Phase 1 ─ 検査"], "✅ 準備：成功\n❌ 保存：失敗\n⏭️ 公開：スキップ")
        self.assertEqual(fields["遊ぶ"], "[ここ](https://x)\n7日で消える")
        self.assertNotIn("空", fields)
        self.assertEqual(fields["ビルドエラー詳細"], "- [save/a] 失敗(exit=1); 保存値が違います")
        self.assertEqual(payload["allowed_mentions"], {"parse": [], "users": [USER]})
        self.assertEqual(payload["username"], "bot")
        self.assertLessEqual(sum(len(f["name"]) + len(f["value"]) for f in embed["fields"]), 6000)

    def test_success_payload_has_no_errors_or_mention(self):
        payload = self.payload("success", [])
        self.assertNotIn("content", payload)
        self.assertNotIn("ビルドエラー詳細", [f["name"] for f in payload["embeds"][0]["fields"]])
        self.assertTrue(payload["embeds"][0]["title"].startswith("✅ ビルド成功"))

    def test_log_excerpt_used_when_no_annotation(self):
        run_jobs = [{"id": 1, "name": "build", "status": "completed", "conclusion": "failure",
                     "steps": [{"name": "Checkout", "conclusion": "failure"}]}]
        log = "\x1b[31mfatal: reference is not a tree: deadbeef\x1b[0m\n##[error]Process completed with exit code 128."
        value = {f["name"]: f["value"] for f in self.payload("failure", run_jobs, log)["embeds"][0]["fields"]}
        self.assertEqual(value["ビルドエラー詳細"], "build / Checkout:\nfatal: reference is not a tree: deadbeef")

    def test_api_failure_keeps_notification(self):
        os.environ["MORN_BUILD_NOTIFY_NEEDS"] = json.dumps({"build": {"result": "failure"}})
        self.config.write_text("{}")
        with patch.object(notify, "jobs", side_effect=OSError), \
                patch.object(notify, "commit_info", return_value=("t", "")), patch("sys.stderr", new_callable=io.StringIO):
            payload = notify.build_payload(notify.load_config())
        fields = {f["name"]: f["value"] for f in payload["embeds"][0]["fields"]}
        self.assertIn("build: failure", fields["処理結果"])
        self.assertIn("API unavailable", fields["ビルドエラー詳細"])
        self.assertNotIn("content", payload)  # mentions 未設定なら誰も呼ばない

    def test_default_results_list_completed_jobs(self):
        self.assertEqual(notify.result_fields({}, [
            {"name": "build", "status": "completed", "conclusion": "success"},
            {"name": "notify", "status": "in_progress", "conclusion": None}]),
            [{"name": "処理結果", "value": "✅ build：成功", "inline": False}])

    def test_status_from_needs(self):
        self.assertEqual(notify.derive_status({"a": {"result": "success"}, "b": {"result": "cancelled"}}), "cancelled")
        self.assertEqual(notify.derive_status({"a": {"result": "failure"}, "b": {"result": "skipped"}}), "failure")
        self.assertEqual(notify.derive_status({"a": {"result": "success"}}), "success")
        self.assertEqual(notify.derive_status({"a": {"result": "success"}, "b": {"result": "skipped"}}), "skipped")

    def test_bounded_errors(self):
        self.assertEqual(notify.bounded(["a: " + "x" * 100], 10), "a: xxxxxx…")
        value = notify.bounded(["save/a: cause", "wonder/b: cause", "novel/c: cause"], 38)
        self.assertIn("save/a: cause", value)
        self.assertIn("ほか2件はActionsログ参照", value)
        self.assertLessEqual(len(value), 38)


if __name__ == "__main__":
    unittest.main()


class JenkinsTest(unittest.TestCase):
    """Jenkins では工程をパイプラインから受け取り、GitHub Actions の API を使わない。"""
    send_all = NotifyTest.send_all

    def setUp(self):
        NotifyTest.setUp(self)
        for key in ("GITHUB_OUTPUT", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA",
                    "GITHUB_ACTIONS", "RUNNER_TEMP"):
            os.environ.pop(key, None)
        os.environ.update({
            "JENKINS_URL": "https://jenkins.example/", "BUILD_URL": "https://jenkins.example/job/build/7/",
            "MORN_BUILD_NOTIFY_REPO": "org/repo", "GIT_COMMIT": "b" * 40,
            "MORN_BUILD_NOTIFY_DIR": str(Path(self.temp.name) / "state"),
            "MORN_BUILD_NOTIFY_HISTORY": str(Path(self.temp.name) / "history.json"),
        })
        self.config.write_text(json.dumps({"results": [{"name": "工程", "items": [
            {"label": "書き出し", "job": "Export"}, {"label": "公開", "job": "Publish"}]}]}))
        # gh はコミット情報だけに使う。取れなければ git log に戻る。
        unavailable = patch.object(notify, "gh", side_effect=OSError)
        unavailable.start()
        self.addCleanup(unavailable.stop)

    def test_stage_and_update_send_progress_without_tick(self):
        calls = self.send_all(["start"], ["stage", "Export", "in_progress"], ["update", "Web"])
        self.assertEqual([c.method for c in calls], ["POST", "PATCH", "PATCH"])
        embed = json.loads(calls[2].data)["embeds"][0]
        self.assertEqual(embed["description"], "Web")
        self.assertIn("▶️ 書き出し", embed["fields"][1]["value"])
        self.assertIn("⬜ 公開：待機中", embed["fields"][1]["value"])
        self.assertIn("(https://jenkins.example/job/build/7/console)", embed["fields"][-1]["value"])
        self.assertIn("/commit/" + "b" * 40, embed["fields"][0]["value"])

    def test_failure_reads_log_and_success_keeps_history(self):
        self.send_all(["start"], ["stage", "Export", "in_progress"], ["stage", "Export", "failure"])
        (Path(os.environ["MORN_BUILD_NOTIFY_DIR"]) / "log.txt").write_text("+ make\n::error::書き出しに失敗\n")
        os.environ["MORN_BUILD_NOTIFY_STATUS"] = "failure"
        calls = self.send_all(["finish"])
        fields = {f["name"]: f["value"] for f in json.loads(calls[0].data)["embeds"][0]["fields"]}
        self.assertEqual(fields["ビルドエラー詳細"], "- 書き出しに失敗")
        self.assertEqual(fields["工程"], "❌ 書き出し：失敗\n⏭️ 公開：スキップ")
        self.assertFalse(Path(os.environ["MORN_BUILD_NOTIFY_HISTORY"]).exists())
        os.environ["MORN_BUILD_NOTIFY_STATUS"] = "success"
        self.send_all(["stage", "Export", "success"], ["finish"])
        self.assertEqual(list(json.loads(Path(os.environ["MORN_BUILD_NOTIFY_HISTORY"]).read_text())), ["Export"])
        self.assertIn(("Export", None), notify.estimates())

    def test_structured_jenkins_results_keep_other_log_errors(self):
        directory = notify.state_dir()
        (directory / "test-results.jsonl").write_text(
            '{"version":1,"message":"setup failed"}\n'
            '{"version":1,"message":"structured only"}\n'
            '{"version":2,"message":"unsupported"}\n'
            '{"version":1,"message":false}\n'
            'truncated\n'
        )
        (directory / "log.txt").write_text("::error::setup failed\n::error::another error\n")
        self.assertEqual(notify.jenkins_error_details([]), ["- setup failed", "- structured only", "- another error"])

    def test_stage_is_ignored_on_actions(self):
        os.environ["GITHUB_ACTIONS"] = "true"
        with patch.object(notify, "warn") as warned:
            self.assertEqual(self.send_all(["stage", "Export", "in_progress"]), [])
        warned.assert_called_once()


class RelayTest(unittest.TestCase):
    """MORN_BUILD_NOTIFY_RELAY があれば webhook の代わりに同じ機械の受付へ送る。"""
    send_all = NotifyTest.send_all

    def setUp(self):
        JenkinsTest.setUp(self)
        os.environ.pop("MORN_BUILD_NOTIFY_WEBHOOK")
        os.environ.update({"MORN_BUILD_NOTIFY_RELAY": "http://127.0.0.1:8791/channels/build",
                           "MORN_BUILD_NOTIFY_RELAY_TOKEN": "t"})
        self.addCleanup(os.environ.pop, "MORN_BUILD_NOTIFY_RELAY", None)
        self.addCleanup(os.environ.pop, "MORN_BUILD_NOTIFY_RELAY_TOKEN", None)

    def test_posts_and_edits_through_relay(self):
        calls = self.send_all(["start"], ["stage", "Export", "in_progress"])
        self.assertEqual([(c.method, c.full_url) for c in calls], [
            ("POST", "http://127.0.0.1:8791/channels/build/messages"),
            ("PATCH", "http://127.0.0.1:8791/channels/build/messages/123456789012345678")])
        self.assertEqual(calls[0].get_header("Authorization"), "Bearer t")

    def test_relay_must_be_local(self):
        os.environ["MORN_BUILD_NOTIFY_RELAY"] = "https://example.com/channels/build"
        with patch.object(notify, "warn"):
            self.assertEqual(self.send_all(["start"]), [])
