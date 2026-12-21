"""CI-only installed-wheel checks for the fresh synthetic v3.3.3 stack."""
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import traceback
import xml.etree.ElementTree as ET

import immich_integration as harness

SCENARIOS = ("correct", "problems")
SERVER = "http://127.0.0.1:22839"


def load(path):
    return json.loads(path.read_bytes())


def audit(private, name):
    target = private / (name + ".json")
    subprocess.run([sys.executable, "scripts/audit_disposable.py", "--owner-dir", private / "stack",
                    "--output", target], check=True)
    result = load(target)
    result["originals"].sort(key=lambda item: item["id"])
    return result


def browsers(private):
    ledger = private / "ledger.json"
    env = dict(os.environ, PMC_REAL_STATE=str(private / "stack/extended/state.private.json"),
               PMC_REAL_PYTHON=str(private / "venv/bin/python"), PMC_REAL_APP_CWD=str(private / "app"),
               PMC_REAL_URL="http://127.0.0.1:22841", PMC_REAL_OBSERVER_LEDGER=str(ledger))
    env.pop("PYTHONPATH", None)
    with (private / "observer.log").open("wb") as errors:
        observer = subprocess.Popen([sys.executable, "scripts/observe_immich.py", "--port", "22841",
                                     "--bytes-per-second", "4194304", "--ledger", ledger],
                                    stdout=subprocess.PIPE, stderr=errors)
        try:
            assert observer.stdout.readline().startswith(b"Read observer listening on 127.0.0.1:22841;")
            for name in SCENARIOS:
                assert observer.poll() is None
                env.update(PMC_REAL_SCENARIO=name, PMC_REAL_BROWSER_OUTPUT=str(private / name),
                           PMC_REAL_DATA_DIR=str(private / name / "data"))
                child = subprocess.Popen(["node", "scripts/browser-real-immich.mjs"], env=env, start_new_session=True)
                try:
                    assert child.wait(timeout=420) == 0
                finally:
                    if child.poll() is None:
                        os.killpg(child.pid, signal.SIGKILL)
                        child.wait()
            assert observer.poll() is None
        finally:
            observer.terminate()
            observer.wait(timeout=10)
    assert not (private / "observer.log").stat().st_size


def number(value):
    assert type(value) is int and value >= 0
    return value


def validate_ledger(ledger, stored):
    completed, interrupted = {}, {}
    for i, row in enumerate(ledger):
        path, method = row["path"], row["method"]
        assert row["allowed_read"] is True and row["status"] == 200 and "ledger_write_failed" not in row
        assert (method == "POST" and path == "/api/search/metadata" or
                method == "GET" and (path in ("/api/server/version", "/api/albums") or
                                     re.fullmatch(r"/api/assets/[a-f0-9-]{36}(/original)?", path)))
        size = number(row["bytes"])
        if row["complete"] is True:
            assert not row.get("connection_interrupted") and re.fullmatch("[a-f0-9]{64}", row["response_sha256"])
            if path.endswith("/original"):
                ident = path.split("/")[3]
                assert stored[ident] == (size, row["response_sha256"])
                completed[i] = ident
        else:
            assert row["complete"] is False and row["connection_interrupted"] is True
            assert path.endswith("/original") and 2**20 <= size < stored[path.split("/")[3]][0]
            interrupted[i] = size

    assert len(interrupted) == 2
    return completed, interrupted


