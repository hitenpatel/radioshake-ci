"""Build provenance and dashboard records for the simulator Maestro job."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args]).decode()


def snapshot(root, scopes, sha, pristine=False):
    root = root.resolve()
    if git(root, "rev-parse", "HEAD").strip() != sha:
        raise ValueError("unexpected checkout")
    if pristine and git(root, "status", "--porcelain", "--untracked-files=all", "--", *scopes):
        raise ValueError("dirty build inputs")
    names = git(root, "ls-files", "--cached", "--others", "--exclude-standard",
                "-z", "--", *scopes).split("\0")
    files = []
    for name in sorted(set(filter(None, names)), key=str.encode):
        path = root / name
        if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.is_file():
            raise ValueError("unexpected build input")
        files.append([name, hashlib.sha256(path.read_bytes()).hexdigest()])
    if not files:
        raise ValueError("no build inputs")
    return files


def manifest(runner, root, app, sha, app_id, before, after, tools):
    original = dict(before)
    return dict(schema=1, verifiedSha=sha, appId=app_id, toolVersions=tools,
                bundleDigest=runner.tree_digest(app.resolve()),
                flowTreeDigest=runner.tree_digest(root / ".maestro/ios"),
                buildInputs=dict(schema=1, paths=runner.BUILD_INPUT_PATHS,
                                 before=before, after=after,
                                 generatedOutputs=[x for x in after if original.get(x[0]) != x[1]]))


def payload(result, incomplete):
    # Only the final outcome of each flow counts, even after a retry.
    if not isinstance(result, dict):
        result = {}
    counts = {}
    flows = result.get("flows")
    failures = result.get("infrastructureFailures", [])
    if not isinstance(failures, list) or not all(isinstance(x, str) for x in failures):
        failures = ["invalid-results"]
    for flow in flows if isinstance(flows, list) else []:
        if not isinstance(flow, dict) or not all(isinstance(flow.get(k), str) for k in ("tier", "id", "status")):
            incomplete = True
            continue
        name = flow["tier"]
        tier = counts.setdefault(name, dict(name=name, passed=0, failed=0, total=0, failed_flows=[]))
        tier["total"] += 1
        if flow["status"] == "passed":
            tier["passed"] += 1
        else:
            tier["failed"] += 1
            tier["failed_flows"].append(flow["id"])
    tiers = list(counts.values())
    if incomplete or (not tiers and not failures):
        failures = [*failures, "incomplete"]
    if failures:
        tiers.append(dict(name="infra", passed=0, failed=len(failures), total=len(failures), failed_flows=failures))
    duration = result.get("durationSeconds")
    return dict(project="radioshake", platform="ios", execution_target="simulator",
                workflow="ios-maestro-e2e", duration_seconds=duration if isinstance(duration, (int, float)) else 0,
                tiers=tiers)


def main(stage):
    out = Path(os.environ["EVIDENCE"])
    if stage == "publish":
        try:
            result = json.loads((out / "evidence/results.json").read_text())
        except (OSError, ValueError):
            result = {}
        doc = payload(result, os.environ["INCOMPLETE"] == "true")
        doc.update(commit_sha=os.environ["COMMIT_SHA"], suite_id=os.environ["SUITE_ID"],
                   run_url=os.environ["RUN_URL"])
        print(json.dumps(doc))
        return
    root = Path.cwd().resolve()
    sys.path.insert(0, str(root / "ci/ios"))
    import maestro_runner as runner
    sha = os.environ["SHA"]
    if stage in ("before", "after"):
        files = snapshot(root, runner.BUILD_INPUT_PATHS, sha, pristine=stage == "before")
        (out / (stage + ".json")).write_text(json.dumps(files))
    elif stage == "manifest":
        tools = {name: subprocess.check_output(cmd, text=True).strip() for name, cmd in [
            ("xcode", ["xcodebuild", "-version"]),
            ("iosSdk", ["xcrun", "--sdk", "iphonesimulator", "--show-sdk-version"]),
            ("maestro", ["maestro", "--version"])]}
        doc = manifest(runner, root, Path(sys.argv[2]), sha, os.environ["APP_ID"],
                       json.loads((out / "before.json").read_text()),
                       json.loads((out / "after.json").read_text()), tools)
        runner.verify_build_inputs(doc["buildInputs"], runner.ProcessRunner(), root)
        (out / "build-manifest.json").write_text(json.dumps(doc))
    else:
        raise ValueError("unknown stage")


if __name__ == "__main__":
    main(sys.argv[1])
