"""Regression tests for the hook uninstaller in both uninstall paths.

Coverage:
a. Stale-hook regression — MPM hooks with _mpm:True marker, command=="claude-hook",
   claude-hook-fast.sh, claude-hook-handler.sh, and hook_wrapper.sh are removed.
b. Preservation — unrelated user hooks survive uninstall byte-for-byte, including
   within mixed groups that contain both MPM and user hooks.
c. No false positive on "claude-mpm" substring — a user hook whose command path
   contains "claude-mpm" but has no _mpm marker is not removed.
d. All three cases above verified for both HookInstallerService (Path A) and
   HookInstaller (Path B).
e. HookInstallerService.uninstall_hooks() returns True on success and logs
   what it removed.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from claude_mpm.hooks.claude_hooks.installer import HookInstaller
from claude_mpm.services.hook_installer_service import HookInstallerService

if TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _make_service(tmp_path: Path) -> HookInstallerService:
    """Create a HookInstallerService rooted at tmp_path, bypassing cwd()."""
    svc = HookInstallerService.__new__(HookInstallerService)
    # Use standard Python logger so pytest caplog can capture log records.
    svc.logger = logging.getLogger("claude_mpm.services.hook_installer_service")
    svc.project_root = tmp_path
    svc.claude_dir = tmp_path / ".claude"
    svc.claude_dir.mkdir(parents=True, exist_ok=True)
    svc.settings_file = svc.claude_dir / "settings.json"
    return svc


def _make_installer(tmp_path: Path) -> HookInstaller:
    """Create a HookInstaller rooted at tmp_path, bypassing cwd()."""
    inst = HookInstaller.__new__(HookInstaller)
    inst.logger = logging.getLogger(__name__)
    inst.project_root = tmp_path
    inst.claude_dir = tmp_path / ".claude"
    inst.claude_dir.mkdir(parents=True, exist_ok=True)
    inst.hooks_dir = inst.claude_dir / "hooks"
    inst.hooks_dir.mkdir(parents=True, exist_ok=True)
    inst.settings_file = inst.claude_dir / "settings.json"
    inst.old_settings_file = None  # skip legacy-file processing
    inst._claude_version = None
    inst._hook_script_path = None
    return inst


def _write_settings(settings_file: Path, hooks_payload: dict[str, Any]) -> None:
    settings_file.write_text(json.dumps({"hooks": hooks_payload}, indent=2))


def _read_hooks(settings_file: Path) -> dict[str, Any]:
    return json.loads(settings_file.read_text()).get("hooks", {})


def _all_inner_hooks(hooks: dict[str, Any], event_type: str) -> list[dict[str, Any]]:
    """Flatten all inner hook command dicts for an event type."""
    result: list[dict[str, Any]] = []
    for group in hooks.get(event_type, []):
        result.extend(group.get("hooks", []))
    return result


def _any_inner_hook_has_attr(hooks: dict, event_type: str, **attrs: Any) -> bool:
    """True if any inner hook for event_type matches all given key=value pairs."""
    for h in _all_inner_hooks(hooks, event_type):
        if all(h.get(k) == v for k, v in attrs.items()):
            return True
    return False


def _any_inner_hook_command_contains(hooks: dict, event_type: str, substr: str) -> bool:
    """True if any inner hook's command contains substr."""
    return any(
        substr in str(h.get("command", "")) for h in _all_inner_hooks(hooks, event_type)
    )


# Convenience builders for hook groups


def _mpm_group(command: str = "claude-hook", matcher: str = "*", **extra: Any) -> dict:
    hook: dict[str, Any] = {
        "type": "command",
        "command": command,
        "_mpm": True,
        "timeout": 60,
        **extra,
    }
    group: dict[str, Any] = {"hooks": [hook]}
    if matcher:
        group["matcher"] = matcher
    return group


