"""Which reviewers one review sends: level from review.depth, counts from review.levels, models from roles.yaml.

- by-risk → deep when the change (tools/change_scope.py, the same reading ship uses) touches
 review.sensitive_paths, has more than review.deep_over_lines changed lines (null = off; generated files
 do not count), or --high-risk is given (ship found a merge-gate high-risk item); else lite.
- A role sent more times than roles.yaml lists models reuses the last one; fewer takes them in order.
- review.acceptance decides whether review runs at all; it is ship's call, so this always plans one.

With --spec (item 6):
- check_spec --stage post runs first; when it fails the plan is not printed and the exit code is 1.
- <spec>/review.md headings `## 第 N 輪（<commit>）` say which rounds ran; the next line `審查等級：…` says
 修正輪 (a fix round) or 收斂輪 (the convergence round); anything else was a full review.
- A round with an important marked 已修, and the convergence round, need `### 根因掃描（第 N 輪）` (every call site of
 the same check, fixed or why not); without it no round is planned, exit code 1.
- The next round is a full review when there is no round yet or spec.md changed since the last round's commit
 (amend). After a full review it is a fix round. After a fix round it is a fix round while the importants shrink
 (that round had fewer than the one before, or none, and no row opens its note with 修正帶出：) and fewer than
 FIX_ROUND_LIMIT fix rounds ran since the last full review; otherwise the convergence round. A fix round:
 - no code changed since that commit (docs, evidence, config, the spec folder): no reviewer, tests + check_spec only;
 - code changed: one reviewer_bugs set like round 1's first one, plus reviewer_verifier when the level has one,
 sent only for findings without a reproduction.
- Full reviews at review.max_rounds with an important still open: the convergence round too.
- The convergence round: a root-cause scan over the whole change first, then one reviewer_bugs in a new session
 (plus the verifier as in a fix round) over the whole change, base to HEAD. Once per spec.
- After it (whatever changed since, an amend too): triage, no reviewer. An important still open (or turned into
 a todo) that reviewer_security reported, that is in category 安全, or that sits in a review.sensitive_paths file
 stops, exit code 1, for the user to decide; the rest become known limits and todos, exit code 0, can merge.


- base defaults to verification.review_rules_ref (unwritten: git.main_branch), the same ref the reviewers read
 REVIEW.md from. A base given on the command line is also check_spec's base: on a branch stacked on another
 feature branch, give the lower branch and neither the diff nor the post check counts the lower branch's files.
- --write-tasks writes one task file per reviewer under .yunstack/state/review/<spec>/ and adds its path as
 `task`: range, what the role looks at, the reproduction it must attach, the spec, and the scan of this
 PR from every review.static_analysis tool, or why it could not be read.

Usage:
 python tools/review_plan.py [<base>] [--spec specs/NNN-name] [--high-risk] [--write-tasks] [--json] [--project DIR]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.change_scope import (
    GitMissing, PlanError, _git, branch_files, changed_code_since, changed_lines, changed_since, sensitive_paths,
)
from tools.check_spec import (
    BROUGHT_IN, CONVERGE_LEVEL_RE, FIX_LEVEL_RE, HANDLED_RE, REVIEW_CATEGORIES, REVIEW_FILE, ROUND_RE, TODO_REFUSED_PREFIX,
    UNHANDLED_PREFIX, check, evidence_freshness, missing_scan_problems, read_text, review_findings, stop_reasons,
)
from tools.git_cmd import run_git, untracked_outside_workspaces
from tools.session_archive import unreported
from tools.workflow_config import (
    ANALYZERS_DIR, BY_RISK, load_valid_config, parse_yaml_text, role_choices, validate_roles,
)

FIX_ROUND_LIMIT = 4  # fix rounds since the last full review before the convergence round
FIX_FOCUS = "這次修正新碰到哪些輸入、檔案、呼叫處？每一個異常時會怎樣？"
VERIFIER_NOTE = "只在有發現沒附重現時派"
ROUND_COMMIT_RE = re.compile(r"[（(]\s*([0-9a-fA-F]{7,40})\s*[）)]")
BROUGHT_IN_ASK = (f"- 每條發現寫明是不是上一輪修正帶出的：是就在說明欄開頭寫 `{BROUGHT_IN}`，不是就照常寫；"
                  "主 session 照抄，程式靠它判斷修正有沒有在收斂。")
TASKS_DIR = Path(".yunstack") / "state" / "review"  # .gitignore leaves .yunstack/state/ out
UNVERIFIED_PREFIX = "未驗證："
# what each role looks at and the reproduction it attaches (moved here from the review Skill).
ROLE_GUIDES = {
    "reviewer_standards": (
        "規則原句＋違反的那一行",
        "只報能引用 REVIEW.md、AGENTS.md 或 .yunstack/constitution.md 原句的違反；檔案不存在時照常審並註明。"
        "也先看 `git diff --stat` 與測試檔的 diff，找測試被改弱或答案寫死（零件 test-integrity）。"),
    "reviewer_bugs": (
        "能執行的指令或腳本＋實測輸出",
        "找會讓結果錯、當掉或無法執行的 bug 與邏輯錯誤，只看改動範圍內的程式；改動是在修 bug 時，查是否修在根因，"
        "只擋住一個呼叫處、其他呼叫處還會壞的要報。"),
    "reviewer_security": (
        "能執行的指令或腳本＋實測輸出",
        "只找改動引入的安全問題（注入、權限、秘密外洩、危險的外部動作）。"),
    "reviewer_spec": (
        "規格行號＋顯示證據缺什麼的指令輸出",
        "讀 {spec}/spec.md 與 {spec}/proof.md，照 FR／NFR 編號逐條給「過」或「不過」並附一句理由；"
        "「待人工驗收」照列，不算過也不算不過。看證據不讀程式碼，證據和 diff 摘要對不上時才讀。"
        "「不過」以 important 回報、類別「規格不過」，說明開頭寫編號（例：「FR-002 不過：截圖是改前的畫面」），"
        "位置寫該條在 spec.md 的行號。另查 spec.md 有沒有寫做法（指定套件、檔案格式、存放位置）卻沒寫來源"
        "（「（使用者定）」「（拷問第 N 題）」這類）：有就以 important 回報，位置是那一行，類別「規格寫了做法」。"),
    "reviewer_verifier": (
        "對每條發現實際查過的指令或檔案行",
        "逐條確認下方「待確認的發現」是不是真的（例：說變數沒定義，就去看是不是真的沒定義；說違反規則，就看那條規則"
        "是否管得到這個檔案）。確認不了的刪掉；沒附重現的，補得出重現才留。"),
}


def _roles(root: Path) -> dict[str, Any]:
    path = root / ".yunstack" / "roles.yaml"
    if not path.is_file():
        raise PlanError("找不到 .yunstack/roles.yaml：先跑 setup")
    try:
        data = parse_yaml_text(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise PlanError(f".yunstack/roles.yaml 讀不了：{exc}") from exc
    errors = validate_roles(data)
    if errors:
        raise PlanError(".yunstack/roles.yaml 有誤：" + "；".join(errors))
    return data


def _rounds(text: str) -> list[tuple[int, str, str]]:
    """(round number, commit, kind) for every round heading in review.md, oldest first; kind is
 完整審查, 修正輪 or 收斂輪."""
    rounds = []
    for found in ROUND_RE.finditer(text):
        commit = ROUND_COMMIT_RE.search(found.group(2))
        if commit is None:
            raise PlanError(f"{REVIEW_FILE} 的「第 {found.group(1)} 輪」標題沒有 commit（格式：## 第 N 輪（<commit>））")
        level_line = text[found.end():].lstrip().split("\n", 1)[0]  # blank or whitespace-only lines skipped
        kind = ("修正輪" if FIX_LEVEL_RE.match(level_line)
                else "收斂輪" if CONVERGE_LEVEL_RE.match(level_line) else "完整審查")
        rounds.append((int(found.group(1)), commit.group(1), kind))
    return sorted(rounds)


def _importants(findings: list[dict[str, str]], number: int) -> list[dict[str, str]]:
    return [row for row in findings if row["等級"] == "important" and row["輪次"].strip() == str(number)]


def _converge_why(rounds: list[tuple[int, str, str]], findings: list[dict[str, str]], fixes: int) -> str | None:
    """why the round after a fix round is the convergence round; None while the fix rounds still converge."""
    if fixes >= FIX_ROUND_LIMIT:
        return f"上次完整審查後已有 {fixes} 個修正輪，到了上限 {FIX_ROUND_LIMIT}"
    last = rounds[-1][0]
    previous = rounds[-2][0] if len(rounds) > 1 else 0  # a review.md that starts with a fix round: nothing before
    brought = [row for row in findings if row["輪次"].strip() == str(last) and row["說明"].startswith(BROUGHT_IN)]
    if brought:
        return f"第 {last} 輪有 {len(brought)} 條是上一輪修正帶出的"
    now, before = len(_importants(findings, last)), len(_importants(findings, previous))
    if now and now >= before:
        return f"第 {last} 輪 {now} 條 important，沒有比第 {previous} 輪的 {before} 條少"
    return None


def _next_round(
    root: Path, spec_path: Path, own: str, untracked: list[str], head_sha: str | None = None,
    findings: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Which round comes next for this spec: number, kind, and for a fix round the commit it starts from
 and the paths changed since (`changed`, read once for both the amend check and the code check)."""
    review = spec_path / REVIEW_FILE
    rounds = _rounds(read_text(review)) if review.exists() else []
    findings = findings or []
    full = sum(1 for _, _, kind in rounds if kind == "完整審查")
    fixes = 0
    for _, _, kind in rounds:
        fixes = fixes + 1 if kind == "修正輪" else 0  # fix rounds since the last full review
    info = {"round": (rounds[-1][0] if rounds else 0) + 1, "kind": "完整審查", "since": None,
            "full_rounds": full, "fix_rounds": fixes}
    if not rounds:
        return info
    last, since = rounds[-1][0], rounds[-1][1]
    if not (head_sha and head_sha.startswith(since.lower())):
        try:  # unknown to git, or left behind by a rebase (the object still exists, the branch no longer has it)
            _git(root, "merge-base", "--is-ancestor", since, "HEAD")
        except GitMissing:
            raise
        except PlanError:
            raise PlanError(f"{REVIEW_FILE} 第 {last} 輪的 commit {since} 不在這個分支上（rebase 過？）：改成分支裡的 commit 再送審") from None
    changed = changed_since(root, since, untracked)
    if f"{own}/spec.md" in changed:
        return info  # amend changed the spec: a full review again
    if rounds[-1][2] == "修正輪" and (why := _converge_why(rounds, findings, fixes)):
        info.update(kind="收斂輪", why=why)
        return info
    info.update(kind="修正輪", since=since, changed=changed)
    return info


