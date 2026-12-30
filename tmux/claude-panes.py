#!/usr/bin/env python3
"""tmux pane 과 그 안의 claude 세션을 이어 주는 도구.

  claude-panes.py autosave           tmux 서버가 살아 있는 동안 주기적으로 저장한다
  claude-panes.py save [--auto]      저장한다
  claude-panes.py restore            복원하고, 뜨지 않은 claude pane 이 있으면 알린다
  claude-panes.py save-hook <file>   resurrect 저장 파일의 claude pane 을 복원 가능한 명령으로 고쳐 쓴다
  claude-panes.py prune              오래된 resurrect 저장 파일을 솎아낸다
  claude-panes.py context [--hook]   같은 window 의 다른 pane 에서 도는 claude 세션의 작업 맥락을 출력한다
"""
import contextlib
import fcntl
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import time

CLAUDE_DIR = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude"))
KEEP_RECENT = 50
KEEP_DAYS = 7
SAVE_INTERVAL = 300
RESURRECT_SCRIPTS = os.path.expanduser("~/.tmux/plugins/tmux-resurrect/scripts")
# 서버가 새로 떴을 때의 last. 복원 전에 자동 저장이 last 를 바꿔도 복원은 이 파일로 한다
PENDING_OPTION = "@claude-panes-pending-restore"
STATE_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "claude-panes")
# SessionStart 훅 출력은 10,000자를 넘으면 본문 대신 파일로 빠진다
CONTEXT_LIMIT = 9000
KEEP_FLAGS = {"--dangerously-skip-permissions"}
KEEP_FLAGS_WITH_VALUE = {"--permission-mode", "--model", "--agent", "--teammate-mode"}