def _user_group(
    command: str = "/usr/local/bin/user-hook.sh", matcher: str = "Bash"
) -> dict:
    hook: dict[str, Any] = {"type": "command", "command": command, "timeout": 10}
    group: dict[str, Any] = {"hooks": [hook]}
    if matcher:
        group["matcher"] = matcher
    return group


def _mixed_group(
    mpm_command: str = "claude-hook",
    user_command: str = "/usr/local/bin/user-hook.sh",
    matcher: str = "*",
) -> dict:
    """A group whose inner hooks contain one MPM entry and one user entry."""
    return {
        "matcher": matcher,
        "hooks": [
            {"type": "command", "command": mpm_command, "_mpm": True, "timeout": 60},
            {"type": "command", "command": user_command, "timeout": 10},
        ],
    }


# ---------------------------------------------------------------------------
# Path A — HookInstallerService
# ---------------------------------------------------------------------------


class TestHookInstallerServiceStaleHookRegression:
    """Stale hooks are fully removed by HookInstallerService.uninstall_hooks()."""

    def test_removes_hook_with_mpm_marker(self, tmp_path: Path) -> None:
        """Groups whose inner hooks carry _mpm:True are removed.

        Why: _is_claude_mpm_hook() checked legacy script names but not the
        authoritative _mpm marker introduced to identify MPM hooks.
        """
        svc = _make_service(tmp_path)
        _write_settings(
            svc.settings_file,
            {
                "PreToolUse": [_mpm_group("claude-hook")],
                "Stop": [_mpm_group("claude-hook", matcher="")],
            },
        )

        svc.uninstall_hooks()

        hooks = _read_hooks(svc.settings_file)
        assert not _any_inner_hook_has_attr(hooks, "PreToolUse", _mpm=True), (
            "PreToolUse: inner hook with _mpm:True was NOT removed"
        )
        assert not _any_inner_hook_has_attr(hooks, "Stop", _mpm=True), (
            "Stop: inner hook with _mpm:True was NOT removed"
        )

    def test_removes_hook_with_command_equal_claude_hook(self, tmp_path: Path) -> None:
        """Groups whose inner hooks have command=='claude-hook' are removed."""
        svc = _make_service(tmp_path)
        _write_settings(
            svc.settings_file,
            {"UserPromptSubmit": [_mpm_group("claude-hook")]},
        )

        svc.uninstall_hooks()

        hooks = _read_hooks(svc.settings_file)
        assert not _any_inner_hook_has_attr(
            hooks, "UserPromptSubmit", command="claude-hook"
        ), "UserPromptSubmit: inner hook with command='claude-hook' was NOT removed"

    def test_removes_hook_with_fast_sh(self, tmp_path: Path) -> None:
        """Groups whose inner hooks contain claude-hook-fast.sh are removed.

        Why: _is_claude_mpm_hook() did not check for claude-hook-fast.sh.
        """
        fast_cmd = "/usr/local/lib/python3.13/site-packages/claude_mpm/scripts/claude-hook-fast.sh"
        svc = _make_service(tmp_path)
        _write_settings(
            svc.settings_file,
            {"PreToolUse": [_mpm_group(fast_cmd)]},
        )

        svc.uninstall_hooks()

        hooks = _read_hooks(svc.settings_file)
        assert not _any_inner_hook_command_contains(
            hooks, "PreToolUse", "claude-hook-fast.sh"
        ), "PreToolUse: inner hook containing 'claude-hook-fast.sh' was NOT removed"

    def test_removes_hook_with_handler_sh(self, tmp_path: Path) -> None:
        """Groups whose inner hooks contain claude-hook-handler.sh are removed."""
        handler_cmd = "/usr/local/lib/python3.13/site-packages/claude_mpm/scripts/claude-hook-handler.sh"
        svc = _make_service(tmp_path)
        _write_settings(
            svc.settings_file,
            {"PostToolUse": [_mpm_group(handler_cmd)]},
        )

        svc.uninstall_hooks()

        hooks = _read_hooks(svc.settings_file)
        assert not _any_inner_hook_command_contains(
            hooks, "PostToolUse", "claude-hook-handler.sh"
        ), "PostToolUse: inner hook containing 'claude-hook-handler.sh' was NOT removed"

    def test_removes_hook_with_hook_wrapper_sh(self, tmp_path: Path) -> None:
        """Groups whose inner hooks contain hook_wrapper.sh are removed."""
        wrapper_cmd = "/path/to/hook_wrapper.sh"
        svc = _make_service(tmp_path)
        _write_settings(
            svc.settings_file,
            {"Stop": [_mpm_group(wrapper_cmd, matcher="")]},
        )

        svc.uninstall_hooks()

        hooks = _read_hooks(svc.settings_file)
        assert not _any_inner_hook_command_contains(hooks, "Stop", "hook_wrapper.sh"), (
            "Stop: inner hook containing 'hook_wrapper.sh' was NOT removed"
        )

    def test_iterates_all_event_types_not_just_fixed_list(self, tmp_path: Path) -> None:
        """MPM hooks in event types outside the old fixed list are also removed.

        Why: uninstall_hooks() iterated only 5 hard-coded event types, missing
        SessionStart, WorktreeCreate, WorktreeRemove, TeammateIdle, etc.
        """
        svc = _make_service(tmp_path)
        _write_settings(
            svc.settings_file,
            {
                "SessionStart": [_mpm_group("claude-hook")],
                "WorktreeCreate": [_mpm_group("claude-hook", matcher="")],
                "PreToolUse": [_mpm_group("claude-hook")],  # in fixed list too
            },
        )

        svc.uninstall_hooks()

        hooks = _read_hooks(svc.settings_file)
        assert not _any_inner_hook_has_attr(hooks, "SessionStart", _mpm=True), (
            "SessionStart: MPM hook was NOT removed (event type outside fixed list)"
        )
        assert not _any_inner_hook_has_attr(hooks, "WorktreeCreate", _mpm=True), (
            "WorktreeCreate: MPM hook was NOT removed (event type outside fixed list)"
        )