def _stop_loss(text: str, findings: list[dict[str, str]], max_rounds: int) -> str | None:
    """分流 when the convergence round already ran; 收斂輪 when full reviews reached review.max_rounds with an
 important still open; None otherwise."""
    rounds = _rounds(text)
    if any(kind == "收斂輪" for _, _, kind in rounds):
        return "分流"
    full = sum(1 for _, _, kind in rounds if kind == "完整審查")
    if full >= max_rounds and any(row["等級"] == "important" and not HANDLED_RE.match(row["處理"]) for row in findings):
        return "收斂輪"
    return None


def _triage(findings: list[dict[str, str]], sensitive_globs: list[str]) -> tuple[list[dict[str, str]], list[str]]:
    """the importants still open after the convergence round, and the ones of them that must stop."""
    left = [row for row in findings if row["等級"] == "important" and not HANDLED_RE.match(row["處理"])]
    stops = []
    for row in left:
        if reasons := stop_reasons(row, sensitive_globs):
            stops.append(f"第 {row['輪次']} 輪 {row['崗位']} {row['位置']} {row['說明']}：{'、'.join(reasons)}")
    return left, stops


def review_plan(root: Path | str, base: str | None = None, high_risk: bool = False,
                spec: str | None = None) -> dict[str, Any]:
    root = Path(root)
    try:
        config = load_valid_config(project_root=root)
    except (OSError, ValueError) as exc:
        raise PlanError(str(exc)) from exc
    review = config["review"]
    explicit_base = base  # given on the command line: check_spec compares with it too (stacked branches)
    base = base or config["verification"]["review_rules_ref"]  # unwritten it is git.main_branch
    round_info: dict[str, Any] = {"round": None, "kind": "完整審查", "since": None}
    git_ctx: dict[str, Any] = {}
    if spec is not None:
        spec_path = root / spec
        try:
            own = spec_path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            raise PlanError(f"規格資料夾 {spec} 不在專案 {root} 裡") from None
        review_path = spec_path / REVIEW_FILE
        try:
            text = read_text(review_path) if review_path.exists() else ""
        except ValueError as exc:
            raise PlanError(str(exc)) from None
        findings, _ = review_findings(text) if text else ([], [])
        missing = missing_scan_problems(text, findings)
        if missing:
            raise PlanError("根因掃描沒寫，不排下一輪：\n" + "\n".join("- " + p for p in missing))
        stop_loss = _stop_loss(text, findings, review["max_rounds"])
        _, problems = evidence_freshness(spec_path, root)  # reruns stale command evidence before the check reads it
        problems += check(spec_path, config=config, project_root=root, stage="post", _git_ctx=git_ctx,
                          base=explicit_base)  # reports unreadable files itself
        if stop_loss:  # the open importants are what the convergence round and triage are for
            problems = [p for p in problems if not p.startswith((UNHANDLED_PREFIX, TODO_REFUSED_PREFIX))]
        if problems:
            raise PlanError("check_spec --stage post 沒過，先修好再送審：\n" + "\n".join("- " + p for p in problems))
    # change_scope's pieces, not all of it: a plan needs the sensitive files, and the line count only for by-risk
    # with review.deep_over_lines set, so the generated-file and line-count git processes run only then.
    cached_mb = git_ctx.get(("merge_base", base))
    if (
        cached_mb is not None
        and cached_mb.returncode == 0
        and "untracked" in git_ctx
        and ("diff_files", cached_mb.stdout.strip()) in git_ctx
    ):
        merge_base = cached_mb.stdout.strip()
        untracked = list(git_ctx["untracked"])
        files = sorted(set(git_ctx[("diff_files", merge_base)] + untracked))
    else:
        merge_base, files, untracked = branch_files(root, base)
    if spec is not None and stop_loss:
        rounds = _rounds(text)
        round_info = {"round": rounds[-1][0] + 1, "kind": stop_loss, "since": None,
                      "full_rounds": sum(1 for _, _, kind in rounds if kind == "完整審查"),
                      "fix_rounds": sum(1 for _, _, kind in rounds if kind == "修正輪")}
        if stop_loss == "分流":
            round_info["round"] = None
        else:
            round_info["why"] = f"完整審查已到 review.max_rounds（{review['max_rounds']}），還有沒處理的 important"
    elif spec is not None:
        try:
            round_info = _next_round(root, spec_path, own, untracked, head_sha=git_ctx.get("head_sha"),
                                     findings=findings)
        except ValueError as exc:  # check_spec.read_text: review.md changed or unreadable since
            raise PlanError(str(exc)) from None
    roles = _roles(root)
    sensitive, limit = sensitive_paths(files, review), review["deep_over_lines"]
    plan: dict[str, Any] = {"base": base, "spec": spec, "level": None, "reason": "", "sensitive": sensitive,
                            "reviewers": [], **round_info, "focus": None, "note": ""}

    depth = review["depth"]
    if depth != BY_RISK:
        level, reason = depth, "review.depth 指定"
    elif sensitive:
        level, reason = "deep", "by-risk：改到敏感檔"
    elif limit is not None and (lines := changed_lines(root, merge_base, files, untracked)) > limit:
        level, reason = "deep", f"by-risk：改動 {lines} 行，超過 review.deep_over_lines {limit} 行"
    elif high_risk:
        level, reason = "deep", "by-risk：命中合併門檻高風險清單（--high-risk）"
    else:
        level, reason = "lite", "by-risk：沒改到敏感檔、沒超過行數上限、沒有 --high-risk"
    plan["level"], plan["reason"] = level, reason

    def reviewer(role: str, index: int) -> dict[str, Any]:
        choices = role_choices(roles["roles"][role])
        setting = choices[min(index, len(choices)) - 1]
        return {"role": role, "index": index, **{k: setting[k] for k in ("engine", "model", "effort")}}

    if plan["kind"] == "完整審查":
        for role, count in review["levels"][level].items():
            plan["reviewers"].extend(reviewer(role, index) for index in range(1, count + 1))
        return plan
    if plan["kind"] == "分流":
        left, stops = _triage(findings, review["sensitive_paths"])
        if stops:
            raise PlanError("停下等使用者：收斂輪之後還有一定要人看的 important，程式不會轉成待辦；"
                            "由使用者決定修（回到修正）或關掉（處理欄寫「關掉：<理由>（使用者定 <日期>）」）：\n"
                            + "\n".join("- " + s for s in stops))
        plan.update(merge=True, todos=[{k: row[k] for k in ("輪次", "崗位", "類別", "位置", "說明", "處理")} for row in left])
        plan["note"] = ("可以合併：收斂輪已用過，不再排審查。" + (
            f"下面 {len(left)} 條 important 寫成已知限制、轉成待辦：處理欄寫「轉待辦：<一句話>」，"
            "合併後主 session 把它們記進狀態檔的待辦" if left else "沒有要轉待辦的 important"))
        return plan
    if plan["kind"] == "收斂輪":
        plan["fresh_session"] = True
        plan["note"] = (
            f"收斂輪（{plan.pop('why')}）：先做一次涵蓋整份改動的根因掃描，寫進 {REVIEW_FILE} 這一輪標題底下的"
            f"「### 根因掃描（第 {plan['round']} 輪）」；再派 1 個新開的審查員（不沿用之前任何一輪的審查 session），"
            "範圍是整份改動（比對基準到 HEAD），不是只看修正那段。每份規格只有一次收斂輪")
        plan["reviewers"].append(reviewer("reviewer_bugs", 1))
        if review["levels"][level].get("reviewer_verifier", 0) > 0:
            plan["reviewers"].append({**reviewer("reviewer_verifier", 1), "note": VERIFIER_NOTE})
        return plan
    code = changed_code_since(root, plan["since"], own, plan.pop("changed"))
    if not code:
        plan["note"] = "修正輪沒改到程式碼（只改文件、證據或設定檔）：不派審查者，跑測試與 check_spec --stage post"
        return plan
    plan["focus"] = FIX_FOCUS
    plan["note"] = f"修正輪改到程式碼（{', '.join(code)}）：範圍只看 {plan['since']} 到 HEAD"
    plan["reviewers"].append(reviewer("reviewer_bugs", 1))  # same as round 1's first reviewer_bugs, not downgraded
    if review["levels"][level].get("reviewer_verifier", 0) > 0:
        plan["reviewers"].append({**reviewer("reviewer_verifier", 1), "note": VERIFIER_NOTE})
    return plan


