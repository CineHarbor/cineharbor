#!/usr/bin/env python3
"""
CineHarbor Runtime Bridge daemon.

Implements the repo-local `.runtime/` three-file bridge protocol:
- `.runtime/status.json`: periodic live status snapshot (atomic write)
- `.runtime/RELOAD`: trigger file polled every ~1s and unlinked immediately
- `.runtime/reload-result.json`: result of the latest build/test/reload run
"""

from __future__ import annotations

import collections
import datetime as dt
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_DIR_NAME = ".runtime"
STATUS_TICK_SECONDS = 30.0
POLL_INTERVAL_SECONDS = 1.0
MAX_OUTPUT_CHARS = 2000
MAX_RECENT_LOGS = 20

REPOS = (
    "cineharbor",
    "cineharbor-core",
    "cineharbor-addon-sdk",
    "cineharbor-web",
    "cineharbor-desktop",
    "cineharbor-download-site",
    "cineharbor-worker",
)


def build_enriched_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Prepend common macOS/Homebrew/Rust/Node tool directories to PATH."""
    env = dict(os.environ if base_env is None else base_env)
    home = Path.home()
    extra_paths: List[str] = [
        str(home / ".cargo" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(home / ".volta" / "bin"),
        str(home / ".fnm" / "current" / "bin"),
        str(home / "Library" / "pnpm"),
    ]
    nvm_bins = sorted(glob.glob(str(home / ".nvm" / "versions" / "node" / "*" / "bin")))
    if nvm_bins:
        extra_paths.append(nvm_bins[-1])

    existing = env.get("PATH", "").split(os.pathsep) if env.get("PATH") else []
    merged: List[str] = []
    for entry in extra_paths + existing:
        if entry and entry not in merged:
            merged.append(entry)
    env["PATH"] = os.pathsep.join(merged)
    env.setdefault("COREPACK_ENABLE_DOWNLOAD_PROMPT", "0")
    return env


def atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """Atomically write JSON via temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def get_workspace_version(workspace_root: Path) -> str:
    """Build a compact version fingerprint from the sub-repos' git HEADs."""
    parts: List[str] = []
    for name in REPOS:
        repo_dir = workspace_root / name
        if not (repo_dir / ".git").exists():
            continue
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                short_name = name.replace("cineharbor-", "") if name != "cineharbor" else "root"
                parts.append(f"{short_name}:{proc.stdout.strip()}")
        except Exception:
            continue
    return ",".join(parts) or "unknown"


def detect_tools(env: Dict[str, str]) -> Dict[str, Optional[str]]:
    path = env.get("PATH", "")
    return {
        tool: shutil.which(tool, path=path)
        for tool in ("cargo", "rustc", "node", "pnpm", "git")
    }


