#!/usr/bin/env python3
"""Run every test class in its own process, several at a time."""
import concurrent.futures
import os
import pathlib
import subprocess
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent


def classes(suite):
    for each in suite:
        if isinstance(each, unittest.TestSuite):
            yield from classes(each)
        else:
            yield each.id().rsplit(".", 1)[0]


def run(name):
    return name, subprocess.run([sys.executable, "-m", "unittest", name], cwd=HERE, capture_output=True, text=True)


names = sorted(set(classes(unittest.defaultTestLoader.discover(str(HERE)))))
failed = 0
with concurrent.futures.ThreadPoolExecutor(min(6, os.cpu_count() or 2)) as pool:
    for name, done in pool.map(run, names):
        lines = done.stderr.strip().splitlines()
        count = next((line for line in lines if line.startswith("Ran ")), "did not run")
        print(f"{'ok  ' if done.returncode == 0 else 'FAIL'}  {name}: {count}")
        if done.returncode:
            failed += 1
            print(done.stderr)
print("All passed" if names and not failed else f"{failed} of {len(names)} groups failed")
sys.exit(bool(failed) or not names)
