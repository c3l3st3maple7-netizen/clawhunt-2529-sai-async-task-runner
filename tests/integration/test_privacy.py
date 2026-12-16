"""Data-safety gate: fictional data only, no credentials, no outbound SDK.

This is the same check a reviewer would run by hand over the repository, encoded
so a regression fails CI instead of slipping into a delivery.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEXT_SUFFIXES = {".py", ".ts", ".md", ".json", ".yml", ".yaml", ".ini", ".sh", ".toml", ".mako", ".txt"}
SKIP_DIRS = {"node_modules", ".git", ".pgdata", ".redis-data", "__pycache__", ".mypy_cache", ".pytest_cache"}


def repository_files() -> list[Path]:
    files = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix not in TEXT_SUFFIXES:
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        files.append(path)
    return files


EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@(?!(?:127\.0\.0\.1|localhost)\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
KR_PHONE = re.compile(r"\b01[016789][-. ]?\d{3,4}[-. ]?\d{4}\b")
CN_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
DSN_WITH_PASSWORD = re.compile(r"[a-z0-9+]+://[^\s:@/`$]+:(?![\s@`]*@)[^\s@`$]+@")
SECRET_SHAPES = re.compile(r"(ghp_[A-Za-z0-9]{20,}|cph_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)")


def test_no_personal_contact_details_in_the_repository() -> None:
    offenders = []
    for path in repository_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for pattern in (EMAIL, KR_PHONE, CN_PHONE):
            if pattern.search(text):
                offenders.append(f"{path.relative_to(ROOT)}:{pattern.pattern}")
    assert offenders == [], offenders


def test_no_credential_shapes_in_the_repository() -> None:
    offenders = []
    for path in repository_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        if SECRET_SHAPES.search(text):
            offenders.append(f"secret:{path.relative_to(ROOT)}")
        if DSN_WITH_PASSWORD.search(text):
            offenders.append(f"dsn-with-password:{path.relative_to(ROOT)}")
    assert offenders == [], offenders


def test_application_code_makes_no_outbound_network_calls() -> None:
    """No third-party SDK may send data abroad; the only external systems are
    the client's own PostgreSQL and Redis."""
    forbidden = ("requests", "httpx", "aiohttp", "urllib.request", "http.client", "openai", "anthropic", "boto3", "socket")
    offenders = []
    for path in (ROOT / "app").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for name in forbidden:
            if re.search(rf"^\s*(import|from)\s+{re.escape(name)}\b", text, re.MULTILINE):
                offenders.append(f"{path.name}:{name}")
    assert offenders == [], offenders


def test_fixtures_are_explicitly_fictional() -> None:
    fixture_file = ROOT / "tests" / "conftest.py"
    text = fixture_file.read_text(encoding="utf-8")
    assert "虚构" in text, "fixture company names must be visibly fictional"


HANGUL = re.compile("[\uac00-\ud7a3]")
CHINESE = re.compile("[\u4e00-\u9fff]")


def test_readme_documents_data_handling() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "运行" in readme and "测试" in readme, "README must document how to run and test"
    assert "安全" in readme and ("数据" in readme or "虚构" in readme)


def test_documents_are_written_in_chinese() -> None:
    """The integration reviewer reads Chinese; Korean is kept as an appendix."""
    for name in ("README.md", "docs/api.md", "docs/reproduce.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert HANGUL.search(text) is None, f"{name} still has Korean prose in its main body"
        assert len(CHINESE.findall(text)) > 300, f"{name} is not a Chinese document"
    for name in ("docs/README.ko.md", "docs/api.ko.md", "docs/reproduce.ko.md"):
        assert (ROOT / name).exists(), f"the Korean appendix {name} is missing"


def test_no_absolute_workspace_paths_in_documents() -> None:
    offenders = []
    for path in [*(ROOT / "docs").glob("*.md"), ROOT / "README.md"]:
        text = path.read_text(encoding="utf-8")
        if re.search(r"(/workspace/|/home/[a-z]|C:\\Users)", text):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == [], offenders