def validate(private, state, snapshot):
    # Match independently audited bytes for each original, including each resume.
    stored = {item["id"]: (number(item["size"]), item["sha256"]) for item in snapshot["originals"]}
    assert len(stored) == len(snapshot["originals"]) and len(snapshot["tables"]) == 13
    assert sum(size for size, _ in stored.values()) == snapshot["original_bytes"]
    assert snapshot["immich_image"] == "ghcr.io/immich-app/immich-server:v3.3.3"
    ledger = load(private / "ledger.json")
    completed, interrupted = validate_ledger(ledger, stored)
    result = {"observer": {"reads": len(ledger), "writes": 0, "completed_originals": len(completed),
                           "deliberate_interruptions": len(interrupted), "interrupted_bytes": list(interrupted.values())},
              "unchanged": {"tables": 13, "originals": len(stored), "bytes": snapshot["original_bytes"]}}
    previous = 0
    for name in SCENARIOS:
        case = state["scenarios"][name]
        ids = sorted(case["ids"].values())
        total = sum(stored[ident][0] for ident in ids)
        evidence = load(private / name / "browser-real-evidence.json")
        assert evidence["scenario"] == name and evidence["immich_version"] == "3.3.3" and not evidence["errors"]
        checks = evidence["checks"]
        assert len(checks) == (8 if name == "correct" else 10) and all(c["passed"] is True for c in checks)
        assert re.fullmatch(r"\d+\.\d+\.\d+\.\d+", evidence["browser"])
        assert result.setdefault("chromium", evidence["browser"]) == evidence["browser"]
        metrics = result[name] = {"browser_checks": len(checks), "source_unchanged": True,
                                  "restart_network_events": len(evidence["expected_restart_network_events"])}
        for mode in ("checksum", "original"):
            filename = f"{name}-{mode}-report.json"
            report = load(private / name / filename)
            backend = load(private / "stack/extended" / filename)
            for field in ("created_at", "scan_id"):
                report.pop(field)
                backend.pop(field)
            assert report == backend
            summary = report["summary"]
            assert summary["destination_assets"] == len(ids) and type(summary["coverage_complete"]) is bool
            metrics[mode] = {key: number(summary[key]) for key in
                             ("inventory_files", "source_files", "destination_assets", "matched", "attention")}
            metrics[mode].update(findings=len(report["findings"]), coverage_complete=summary["coverage_complete"])
        streams = []
        modes = ["checksum", "original"]
        if name == "problems":
            modes += ["original", "original"]
            streams = [c["detail"]["active_original_stream"] for c in checks
                       if isinstance(c["detail"], dict) and "active_original_stream" in c["detail"]]
            assert [s["ledger_index"] for s in streams] == list(interrupted)
            for stream in streams:
                i = stream["ledger_index"]
                assert stream["observed"] is True and ledger[i]["path"] == stream["path"]
                assert stream["path"].split("/")[3] in ids and 2**20 <= stream["bytes"] <= interrupted[i]
        transfers = evidence["transfers"]
        assert [t["mode"] for t in transfers] == modes
        for index, t in enumerate(transfers):
            start, end = t["start"], t["end"]
            assert previous <= start < end <= len(ledger)
            if index >= 2:
                assert previous <= streams[index - 2]["ledger_index"] < start
            assert sorted(v for i, v in completed.items() if start <= i < end) == (ids if index else [])
            assert number(t["bytes"]) == (total if index else 0)
            previous = end
        metrics["transfer_bytes"] = dict(zip(("checksum", "original", "cancel_resume", "restart_resume"),
                                             [t["bytes"] for t in transfers]))
    return result


