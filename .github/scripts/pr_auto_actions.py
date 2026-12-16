#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PR自動マージ→デプロイ確認 (GitHub Actions版, repo内蔵)

PC常駐版 pr_auto.py (5分ポーリング, 7repo走査) の移行先。
各repoの .github/workflows/pr-auto-merge.yml からイベント駆動で起動し、
自repoのみを対象に現行条件を再現する。

- マージ条件: ブランチprefix feat/fix/chore/docs/refactor/perf/claude/、
  draft除外、除外ラベル manual/wip/destructive/breaking/breaking-change/
  do-not-merge、tagdeck #46/#47/#48除外、mergeable=MERGEABLE、
  CI全PASS (SUCCESS/NEUTRAL/SKIPPED) またはCIなし。squashマージ+ブランチ削除。
  自ワークフロー自身のチェックはCI判定から除外する (自己参照回避)。
  forkからのPR (isCrossRepository) は対象外 (pull_request契機では
  GITHUB_TOKENが読み取り専用になるため。PC版との差分)。
- GITHUB_TOKENによるマージはpushイベントを発火させないため、マージ後に
  on.push(branches: main相当)+workflow_dispatch を持つワークフローを
  PR変更ファイルとpaths照合のうえ workflow_dispatch で再発火する。
- mainのデプロイWorkflow結果を後続実行で確認 (pending_deploys, 40分timeout,
  Cloudflare cron上限error 10072は既知扱い)。状態はActions cacheで永続化。
- 連続失敗3回でhalt。notify-gwへイベント送信+heartbeat (鍵はsecret
  NOTIFY_GW_KEY)。送信不可でもログに残す。
