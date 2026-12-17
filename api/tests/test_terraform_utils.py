"""Unit tests for the shared Terraform plumbing (app/backends/terraform_utils.py)
used by both the Proxmox and Azure backends.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from app.backends import terraform_utils
from app.backends.base import ProvisioningError


def test_environment_dir_resolves_known_backend() -> None:
    path = terraform_utils.environment_dir("proxmox")
    assert path.name == "proxmox"
    assert (path / "main.tf").is_file()


def test_environment_dir_rejects_unknown_backend() -> None:
    with pytest.raises(ProvisioningError, match="no terraform environment folder"):
        terraform_utils.environment_dir("not-a-real-backend")


def test_terraform_path_raises_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.backends.terraform_utils.shutil.which", lambda name: None)
    with pytest.raises(ProvisioningError, match="terraform is not installed"):
        terraform_utils.terraform_path()


def test_render_tfvars_file_writes_valid_json() -> None:
    path = terraform_utils.render_tfvars_file({"name": "dev-1", "cpu_cores": 2})
    try:
        assert json.loads(path.read_text()) == {"name": "dev-1", "cpu_cores": 2}
    finally:
        path.unlink()


_PLAN_LINE = "Plan: 1 to add, 0 to change, 0 to destroy."


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        (f"blah\n{_PLAN_LINE}\nblah", _PLAN_LINE),
        ("No changes. Your infrastructure matches the configuration.", "No changes."),
        ("some unrelated output", "terraform plan succeeded"),
    ],
)
def test_plan_summary(stdout: str, expected: str) -> None:
    assert terraform_utils.plan_summary(stdout) == expected


def test_plan_raises_when_init_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("app.backends.terraform_utils.terraform_path", lambda: "/usr/bin/terraform")

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[2] == "init"
        return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr="no network")

    monkeypatch.setattr("app.backends.terraform_utils.subprocess.run", fake_run)

    env_dir = tmp_path / "env"
    env_dir.mkdir()
    tfvars_path = terraform_utils.render_tfvars_file({})
    try:
        with pytest.raises(ProvisioningError, match="terraform init failed"):
            terraform_utils.plan(env_dir, tfvars_path, env={})
    finally:
        tfvars_path.unlink()


def test_plan_raises_when_plan_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("app.backends.terraform_utils.terraform_path", lambda: "/usr/bin/terraform")

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[2] == "plan"
        return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr="connection refused")

    monkeypatch.setattr("app.backends.terraform_utils.subprocess.run", fake_run)

    # already-initialized env dir, so plan() skips straight to `terraform plan`
    env_dir = tmp_path / "env"
    (env_dir / ".terraform").mkdir(parents=True)
    tfvars_path = terraform_utils.render_tfvars_file({})
    try:
        with pytest.raises(ProvisioningError, match="connection refused"):
            terraform_utils.plan(env_dir, tfvars_path, env={})
    finally:
        tfvars_path.unlink()


def test_plan_returns_stdout_on_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("app.backends.terraform_utils.terraform_path", lambda: "/usr/bin/terraform")

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, returncode=0, stdout=_PLAN_LINE, stderr="")

    monkeypatch.setattr("app.backends.terraform_utils.subprocess.run", fake_run)

    env_dir = tmp_path / "env"
    (env_dir / ".terraform").mkdir(parents=True)
    tfvars_path = terraform_utils.render_tfvars_file({})
    try:
        stdout = terraform_utils.plan(env_dir, tfvars_path, env={})
        assert "1 to add" in stdout
    finally:
        tfvars_path.unlink()


def test_plan_serializes_concurrent_calls_against_same_environment_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Issue #26: terraform's local backend takes an exclusive lock on a given
    environment directory's state file for every `plan`, so two `plan()` calls
    against the *same* directory that overlap in time collide and one of them
    fails with a raw state-lock error. This fakes exactly that collision (not
    a real terraform binary) and asserts `plan()` queues same-directory calls
    instead of letting them race - mirroring the per-directory lock already
    used for the sqlite store in app/store.py.
    """
    monkeypatch.setattr("app.backends.terraform_utils.terraform_path", lambda: "/usr/bin/terraform")

    env_dir = tmp_path / "env"
    (env_dir / ".terraform").mkdir(parents=True)

    state_lock = threading.Lock()
    held = {"locked": False}

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[2] == "plan"
        with state_lock:
            if held["locked"]:
                return subprocess.CompletedProcess(
                    args,
                    returncode=1,
                    stdout="",
                    stderr=(
                        "Error: Error acquiring the state lock\n\n"
                        "Error message: resource temporarily unavailable\n"
                        "Lock Info:\n"
                        "  ID:        b534aef3-da80-df28-6680-f08be6261b5f\n"
                        "  Path:      terraform.tfstate\n"
                        "  Operation: OperationTypePlan\n"
                    ),
                )
            held["locked"] = True
        try:
            # Simulate the real `terraform plan` taking long enough for a
            # second, overlapping call to show up while this one is running -
            # exactly what happens when two POST /environments requests land
            # close together.
            time.sleep(0.05)
            return subprocess.CompletedProcess(
                args, returncode=0, stdout=_PLAN_LINE, stderr=""
            )
        finally:
            with state_lock:
                held["locked"] = False

    monkeypatch.setattr("app.backends.terraform_utils.subprocess.run", fake_run)

    tfvars_path = terraform_utils.render_tfvars_file({})
    errors: list[ProvisioningError] = []

    def call() -> None:
        try:
            terraform_utils.plan(env_dir, tfvars_path, env={})
        except ProvisioningError as exc:
            errors.append(exc)

    try:
        threads = [threading.Thread(target=call) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert not errors, (
            "concurrent plan() calls against the same environment dir raced "
            f"instead of queueing, surfacing raw terraform lock errors: {errors}"
        )
    finally:
        tfvars_path.unlink()