def resolve_target_commands(workspace_root: Path, target: str) -> List[Tuple[str, Path, List[str]]]:
    """Return allowlisted (label, cwd, argv) steps for a requested build/test target."""
    core_dir = workspace_root / "cineharbor-core"
    sdk_dir = workspace_root / "cineharbor-addon-sdk"
    web_dir = workspace_root / "cineharbor-web"
    desktop_dir = workspace_root / "cineharbor-desktop"
    site_dir = workspace_root / "cineharbor-download-site"
    worker_dir = workspace_root / "cineharbor-worker"

    worker_check_script = (
        'import("./proxy.worker.js").then(async ({ handleRequest }) => {'
        'const r0 = await handleRequest(new Request("https://p.test/"), {});'
        'if (r0.status !== 200) throw new Error("root:" + r0.status);'
        'const r1 = await handleRequest(new Request("https://p.test/https%3A%2F%2Fexample.com"), {});'
        'if (r1.status !== 503) throw new Error("fail-closed:" + r1.status);'
        'const r2 = await handleRequest(new Request("https://p.test/https%3A%2F%2Fexample.com"), { PROXY_TOKEN: "sec" });'
        'if (r2.status !== 401) throw new Error("unauth:" + r2.status);'
        'const r3 = await handleRequest(new Request("https://p.test/http%3A%2F%2F127.0.0.1%3A8080/x", { headers: { "x-proxy-token": "sec" } }), { PROXY_TOKEN: "sec" });'
        'if (r3.status !== 403) throw new Error("ssrf:" + r3.status);'
        'globalThis.fetch = async () => new Response(null, { status: 302, headers: { Location: "/next", "X-Custom": "ok" } });'
        'const r4 = await handleRequest(new Request("https://p.test/https%3A%2F%2Fapi.bgm.tv/old", { headers: { "x-proxy-token": "sec" } }), { PROXY_TOKEN: "sec", ALLOWED_HOSTS: "bgm.tv" });'
        'if (r4.status !== 302 || r4.headers.get("x-custom") !== "ok") throw new Error("redirect-failed");'
        'console.log("worker-proxy-checks-ok");'
        '});'
    )

    step_map: Dict[str, List[Tuple[str, Path, List[str]]]] = {
        "core": [
            ("core:check", core_dir, ["cargo", "check", "--workspace"]),
            ("core:test", core_dir, ["cargo", "test", "--workspace"]),
        ],
        "addon-sdk": [
            ("addon-sdk:test", sdk_dir, ["cargo", "test", "--workspace", "--all-targets"]),
        ],
        "web": [
            ("web:install", web_dir, ["pnpm", "install", "--frozen-lockfile"]),
            ("web:typecheck", web_dir, ["pnpm", "typecheck"]),
            ("web:test", web_dir, ["pnpm", "test"]),
        ],
        "desktop": [
            ("desktop:cargo-check", desktop_dir, ["cargo", "check"]),
            ("desktop:cargo-test", desktop_dir, ["cargo", "test", "-p", "cineharbor-desktop-shell", "--lib"]),
            ("desktop:jest", desktop_dir, ["pnpm", "test"]),
        ],
        "download-site": [
            ("download-site:test", site_dir, ["pnpm", "test"]),
        ],
        "worker": [
            ("worker:proxy-check", worker_dir, ["node", "--input-type=module", "-e", worker_check_script]),
        ],
        "sync-desktop": [
            ("desktop:sync-sidecar-release", desktop_dir, ["node", "scripts/sync-desktop-sidecar.mjs", "--release"]),
        ],
        "publish": [
            (
                "web:commit-cleanup",
                web_dir,
                [
                    "sh",
                    "-c",
                    'git add src/app/api/image-proxy src/app/api/proxy && '
                    '(git diff --cached --quiet || git commit -m "fix(web): 清理零调用旧媒体代理并加固图片代理防内网探测")',
                ],
            ),
            (
                "root:commit-bridge",
                workspace_root / "cineharbor",
                [
                    "sh",
                    "-c",
                    'git add scripts/runtime-bridge.py && '
                    '(git diff --cached --quiet || git commit -m "feat(scripts): 桥接脚本支持网页端自动装依赖、正式版同步与推送")',
                ],
            ),
            ("worker:push", worker_dir, ["git", "push", "origin", "main"]),
            ("core:push", core_dir, ["git", "push", "origin", "main"]),
            ("web:push", web_dir, ["git", "push", "origin", "main"]),
            ("root:push", workspace_root / "cineharbor", ["git", "push", "origin", "main"]),
        ],
        "sync-push": [
            (
                "root:commit-bridge",
                workspace_root / "cineharbor",
                [
                    "sh",
                    "-c",
                    'git add scripts/runtime-bridge.py && '
                    '(git diff --cached --quiet || git commit -m "feat(scripts): 桥接脚本新增安全拉取变基并推送流程")',
                ],
            ),
            (
                "all:sync-and-push",
                workspace_root,
                [
                    "sh",
                    "-c",
                    'for d in cineharbor-worker cineharbor-core cineharbor-web cineharbor; do '
                    'echo "=== Sync & Push $d ==="; '
                    'git -C "$d" fetch origin main || exit 1; '
                    'behind=$(git -C "$d" rev-list --count HEAD..origin/main); '
                    'if [ "$behind" -gt 0 ]; then '
                    '  echo "$d is behind by $behind commit(s), rebasing with autostash..."; '
                    '  if ! git -C "$d" pull --rebase --autostash origin main; then '
                    '    echo "CONFLICT in $d! Remote commits:"; '
                    '    git -C "$d" log --oneline HEAD..origin/main; '
                    '    git -C "$d" rebase --abort 2>/dev/null || true; '
                    '    exit 1; '
                    '  fi; '
                    'fi; '
                    'git -C "$d" push origin main || exit 1; '
                    'echo "$d pushed successfully"; '
                    'done',
                ],
            ),
        ],
        "web-audit": [
            (
                "web:audit-both",
                web_dir,
                [
                    "sh",
                    "-c",
                    'pnpm audit --prod --json --audit-level high > /tmp/ch-web-audit-prod.json 2>/tmp/ch-web-audit-prod.err; rc_prod=$?; '
                    'pnpm audit --json --audit-level high > /tmp/ch-web-audit.json 2>/tmp/ch-web-audit.err; rc_all=$?; '
                    'python3 -c "import json; '
                    'jp=json.load(open(\'/tmp/ch-web-audit-prod.json\')); '
                    'ja=json.load(open(\'/tmp/ch-web-audit.json\')); '
                    'print(\'PROD rc=\' + str(' + '$rc_prod' + '), \'COUNTS:\', jp.get(\'metadata\', {}).get(\'vulnerabilities\')); '
                    'print(\'ALL  rc=\' + str(' + '$rc_all' + '), \'COUNTS:\', ja.get(\'metadata\', {}).get(\'vulnerabilities\')); '
                    '[print(\'ALL HIGH/CRIT:\', a.get(\'severity\'), a.get(\'module_name\'), a.get(\'github_advisory_id\'), \'patched:\', a.get(\'patched_versions\')) '
                    'for a in (ja.get(\'advisories\') or {}).values() if a.get(\'severity\') in (\'high\', \'critical\')]"; '
                    'echo "rc_prod=$rc_prod rc_all=$rc_all"; '
                    'test "$rc_prod" -eq 0 && test "$rc_all" -eq 0',
                ],
            ),
        ],
        "web-lock": [
            ("web:reinstall", web_dir, ["pnpm", "install", "--no-frozen-lockfile"]),
            ("web:typecheck", web_dir, ["pnpm", "typecheck"]),
            ("web:lint", web_dir, ["pnpm", "lint", "--max-warnings", "0"]),
            ("web:test", web_dir, ["pnpm", "test", "--runInBand"]),
        ],
        "push": [
            (
                "all:push-ahead",
                workspace_root,
                [
                    "sh",
                    "-c",
                    'for d in cineharbor-worker cineharbor-core cineharbor-web cineharbor cineharbor-addon-sdk cineharbor-desktop cineharbor-download-site; do '
                    'if [ -n "$(git -C "$d" log --branches --not --remotes --oneline 2>/dev/null)" ]; then '
                    'echo "Pushing $d..."; git -C "$d" push origin main || exit 1; '
                    'fi; done',
                ],
            ),
        ],
        "sync-remaining": [
            (
                "remaining:sync-main",
                workspace_root,
                [
                    "sh",
                    "-c",
                    'for d in cineharbor-addon-sdk cineharbor-desktop cineharbor-download-site; do '
                    'echo "=== Sync $d ==="; '
                    'git -C "$d" fetch origin main || exit 1; '
                    'git -C "$d" pull --rebase --autostash origin main || exit 1; '
                    'echo "$d -> $(git -C "$d" rev-parse --short HEAD)"; '
                    'done',
                ],
            ),
        ],
        "gh-runs": [
            (
                "github:runs",
                workspace_root,
                [
                    "sh",
                    "-c",
                    'for r in cineharbor-web cineharbor-desktop cineharbor-core; do '
                    'echo "=== $r ==="; '
                    'gh run list -R "CineHarbor/$r" -L 5 2>&1 || true; '
                    'done',
                ],
            ),
        ],
        "gh-web-fail": [
            (
                "github:desktop-run-view",
                workspace_root,
                [
                    "sh",
                    "-c",
                    'gh run view 47806563332 -R CineHarbor/cineharbor-desktop 2>&1 | head -n 25; '
                    'echo "=== ERROR LINES ==="; '
                    'gh run view 47806563332 -R CineHarbor/cineharbor-desktop --log-failed 2>&1 | grep -iE "error|failed|exit code|timed out|hdiutil|dmg" | tail -n 25',
                ],
            ),
        ],
        "gh-desktop-dispatch": [
            (
                "github:desktop-dispatch",
                workspace_root,
                [
                    "gh",
                    "workflow",
                    "run",
                    "ci.yml",
                    "-R",
                    "CineHarbor/cineharbor-desktop",
                    "--ref",
                    "main",
                ],
            ),
        ],
        "web-build": [
            ("web:build", web_dir, ["pnpm", "build"]),
        ],
    }

    if target == "all":
        steps: List[Tuple[str, Path, List[str]]] = []
        for key in ("worker", "core", "addon-sdk", "download-site", "desktop", "web"):
            steps.extend(step_map[key])
        return steps

    if target in step_map:
        return step_map[target]

    raise ValueError(f"Unsupported target: {target}")