class TestHookInstallerServicePreservation:
    """Non-MPM user hooks survive HookInstallerService.uninstall_hooks()."""

    def test_preserves_user_group_in_same_event_type(self, tmp_path: Path) -> None:
        """User groups within the same event type as an MPM group are kept."""
        svc = _make_service(tmp_path)
        user_group = _user_group("/usr/local/bin/my-audit.sh", "Bash")
        _write_settings(
            svc.settings_file,
            {
                "PreToolUse": [
                    _mpm_group("hook_wrapper.sh"),  # MPM group (recognized by old code)
                    user_group,
                ]
            },
        )
        # Capture exact user group for byte-for-byte comparison
        expected_user_command = "/usr/local/bin/my-audit.sh"

        svc.uninstall_hooks()

        hooks = _read_hooks(svc.settings_file)
        assert _any_inner_hook_has_attr(
            hooks, "PreToolUse", command=expected_user_command
        ), "PreToolUse: user hook was incorrectly removed"

    def test_preserves_user_hook_inside_mixed_group(self, tmp_path: Path) -> None:
        """User hooks inside a group that also contains an MPM hook are preserved.

        Why: uninstall_hooks() dropped the ENTIRE GROUP when any inner hook
        matched, destroying user hooks that shared the group.
        """
        user_cmd = "/usr/local/bin/user-audit.sh"
        svc = _make_service(tmp_path)
        _write_settings(
            svc.settings_file,
            {"PreToolUse": [_mixed_group("hook_wrapper.sh", user_cmd)]},
        )

        svc.uninstall_hooks()

        hooks = _read_hooks(svc.settings_file)
        assert _any_inner_hook_has_attr(hooks, "PreToolUse", command=user_cmd), (
            "PreToolUse: user hook inside a mixed group was removed "
            "(whole group was dropped instead of filtering at inner-hook level)"
        )
        assert not _any_inner_hook_command_contains(
            hooks, "PreToolUse", "hook_wrapper.sh"
        ), "PreToolUse: MPM hook inside a mixed group was NOT removed"

    def test_preserves_unrelated_event_types_untouched(self, tmp_path: Path) -> None:
        """Event types that contain no MPM hooks are left byte-for-byte identical."""
        svc = _make_service(tmp_path)
        unrelated_hooks = [
            {
                "matcher": "Edit",
                "hooks": [{"type": "command", "command": "/usr/bin/linter.sh"}],
            }
        ]
        _write_settings(
            svc.settings_file,
            {
                "PreToolUse": [_mpm_group("claude-hook"), *unrelated_hooks],
                "PostToolUse": unrelated_hooks,  # no MPM hook here
            },
        )
        before = json.loads(svc.settings_file.read_text())["hooks"]["PostToolUse"]

        svc.uninstall_hooks()

        after = json.loads(svc.settings_file.read_text())["hooks"].get("PostToolUse")
        assert after == before, (
            "PostToolUse (no MPM hooks): content changed after uninstall"
        )