def run(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace").stdout


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def processes():
    procs = {}
    for line in run("ps", "-axo", "pid=,ppid=,args=").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit():
            procs[int(parts[0])] = (int(parts[1]), parts[2])
    return procs


def is_claude(args):
    return os.path.basename(args.split(" ", 1)[0]) in ("claude", "claude.exe")


def find_transcript(session_id):
    found = glob.glob(os.path.join(CLAUDE_DIR, "projects", "*", session_id + ".jsonl"))
    return max(found, key=os.path.getmtime) if found else None


def read_job(job_id):
    return read_json(os.path.join(CLAUDE_DIR, "jobs", job_id, "state.json")) or {}


def job_from_title(title, launched_as, live_only=False):
    """attach·agents 화면은 안에서 세션을 바꿔 열 수 있고, 지금 연 세션은 pane 제목으로만 드러난다."""
    title = re.sub(r"^[^\w\s]\s+", "", title).strip()
    if not title:
        return None
    if launched_as and read_job(launched_as).get("name") == title:
        return launched_as
    roster = read_json(os.path.join(CLAUDE_DIR, "daemon", "roster.json")) or {}
    alive = set(roster.get("workers") or {})
    if live_only and not alive:
        return None
    matches = []
    for path in glob.glob(os.path.join(CLAUDE_DIR, "jobs", "*", "state.json")):
        job = read_json(path) or {}
        if job.get("name") == title:
            job_id = os.path.basename(os.path.dirname(path))
            matches.append((job_id in alive, os.path.getmtime(path), job_id))
    if live_only:
        matches = [m for m in matches if m[0]]
    return max(matches)[2] if matches else None


def pane_claude(pane_pid, procs, title=""):
    """pane 에서 직접 띄운 claude 하나. claude 가 도구로 띄운 하위 claude 는 pane 셸의 자식이 아니라 제외된다."""
    candidates = [pane_pid] + [pid for pid, (ppid, _) in procs.items() if ppid == pane_pid]
    for pid in candidates:
        args = procs.get(pid, (0, ""))[1]
        if not args or not is_claude(args):
            continue
        attach = re.search(r"\sattach\s+(.+?)\s*$", args)
        live = read_json(os.path.join(CLAUDE_DIR, "sessions", "%d.json" % pid))
        # 대화형 세션도 목록 화면으로 나가면 백그라운드로 넘어가고, 이 프로세스는 다른 세션을 여는 화면이 된다
        in_list = bool(re.search(r"(^|· )claude agents$", title))
        if live and live.get("sessionId") and not in_list:
            switched = job_from_title(title, None, live_only=True)
            in_list = bool(switched) and (
                switched == live["sessionId"][:8] or not title.endswith(live.get("name") or title)
            )
        if live and live.get("sessionId") and not in_list:
            return {"pid": pid, "args": args, "kind": "interactive", "session": live["sessionId"], "live": live}
        target = attach.group(1) if attach else None
        if re.search(r"(^|· )claude agents$", title):  # 목록만 띄운 상태
            return {"pid": pid, "args": args, "kind": "agents", "session": None, "live": {}}
        target = job_from_title(title, target) or target
        if target:
            job = read_job(target)
            session = job.get("resumeSessionId") or job.get("sessionId")
            return {"pid": pid, "args": args, "kind": "attach", "target": target, "session": session, "live": job}
        kind = "agents" if re.search(r"\sagents(\s|$)", args) else "other"
        return {"pid": pid, "args": args, "kind": kind, "session": None, "live": {}}
    return None


def restore_command(info):
    if info["kind"] == "attach":
        return "claude attach " + shlex.quote(info["target"])
    if info["kind"] == "agents":
        return "claude agents"
    if info["kind"] != "interactive":
        return None
    # 한 번도 대화하지 않은 세션은 기록 파일이 없어 --resume 이 실패한다
    if not find_transcript(info["session"]):
        return ""
    command = ["claude", "--resume", info["session"]]
    tokens = info["args"].split()
    for i, token in enumerate(tokens):
        if token in KEEP_FLAGS:
            command.append(token)
        elif token in KEEP_FLAGS_WITH_VALUE and i + 1 < len(tokens):
            command += [token, shlex.quote(tokens[i + 1])]
    return " ".join(command)


def save_hook(path):
    panes = {}
    fmt = "#{session_name}\t#{window_index}\t#{pane_index}\t#{pane_pid}\t#{pane_title}"
    for line in run("tmux", "list-panes", "-a", "-F", fmt).splitlines():
        session, window, pane, pid, title = line.split("\t", 4)
        panes[(session, window, pane)] = (int(pid), title)
    procs = processes()

    with open(path, encoding="utf-8", errors="surrogateescape") as f:
        lines = f.read().split("\n")
    out, dropping = [], False
    for line in lines:
        fields = line.split("\t")
        if fields[0] in ("pane", "window", "state", "grouped_session"):
            dropping = False
        elif dropping:
            continue
        if fields[0] == "pane" and len(fields) >= 11:
            live_pane = panes.get((fields[1], fields[2], fields[5]))
            info = pane_claude(live_pane[0], procs, live_pane[1]) if live_pane else None
            command = restore_command(info) if info else None
            if command is not None:
                line = "\t".join(fields[:10] + [":" + command])
                # 하위 프로세스가 여럿이면 저장 파일에 명령이 여러 줄로 이어진다
                dropping = True
        out.append(line)
    if lines and lines[-1] == "" and out[-1] != "":
        out.append("")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write("\n".join(out))
    os.replace(tmp, path)


def resurrect_dir():
    configured = run("tmux", "show-option", "-gqv", "@resurrect-dir").strip()
    if configured:
        return os.path.expanduser(os.path.expandvars(configured))
    legacy = os.path.expanduser("~/.tmux/resurrect")
    if os.path.isdir(legacy):
        return legacy
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "tmux/resurrect")


def tmux_option(name):
    return run("tmux", "show-option", "-gqv", name).strip()


@contextlib.contextmanager
def lock(name, timeout):
    directory = resurrect_dir()
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, name), "w") as f:
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() >= deadline:
                    yield False
                    return
                time.sleep(0.2)
        yield True


def save(auto):
    # 같은 초에 두 번 저장하면 resurrect 가 방금 만든 파일을 지우고, 복원 도중 저장하면 반쪽 배치가 남는다
    with lock(".save.lock", 60) as acquired:
        if not acquired:
            return
        if auto and tmux_option(PENDING_OPTION):
            procs = processes()
            pids = run("tmux", "list-panes", "-a", "-F", "#{pane_pid}").split()
            if not any(pane_claude(int(pid), procs) for pid in pids):
                return
        subprocess.run([os.path.join(RESURRECT_SCRIPTS, "save.sh")] + (["quiet"] if auto else []))
        if not auto:
            run("tmux", "set-option", "-gu", PENDING_OPTION)