class RuntimeBridge:
    def __init__(
        self,
        workspace_root: Path = WORKSPACE_ROOT,
        command_runner: Optional[Callable[[Path, List[str], Dict[str, str]], Tuple[int, str]]] = None,
    ) -> None:
        self.workspace_root = Path(workspace_root)
        self.runtime_dir = self.workspace_root / RUNTIME_DIR_NAME
        self.status_path = self.runtime_dir / "status.json"
        self.reload_path = self.runtime_dir / "RELOAD"
        self.result_path = self.runtime_dir / "reload-result.json"
        self.logs: collections.deque[str] = collections.deque(maxlen=MAX_RECENT_LOGS)
        self.should_exit = False
        self._command_runner = command_runner or self._default_run_command

    def log(self, message: str) -> None:
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{stamp}] {message}"
        self.logs.append(line)
        print(line, flush=True)

    def _default_run_command(
        self, cwd: Path, argv: List[str], env: Dict[str, str]
    ) -> Tuple[int, str]:
        try:
            proc = subprocess.run(
                argv,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
            combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            return proc.returncode, combined.strip()
        except FileNotFoundError as exc:
            return 127, str(exc)
        except subprocess.TimeoutExpired as exc:
            return 124, f"Command timed out: {exc}"

    def write_status(self) -> Dict[str, Any]:
        now_utc = dt.datetime.now(dt.timezone.utc)
        now_local = dt.datetime.now().astimezone()
        env = build_enriched_env()
        payload: Dict[str, Any] = {
            "updated_at": now_utc.isoformat(),
            "updated_local": now_local.isoformat(),
            "pid": os.getpid(),
            "version": get_workspace_version(self.workspace_root),
            "workspace": str(self.workspace_root),
            "tools": detect_tools(env),
            "services": [
                {
                    "name": "cineharbor-runtime-bridge",
                    "pid": os.getpid(),
                    "running": not self.should_exit,
                }
            ],
            "recent_logs": list(self.logs),
        }
        try:
            atomic_write_json(self.status_path, payload)
        except Exception as exc:
            self.log(f"write_status error: {exc}")
        return payload

    def handle_reload_trigger(self) -> Optional[Dict[str, Any]]:
        if not self.reload_path.exists():
            return None

        raw_text = ""
        try:
            raw_text = self.reload_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            self.log(f"failed reading RELOAD: {exc}")
        finally:
            # Always unlink RELOAD immediately to prevent restart loops.
            try:
                self.reload_path.unlink()
            except FileNotFoundError:
                pass

        req: Dict[str, Any] = {}
        if raw_text:
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    req = parsed
            except json.JSONDecodeError:
                req = {"reason": raw_text}

        do_build = bool(req.get("build", True))
        do_restart = bool(req.get("restart", False))
        do_self_reload = bool(req.get("self_reload", False))
        target = str(req.get("target", "all")).strip() or "all"
        reason = str(req.get("reason", "")).strip() or "manual-reload"
        previous_version = get_workspace_version(self.workspace_root)

        self.log(f"RELOAD received: target={target} build={do_build} restart={do_restart} reason={reason}")

        build_rc = 0
        output_chunks: List[str] = []

        if do_build:
            env = build_enriched_env()
            try:
                steps = resolve_target_commands(self.workspace_root, target)
            except ValueError as exc:
                build_rc = 2
                output_chunks.append(str(exc))
                steps = []

            for label, cwd, argv in steps:
                self.log(f"running {label} ...")
                rc, out = self._command_runner(cwd, argv, env)
                output_chunks.append(f"=== {label} (rc={rc}) ===\n{out}")
                if rc != 0:
                    build_rc = rc
                    self.log(f"{label} failed with rc={rc}")
                    break
                self.log(f"{label} succeeded")

        ok = build_rc == 0
        restarting = ok and do_restart
        full_output = "\n\n".join(output_chunks)
        tail_output = full_output[-MAX_OUTPUT_CHARS:] if len(full_output) > MAX_OUTPUT_CHARS else full_output

        result: Dict[str, Any] = {
            "ok": ok,
            "at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "reason": reason,
            "target": target,
            "build": do_build,
            "build_rc": build_rc,
            "build_output": tail_output,
            "restarting": restarting,
            "previous_version": previous_version,
        }
        atomic_write_json(self.result_path, result)

        if not ok:
            self.log("build failed; keeping bridge running without restart")
            self.write_status()
            return result

        if restarting:
            self.log("build succeeded; exiting cleanly for supervisor restart")
            self.should_exit = True
        self.write_status()
        if ok and do_self_reload:
            self.log("self-reloading runtime-bridge in place")
            os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve())])
        return result

    def serve_forever(self) -> int:
        def _handle_signal(signum: int, _frame: Any) -> None:
            self.log(f"received signal {signum}, shutting down")
            self.should_exit = True

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

        self.log(f"runtime-bridge started for {self.workspace_root}")
        self.write_status()
        last_status = time.monotonic()

        while not self.should_exit:
            self.handle_reload_trigger()
            if self.should_exit:
                break
            now = time.monotonic()
            if now - last_status >= STATUS_TICK_SECONDS:
                self.write_status()
                last_status = now
            time.sleep(POLL_INTERVAL_SECONDS)

        return 0


def main() -> int:
    bridge = RuntimeBridge(WORKSPACE_ROOT)
    return bridge.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