def _verified(value: Any) -> str:
    """An adapter value without the 「未驗證：」 mark (analyzers/README.md): the mark tells people, not programs."""
    return str(value or "").removeprefix(UNVERIFIED_PREFIX).strip()


def _project_key(root: Path, value: Any) -> str:
    """An adapter's project_key: literal, or 「<file>: <key>」 read from a key=value file in the project."""
    text = _verified(value)
    if ": " not in text:
        return text
    name, key = text.split(": ", 1)
    try:
        lines = (root / name).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    for line in lines:
        left, sep, right = line.partition("=")
        if sep and left.strip() == key.strip():
            return right.strip()
    return ""


def _pr_number(root: Path) -> tuple[int | None, str]:
    """This branch's PR number from gh, or None and why not."""
    try:
        result = subprocess.run(["gh", "pr", "view", "--json", "number"], cwd=root, capture_output=True, text=True,
                                encoding="utf-8", errors="replace")
    except OSError as exc:
        return None, f"找不到 gh（GitHub CLI）：{exc}"
    if result.returncode != 0:
        return None, result.stderr.strip() or f"gh pr view 結束碼 {result.returncode}"
    try:
        return int(json.loads(result.stdout)["number"]), ""
    except (ValueError, KeyError, TypeError):
        return None, f"gh pr view 的輸出看不懂：{result.stdout[:200]}"


