"""Run the existing release policy test on Intel in the disposable CI checkout."""
import argparse
from pathlib import Path
import subprocess


def for_intel(source):
    # Both simulators already build identical static frameworks. Move the test
    # registration and its existing logging filters together, leaving device
    # and app build settings alone. Reject unfamiliar or duplicate wiring.
    replacements = (
        (b'iosX64().binaries.framework', b'iosSimulatorArm64().binaries.framework'),
        (b'iosSimulatorArm64().apply', b'iosX64().apply'),
        (b'it.name == "iosSimulatorArm64ReleasePolicyTest"', b'it.name == "iosX64ReleasePolicyTest"'),
    )
    markers = [old for old, _ in replacements] + [
        b'binaries.test("releasePolicy", listOf(NativeBuildType.RELEASE))',
        b'testRuns.create("releasePolicy")',
    ]
    if any(source.count(marker) != 1 for marker in markers) or any(new in source for _, new in replacements):
        raise ValueError("Unexpected simulator release policy wiring")
    for old, new in replacements:
        source = source.replace(old, new)
    return source


def run(build, *, list_tasks=False):
    original = build.read_bytes()
    intel = for_intel(original)
    try:
        build.write_bytes(intel)
        tasks = [":shared:tasks", "--all"] if list_tasks else [":shared:iosX64ReleasePolicyTest"]
        subprocess.run(["./gradlew", "--no-daemon", "-Dorg.gradle.workers.max=2",
                        *tasks], check=True)
    finally:
        build.write_bytes(original)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--list-tasks", action="store_true")
    run(Path("shared/build.gradle.kts"), list_tasks=parser.parse_args().list_tasks)
