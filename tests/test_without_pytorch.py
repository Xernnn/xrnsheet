"""The app's .venv has no PyTorch: only training, exporting and the tests of those need it.

So everything else has to load without it, and what needs it has to skip with a reason, not fail on
an import. Each check runs in a Python of its own where `import torch` fails, whether or not PyTorch is
installed here.
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WITHOUT_TORCH = "import sys; sys.modules['torch'] = None; "


def run(code: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", WITHOUT_TORCH + code], cwd=ROOT, capture_output=True, text=True, timeout=600)


def pytest_without_torch(*arguments: str) -> subprocess.CompletedProcess:
    return run(f"import pytest; sys.exit(pytest.main({list(arguments)!r}))")


def test_every_test_loads_without_pytorch():
    result = pytest_without_torch("--collect-only", "-q", "-p", "no:cacheprovider", "tests")
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]


def test_the_tests_that_need_pytorch_skip_without_it():
    """`-m skipif` runs the tests in these files that carry a skip condition, needs_torch alone, so the
    rest, some of which need the fonts, aren't run twice."""
    files = ["tests/test_chord_images.py", "tests/test_corrections.py", "tests/test_exported.py", "tests/test_notes.py"]
    result = pytest_without_torch("-q", "-rs", "-p", "no:cacheprovider", "-m", "skipif", *files)
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    skipped = [line for line in result.stdout.splitlines() if line.startswith("SKIPPED")]
    assert len(skipped) >= 20 and all("needs PyTorch" in line for line in skipped), result.stdout[-3000:]
    assert " passed" not in result.stdout and " failed" not in result.stdout, result.stdout[-3000:]


def test_the_real_page_benchmark_says_it_needs_pytorch():
    result = run("import runpy; sys.argv = ['bench/real_page.py', 'folder']; runpy.run_path('bench/real_page.py', run_name='__main__')")
    assert result.returncode == 0 and "PyTorch" in result.stderr and "Traceback" not in result.stderr, result.stderr