def autosave():
    socket, server_pid = os.environ.get("TMUX", ",").split(",")[:2]
    # 저장 폴더는 하나라 -L 로 따로 띄운 서버가 저장하면 평소 배치를 덮는다
    if os.path.basename(socket) != "default" and not tmux_option("@resurrect-dir"):
        return
    # 이전 서버의 루프가 끝나기를 기다린다. 같은 서버에서 설정만 다시 읽었으면 기존 루프가 계속 맡는다
    with lock(".autosave.lock", 30) as acquired:
        if not acquired:
            return
        last = os.path.join(resurrect_dir(), "last")
        started = int(run("tmux", "display-message", "-p", "#{start_time}").strip() or 0)
        if os.path.exists(last) and os.path.getmtime(last) < started:
            run("tmux", "set-option", "-g", PENDING_OPTION, os.path.basename(os.path.realpath(last)))
        next_save = time.time() + SAVE_INTERVAL
        while True:
            time.sleep(5)
            try:
                os.kill(int(server_pid), 0)
            except OSError:
                return
            if time.time() >= next_save:
                # 스크립트를 고치면 다음 저장부터 반영되도록 매번 새로 실행한다
                subprocess.run([sys.executable, os.path.realpath(__file__), "save", "--auto"])
                next_save = time.time() + SAVE_INTERVAL


def restore():
    directory = resurrect_dir()
    last = os.path.join(directory, "last")
    before = set(run("tmux", "list-panes", "-a", "-F", "#{pane_id}").split())
    with lock(".save.lock", 60) as acquired:
        if not acquired:
            run("tmux", "display-message", "저장이 끝나지 않아 복원하지 못했습니다. 다시 시도해 주세요.")
            return
        pending = tmux_option(PENDING_OPTION)
        if pending and os.path.exists(os.path.join(directory, pending)):
            os.symlink(pending, last + ".tmp")
            os.replace(last + ".tmp", last)
        subprocess.run([os.path.join(RESURRECT_SCRIPTS, "restore.sh")])
        run("tmux", "set-option", "-gu", PENDING_OPTION)
    command = [os.path.realpath(__file__), "verify", os.path.realpath(last)] + sorted(before)
    run("tmux", "run-shell", "-b", " ".join(shlex.quote(c) for c in command))


def verify(path, before):
    """복원으로 새로 생긴 pane 중 claude 가 뜨지 않은 곳을 알린다."""
    expected = set()
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            fields = line.rstrip("\n").split("\t")
            if fields[0] == "pane" and len(fields) >= 11 and fields[10].startswith(":claude "):
                expected.add("%s:%s.%s" % (fields[1], fields[2], fields[5]))
    missing = set()
    # 저장을 막아 두어 claude 가 뜨기 전의 빈 셸이 last 로 남지 않게 한다
    with lock(".save.lock", 60):
        deadline = time.time() + 90
        while time.time() < deadline:
            procs = processes()
            missing = set()
            fmt = "#{session_name}:#{window_index}.#{pane_index}\t#{pane_id}\t#{pane_pid}"
            for line in run("tmux", "list-panes", "-a", "-F", fmt).splitlines():
                name, pane_id, pid = line.split("\t")
                if name in expected and pane_id not in before and not pane_claude(int(pid), procs):
                    missing.add(name)
            if not missing:
                return
            time.sleep(2)
    run("tmux", "display-message", "-d", "0", "claude 가 뜨지 않은 pane: " + ", ".join(sorted(missing)))


def prune():
    directory = resurrect_dir()
    pattern = re.compile(r"^tmux_resurrect_(\d{8})T\d{6}\.txt$")
    names = sorted(
        (n for n in os.listdir(directory) if pattern.match(n) and not os.path.islink(os.path.join(directory, n))),
        reverse=True,
    )
    last = os.path.join(directory, "last")
    if names and not os.path.exists(last):
        # 수동 저장과 자동 저장이 같은 초에 겹치면 resurrect 가 last 가 가리키는 파일을 지운다
        if os.path.islink(last):
            os.remove(last)
        os.symlink(names[0], last)
    keep = set(names[:KEEP_RECENT])
    keep.add(os.path.basename(os.path.realpath(last)))
    keep.add(tmux_option(PENDING_OPTION))
    days = {}
    for name in names:
        days.setdefault(pattern.match(name).group(1), name)
    keep.update(days[day] for day in sorted(days, reverse=True)[:KEEP_DAYS])
    for name in names:
        if name not in keep:
            os.remove(os.path.join(directory, name))