def _fetch_json(url: str, token: str | None) -> Any:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def scan_section(root: Path, tools: list[str]) -> list[str]:
    """this PR's results of every review.static_analysis tool, read the way analyzers/<name>.yaml says;
 a tool that cannot be read says which and why."""
    if not tools:
        return []
    lines = ["## 規則掃描結果（review.static_analysis）", "", "下面已報過的不再報。", ""]
    pr: int | None = None
    why = ""
    for name in tools:
        data = parse_yaml_text((ANALYZERS_DIR / f"{name}.yaml").read_text(encoding="utf-8"))  # validated with the config
        template = _verified(data.get("fetch_url"))
        if not template:
            lines.append(f"- {name}：抓不到：analyzers/{name}.yaml 沒有 fetch_url；照它的 results 欄位自己取")
            continue
        project_key = _project_key(root, data.get("project_key"))
        if "{project_key}" in template and not project_key:  # an empty key would fetch nothing and read as no issue
            lines.append(f"- {name}：抓不到：analyzers/{name}.yaml 的 project_key（{data.get('project_key')}）讀不到值")
            continue
        if "{pr}" in template and pr is None and not why:
            pr, why = _pr_number(root)
        if "{pr}" in template and pr is None:
            lines.append(f"- {name}：抓不到：找不到這個分支的 PR（{why}）")
            continue
        url = template.format(pr=pr, project_key=urllib.parse.quote(project_key))
        token = os.environ.get(_verified(data.get("token_env"))) if data.get("token_env") else None
        try:
            result = _fetch_json(url, token)
        except (OSError, ValueError) as exc:  # URLError and HTTPError are OSErrors
            lines.append(f"- {name}：抓不到：{exc}")
            continue
        issues = result.get("issues") if isinstance(result, dict) else None
        # ponytail: reads SonarCloud's issue shape; a second tool with another shape adds its own field names
        where = f"（PR #{pr}）" if pr is not None else ""
        if not isinstance(issues, list):
            lines.append(f"- {name}：抓不到：回傳沒有 issues 清單")
        elif not issues:
            lines.append(f"- {name}{where}：沒有 issue")
        else:
            lines.append(f"- {name}{where}：{len(issues)} 條 issue")
            lines += [f"  - {i.get('severity', '?')} {i.get('rule', '?')} {i.get('component', '?')}:{i.get('line', '?')}"
                      f" {i.get('message', '')}" for i in issues if isinstance(i, dict)]
    return lines + [""]