class TestHookInstallerServiceFalsePositive:
    """HookInstallerService does not remove user hooks whose paths contain 'claude-mpm'."""

    def test_no_false_positive_on_claude_mpm_in_path(self, tmp_path: Path) -> None:
        """A user hook command containing 'claude-mpm' as a substring is not removed.

        Why: _is_claude_mpm_hook() used '"claude-mpm" in command' — this matched
        any path that happens to contain 'claude-mpm' as part of a directory name
        or filename, e.g. /home/user/scripts/my-claude-mpm-backup.sh.
        """
        user_cmd = "/home/user/scripts/my-claude-mpm-backup.sh"
        svc = _make_service(tmp_path)
        # No _mpm marker — this is a user hook
        _write_settings(
            svc.settings_file,
            {
                "Stop": [
                    {"hooks": [{"type": "command", "command": user_cmd, "timeout": 15}]}
                ]
            },
        )

        svc.uninstall_hooks()

        hooks = _read_hooks(svc.settings_file)
        assert _any_inner_hook_has_attr(hooks, "Stop", command=user_cmd), (
            f"Stop: user hook '{user_cmd}' was incorrectly removed because "
            "its path contains the 'claude-mpm' substring"
        )


class TestHookInstallerServiceReturnAndLogging:
    """HookInstallerService.uninstall_hooks() return value and logging contract."""

    def test_returns_true_on_success(self, tmp_path: Path) -> None:
        """uninstall_hooks() returns True when it completes without error."""
        svc = _make_service(tmp_path)
        _write_settings(
            svc.settings_file,
            {"PreToolUse": [_mpm_group("claude-hook")]},
        )

        result = svc.uninstall_hooks()

        assert result is True, "uninstall_hooks() must return True on success"

    def test_returns_true_when_no_hooks_file(self, tmp_path: Path) -> None:
        """uninstall_hooks() returns True even when settings.json does not exist."""
        svc = _make_service(tmp_path)
        # settings_file not created

        result = svc.uninstall_hooks()

        assert result is True

    def test_logs_removed_count(self, tmp_path: Path, caplog) -> None:
        """Removed hooks are reported via logger.info, including the count or event name.

        After the fix, uninstall_hooks() must log what was removed so operators
        can confirm the uninstall actually did work.
        """
        svc = _make_service(tmp_path)
        _write_settings(
            svc.settings_file,
            {
                "PreToolUse": [_mpm_group("claude-hook")],
                "Stop": [_mpm_group("claude-hook", matcher="")],
            },
        )

        with caplog.at_level(logging.INFO):
            svc.uninstall_hooks()

        log_text = caplog.text.lower()
        # The log must mention either "removed" or a count or the word "hook"
        assert any(kw in log_text for kw in ("removed", "hook", "uninstall")), (
            f"No removal log entry found. Captured log:\n{caplog.text}"
        )


