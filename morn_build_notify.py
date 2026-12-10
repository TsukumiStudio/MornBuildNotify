#!/usr/bin/env python3
"""GitHub Actions の進捗と結果を、1つの Discord メッセージへ書き換えながら通知する。

使い方（action.yml が PATH と環境変数を整える）:
  morn-build-notify start           開始メッセージを送り、message_id を GITHUB_OUTPUT へ書く
  morn-build-notify update <文言>   同じメッセージの進捗文言を書き換える
  morn-build-notify tick            setup が裏で動かす。数秒ごとに工程の進み具合を書き換える
  morn-build-notify finish          結果・工程・失敗ログ・メンション付きの埋め込みへ置き換える

途中経過も完成形と同じ埋め込み（コミット・工程・ログ）で出す。工程は済・実行中・待機で並び、
実行中の工程には、前回成功した同じ workflow の所要時間から見積もったプログレスバーが付く。

通知の失敗はビルドを止めない。警告だけ出して終了コード 0 で抜ける。

Jenkins（JENKINS_URL があり GITHUB_ACTIONS が無い）では、工程を API から取らず、パイプラインが
`morn-build-notify stage <工程> <状態>` で知らせたものを MORN_BUILD_NOTIFY_DIR に溜めて使う。
裏の tick は動かさず、stage と update のたびに送る。README の「Jenkins で使う」を参照。
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

MESSAGE_ID = re.compile(r"[0-9]{17,20}\Z")
USER_AGENT = "MornBuildNotify/1.0"
COLORS = {"success": 5763719, "failure": 15548997, "cancelled": 9807270, "skipped": 9807270}
RUNNING_COLOR = 16705372
BAR = 12
# Discord の Webhook は1分に30回まで。進捗は6秒ごと（最大10回/分）に抑え、
# 同じ Webhook を使う他のビルドや start / finish の分を残す。
TICK_SECONDS = 6
TICK_LIMIT = 3 * 60 * 60
TITLES = {"success": "✅ ビルド成功", "failure": "❌ ビルド失敗",
          "cancelled": "⏹️ ビルド中止", "skipped": "⏭️ ビルドスキップ"}
STATUS_LABELS = {
    "success": "✅ 成功", "failure": "❌ 失敗", "skipped": "⏭️ スキップ",
    "cancelled": "🚫 キャンセル", "timed_out": "⏰ 時間切れ",
    "in_progress": "🔄 実行中", "queued": "⏳ 待機中",
    "neutral": "➖ 中立", "action_required": "⚠️ 要対応",
}
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT[^ ]+Z\s*")
ERROR = re.compile(r"fatal|error|script error|exception|traceback|missing|not found|failed", re.I)
ACTIONABLE = re.compile(r"##\[error\]|fatal:|script error|exception|traceback", re.I)
GENERIC_EXIT = re.compile(r"exit(?:ed|ing)?\s+(?:with\s+)?(?:code\s+)?[1-9]\d*\b", re.I)
# 行頭だけを見る。ログに残る step 本文の `echo "::error::…"` は拾わない。
ANNOTATION = re.compile(r"(?:##\[error\]|::error(?:\s[^:]*)?::)(.*)")


def warn(message):
    print(f"::warning::{message}", file=sys.stderr)


def on_jenkins():
    return bool(os.environ.get("JENKINS_URL")) and not os.environ.get("GITHUB_ACTIONS")


def repo():
    return os.environ["MORN_BUILD_NOTIFY_REPO" if on_jenkins() else "GITHUB_REPOSITORY"]


def run_url():
    if on_jenkins():
        return os.environ["BUILD_URL"]
    return f"https://github.com/{repo()}/actions/runs/{os.environ['GITHUB_RUN_ID']}"


def log_link():
    return f"[Jenkinsを開く]({run_url()}console)" if on_jenkins() else f"[GitHub Actionsを開く]({run_url()})"


def state_dir():
    """Jenkins の1ビルド分の置き場（工程・メッセージID・ログ）。"""
    path = Path(os.environ["MORN_BUILD_NOTIFY_DIR"])
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_config():
    path = Path(os.environ.get("MORN_BUILD_NOTIFY_CONFIG") or ".github/morn-build-notify.json")
    if not path.is_file():
        return {}
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("設定ファイルはJSONオブジェクトにしてください")
    return config


# --- Discord 送信 ---------------------------------------------------------

def webhook_url():
    parts = urlsplit(os.environ["MORN_BUILD_NOTIFY_WEBHOOK"])
    if (parts.scheme != "https" or parts.hostname not in {"discord.com", "discordapp.com"}
            or not re.fullmatch(r"/api/webhooks/[0-9]+/[^/]+", parts.path)):
        raise ValueError
    return parts


def relay_url():
    """MORN_BUILD_NOTIFY_RELAY（同じ機械の受付。MornDiscordBot の relay.py）。webhook と同じ形で受け、bot として投稿する。"""
    value = os.environ.get("MORN_BUILD_NOTIFY_RELAY", "")
    if not value:
        return None
    parts = urlsplit(value)
    if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError
    return parts


def request(method, payload, *, wait=False, message_id=None):
    relay = relay_url()
    parts = relay or webhook_url()
    path = parts.path + ("/messages" if relay and method == "POST" else "") + (f"/messages/{message_id}" if message_id else "")
    query = "&".join(q for q in (parts.query, "wait=true" if wait and not relay else "") if q)
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if relay:
        headers["Authorization"] = "Bearer " + os.environ.get("MORN_BUILD_NOTIFY_RELAY_TOKEN", "")
    req = Request(urlunsplit((parts.scheme, parts.netloc, path, query, "")), data=body, method=method, headers=headers)
    for attempt in range(2):
        try:
            with urlopen(req, timeout=10) as response:
                return json.loads(response.read()) if response.status != 204 else {}
        except HTTPError as error:
            # 回数制限に当たったら、Discord が示す時間だけ待って一度だけやり直す。
            if error.code != 429 or attempt:
                raise
            retry = json.loads(error.read() or b"{}").get("retry_after", 2)
            time.sleep(min(float(retry), 30.0))


def message_id():
    value = os.environ.get("MORN_BUILD_NOTIFY_MESSAGE_ID", "")
    if not value and on_jenkins() and (state_dir() / "message_id").is_file():
        value = (state_dir() / "message_id").read_text(encoding="utf-8").strip()
    return value if MESSAGE_ID.fullmatch(value) else None


def mention_file():
    """失敗メンションのIDを、同じ run の次の試行へ渡す置き場（action が Actions の cache で運ぶ）。"""
    value = os.environ.get("MORN_BUILD_NOTIFY_MENTION_FILE", "")
    return Path(value) if value else None


def retract_previous_mention():
    """前の試行が送った失敗メンションを消す。再実行で成功したのに「失敗しました」が残らないように。"""
    path = mention_file()
    if path is None or not path.is_file():
        return
    previous = path.read_text(encoding="utf-8").strip()
    path.unlink()
    if not MESSAGE_ID.fullmatch(previous):
        return
    try:
        request("DELETE", None, message_id=previous)
    except HTTPError as error:
        # 手で消された後なら 404。消せなくても結果の通知は止めない。
        if error.code != 404:
            warn(f"前回の失敗メンションを消せません: HTTP {error.code}")


def post(payload):
    sent = request("POST", payload, wait=True)["id"]
    if not isinstance(sent, str) or not MESSAGE_ID.fullmatch(sent):
        raise ValueError
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as file:
            file.write(f"message_id={sent}\n")
    if on_jenkins():
        (state_dir() / "message_id").write_text(sent, encoding="utf-8")


def progress_content(config, phase):
    name = config.get("name") or repo().split("/")[-1]
    url = run_url() if on_jenkins() else f"{run_url()}/attempts/{os.environ['GITHUB_RUN_ATTEMPT']}"
    return f"{name} ビルド進捗\n{repo()}@{sha()[:7]}\n{phase[:1500]}\n{url}"


def phase_path():
    base = state_dir() if on_jenkins() else Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
    return base / "morn-build-notify-phase.txt"


# --- GitHub API -----------------------------------------------------------

def gh(*args):
    return subprocess.run(["gh", "api", "--allow-escape-sequences", *args], capture_output=True,
                          text=True, timeout=20, check=True).stdout


def jenkins_stages():
    path = state_dir() / "stages.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


def mark_stage(name, status):
    """Jenkins の工程を Actions の job と同じ形（name・status・conclusion・時刻）で残す。"""
    now = datetime.now(timezone.utc).isoformat()
    stages = [s for s in jenkins_stages() if s["name"] != name]
    previous = next((s for s in jenkins_stages() if s["name"] == name), {})
    entry = {"name": name, "steps": [], "started_at": previous.get("started_at") or now}
    if status == "in_progress":
        entry.update(status="in_progress", started_at=now)
    else:
        entry.update(status="completed", conclusion=status, completed_at=now)
    (state_dir() / "stages.json").write_text(json.dumps([*stages, entry], ensure_ascii=False), encoding="utf-8")


def save_history(run_jobs):
    """成功したビルドの工程ごとの所要秒数を、次のビルドの見積もりに残す。"""
    if path := os.environ.get("MORN_BUILD_NOTIFY_HISTORY"):
        found = {job["name"]: duration for job in run_jobs if (duration := seconds(job)) is not None}
        Path(path).write_text(json.dumps(found, ensure_ascii=False), encoding="utf-8")


def jobs():
    if on_jenkins():
        return jenkins_stages()
    endpoint = (f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
                f"/attempts/{os.environ['GITHUB_RUN_ATTEMPT']}/jobs")
    return [job for page in json.loads(gh("--paginate", "--slurp", endpoint)) for job in page["jobs"]]


def sha():
    if on_jenkins():
        return os.environ.get("MORN_BUILD_NOTIFY_SHA") or os.environ["GIT_COMMIT"]
    return os.environ.get("MORN_BUILD_NOTIFY_SHA") or os.environ["GITHUB_SHA"]


def commit_info():
    """コミット件名と作者の GitHub ログイン名。取れない部分は空。"""
    # push イベントの件名は github.sha のもの。別のコミットを載せるときは API から取る。
    title = os.environ.get("MORN_BUILD_NOTIFY_COMMIT_TITLE", "") if sha() == os.environ.get("GITHUB_SHA") else ""
    author = ""
    try:
        commit = json.loads(gh(f"repos/{repo()}/commits/{sha()}"))
        title = title or commit["commit"]["message"]
        author = (commit.get("author") or {}).get("login") or ""
    except (KeyError, TypeError, OSError, subprocess.SubprocessError, json.JSONDecodeError):
        warn("コミット情報を取得できませんでした")
    if not title and on_jenkins():
        title = subprocess.run(["git", "log", "-1", "--format=%B", sha()], capture_output=True, text=True,
                               timeout=20).stdout.strip()
    return title or "コミット名を取得できませんでした", author


# --- 埋め込みの組み立て ---------------------------------------------------

def derive_status(needs):
    results = [job.get("result") for job in needs.values() if isinstance(job, dict)]
    if "cancelled" in results:
        return "cancelled"
    if "failure" in results:
        return "failure"
    return "success" if results and all(r == "success" for r in results) else "skipped"


def status_line(label, result):
    icon, text = STATUS_LABELS.get(result, "❔ 不明").split(" ", 1)
    return f"{icon} {label}：{text}"


def result_fields(config, run_jobs):
    """config の results（段ごとの job/step 対応）か、既定では job ごとの結論を並べる。"""
    def conclusion(job_name, step_name=None):
        job = next((j for j in run_jobs if j.get("name") == job_name), {})
        if step_name is None:
            return job.get("conclusion") or job.get("status") or "skipped"
        return next((s.get("conclusion") or s.get("status") or "unknown" for s in job.get("steps", [])
                     if s.get("name") == step_name), "skipped")

    groups = config.get("results")
    if not groups:
        lines = [status_line(j.get("name", "?"), j.get("conclusion")) for j in run_jobs
                 if j.get("status") == "completed"]
        return [{"name": "処理結果", "value": "\n".join(lines), "inline": False}] if lines else []
    return [{"name": group["name"],
             "value": "\n".join(status_line(item["label"], conclusion(item["job"], item.get("step")))
                                for item in group["items"]),
             "inline": False}
            for group in groups]


def room(embed, fields, name):
    used = sum(len(str(embed.get(key, ""))) for key in ("title", "description"))
    used += sum(len(str(field.get(key, ""))) for field in fields for key in ("name", "value"))
    return max(0, min(1024, 6000 - used - len(name)))


def extra_fields(text):
    """`名前: 値` を1行1項目で受け取る。値の `\\n` は改行にし、値が空の行は出さない。"""
    fields = []
    for line in text.splitlines():
        name, sep, value = line.partition(": ")
        value = value.replace("\\n", "\n").strip()
        if sep and name.strip() and value:
            fields.append({"name": name.strip()[:256], "value": value[:1024]})
    return fields


def clean(line):
    line = ANSI.sub("", line).replace("\r", "")
    line = TIMESTAMP.sub("", line).strip()
    return re.sub(r"^##\[[^]]+\]\s*", "", line)


def excerpt(log, limit=860):
    raw = log.splitlines()
    lines = [line for line in map(clean, raw) if line]
    actionable = []
    for index, line in enumerate(raw):
        if ACTIONABLE.search(line):
            detail = clean(line)
            if index + 1 < len(raw) and clean(raw[index + 1]).startswith("at:"):
                detail += "\n" + clean(raw[index + 1])
            actionable.append(detail)
    useful = actionable or [line for line in lines if ERROR.search(line)]
    useful = [line for line in useful if not GENERIC_EXIT.search(line)] or useful
    useful.sort(key=len, reverse=True)
    selected = []
    for line in useful or list(reversed(lines)):
        if line not in selected:
            selected.append(line)
        if len(selected) == 3:
            break
    if not selected:
        return "ログにエラー詳細がありません。"
    text = "\n".join(selected)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def annotations(log):
    """`::error` で出したエラーを、ログの順に重複なく返す。終了コードだけの行は除く。"""
    found = []
    for raw in log.splitlines():
        match = ANNOTATION.match(TIMESTAMP.sub("", ANSI.sub("", raw)))
        if not match:
            continue
        message = match[1].strip()
        message = message.replace("%0D", "").replace("%0A", " ").replace("%25", "%")[:300]
        if message and not GENERIC_EXIT.search(message) and message not in found:
            found.append(message)
    return found


def log_name():
    return "Jenkins" if on_jenkins() else "Actions"


def bounded(details, limit):
    if details and limit and len(details[0]) > limit:
        return details[0][:limit - 1] + "…"
    lines = []
    for detail in details:
        omitted = len(details) - len(lines) - 1
        suffix = f"\nほか{omitted}件は{log_name()}ログ参照" if omitted else ""
        if len("\n".join([*lines, detail]) + suffix) > limit:
            break
        lines.append(detail)
    omitted = len(details) - len(lines)
    if omitted:
        suffix = f"ほか{omitted}件は{log_name()}ログ参照"
        while lines and len("\n".join([*lines, suffix])) > limit:
            lines.pop()
            omitted += 1
            suffix = f"ほか{omitted}件は{log_name()}ログ参照"
        if len("\n".join([*lines, suffix])) <= limit:
            lines.append(suffix)
    return "\n".join(lines)


def error_details(run_jobs):
    if on_jenkins():
        return jenkins_error_details(run_jobs)
    details = []
    for job in run_jobs:
        if job.get("conclusion") not in {"failure", "timed_out"}:
            continue
        log = gh(f"repos/{repo()}/actions/jobs/{job['id']}/logs")
        found = annotations(log)
        if found:
            details.extend(f"- {message}" for message in found)
        else:
            step = next((s.get("name") for s in job.get("steps", [])
                         if s.get("conclusion") in {"failure", "timed_out"}), "失敗ステップ")
            details.append(f"{job.get('name', '失敗ジョブ')} / {step}:\n{excerpt(log)}")
    return details


def jenkins_result_messages(path):
    """Read optional failure records from the producer without making network calls."""
    messages = []
    try:
        with path.open(encoding="utf-8", errors="replace") as records:
            for line in records:
                try:
                    result = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(result, dict) or result.get("version") != 1:
                    continue
                message = result.get("message")
                if not isinstance(message, str):
                    continue
                message = " ".join(message.splitlines()).strip()[:300]
                if message and message not in messages:
                    messages.append(message)
    except OSError:
        pass
    return messages


def jenkins_error_details(run_jobs):
    """Jenkins のログはビルド1本分（パイプラインが MORN_BUILD_NOTIFY_DIR/log.txt に書く）。"""
    failed = [job["name"] for job in run_jobs if job.get("conclusion") in {"failure", "timed_out"}]
    path = state_dir() / "log.txt"
    log = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    found = jenkins_result_messages(path.with_name("test-results.jsonl"))
    found = list(dict.fromkeys([*found, *annotations(log)]))
    if found:
        return [f"- {message}" for message in found]
    return [f"{failed[0] if failed else '失敗工程'}:\n{excerpt(log)}"] if log else []


def mention(config, author):
    users = {login.lower(): user for login, user in (config.get("mentions") or {}).items()}
    user_id = str(users.get(author.lower(), users.get("*", "")))
    if not MESSAGE_ID.fullmatch(user_id):
        return {}
    text = config.get("mention-message", "ビルドが失敗しました。確認をお願いします。")
    return {"content": f"<@{user_id}> {text}", "allowed_mentions": {"parse": [], "users": [user_id]}}


def build_payload(config):
    needs = json.loads(os.environ.get("MORN_BUILD_NOTIFY_NEEDS") or "{}")
    status = os.environ.get("MORN_BUILD_NOTIFY_STATUS") or derive_status(needs)
    if status not in COLORS:
        warn(f"status は {'/'.join(COLORS)} のいずれかにしてください: {status}")
        status = "failure"
    title, author = commit_info()
    subject = title.split("\n")[0][:350].replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    embed = {"title": f"{({**TITLES, **config.get('titles', {})})[status]}: {repo()}", "color": COLORS[status]}
    fields = [{"name": "コミット", "value": f"[{subject}](https://github.com/{repo()}/commit/{sha()})"}]
    try:
        run_jobs = jobs()
    except (KeyError, OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        warn(f"工程結果を取得できません: {type(error).__name__}")
        run_jobs = None
    if run_jobs is None:
        summary = " / ".join(f"{name}: {job.get('result')}" for name, job in needs.items())
        fields.append({"name": "処理結果", "value": ("GitHub APIから工程結果を取得できませんでした"
                                                   + (f"（{summary}）" if summary else ""))[:1024]})
    else:
        for field in result_fields(config, run_jobs):
            if len(fields) >= 20 or len(field["value"]) > room(embed, fields, field["name"]):
                break
            fields.append(field)
    fields.append({"name": "ログ", "value": log_link()})
    for field in extra_fields(os.environ.get("MORN_BUILD_NOTIFY_FIELDS", "")):
        if len(fields) < 24 and len(field["value"]) <= room(embed, fields, field["name"]):
            fields.append(field)
    payload = {"embeds": [embed]}
    if config.get("username"):
        payload["username"] = config["username"]
    if status == "failure":
        if config.get("errors", True):
            details = []
            if run_jobs is not None:
                try:
                    details = error_details(run_jobs)
                except (KeyError, OSError, subprocess.SubprocessError) as error:
                    warn(f"ビルドエラー詳細を取得できません: {type(error).__name__}")
            details = details or ["GitHub API unavailable: ビルドエラー詳細を取得できませんでした。"]
            value = bounded(details, room(embed, fields, "ビルドエラー詳細"))
            if value:
                fields.append({"name": "ビルドエラー詳細", "value": value, "inline": False})
        payload.update(mention(config, author))
    embed["fields"] = fields
    return payload


# --- 途中経過 -------------------------------------------------------------

def parse_time(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


def seconds(entry):
    start, end = parse_time(entry.get("started_at")), parse_time(entry.get("completed_at"))
    return (end - start).total_seconds() if start and end else None


def estimates():
    """前回成功した同じ workflow の run から、(job名, step名 or None) ごとの所要秒数。取れなければ空。"""
    if on_jenkins():
        try:
            return {(name, None): value for name, value in
                    json.loads(Path(os.environ["MORN_BUILD_NOTIFY_HISTORY"]).read_text(encoding="utf-8")).items()}
        except (KeyError, OSError, ValueError, AttributeError):
            return {}
    repo, run_id = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"]
    try:
        workflow = json.loads(gh(f"repos/{repo}/actions/runs/{run_id}"))["workflow_id"]
        runs = json.loads(gh(f"repos/{repo}/actions/workflows/{workflow}/runs?status=success&per_page=5"))
        previous = next(r["id"] for r in runs["workflow_runs"] if str(r["id"]) != run_id)
        found = {}
        for job in json.loads(gh(f"repos/{repo}/actions/runs/{previous}/jobs"))["jobs"]:
            for key, entry in [(None, job), *((s.get("name"), s) for s in job.get("steps", []))]:
                if (duration := seconds(entry)) is not None:
                    found[(job.get("name"), key)] = duration
        return found
    except (KeyError, StopIteration, OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {}


def bar(elapsed, estimate):
    """見積もりがあれば進み具合、無ければ経過に合わせて流れる光。"""
    if estimate:
        ratio = min(elapsed / estimate, 0.95)
        filled = max(1, round(ratio * BAR))
        return f"{'▰' * filled}{'▱' * (BAR - filled)} {int(ratio * 100)}%"
    head = int(elapsed // TICK_SECONDS) % BAR
    return "".join("▰" if i == head else "▱" for i in range(BAR)) + f" {int(elapsed)}秒"


def progress_line(label, entry, estimate, now):
    status = entry.get("status")
    if status == "completed":
        return status_line(label, entry.get("conclusion"))
    if status == "in_progress":
        started = parse_time(entry.get("started_at"))
        elapsed = max(0.0, (now - started).total_seconds()) if started else 0.0
        return f"▶️ {label}：{bar(elapsed, estimate)}"
    return f"⬜ {label}：待機中"


def progress_items(config, run_jobs):
    """(表示名, 工程の状態, 見積もりの鍵) を段ごとに。設定が無ければ job ごと。"""
    groups = config.get("results")
    if not groups:
        return [("処理", [(j.get("name", "?"), j, (j.get("name"), None)) for j in run_jobs])]
    result = []
    for group in groups:
        items = []
        for item in group["items"]:
            job = next((j for j in run_jobs if j.get("name") == item["job"]), {})
            step = item.get("step")
            entry = job if step is None else next((s for s in job.get("steps", []) if s.get("name") == step), {})
            items.append((item["label"], entry, (item["job"], step)))
        result.append((group["name"], items))
    return result


def progress_payload(config, run_jobs, found, phase, commit, now=None):
    now = now or datetime.now(timezone.utc)
    groups = progress_items(config, run_jobs)
    entries = [entry for _, items in groups for _, entry, _ in items]
    done = sum(entry.get("status") == "completed" for entry in entries)
    title = config.get("titles", {}).get("running", "🔄 ビルド中")
    embed = {"title": f"{title}（{done}/{len(entries)}）: {repo()}", "color": RUNNING_COLOR}
    if phase:
        embed["description"] = phase[:1500]
    subject = commit.split("\n")[0][:350].replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    fields = [{"name": "コミット", "value": f"[{subject}](https://github.com/{repo()}/commit/{sha()})"}]
    for name, items in groups:
        lines = [progress_line(label, entry, found.get(key), now) for label, entry, key in items]
        if lines:
            fields.append({"name": name, "value": "\n".join(lines)[:1024], "inline": False})
    fields.append({"name": "ログ", "value": log_link()})
    embed["fields"] = fields[:25]
    payload = {"content": "", "embeds": [embed], "allowed_mentions": {"parse": []}}
    if config.get("username"):
        payload["username"] = config["username"]
    return payload


def read_phase():
    try:
        return phase_path().read_text(encoding="utf-8")
    except OSError:
        return ""


def send_progress(config, found, commit, *, post_new=False):
    """工程を取れなければ、従来の文字だけの進捗に戻す。"""
    phase = read_phase()
    try:
        payload = progress_payload(config, jobs(), found, phase, commit)
    except (KeyError, OSError, subprocess.SubprocessError, json.JSONDecodeError):
        payload = {"content": progress_content(config, phase or "ビルド中"), "embeds": [],
                   "allowed_mentions": {"parse": []}}
    if post_new:
        post(payload)
    else:
        request("PATCH", payload, message_id=message_id())


def own_job(run_jobs):
    runner = os.environ.get("RUNNER_NAME")
    return next((j.get("id") for j in run_jobs
                 if j.get("status") == "in_progress" and runner and j.get("runner_name") == runner), None)


def tick(config):
    """自分の job が終わるまで、数秒ごとにプログレスバーを進める。"""
    found, (commit, _) = estimates(), commit_info()
    mine, sent = None, None
    deadline = time.monotonic() + TICK_LIMIT
    while time.monotonic() < deadline:
        run_jobs = jobs()
        mine = mine or own_job(run_jobs)
        job = next((j for j in run_jobs if j.get("id") == mine), None)
        if mine and (not job or job.get("status") == "completed"):
            return
        payload = progress_payload(config, run_jobs, found, read_phase(), commit)
        if payload != sent:
            request("PATCH", payload, message_id=message_id())
            sent = payload
        time.sleep(TICK_SECONDS)


# --- 入口 -----------------------------------------------------------------

STAGE_STATES = ("in_progress", "success", "failure", "cancelled", "skipped")


def jenkins_commit_title():
    """stage・update のたびに API を引かないよう、コミット件名は start のときの分を使い回す。"""
    path = state_dir() / "commit.txt"
    if not path.is_file():
        path.write_text(commit_info()[0], encoding="utf-8")
    return path.read_text(encoding="utf-8")


def main(args):
    try:
        command = args[0] if args else ""
        config = load_config()
        if command == "start" and len(args) == 1:
            phase_path().write_text("ビルド開始", encoding="utf-8")
            commit = jenkins_commit_title() if on_jenkins() else commit_info()[0]
            send_progress(config, estimates(), commit, post_new=True)
        elif command == "update" and len(args) >= 2:
            # 送るのは setup が裏で動かす tick。ここで送ると回数制限に近づき、
            # 各 step には GitHub API のトークンも無い。Jenkins には tick が無いのでここで送る。
            phase_path().write_text(" ".join(args[1:]), encoding="utf-8")
            if on_jenkins() and message_id():
                send_progress(config, estimates(), jenkins_commit_title())
        elif command == "stage" and len(args) == 3 and on_jenkins() and args[2] in STAGE_STATES:
            mark_stage(args[1], args[2])
            if message_id():
                send_progress(config, estimates(), jenkins_commit_title())
        elif command == "tick" and len(args) == 1:
            if message_id():
                tick(config)
        elif command == "finish" and len(args) == 1:
            payload = build_payload(config)
            if on_jenkins() and os.environ.get("MORN_BUILD_NOTIFY_STATUS") == "success":
                save_history(jenkins_stages())
            retract_previous_mention()
            if message_id():
                # 編集で足したメンションは Discord が通知しないので、メンションだけ別に投稿する。
                ping = {key: payload.pop(key) for key in ("content", "allowed_mentions") if key in payload}
                request("PATCH", {**payload, "content": "", "allowed_mentions": {"parse": []}},
                        message_id=message_id())
                if ping:
                    sent = request("POST", {**ping, **({"username": payload["username"]} if "username" in payload else {})},
                                   wait=True).get("id", "")
                    path = mention_file()
                    if path is not None and isinstance(sent, str) and MESSAGE_ID.fullmatch(sent):
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(sent, encoding="utf-8")
            else:
                payload.setdefault("content", "")
                payload.setdefault("allowed_mentions", {"parse": []})
                post(payload)
        elif command == "payload" and len(args) == 1:
            # 送信せずに組み立て結果だけを見る（確認・テスト用）。
            print(json.dumps(build_payload(config), ensure_ascii=False, indent=2))
        else:
            warn("引数は start / update <文言> / stage <工程> <状態>（Jenkins） / finish / payload のいずれかです")
    except Exception:
        # urllib や JSON の例外には Webhook URL や応答本文が含まれうるので出さない。
        warn("Discord通知に失敗しました（処理は継続します）")


if __name__ == "__main__":
    main(sys.argv[1:])