def _spec_title(root: Path, spec: str | None) -> str:
    if spec is None:
        return ""
    try:
        for line in (root / spec / "spec.md").read_text(encoding="utf-8").splitlines():
            if line.startswith("#"):
                return line.lstrip("#").strip()
    except (OSError, UnicodeDecodeError):
        pass
    return ""


def _pack_diff(root: Path, plan: dict[str, Any]) -> str:
    """pack stat, unified diff (committed + uncommitted), and untracked new files into one
 readable file inside the worktree so reviewers need not run git."""
    ref = plan["since"] if plan["kind"] == "修正輪" else _git(root, "merge-base", plan["base"], "HEAD").strip()
    stat = _git(root, "diff", "--stat", "--no-renames", ref).rstrip()
    diff = _git(root, "diff", "--no-renames", ref).rstrip()
    untracked = [
        rel for rel in untracked_outside_workspaces(_git(root, "ls-files", "--others", "--exclude-standard").splitlines())
        if not rel.startswith(".yunstack/state/")
    ]
    parts = ["# 改動摘要（--stat）", "", stat or "（無追蹤檔差異）", "", "# 差異內容（含未 commit 改動）", "", diff or "（無）"]
    if untracked:
        parts += ["", "# 未追蹤新檔"]
        for rel in untracked:
            file = root / rel
            if not file.is_file():
                continue
            raw = file.read_bytes()
            if b"\x00" in raw:
                parts += ["", f"diff --git a/{rel} b/{rel}", "new file", f"Binary file {rel}"]
                continue
            lines = raw.decode("utf-8", errors="replace").splitlines()
            parts += [
                "",
                f"diff --git a/{rel} b/{rel}",
                "new file mode 100644",
                "--- /dev/null",
                f"+++ b/{rel}",
                f"@@ -0,0 +1,{len(lines)} @@",
                *(f"+{line}" for line in lines),
            ]
    return "\n".join(parts) + "\n"