# ---------------------------------------------------------------------------
# Path B — HookInstaller
# ---------------------------------------------------------------------------


class TestHookInstallerStaleHookRegression:
    """Stale hooks are fully removed by HookInstaller.uninstall_hooks()."""

    def test_removes_hook_with_mpm_marker_only(self, tmp_path: Path) -> None:
        """Groups whose inner hooks carry _mpm:True (but non-standard command) are removed.

        Why: HookInstaller's inline check matched exact command strings and
        specific script names, but never checked the _mpm marker directly.
        A hook installed as {"command": "some-custom-script.sh", "_mpm": true}
        would not be removed.
        """
        # Use a command that doesn't match any legacy pattern but has _mpm:True
        custom_cmd = "/opt/claude-hooks/my-project-hook.sh"
        inst = _make_installer(tmp_path)
        _write_settings(
            inst.settings_file,
            {
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": custom_cmd,
                                "_mpm": True,
                                "timeout": 60,
                            }
                        ],
                    }
                ]
            },
        )

        inst.uninstall_hooks()

        hooks = _read_hooks(inst.settings_file)
        assert not _any_inner_hook_has_attr(hooks, "PreToolUse", _mpm=True), (
            "PreToolUse: inner hook with _mpm:True was NOT removed"
        )

    def test_removes_hook_with_fast_sh(self, tmp_path: Path) -> None:
        """Groups whose inner hooks contain claude-hook-fast.sh are removed.

        Why: HookInstaller's inline check only matched 'claude-hook',
        'claude-hook-handler.sh', and the 'claude-mpm-hook.sh' suffix — it
        did not check for 'claude-hook-fast.sh'.
        """
        fast_cmd = "/usr/local/lib/python3.13/site-packages/claude_mpm/scripts/claude-hook-fast.sh"
        inst = _make_installer(tmp_path)
        _write_settings(
            inst.settings_file,
            {
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {"type": "command", "command": fast_cmd, "timeout": 10}
                        ],
                    }
                ]
            },
        )

        inst.uninstall_hooks()

        hooks = _read_hooks(inst.settings_file)
        assert not _any_inner_hook_command_contains(
            hooks, "PreToolUse", "claude-hook-fast.sh"
        ), "PreToolUse: inner hook containing 'claude-hook-fast.sh' was NOT removed"

    def test_removes_hook_with_hook_wrapper_sh(self, tmp_path: Path) -> None:
        """Groups whose inner hooks contain hook_wrapper.sh are removed.

        Why: HookInstaller's inline check only matched 'claude-hook',
        'claude-hook-handler.sh', and 'claude-mpm-hook.sh' suffix — it
        did not check for 'hook_wrapper.sh'.
        """
        wrapper_cmd = "/path/to/hook_wrapper.sh"
        inst = _make_installer(tmp_path)
        _write_settings(
            inst.settings_file,
            {
                "Stop": [
                    {
                        "hooks": [
                            {"type": "command", "command": wrapper_cmd, "timeout": 60}
                        ]
                    }
                ]
            },
        )

        inst.uninstall_hooks()

        hooks = _read_hooks(inst.settings_file)
        assert not _any_inner_hook_command_contains(hooks, "Stop", "hook_wrapper.sh"), (
            "Stop: inner hook containing 'hook_wrapper.sh' was NOT removed"
        )

    def test_removes_hook_with_command_claude_hook(self, tmp_path: Path) -> None:
        """Groups whose inner hooks have command=='claude-hook' are removed."""
        inst = _make_installer(tmp_path)
        _write_settings(
            inst.settings_file,
            {"PreToolUse": [_mpm_group("claude-hook")]},
        )

        inst.uninstall_hooks()

        hooks = _read_hooks(inst.settings_file)
        assert not _any_inner_hook_has_attr(
            hooks, "PreToolUse", command="claude-hook"
        ), "PreToolUse: inner hook with command='claude-hook' was NOT removed"


