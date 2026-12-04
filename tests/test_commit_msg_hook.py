"""The commit-msg hook, .githooks/commit-msg."""

import os
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).parents[1] / ".githooks" / "commit-msg"
PERSON = "A Person <person@example.com>"


def hook(*args: str | Path, env: dict[str, str] | None = None) -> int:
    return subprocess.run(
        ["sh", HOOK, *args], env=env, capture_output=True, check=False
    ).returncode


def written(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "file"
    path.write_text(text)
    return path


@pytest.mark.parametrize(
    "message",
    [
        "Fix the read\n",
        "Fix the read\n\nA claudent word; claudes too.\n",
        "Fix the read\n# Claude, in the editor's comments\n",
        "# only comments\n",
    ],
)
def test_a_message_passes(tmp_path: Path, message: str) -> None:
    assert hook("--messages", written(tmp_path, message)) == 0


@pytest.mark.parametrize(
    "message",
    [
        "Fix\n\nCo-Authored-By: A Person <person@example.com>\n",
        "Fix\n\n  co-authored-by: someone\n",
        "Fix\n\nClaude-Session: 1234\n",
        "Fix\n\nGenerated with [Claude Code](https://claude.ai/code)\n",
        "Fix\n\nnoreply@anthropic.com\n",
        "Fix, as Claude suggested\n",
        "Fix\n\nANTHROPIC\n",
    ],
)
def test_a_message_is_refused(tmp_path: Path, message: str) -> None:
    assert hook("--messages", written(tmp_path, message)) == 1


@pytest.mark.parametrize(
    "identity",
    [PERSON, "Claude Monet <monet@example.com>", "Claudette <c@example.com>"],
)
def test_an_identity_passes(tmp_path: Path, identity: str) -> None:
    assert hook("--identities", written(tmp_path, identity + "\n")) == 0


@pytest.mark.parametrize(
    "identity",
    [
        "Claude <noreply@example.com>",
        "Claude Code <noreply@example.com>",
        "claude[bot] <bot@example.com>",
        "A Person <person@anthropic.com>",
        "A Person <person@mail.anthropic.com>",
        "Anthropic Bot <bot@example.com>",
    ],
)
def test_an_identity_is_refused(tmp_path: Path, identity: str) -> None:
    assert hook("--identities", written(tmp_path, f"{PERSON}\n{identity}\n")) == 1


@pytest.mark.parametrize("option", ["--messages", "--identities"])
def test_a_file_that_cannot_be_read_is_refused(tmp_path: Path, option: str) -> None:
    assert hook(option, tmp_path / "missing") == 1
    assert hook(option, tmp_path) == 1


def git_env(tmp_path: Path, author: str) -> dict[str, str]:
    """An environment for git in a new repository at tmp_path, with the
    author and a person as committer."""
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    name, email = author.removesuffix(">").split(" <")
    return {
        **os.environ,
        "GIT_DIR": str(tmp_path / ".git"),
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "A Person",
        "GIT_COMMITTER_EMAIL": "person@example.com",
    }


@pytest.mark.parametrize(
    ("author", "message", "status"),
    [
        (PERSON, "Fix the read\n", 0),
        (PERSON, "Fix\n\nCo-Authored-By: someone\n", 1),
        ("Claude <noreply@example.com>", "Fix the read\n", 1),
    ],
)
def test_as_the_hook(tmp_path: Path, author: str, message: str, status: int) -> None:
    env = git_env(tmp_path, author)
    assert hook(written(tmp_path, message), env=env) == status
