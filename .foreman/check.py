"""Run CI's unittest discovery and Pyright in the Foreman container."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET


def run_suite(report: ET.Element, scratch: Path) -> bool:
    # Separate processes give each discovery its own test runtime directory and issue locks.
    patterns = sorted({path.name for path in Path("tests").rglob("test*.py")})

    def run_shard(pattern: str) -> tuple[Path, subprocess.CompletedProcess[str]]:
        output = scratch / f"{pattern}.xml"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "xmlrunner",
                "discover",
                "-s",
                "tests",
                "-p",
                pattern,
                "--output-file",
                str(output),
                "--outsuffix",
                "",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        return output, result

    passed = True
    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as workers:
        for output, result in workers.map(run_shard, patterns):
            print(f"{output.stem}:\n{result.stdout.rstrip()}", flush=True)
            if output.is_file():
                report.extend(ET.parse(output).getroot())
            else:
                print(f"Missing JUnit report for {output.stem}", file=sys.stderr)
                passed = False
            passed &= result.returncode == 0
    if next(report.iter("testcase"), None) is None:
        print("Discovery produced no test cases", file=sys.stderr)
        return False
    return passed


def main(*, unit_only: bool = False) -> int:
    os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"
    os.environ["FOREMAN_PINNED_SKILL_REPO"] = "/opt/foreman-pstack"
    os.environ["FOREMAN_PINNED_MATT_SKILLS"] = "/opt/foreman-matt-skills"
    report = ET.Element("testsuites")
    with TemporaryDirectory() as scratch:
        passed = run_suite(report, Path(scratch))
    if unit_only:
        return int(not passed)

    pyright = subprocess.run(
        [sys.executable, "-m", "pyright", "--pythonpath", sys.executable],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    print(pyright.stdout.rstrip(), flush=True)
    suite = ET.SubElement(
        report,
        "testsuite",
        name="pyright",
        tests="1",
        failures=str(int(pyright.returncode != 0)),
        errors="0",
        skipped="0",
    )
    case = ET.SubElement(suite, "testcase", classname="pyright", name="strict")
    if pyright.returncode:
        ET.SubElement(
            case, "failure", message=f"Pyright exited {pyright.returncode}"
        ).text = pyright.stdout

    output = Path("evidence/foreman-junit.xml")
    output.parent.mkdir(exist_ok=True)
    ET.ElementTree(report).write(output, encoding="utf-8", xml_declaration=True)
    return int(not passed or pyright.returncode != 0)


if __name__ == "__main__":
    sys.exit(main(unit_only=sys.argv[1:] == ["--unit-only"]))