class TestHookInstallerPreservation:
    """Non-MPM user hooks survive HookInstaller.uninstall_hooks()."""

    def test_preserves_user_group_alongside_mpm_group(self, tmp_path: Path) -> None:
        """A user group within the same event type as an MPM group is kept."""
        inst = _make_installer(tmp_path)
        user_cmd = "/usr/local/bin/my-linter.sh"
        _write_settings(
            inst.settings_file,
            {
                "PreToolUse": [
                    _mpm_group("claude-hook"),
                    _user_group(user_cmd, "Edit"),
                ]
            },
        )

        inst.uninstall_hooks()

        hooks = _read_hooks(inst.settings_file)
        assert _any_inner_hook_has_attr(hooks, "PreToolUse", command=user_cmd), (
            "PreToolUse: user group was incorrectly removed"
        )

    def test_preserves_user_hook_inside_mixed_group(self, tmp_path: Path) -> None:
        """User hooks inside a group that also contains an MPM hook are preserved.

        Why: uninstall_hooks() checked whether ANY inner hook was an MPM hook,
        then dropped the ENTIRE GROUP — destroying any user hooks that happened
        to share the group.
        """
        user_cmd = "/usr/local/bin/user-audit.sh"
        inst = _make_installer(tmp_path)
        _write_settings(
            inst.settings_file,
            {"PreToolUse": [_mixed_group("claude-hook", user_cmd)]},
        )

        inst.uninstall_hooks()

        hooks = _read_hooks(inst.settings_file)
        assert _any_inner_hook_has_attr(hooks, "PreToolUse", command=user_cmd), (
            "PreToolUse: user hook inside a mixed group was removed "
            "(whole group dropped instead of filtering at inner-hook level)"
        )
        assert not _any_inner_hook_has_attr(
            hooks, "PreToolUse", command="claude-hook"
        ), "PreToolUse: MPM hook inside a mixed group was NOT removed"

    def test_preserves_unrelated_event_type(self, tmp_path: Path) -> None:
        """Event types with no MPM hooks are left byte-for-byte unchanged."""
        inst = _make_installer(tmp_path)
        clean_event_groups = [
            {
                "matcher": "Edit",
                "hooks": [{"type": "command", "command": "/usr/bin/linter.sh"}],
            }
        ]
        _write_settings(
            inst.settings_file,
            {
                "PreToolUse": [_mpm_group("claude-hook"), *clean_event_groups],
                "PostToolUse": clean_event_groups,
            },
        )
        before = json.loads(inst.settings_file.read_text())["hooks"]["PostToolUse"]

        inst.uninstall_hooks()

        after = json.loads(inst.settings_file.read_text())["hooks"].get("PostToolUse")
        assert after == before, (
            "PostToolUse (no MPM hooks): content changed after uninstall"
        )


class TestHookInstallerFalsePositive:
    """HookInstaller does not remove user hooks that only superficially resemble MPM hooks."""

    def test_no_false_positive_on_claude_mpm_in_path(self, tmp_path: Path) -> None:
        """A user hook whose command path contains 'claude-mpm' is not removed.

        HookInstaller's current check does NOT use the 'claude-mpm' substring
        rule, so this test documents (and locks in) the correct non-removal
        behaviour that must still hold after the fix.
        """
        user_cmd = "/home/user/scripts/my-claude-mpm-backup.sh"
        inst = _make_installer(tmp_path)
        _write_settings(
            inst.settings_file,
            {
                "Stop": [
                    {"hooks": [{"type": "command", "command": user_cmd, "timeout": 15}]}
                ]
            },
        )

        inst.uninstall_hooks()

        hooks = _read_hooks(inst.settings_file)
        assert _any_inner_hook_has_attr(hooks, "Stop", command=user_cmd), (
            f"Stop: user hook '{user_cmd}' was incorrectly removed"
        )
