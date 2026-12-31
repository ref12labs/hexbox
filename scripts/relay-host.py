"""One disposable JIT runner for one private job. Public logs: fixed messages and the opaque id only.
No credential is stored here: the Worker authenticates this run by its OIDC token and returns the JIT config."""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

RELAY = "https://runner-relay.ref12cf.workers.dev"
VERSION = "2.338.0"
ASSETS = {
    "linux": ("actions-runner-linux-x64-%s.tar.gz", "af4b794c1bc41d73d40535e3fe092a39f9679cd8d965954c2aca25a05ca41d32"),
    "windows": ("actions-runner-win-x64-%s.zip", "f48e0750a21812bca5f82de5f7f5aeae71abee647fab5a582f1742d07eba455f"),
    "macos": ("actions-runner-osx-arm64-%s.tar.gz", "df4cebda25c86a886ed204e49fee63f5c2e7cec5f447b5c98440a826bbdf9df2"),
}
MACOS_X64 = ("actions-runner-osx-x64-%s.tar.gz", "dea7a58796ce215fc424a8b27c0fdd9b813fa5fc03d109a4a1d38131d6bfa1a3")
MAX_SECONDS = 356 * 60
EXPECTED = {"Linux": "linux", "Windows": "windows", "Darwin": "macos"}


def summary(text):
    print(text, flush=True)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(text + "\n")


def oidc_token():
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=" + urllib.parse.quote(RELAY, safe="")
    req = urllib.request.Request(url, headers={"Authorization": "bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
    with urllib.request.urlopen(req, timeout=30) as r:
        token = json.load(r)["value"]
    print("::add-mask::" + token, flush=True)
    return token


def ask_jit(token, relay_id):
    req = urllib.request.Request(RELAY + "/jit", data=json.dumps({"id": relay_id}).encode(),
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json", "User-Agent": "relay-host"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as error:
        try:
            body = json.load(error)
            reason = ": ".join(str(body[k]) for k in ("error", "reason") if body.get(k))[:200]
        except Exception:
            reason = ""
        raise RuntimeError("relay refused the request: HTTP %d %s" % (error.code, reason)) from None


def download(system, root):
    pattern, digest = MACOS_X64 if system == "macos" and platform.machine() in ("x86_64", "AMD64") else ASSETS[system]
    name = pattern % VERSION
    archive = root / name
    with urllib.request.urlopen("https://github.com/actions/runner/releases/download/v%s/%s" % (VERSION, name), timeout=120) as r, archive.open("wb") as out:
        shutil.copyfileobj(r, out)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        raise RuntimeError("Official runner download checksum mismatch")
    runner = root / "runner"
    runner.mkdir()
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive) as package:
            package.extractall(runner)
    else:
        with tarfile.open(archive) as package:
            package.extractall(runner, filter="data")
    return runner


def child_environment(source):
    # The inner runner must not inherit this public job's context or credentials.
    return {k: v for k, v in source.items()
            if not k.upper().startswith(("GITHUB_", "ACTIONS_", "RUNNER_", "RELAY_"))
            and k.upper() not in {"GH_TOKEN", "GH_ENTERPRISE_TOKEN"}}


def serve(runner, jit, system, timeout=MAX_SECONDS):
    command = (["cmd.exe", "/d", "/c", "run.cmd", "--jitconfig", jit] if system == "windows" else ["./run.sh", "--jitconfig", jit])
    result = []
    process = subprocess.Popen(command, cwd=runner, env=child_environment(os.environ), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")

    def drain():
        for line in process.stdout:
            # Fixed lifecycle messages only: no job names, job output, URLs or diagnostics reach the public log.
            if re.search(r": Running job: ", line):
                print("Private job started (output stays in private logs)", flush=True)
            match = re.search(r": Job .+ completed with result: (Succeeded|Failed|Canceled)\s*$", line)
            if match:
                result.append(match.group(1))
        process.stdout.close()

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise RuntimeError("Runner deadline exceeded") from None
    thread.join(timeout=10)
    if code != 0:
        raise RuntimeError("Runner process exited with code %d; diagnostics suppressed" % code)
    if not result:
        raise RuntimeError("Runner exited without a completed private job")
    return result[-1]


def start_heartbeat():
    """Start the standalone heartbeat process (region + liveness to the Worker). Best effort: it must never fail or slow this job."""
    try:
        path = Path(__file__).with_name("relay-heartbeat.py")
        return subprocess.Popen([sys.executable, str(path)], stdin=subprocess.PIPE, text=True)
    except Exception:
        print("::warning::relay heartbeat could not start (job unaffected)", flush=True)
        return None


def stop_heartbeat(process, outcome):
    if process is None:
        return
    try:
        process.stdin.write(re.sub(r"[^A-Za-z0-9_.-]", "", outcome)[:32] + "\n")
        process.stdin.close()
        process.wait(timeout=15)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


def main():
    relay_id, system = os.environ.get("RELAY_ID", ""), os.environ.get("RELAY_OS", "")
    if not re.fullmatch(r"[0-9a-f]{24}", relay_id) or system not in ASSETS:
        raise ValueError("bad inputs")
    if EXPECTED.get(platform.system()) != system:
        raise ValueError("Requested OS does not match this hosted runner")
    print("Relay " + relay_id + " (" + system + ")", flush=True)
    heartbeat, outcome = start_heartbeat(), "Error"
    try:
        code, outcome = run(relay_id, system)
        return code
    finally:
        stop_heartbeat(heartbeat, outcome)


def run(relay_id, system):
    answer = ask_jit(oidc_token(), relay_id)
    if answer.get("skip"):
        summary("Relay " + relay_id + ": nothing to do")
        return 0, "Skipped"
    jit = answer["jit"]
    print("::add-mask::" + jit, flush=True)
    with tempfile.TemporaryDirectory(prefix="relay-") as temp:
        runner = download(system, Path(temp))
        print("Runner v%s downloaded, checksum verified; listening once" % VERSION, flush=True)
        outcome = serve(runner, jit, system)
    summary("Relay " + relay_id + ": private job " + outcome)
    return (0 if outcome == "Succeeded" else 1), outcome


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        safe = str(error) if type(error) in (ValueError, RuntimeError) else type(error).__name__
        summary("Relay failed: " + safe)
        sys.exit(1)