- halt解除はActions cache (key prefix: pr-auto-state-) の削除で行う。
"""
import base64
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

STATE_PATH = os.environ.get("STATE_PATH", ".pr-auto-state/state.json")
FULL_REPO = os.environ.get("GITHUB_REPOSITORY", "")  # owner/repo
OWNER, _, REPO = FULL_REPO.partition("/")

BRANCH_PREFIXES = ("feat/", "fix/", "chore/", "docs/", "refactor/", "perf/", "claude/")
EXCLUDE_LABELS = {"manual", "wip", "destructive", "breaking", "breaking-change", "do-not-merge"}
EXCLUDE_PRS = {("tagdeck", 46), ("tagdeck", 47), ("tagdeck", 48)}
PASS_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
MAX_CONSECUTIVE_FAILURES = 3
DEPLOY_TIMEOUT_MIN = 40
SELF_WORKFLOW_NAME = "PR Auto Merge"
SELF_CHECK_NAMES = {"pr-auto-merge", SELF_WORKFLOW_NAME}

NOTIFY_URL = "https://notify-gw.bb25xp.workers.dev/event"
HEARTBEAT_URL = "https://notify-gw.bb25xp.workers.dev/heartbeat"
AGENT_ID = "pr-automation"

DRY_RUN = "--dry-run" in sys.argv


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def log(msg):
    print("%s %s" % (now_iso(), msg), flush=True)


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"consecutive_failures": 0, "halted": False, "pending_deploys": [], "seen": {}}


def save_state(st):
    os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def gh(args, timeout=120):
    r = subprocess.run(["gh"] + args, capture_output=True, timeout=timeout)
    out = (r.stdout or b"").decode("utf-8", "replace").strip()
    err = (r.stderr or b"").decode("utf-8", "replace").strip()
    return r.returncode, out, err


def gh_json(args, timeout=120):
    rc, out, err = gh(args, timeout)
    if rc != 0:
        raise RuntimeError("gh %s failed: %s" % (" ".join(args[:3]), err[:300]))
    return json.loads(out) if out else None


def send_event(action, severity, result, target=None, summary=None, evidence_url=None, meta=None):
    body = {"agent_id": AGENT_ID, "action": action, "severity": severity, "result": result}
    if target:
        body["target"] = target
    if summary:
        body["summary"] = summary
    if evidence_url:
        body["evidence_url"] = evidence_url
    meta = dict(meta or {})
    meta.setdefault("repo", REPO)
    meta.setdefault("source", "github-actions")
    body["meta"] = meta
    rec = {"ts": now_iso(), **body, "notify_sent": False}
    key = os.environ.get("NOTIFY_GW_KEY", "")
    if key and not DRY_RUN:
        try:
            req = urllib.request.Request(
                NOTIFY_URL,
                data=json.dumps(body).encode("utf-8"),
                headers={"x-run-key": key, "Content-Type": "application/json",
                         "User-Agent": "pr-automation/1.0 (+https://github.com/tagtech-jp/notify-gw)"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                rec["notify_sent"] = resp.status < 300
                rec["notify_status"] = resp.status
        except Exception as e:
            rec["notify_error"] = str(e)[:200]
    log("EVENT %s" % json.dumps(rec, ensure_ascii=False))
    return rec


def send_heartbeat():
    key = os.environ.get("NOTIFY_GW_KEY", "")
    if not key or DRY_RUN:
        return
    try:
        req = urllib.request.Request(
            HEARTBEAT_URL,
            data=json.dumps({"agent_id": AGENT_ID}).encode("utf-8"),
            headers={"x-run-key": key, "Content-Type": "application/json",
                     "User-Agent": "pr-automation/1.0 (+https://github.com/tagtech-jp/notify-gw)"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:
        pass


def evaluate_pr(repo, pr):
    """戻り値: (decision, reason) decision: merge/skip-ci-fail/skip-ci-pending/skip-conflict/skip-excluded/skip-unknown"""
    num = pr["number"]
    if (repo, num) in EXCLUDE_PRS:
        return "skip-excluded", "旧PR除外"
    if pr.get("isDraft"):
        return "skip-excluded", "ドラフト"
    if pr.get("isCrossRepository"):
        return "skip-excluded", "fork PR対象外"
    labels = {l["name"].lower() for l in pr.get("labels", [])}
    hit = labels & EXCLUDE_LABELS
    if hit:
        return "skip-excluded", "除外ラベル:%s" % ",".join(sorted(hit))
    head = pr.get("headRefName", "")
    if not head.startswith(BRANCH_PREFIXES):
        return "skip-excluded", "対象外ブランチ:%s" % head
    if pr.get("baseRefName") not in (None, "main"):
        return "skip-excluded", "対象外base:%s" % pr.get("baseRefName")
    mergeable = pr.get("mergeable")
    if mergeable == "CONFLICTING":
        return "skip-conflict", "コンフリクト"
    if mergeable != "MERGEABLE":
        return "skip-unknown", "mergeable=%s" % mergeable
    rollup = pr.get("statusCheckRollup") or []
    # 自ワークフロー自身のチェックは判定から除外 (自己参照で永久pendingになるため)
    rollup = [c for c in rollup
              if (c.get("name") or c.get("context") or "") not in SELF_CHECK_NAMES
              and c.get("workflowName") != SELF_WORKFLOW_NAME]
    if not rollup:
        return "merge", "CIなし(mergeable)"
    pending = []
    failed = []
    for c in rollup:
        status = (c.get("status") or "").upper()
        concl = (c.get("conclusion") or "").upper()
        name = c.get("name") or c.get("context") or "?"
        # StatusContext は status に結論が入る形式がある
        if not concl and status in ("SUCCESS", "FAILURE", "ERROR", "PENDING", "EXPECTED"):
            if status == "SUCCESS":
                continue
            if status in ("PENDING", "EXPECTED"):
                pending.append(name)
            else:
                failed.append("%s=%s" % (name, status))
            continue
        if status != "COMPLETED":
            pending.append(name)
        elif concl not in PASS_CONCLUSIONS:
            failed.append("%s=%s" % (name, concl))
    if failed:
        return "skip-ci-fail", "CI失敗:%s" % ";".join(failed[:5])
    if pending:
        return "skip-ci-pending", "CI実行中:%s" % ";".join(pending[:5])
    return "merge", "CI全PASS"


# ---------- push契機ワークフローの再発火 ----------

def glob_match(pattern, path):
    """GitHub pathsフィルタのglob (**, *, ?) を近似判定する。"""
    pat = pattern.strip().strip("'\"")
    if not pat:
        return False
    if pat.startswith("!"):
        return False  # 否定パターンは呼び出し側で扱う
    regex = ""
    i = 0
    while i < len(pat):
        c = pat[i]
        if pat.startswith("**/", i):
            regex += "(?:.*/)?"
            i += 3
        elif pat.startswith("/**", i) and i + 3 == len(pat):
            regex += "(?:/.*)?"
            i += 3
        elif pat.startswith("**", i):
            regex += ".*"
            i += 2
        elif c == "*":
            regex += "[^/]*"
            i += 1
        elif c == "?":
            regex += "[^/]"
            i += 1
        elif c == "[":
            j = pat.find("]", i)
            if j == -1:
                regex += re.escape(c)
                i += 1
            else:
                regex += pat[i:j + 1]
                i = j + 1
        else:
            regex += re.escape(c)
            i += 1
    return re.match("^" + regex + "$", path) is not None


def paths_match(patterns, files):
    """pathsフィルタ: いずれかのファイルが (否定を除き) 一致すればTrue。"""
    if patterns is None:
        return True
    positives = [p for p in patterns if not p.strip().startswith("!")]
    negatives = [p.strip()[1:] for p in patterns if p.strip().startswith("!")]
    for f in files:
        if any(glob_match(p, f) for p in positives) and not any(glob_match(p, f) for p in negatives):
            return True
    return False


def parse_on_section(text):
    """ワークフローYAMLの on: セクションを最小限パースする。

    戻り値: {"events": set, "push": {"branches": list|None,
    "branches-ignore": list|None, "paths": list|None,
    "paths-ignore": list|None, "tags_only": bool}}
    対応形式: on: [push, workflow_dispatch] / on: push /
    on:\\n  push:\\n    branches: [main] または - main 形式。
    """
    lines = text.splitlines()
    result = {"events": set(), "push": {"branches": None, "branches-ignore": None,
                                        "paths": None, "paths-ignore": None, "tags_only": False}}
    start = None
    inline = None
    for idx, line in enumerate(lines):
        m = re.match(r"^['\"]?on['\"]?\s*:\s*(.*)$", line)
        if m:
            start = idx
            inline = m.group(1).strip()
            break
    if start is None:
        return result
    if inline:
        # on: [push, workflow_dispatch] / on: push / on: {push: {...}}
        names = re.findall(r"[A-Za-z_]+", inline)
        result["events"] = {n for n in names if n in
                            ("push", "pull_request", "workflow_dispatch", "schedule",
                             "check_suite", "workflow_run", "release", "issues")}
        if "push" in result["events"] and "branches" not in inline and "paths" not in inline:
            pass  # フィルタなしpush
        return result
    # ブロック形式: 次のトップレベルキーまで
    block = []
    for line in lines[start + 1:]:
        if re.match(r"^[A-Za-z_'\"]", line):
            break
        block.append(line)
    current_event = None
    current_key = None
    push_keys = ("branches", "branches-ignore", "paths", "paths-ignore", "tags", "tags-ignore")
    for line in block:
        if not line.strip() or line.strip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent <= 2 and not stripped.startswith("- "):
            m = re.match(r"^['\"]?([A-Za-z_]+)['\"]?\s*:\s*(.*)$", stripped)
            if m:
                current_event = m.group(1)
                result["events"].add(current_event)
                current_key = None
                continue
        if current_event != "push":
            continue
        m = re.match(r"^([A-Za-z-]+)\s*:\s*(.*)$", stripped)
        if m and m.group(1) in push_keys and not stripped.startswith("- "):
            current_key = m.group(1)
            rest = m.group(2).strip()
            if current_key in ("tags", "tags-ignore"):
                result["push"]["tags_only"] = True
                continue
            if rest.startswith("["):
                items = [x.strip().strip("'\"") for x in rest.strip("[]").split(",") if x.strip()]
                result["push"][current_key] = items
            elif rest:
                result["push"][current_key] = [rest.strip("'\"")]
            else:
                result["push"][current_key] = []
            continue
        if stripped.startswith("- ") and current_key in result["push"] \
                and isinstance(result["push"][current_key], list):
            result["push"][current_key].append(stripped[2:].strip().strip("'\""))
    # branches指定があればtags_onlyではない
    if result["push"]["branches"] is not None or result["push"]["branches-ignore"] is not None:
        result["push"]["tags_only"] = False
    return result


def dispatch_push_workflows(pr_num, changed_files):
    """マージ後にpush契機ワークフローをworkflow_dispatchで再発火する。

    戻り値: dispatchしたワークフロー名のリスト。
    """
    dispatched = []
    try:
        workflows = gh_json(["workflow", "list", "--repo", FULL_REPO, "--all",
                             "--json", "name,path,state"], timeout=60) or []
    except Exception as e:
        log("WORKFLOW_LIST_FAIL %s" % str(e)[:200])
        return dispatched
    for wf in workflows:
        path = wf.get("path", "")
        name = wf.get("name", "")
        if wf.get("state") != "active":
            continue
        if name == SELF_WORKFLOW_NAME or path.endswith("pr-auto-merge.yml"):
            continue
        if not path.startswith(".github/workflows/"):
            continue
        try:
            data = gh_json(["api", "repos/%s/contents/%s?ref=main" % (FULL_REPO, path)], timeout=60)
            text = base64.b64decode(data.get("content", "")).decode("utf-8", "replace")
        except Exception as e:
            log("WORKFLOW_READ_FAIL %s %s" % (path, str(e)[:200]))
            continue
        on = parse_on_section(text)
        if "push" not in on["events"] or "workflow_dispatch" not in on["events"]:
            log("DISPATCH_SKIP %s push=%s dispatch=%s" % (
                path, "push" in on["events"], "workflow_dispatch" in on["events"]))
            continue
        push = on["push"]
        if push["tags_only"]:
            log("DISPATCH_SKIP %s tagsのみ" % path)
            continue
        if push["branches"] is not None and not any(
                fnmatch.fnmatch("main", b.strip("'\"")) or glob_match(b, "main")
                for b in push["branches"]):
            log("DISPATCH_SKIP %s branches=%s" % (path, push["branches"]))
            continue
        if push["branches-ignore"] and any(glob_match(b, "main") for b in push["branches-ignore"]):
            log("DISPATCH_SKIP %s branches-ignore" % path)
            continue
        if push["paths"] is not None and not paths_match(push["paths"], changed_files):
            log("DISPATCH_SKIP %s paths不一致 files=%d" % (path, len(changed_files)))
            continue
        if push["paths-ignore"] is not None and changed_files and all(
                paths_match(push["paths-ignore"], [f]) for f in changed_files):
            log("DISPATCH_SKIP %s paths-ignore全一致" % path)
            continue
        if DRY_RUN:
            log("DRYRUN would dispatch %s" % path)
            dispatched.append(name)
            continue
        rc, out, err = gh(["workflow", "run", path, "--repo", FULL_REPO, "--ref", "main"], timeout=60)
        if rc == 0:
            log("DISPATCHED %s (%s) for %s#%s" % (name, path, REPO, pr_num))
            dispatched.append(name)
        else:
            log("DISPATCH_FAIL %s %s" % (path, err[:300]))
            send_event("deploy-dispatch", "WARN", "failure", target="%s#%s" % (REPO, pr_num),
                       summary="デプロイWorkflow再発火失敗: %s" % name,
                       meta={"repo": REPO, "pr": pr_num, "workflow": name, "error": err[:200]})
    return dispatched


def pr_changed_files(pr_num):
    try:
        rc, out, err = gh(["api", "repos/%s/pulls/%d/files" % (FULL_REPO, pr_num),
                           "--paginate", "--jq", ".[].filename"], timeout=120)
        if rc == 0:
            return [l for l in out.splitlines() if l.strip()]
        log("FILES_FAIL %s#%s %s" % (REPO, pr_num, err[:200]))
    except Exception as e:
        log("FILES_FAIL %s#%s %s" % (REPO, pr_num, str(e)[:200]))
    return []


def check_pending_deploys(st):
    remaining = []
    for pd in st.get("pending_deploys", []):
        repo = pd.get("repo", REPO)
        merged_at = pd["merged_at_epoch"]
        expect = pd.get("workflows")  # dispatchしたワークフロー名 (あれば限定)
        try:
            runs = gh_json(["run", "list", "--repo", "%s/%s" % (OWNER, repo), "--branch", "main",
                            "--limit", "20", "--json",
                            "databaseId,workflowName,status,conclusion,createdAt,url"])
        except Exception as e:
            log("DEPLOY_CHECK_FAIL %s %s" % (repo, str(e)[:200]))
            remaining.append(pd)
            continue
        cands = []
        for r in runs or []:
            if r.get("workflowName") == SELF_WORKFLOW_NAME:
                continue
            if expect and r.get("workflowName") not in expect:
                continue
            try:
                created = datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            if created >= merged_at - 60:
                cands.append(r)
        if not cands:
            if time.time() - merged_at > DEPLOY_TIMEOUT_MIN * 60:
                log("DEPLOY_NONE %s#%s mainのWorkflowが見つからない" % (repo, pd["pr"]))
                send_event("deploy-check", "WARN", "skip", target="%s#%s" % (repo, pd["pr"]),
                           summary="mainのデプロイWorkflowが見つかりません",
                           meta={"repo": repo, "pr": pd["pr"]})
            else:
                remaining.append(pd)
            continue
        if any(r["status"] != "completed" for r in cands):
            remaining.append(pd)
            continue
        failed = [r for r in cands if (r.get("conclusion") or "").upper() not in PASS_CONCLUSIONS]
        if not failed:
            log("DEPLOY_OK %s#%s runs=%d" % (repo, pd["pr"], len(cands)))
            send_event("deploy", "INFO", "success", target="%s#%s" % (repo, pd["pr"]),
                       summary="デプロイ成功", evidence_url=cands[0].get("url"),
                       meta={"repo": repo, "pr": pd["pr"], "runs": [r["workflowName"] for r in cands]})
            continue
        known = False
        for r in failed:
            try:
                rc, out, err = gh(["run", "view", str(r["databaseId"]), "--repo",
                                   "%s/%s" % (OWNER, repo), "--log-failed"], timeout=180)
                txt = out + err
                if "10072" in txt or ("schedules" in txt and "cron" in txt.lower()):
                    known = True
            except Exception:
                pass
        if known:
            log("DEPLOY_KNOWN_ISSUE %s#%s Cloudflare cron上限(既知)" % (repo, pd["pr"]))
            send_event("deploy", "WARN", "skip", target="%s#%s" % (repo, pd["pr"]),
                       summary="デプロイ赤は既知のCloudflare cron上限",
                       evidence_url=failed[0].get("url"),
                       meta={"repo": repo, "pr": pd["pr"], "known_issue": "cloudflare-cron-cap"})
        else:
            log("DEPLOY_FAIL %s#%s %s" % (repo, pd["pr"], failed[0].get("workflowName")))
            send_event("deploy", "CRITICAL", "failure", target="%s#%s" % (repo, pd["pr"]),
                       summary="デプロイ失敗: %s" % failed[0].get("workflowName"),
                       evidence_url=failed[0].get("url"), meta={"repo": repo, "pr": pd["pr"]})
    st["pending_deploys"] = remaining


def main():
    if not OWNER or not REPO:
        log("GITHUB_REPOSITORY未設定のため終了")
        return 2
    st = load_state()
    summary = {"ts": now_iso(), "repo": REPO, "dry_run": DRY_RUN,
               "event": os.environ.get("GITHUB_EVENT_NAME", ""),
               "decisions": [], "merged": [], "errors": []}
    run_failed = False
    try:
        send_heartbeat()
        log("RUN_START repo=%s event=%s halted=%s failures=%s pending=%d" % (
            REPO, summary["event"], st.get("halted"), st.get("consecutive_failures"),
            len(st.get("pending_deploys", []))))
        if st.get("halted"):
            log("HALTED consecutive_failures=%s 自動マージ停止中 "
                "(解除: Actions cache pr-auto-state- を削除)" % st.get("consecutive_failures"))
            summary["halted"] = True
            return 0
        check_pending_deploys(st)
        try:
            prs = gh_json(["pr", "list", "--repo", FULL_REPO, "--state", "open",
                           "--limit", "30", "--json",
                           "number,title,headRefName,baseRefName,isDraft,isCrossRepository,"
                           "labels,mergeable,statusCheckRollup,url,headRefOid"])
        except Exception as e:
            log("LIST_FAIL %s %s" % (REPO, str(e)[:200]))
            summary["errors"].append("%s: %s" % (REPO, str(e)[:120]))
            prs = None
            run_failed = True
        for pr in prs or []:
            num = pr["number"]
            decision, reason = evaluate_pr(REPO, pr)
            key = "%s#%s@%s" % (REPO, num, (pr.get("headRefOid") or "")[:8])
            summary["decisions"].append({"repo": REPO, "pr": num, "branch": pr.get("headRefName"),
                                          "decision": decision, "reason": reason,
                                          "title": pr.get("title")})
            log("DECISION %s#%s %s %s (%s)" % (REPO, num, decision, reason, pr.get("headRefName")))
            if decision == "merge":
                if DRY_RUN:
                    log("DRYRUN would merge %s#%s" % (REPO, num))
                    continue
                changed = pr_changed_files(num)
                try:
                    rc, out, err = gh(["pr", "merge", str(num), "--repo", FULL_REPO,
                                       "--squash", "--delete-branch"], timeout=300)
                    if rc != 0:
                        raise RuntimeError(err[:300])
                except Exception as e:
                    log("MERGE_FAIL %s#%s %s" % (REPO, num, str(e)[:200]))
                    summary["errors"].append("%s#%s merge: %s" % (REPO, num, str(e)[:120]))
                    run_failed = True
                    continue
                log("MERGED %s#%s" % (REPO, num))
                summary["merged"].append({"repo": REPO, "pr": num})
                send_event("pr-merge", "INFO", "success", target="%s#%s" % (REPO, num),
                           summary="自動マージ: %s" % (pr.get("title") or ""),
                           evidence_url=pr.get("url"),
                           meta={"repo": REPO, "pr": num, "reason": reason})
                # GITHUB_TOKENマージはpushを発火させないため再発火する
                dispatched = dispatch_push_workflows(num, changed)
                if dispatched:
                    st.setdefault("pending_deploys", []).append(
                        {"repo": REPO, "pr": num, "merged_at_epoch": time.time(),
                         "workflows": dispatched})
                else:
                    log("DEPLOY_NONE_AT_MERGE %s#%s 再発火対象ワークフローなし" % (REPO, num))
            elif decision in ("skip-ci-fail", "skip-conflict"):
                if st.get("seen", {}).get(key) != decision:
                    st.setdefault("seen", {})[key] = decision
                    send_event("pr-skip", "WARN", "skip", target="%s#%s" % (REPO, num),
                               summary="%s: %s" % (decision, reason), evidence_url=pr.get("url"),
                               meta={"repo": REPO, "pr": num, "decision": decision, "reason": reason})
        if run_failed:
            st["consecutive_failures"] = st.get("consecutive_failures", 0) + 1
        else:
            st["consecutive_failures"] = 0
        if st["consecutive_failures"] >= MAX_CONSECUTIVE_FAILURES and not DRY_RUN:
            st["halted"] = True
            log("HALT consecutive_failures=%d" % st["consecutive_failures"])
            send_event("pr-automation-halt", "CRITICAL", "failure", target="pr-automation",
                       summary="連続失敗%d回のため自動マージを停止 (%s)"
                               % (st["consecutive_failures"], REPO),
                       meta={"errors": summary["errors"][:5]})
    finally:
        if not DRY_RUN:
            save_state(st)
        log("SUMMARY %s" % json.dumps(summary, ensure_ascii=False))
        log("RUN_DONE merged=%d decisions=%d errors=%d"
            % (len(summary["merged"]), len(summary["decisions"]), len(summary["errors"])))
    return 1 if run_failed else 0


if __name__ == "__main__":
    sys.exit(main())