def clip(text, limit):
    text = re.sub(r"\n{2,}", "\n", text.strip())
    return text if len(text) <= limit else text[: max(limit - 1, 0)] + "…"


def user_prompt(record):
    if record.get("type") != "user" or any(record.get(k) for k in ("isMeta", "isSidechain", "isCompactSummary")):
        return None
    content = record["message"]["content"]
    if not isinstance(content, str):
        content = "\n".join(b["text"] for b in content if b.get("type") == "text")
    content = re.sub(r"<system-reminder>.*?</system-reminder>", "", content, flags=re.S).strip()
    # 슬래시 명령·백그라운드 알림처럼 도구가 넣은 메시지는 태그로 시작한다
    return None if content.startswith(("<", "[Request interrupted")) else content


def read_transcript(path):
    prompts, prs, title, answer = [], [], None, None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            head = line[:40]
            try:
                if '"type":"user"' in line and '"tool_result"' not in line:
                    prompt = user_prompt(json.loads(line))
                    if prompt and prompt not in prompts[-1:]:
                        prompts.append(prompt)
                elif '"type":"ai-title"' in head:
                    title = json.loads(line).get("aiTitle") or title
                elif '"type":"pr-link"' in head:
                    url = json.loads(line).get("prUrl")
                    if url:
                        prs = [p for p in prs if p != url] + [url]
                elif '"type":"assistant"' in line and '"type":"text"' in line:
                    record = json.loads(line)
                    if record.get("type") == "assistant" and not record.get("isSidechain"):
                        blocks = record["message"]["content"]
                        text = "\n".join(b["text"] for b in blocks if b.get("type") == "text").strip()
                        answer = text or answer
            except (ValueError, KeyError, TypeError):
                continue
    return prompts, prs, title, answer


def describe(index, info, budget):
    path = find_transcript(info["session"]) if info["session"] else None
    if not path:
        return None
    prompts, prs, title, answer = read_transcript(path)
    if not prompts and not answer:
        return None
    live = info["live"]
    cwd = live.get("cwd") or ""
    branch = run("git", "-C", cwd, "branch", "--show-current").strip() if cwd else ""
    status = live.get("status") or live.get("state") or "?"
    lines = ["## pane %s: %s (%s)" % (index, title or live.get("name") or "제목 없음", status)]
    lines.append("- 작업 폴더: %s%s" % (cwd, " (브랜치 %s)" % branch if branch else ""))
    if prs:
        lines.append("- PR: " + ", ".join(prs[-4:]))
    lines.append("- 전체 대화 기록: " + path)
    room = max(budget - len("\n".join(lines)), 400)
    if prompts:
        lines.append("- 첫 요청: " + clip(prompts[0], int(room * 0.15)))
        recent = prompts[1:][-5:]
        if recent:
            lines.append("- 최근 요청 (오래된 것부터):")
            lines += ["  - " + clip(p, int(room * 0.07)).replace("\n", " ") for p in recent]
    if answer:
        lines.append("- 마지막 답변:\n" + clip(answer, int(room * 0.45)))
    return "\n".join(lines)


def describe_update(index, info, seen):
    """마지막으로 알린 뒤 새로 진행된 내용만 짧게."""
    path = find_transcript(info["session"])
    if not path:
        return None
    mtime = os.path.getmtime(path)
    known = seen.get(info["session"]) or {}
    if known.get("mtime") == mtime:
        return None
    prompts, prs, title, answer = read_transcript(path)
    mark = {"mtime": mtime, "prompt": (prompts or [None])[-1], "answer": answer, "prs": prs}
    seen[info["session"]] = mark
    lines = []
    if prompts and mark["prompt"] != known.get("prompt"):
        lines.append("- 최근 요청: " + clip(prompts[-1], 200).replace("\n", " "))
    if answer and answer != known.get("answer"):
        lines.append("- 답변: " + clip(answer, 400).replace("\n", " "))
    new_prs = [p for p in prs if p not in (known.get("prs") or [])]
    if new_prs:
        lines.append("- 새 PR: " + ", ".join(new_prs[-3:]))
    if not lines:
        return None
    if not known:
        lines.append("- 전체 대화 기록: " + path)
    return "\n".join(["## pane %s: %s" % (index, title or info["live"].get("name") or "제목 없음")] + lines)


