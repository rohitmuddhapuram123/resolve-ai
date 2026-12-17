"""Run Sarvani's recovered suites in a scratch overlay with private Docker PostgreSQL."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("handoff", type=Path)
    parser.add_argument("--vectors-only", action="store_true")
    options = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="resolveai-handoff-") as directory:
        scratch = Path(directory)
        shutil.copytree(root / "backend", scratch / "backend", ignore=shutil.ignore_patterns("__pycache__"))
        migrations = scratch / "database/migrations"
        migrations.mkdir(parents=True)
        shutil.copyfile(root / "database/schema.sql", scratch / "database/schema.sql")
        shutil.copyfile(root / "database/migrations/001_security_hardening.sql", migrations / "001_security_hardening.sql")
        for name in ("002_band_outbox.sql", "003_commitment_claiming.sql"):
            shutil.copyfile(options.handoff / name, migrations / name)
        tests = scratch / "backend/tests"
        for name in ("proposed_receipt_lookup.sql", "test_band_outbox.py", "test_combined_persistence.py"):
            shutil.copyfile(options.handoff / name, tests / name)
        scheduler = (options.handoff / "test_scheduler.py").read_text(encoding="utf-8")
        original = """        tmp = tempfile.TemporaryDirectory(prefix="rai-", dir="/tmp")
        cls.addClassCleanup(tmp.cleanup)
        cls.sock = tmp.name"""
        if scheduler.count(original) != 1:
            raise RuntimeError("Unexpected recovered scheduler harness")
        scheduler = scheduler.replace(original, """        cls.sock = cls.run_cmd("mktemp", "-d", "/tmp/resolveai-handoff.XXXXXXXX")
        cls.addClassCleanup(cls.run_cmd, "rm", "-r", "--", cls.sock)""").replace("cls.data = tmp.name", "cls.data = cls.sock", 1)
        original = "        result = subprocess.run(args, input=statement,"
        if scheduler.count(original) != 1:
            raise RuntimeError("Unexpected recovered command harness")
        scheduler = scheduler.replace(original, """        args = ("docker", "exec", "-i", "-u", "postgres", "resolveai-pg17-test", *args)
        result = subprocess.run(args, input=statement,""")
        # Text-mode Windows pipes translate embedded LF and use the ANSI code page.
        scheduler = scheduler.replace("input=statement, text=True, capture_output=True,",
                                      "input=statement.encode('utf-8') if statement is not None else None, capture_output=True,")
        scheduler = scheduler.replace("RuntimeError(result.stderr)", "RuntimeError(result.stderr.decode('utf-8'))")
        scheduler = scheduler.replace("result.stdout.strip()", "result.stdout.decode('utf-8').strip()")
        (tests / "test_scheduler.py").write_text(scheduler, encoding="utf-8")
        reviewed = scratch / "reviewed"
        reviewed.mkdir()
        for name in ("business_evidence.sql", "business_enqueue.sql"):
            data = subprocess.check_output(("git", "show", f"ecfd063fdf04f4faa61562c939a6c0f6b4a9f665:database/drafts/{name}"), cwd=root)
            (reviewed / name).write_bytes(data)
        env = {**os.environ, "RESOLVEAI_EVIDENCE_DIR": str(reviewed), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        suites = ("backend/tests/test_band_outbox.py::OutboxTests::test_vectors",) if options.vectors_only else (
            "backend/tests/test_band_outbox.py", "backend/tests/test_scheduler.py",
            "backend/tests/test_combined_persistence.py",
        )
        return subprocess.call(
            (sys.executable, "-B", "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider",
             *suites), cwd=scratch, env=env,
        )


if __name__ == "__main__":
    raise SystemExit(main())