def _pack_base_rules(root: Path, base: str, target: Path) -> str | None:
    """export `<base>:REVIEW.md` into the worktree; None when base has no REVIEW.md."""
    result = run_git(root, "show", f"{base}:REVIEW.md")
    if result.returncode != 0:
        target.unlink(missing_ok=True)
        return None
    target.write_text(result.stdout, encoding="utf-8")
    return target.relative_to(root).as_posix()


def task_text(plan: dict[str, Any], reviewer: dict[str, Any], title: str, scan: list[str]) -> str:
    """ & one reviewer's task file pointing to packed diff & base REVIEW.md."""
    base, spec, role = plan["base"], plan["spec"], reviewer["role"]
    repro, guide = ROLE_GUIDES.get(role, ("能執行的指令或腳本＋實測輸出", "照你崗位在 REVIEW.md 的段落審。"))
    round_name = f"第 {plan['round']} 輪，" if plan["round"] is not None else ""
    rules_file = plan.get("review_rules_file")
    diff_file = plan.get("diff_file")
    if rules_file:
        rules_line = (
            f"- 規則來源：直接讀 `{rules_file}`（程式已由 `git show {base}:REVIEW.md` 匯出，不需執行 git）；"
            "不要讀工作區的 REVIEW.md，照你崗位的段落與「什麼算失敗」「不用審的路徑」審。"
        )
    else:
        rules_line = (
            f"- 規則來源：程式已以 `git show {base}:REVIEW.md` 查詢，比對基準 `{base}` 沒有 REVIEW.md（不需再執行 git）；"
            "回報第一行註明「主幹沒有 REVIEW.md，只依 AGENTS.md 審查」。"
        )
    lines = [
        f"# 審查任務單：{role} #{reviewer['index']}（{round_name}{plan['kind']}，等級 {plan['level']}）",
        "",
        "由 `tools/review_plan.py --write-tasks` 產生，不要手改。",
        "",
        f"- 規格：`{spec}/spec.md`（{title}）" if spec else "- 規格：沒有；照 REVIEW.md 的 Spec 軸段落審",
        rules_line,
    ]
    if plan["kind"] == "修正輪":
        range_line = (
            f"- 改動範圍：直接讀 `{diff_file}`（程式已打包 `git diff {plan['since']}..HEAD` 加上還沒 commit 的改動與未追蹤新檔，不需執行 git）。"
            if diff_file
            else f"- 改動範圍：只看 `git diff {plan['since']}..HEAD` 加上還沒 commit 的改動。"
        )
        lines += [
            range_line,
            f"- 重點：{plan['focus']}",
            f"- 上一輪已報的在 `{spec}/{REVIEW_FILE}`：不重報；上一輪的 important 有沒有修好也要看。",
            BROUGHT_IN_ASK,
        ]
    elif plan["kind"] == "收斂輪":
        range_line = (
            f"- 改動範圍：整份改動，直接讀 `{diff_file}`（程式已打包 `git diff $(git merge-base {base} HEAD)` 加上還沒 commit 的改動"
            "與未追蹤新檔，不需執行 git）。"
            if diff_file
            else f"- 改動範圍：整份改動，`git diff $(git merge-base {base} HEAD)` 加上 "
                 "`git ls-files --others --exclude-standard` 列出的新檔。"
        )
        lines += [
            range_line,
            "- 這是收斂輪：修正輪沒在收斂，範圍是整份改動（比對基準到 HEAD），不是只看修正那段；"
            "找同一個根因在其他呼叫處還會不會壞。",
            f"- 之前各輪已報的在 `{spec}/{REVIEW_FILE}`：不重報；之前的 important 有沒有修好也要看。",
            BROUGHT_IN_ASK,
        ]
    else:
        range_line = (
            f"- 改動範圍：直接讀 `{diff_file}`（程式已打包 `git diff $(git merge-base {base} HEAD)` 加上 "
            "`git ls-files --others --exclude-standard` 列出的新檔與 `--stat`，不需執行 git）。"
            if diff_file
            else f"- 改動範圍：`git diff $(git merge-base {base} HEAD)` 加上 "
                 "`git ls-files --others --exclude-standard` 列出的新檔。"
        )
        lines.append(range_line)
    lines += [
        "",
        "## 這個崗位要看的",
        "",
        guide.format(spec=spec or "<規格>"),
        "",
        "## 回報規則",
        "",
        "- 只報有把握是真的問題，沒把握就不報；不報純風格。",
        "- 每條附 `檔案:行號`、等級（important、nit、pre-existing）、類別（固定詞表選一個："
        + "、".join(REVIEW_CATEGORIES) + "）、一句理由。",
        f"- 每條附重現：{repro}；沒附重現的不報。",
        "- 沒有發現就寫「無發現」。",
        "",
        *scan,
    ]
    if role == "reviewer_verifier":
        lines += ["## 待確認的發現", "", "主 session 派你前，把各崗位回報原文貼在這一節下面（只貼原文）。", ""]
    return "\n".join(lines)