def check(private):
    from ci_package import output, stage

    work = private / "stack"
    assert (work / "compose-start-attempted").is_file()
    state = load(work / "extended/state.private.json")
    assert state["url"] == SERVER and state["version"] == "3.3.3"
    assert state["project"] == load(work / "owner.json")["project"]
    harness.assert_owned_stack(state["project"])
    for name in SCENARIOS:
        case = state["scenarios"][name]
        for field in ("source", "expected"):
            assert Path(case[field]).resolve().is_relative_to(work / "extended" / name)
    live = load(work / "integration-evidence.json")
    assert live["status"] == "passed" and live["immich_version"] == "3.3.3"
    page = live["pagination"]
    assert page["assets"] == 260 and page["status"] == "passed"
    assert page["minimum_read_permissions_passed"] and page["download_permission_403"] and page["missing_album_permission_incomplete"]
    for name in SCENARIOS:
        case = live["scenarios"][name]
        assert case["status"] == "passed" and case["checker_write_requests"] == 0
    # LiveSuite.settle waits for idle queues and five stable inventories, including pagination last.
    polls = load(work / "extended/quiescence-observations.json")
    assert len(polls) == 3 and all(p[-1]["queues_idle"] and p[-1]["stable_repetitions"] >= 5 for p in polls)
    before = audit(private, "before")
    ids = state["pagination"]["ids"] + [i for s in SCENARIOS for i in state["scenarios"][s]["ids"].values()]
    assert len(state["pagination"]["ids"]) == 260 and sorted(ids) == [x["id"] for x in before["originals"]]
    browsers(private)
    assert audit(private, "after") == before
    receipt = validate(private, state, before)
    tests = ET.parse(private / "tests.xml").find("testsuite")
    assert tests.get("errors") == tests.get("failures") == "0"
    runtime = {"python": platform.python_version(), "node": output("node", "-p", "process.versions.node"),
               "pnpm": output("pnpm", "--version"), "immich": "3.3.3"}
    for tool in ("playwright", "vite"):
        runtime[tool] = load(Path("frontend/node_modules") / tool / "package.json")["version"]
    assert all(re.fullmatch(r"\d+\.\d+\.\d+", value) for value in runtime.values())
    counts = {k: int(tests.get(k)) for k in ("tests", "skipped", "failures", "errors")}
    synthetic = {"pagination_assets": 260, "permissions_passed": True,
                 "setup_requests": len(live["setup_requests"]), "checker_writes": 0}
    receipt.update(runtime=runtime, pytest_including_subtests=counts, synthetic=synthetic,
                   browser="Both modes, desktop and mobile, JSON and offline HTML, reload and fresh original resumes.",
                   limitations=["No forensic export or personal library was tested.", "No atomic server snapshot.",
                                "Storage audit excludes authentication and queues.", "Linux Chromium only. No native picker."])
    stage(private, receipt)


def cleanup(private):
    work = private / "stack"
    try:
        if os.environ["PROVE"] == "true" and (work / "compose-start-attempted").exists():
            owner = load(work / "owner.json")
            project = owner["project"]
            assert re.fullmatch("pmc-test-[a-f0-9]{12}", project)
            assert owner["version"] == harness.VERSION and owner["port"] == harness.PORT
            assert not work.is_symlink() and not (work / "compose.yml").is_symlink()
            if (work / "extended/state.private.json").exists():
                assert load(work / "extended/state.private.json")["project"] == project
                harness.assert_owned_stack(project)
            harness.docker(work, project, "down", "--volumes", timeout=90)
            for resource in ("container", "volume", "network"):
                flags = ["--all"] if resource == "container" else []
                assert not subprocess.check_output(["docker", resource, "ls", *flags, "-q", "--filter",
                                                    f"label=com.docker.compose.project={project}"])
    finally:
        shutil.rmtree(private)


def main(step):
    private = Path(os.environ["PMC_TEMP"])
    if (not __debug__ or private.parent != Path(os.environ["RUNNER_TEMP"]) or private.resolve() != private
            or not re.fullmatch(r"pmc\.[a-zA-Z0-9]{10}", private.name)):
        raise RuntimeError()
    if step == "package":
        from ci_package import build
        build(private)
    else:
        {"check": check, "cleanup": cleanup}[step](private)


if __name__ == "__main__":
    # Silence inherited child streams too. Only this process can write diagnostics.
    with os.fdopen(os.dup(2), "w") as diagnostic, open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
        step = next((s for s in ("package", "check", "cleanup") if sys.argv[1:] == [s]), "invalid")
        try:
            main(step)
        except Exception as error:
            known = (AssertionError, RuntimeError, ValueError, KeyError, FileNotFoundError, PermissionError,
                     json.JSONDecodeError, subprocess.CalledProcessError, subprocess.TimeoutExpired)
            kind = type(error).__name__ if type(error) in known else "Exception"
            locations = []
            for frame, line in traceback.walk_tb(error.__traceback__):
                source = Path(frame.f_code.co_filename).name
                if source in ("ci_immich.py", "ci_package.py", "immich_integration.py"):
                    locations.append(f"{source}:{line}")
            print("::error::", step, kind, *locations, file=diagnostic)
            raise SystemExit(1) from None