def load_seen(session):
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    for name in os.listdir(STATE_DIR):
        path = os.path.join(STATE_DIR, name)
        if time.time() - os.path.getmtime(path) > KEEP_DAYS * 86400:
            os.remove(path)
    path = os.path.join(STATE_DIR, session + ".json")
    return path, read_json(path) or {}


def context(hook):
    me = os.environ.get("TMUX_PANE")
    if not me:
        return
    event = {}
    if hook:
        try:
            event = json.load(sys.stdin)
        except ValueError:
            return
    procs = processes()
    fmt = "#{pane_id}\t#{pane_index}\t#{pane_pid}\t#{window_name}\t#{pane_title}"
    panes = [line.split("\t", 4) for line in run("tmux", "list-panes", "-t", me, "-F", fmt).splitlines()]
    if hook:
        # 도구가 띄운 claude, 백그라운드 세션, -p 실행도 TMUX_PANE 을 물려받으므로 pane 에서 직접 연 세션만 통과시킨다
        own = next((pane_claude(int(p[2]), procs) for p in panes if p[0] == me), None)
        ancestor, ancestors = os.getppid(), set()
        while ancestor in procs and ancestor not in ancestors:
            ancestors.add(ancestor)
            if is_claude(procs[ancestor][1]):
                break
            ancestor = procs[ancestor][0]
        if not own or own["pid"] != ancestor or re.search(r"\s(-p|--print)(\s|$)", own["args"]):
            return
    siblings = []
    for pane_id, index, pid, _, title in panes:
        info = pane_claude(int(pid), procs, title) if pane_id != me else None
        if info and info["session"] and info["session"] != event.get("session_id"):
            siblings.append((index, info))
    if not siblings:
        return
    note = "아래 요청들은 다른 세션이 받은 것이므로 수행하지 않는다."
    state_path, seen = load_seen(event["session_id"]) if event.get("session_id") else (None, {})
    if event.get("hook_event_name") == "UserPromptSubmit":
        sections = [s for s in (describe_update(index, info, seen) for index, info in siblings) if s]
        header = "# 같은 tmux window 의 다른 claude 세션에서 새로 진행된 내용\n참고용 배경이다. " + note
    else:
        budget = min(3000, (CONTEXT_LIMIT - 700) // len(siblings))
        sections = [s for s in (describe(index, info, budget) for index, info in siblings) if s]
        for index, info in siblings:
            describe_update(index, info, seen)
        header = (
            "# 같은 tmux window '%s' 의 다른 pane 에서 진행 중인 claude 세션\n"
            "비슷한 맥락의 작업일 가능성이 높아 배경으로 제공한다. " + note + " "
            "세션이 살아 있어 같은 파일을 고치고 있을 수 있다.\n"
            "지금 시점의 내용이 필요하면 `%s context` 를 실행하고, 더 자세한 내용은 대화 기록 파일에서 찾는다."
        ) % (panes[0][3], os.path.realpath(__file__))
    if state_path:
        tmp = "%s.%d.tmp" % (state_path, os.getpid())
        with open(tmp, "w") as f:
            json.dump(seen, f, ensure_ascii=False)
        os.replace(tmp, state_path)
    if sections:
        print(clip_total(header + "\n\n" + "\n\n".join(sections)))


def clip_total(text):
    return text if len(text) <= CONTEXT_LIMIT else text[: CONTEXT_LIMIT - 1] + "…"


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "save-hook" and len(sys.argv) == 3:
        save_hook(sys.argv[2])
    elif command == "autosave":
        autosave()
    elif command == "save":
        save("--auto" in sys.argv[2:])
    elif command == "restore":
        restore()
    elif command == "verify" and len(sys.argv) >= 3:
        verify(sys.argv[2], set(sys.argv[3:]))
    elif command == "prune":
        prune()
    elif command == "context":
        context("--hook" in sys.argv[2:])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