def write_tasks(root: Path, plan: dict[str, Any]) -> None:
    """ & pack diff + base REVIEW.md, write every reviewer's task file, and record paths."""
    config = load_valid_config(project_root=root)
    scan = scan_section(root, config["review"]["static_analysis"])
    folder = TASKS_DIR / (Path(plan["spec"]).name if plan["spec"] else "branch")
    (root / folder).mkdir(parents=True, exist_ok=True)
    title = _spec_title(root, plan["spec"])
    prefix = f"r{plan['round']}-" if plan["round"] is not None else ""
    diff_path = folder / f"{prefix}diff.patch"
    (root / diff_path).write_text(_pack_diff(root, plan), encoding="utf-8")
    plan["diff_file"] = diff_path.as_posix()
    plan["review_rules_file"] = _pack_base_rules(root, plan["base"], root / folder / f"{prefix}REVIEW.md")
    for reviewer in plan["reviewers"]:
        path = folder / f"{prefix}{reviewer['role']}-{reviewer['index']}.md"
        (root / path).write_text(task_text(plan, reviewer, title, scan), encoding="utf-8")
        reviewer["task"] = path.as_posix()


def render_text(plan: dict[str, Any]) -> str:
    lines = [f"等級：{plan['level']}（{plan['reason']}）"]
    if plan["round"] is not None:
        lines.append(f"第 {plan['round']} 輪：{plan['kind']}")
    if plan["note"]:
        lines.append(plan["note"])
    for row in plan.get("todos", []):
        lines.append(f"- 轉待辦：第 {row['輪次']} 輪 {row['崗位']} {row['位置']}（{row['類別']}）{row['說明']}")
    if plan["focus"]:
        lines.append("重點：" + plan["focus"])
    for r in plan["reviewers"]:
        extra = f"（{r['note']}）" if r.get("note") else ""
        task = f"  任務單 {r['task']}" if r.get("task") else ""
        lines.append(f"{r['role']} #{r['index']}  {r['engine']} / {r['model']} / {r['effort']}{extra}{task}")
    if not plan["reviewers"] and not plan["note"]:
        lines.append("這個等級沒有要派的審查者")
    lines.append("sensitive: " + (", ".join(plan["sensitive"]) or "（無）"))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parser = argparse.ArgumentParser(description="這次審查要派哪些審查者")
    parser.add_argument("base", nargs="?", help="比對基準分支；不給就用 verification.review_rules_ref（沒寫時是 git.main_branch）")
    parser.add_argument("--spec", help="這次審的規格資料夾，例 specs/002-review-gate：先跑 check_spec，再照 review.md 判斷輪次")
    parser.add_argument("--high-risk", action="store_true", help="ship 判斷命中合併門檻高風險清單時加")
    parser.add_argument("--write-tasks", action="store_true", help="每個審查者寫一份任務單到 .yunstack/state/review/")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--project", default=".")
    args = parser.parse_args(argv)
    try:
        plan = review_plan(Path(args.project), args.base, args.high_risk, args.spec)
        if args.write_tasks:
            write_tasks(Path(args.project), plan)
    except PlanError as exc:
        print(f"[FAIL] {exc}")
        return 1
    print(json.dumps(plan, ensure_ascii=False, indent=2) if args.json else render_text(plan))
    if args.spec:
        spec = Path(args.spec).name
        hints = unreported(Path(args.project), lambda of, role: of == spec and (
            role in ("implementer", "blackbox_tester") or role.startswith("reviewer_")))
        if hints:
            print("\n".join(hints), file=sys.stderr)  # stdout may be JSON
    return 0


if __name__ == "__main__":
    sys.exit(main())
