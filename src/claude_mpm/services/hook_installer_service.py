"""Hook Installer Service for Claude MPM.

This service manages the automatic installation and removal of Claude Code hooks
to enable monitor event forwarding via Socket.IO.

References
----------
SPEC-HOOKS-01~1 : docs/specs/hooks.md#SPEC-HOOKS-01~1
SPEC-HOOKS-02~1 : docs/specs/hooks.md#SPEC-HOOKS-02~1
SPEC-HOOKS-04~1 : docs/specs/hooks.md#SPEC-HOOKS-04~1
"""

import json
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

from ..core.logging_config import get_logger
from ..hooks.claude_hooks.hook_merge import (
    merge_hooks_for_event as _merge_hooks_for_event,
)
from ..hooks.hook_identity import is_our_hook as _is_our_hook
from ..hooks.timeout_constants import canonical_timeout as _canonical_timeout


class HookInstallerService:
    """Service for managing Claude Code hook installation and removal."""

    def __init__(self):
        """Initialize the hook installer service."""
        self.logger = get_logger(__name__)
        # Use project-level paths, NEVER global ~/.claude/settings.json
        # This ensures hooks are scoped to the current project only
        self.project_root = Path.cwd()
        self.claude_dir = self.project_root / ".claude"
        # Use settings.json for project-level (team-shared, checked-in) hook settings.
        # Previously this service wrote to settings.local.json; writing to settings.json
        # keeps MPM hooks consistent with the project-level HookInstaller and allows
        # hooks to be shared across the team.
        self.settings_file = self.claude_dir / "settings.json"

    def is_hooks_configured(self) -> bool:
        """Check if hooks are configured in Claude settings.

        Returns:
            True if hooks are properly configured, False otherwise.

        :spec: SPEC-HOOKS-04~1
        """
        try:
            if not self.settings_file.exists():
                self.logger.debug("Claude settings file does not exist")
                return False

            with self.settings_file.open() as f:
                settings = json.load(f)

            # Check if hooks section exists
            if "hooks" not in settings:
                self.logger.debug("No hooks section in Claude settings")
                return False

            # Check for required hook types
            required_hooks = [
                "UserPromptSubmit",
                "PreToolUse",
                "PostToolUse",
                "Stop",
                "SubagentStop",
            ]

            for hook_type in required_hooks:
                if hook_type not in settings["hooks"]:
                    self.logger.debug(f"Missing hook type: {hook_type}")
                    return False

                # Check if hook is configured with our wrapper
                hooks = settings["hooks"][hook_type]
                if not hooks or not isinstance(hooks, list):
                    self.logger.debug(f"Invalid hooks for {hook_type}")
                    return False

                # Look for our hook wrapper in the configuration.
                # The authoritative signal is the "_mpm": true marker set by
                # install_hooks().  We also recognise the legacy script-name
                # substrings so that configs written by older versions of this
                # service are still considered configured (D5 fix).
                has_our_hook = False
                for hook_config in hooks:
                    if "hooks" in hook_config and isinstance(
                        hook_config["hooks"], list
                    ):
                        for hook in hook_config["hooks"]:
                            if hook.get("type") == "command":
                                command = hook.get("command", "")
                                if (
                                    hook.get("_mpm")  # authoritative marker
                                    or command == "claude-hook"  # entry point
                                    or "hook_wrapper.sh" in command
                                    or "claude-hook-handler.sh" in command
                                ):
                                    has_our_hook = True
                                    break
                    if has_our_hook:
                        break

                if not has_our_hook:
                    self.logger.debug(f"Our hook not found for {hook_type}")
                    return False

            self.logger.info("Claude hooks are properly configured")
            return True

        except Exception as e:
            self.logger.error(f"Error checking hook configuration: {e}")
            return False

    def _detect_package_origin(self) -> tuple[str, Path | None]:
        """Detect how claude-mpm was installed.

        Returns:
            Tuple of (origin_type, base_path) where origin_type is one of:
            'local', 'pypi', 'pipx', 'npm', or 'unknown'
        """
        # Check if we're in development mode (running from source)
        current_file = Path(__file__).resolve()
        project_root = current_file.parent.parent.parent.parent
        if (project_root / "src" / "claude_mpm").exists() and (
            project_root / "pyproject.toml"
        ).exists():
            return "local", project_root

        # Check for pipx installation
        if "pipx/venvs/claude-mpm" in str(sys.executable):
            # pipx installation - find the site-packages directory
            import claude_mpm

            package_path = Path(claude_mpm.__file__).parent
            return "pipx", package_path

        # Check for PyPI installation
        try:
            import claude_mpm

            package_path = Path(claude_mpm.__file__).parent
            if "site-packages" in str(package_path):
                return "pypi", package_path
            return "unknown", package_path
        except ImportError:
            pass

        # Check for npm installation (node_modules)
        node_modules_markers = [
            Path.cwd() / "node_modules" / "claude-mpm",
            Path.home() / "node_modules" / "claude-mpm",
            Path("/usr/local/lib/node_modules/claude-mpm"),
        ]
        for marker in node_modules_markers:
            if marker.exists():
                return "npm", marker

        return "unknown", None

    def _find_hook_script(self) -> Path | None:
        """Find the hook script based on installation type.

        Uses importlib.resources as the primary resolution method, which works
        correctly for both regular and editable installs (pip, uv, pipx).
        Falls back to origin-based detection for non-standard installations.

        Returns:
            Path to the hook script (claude-hook-handler.sh), or None if not found.
        """
        import importlib.resources

        # Primary script to look for (preferred)
        primary_script = "claude-hook-handler.sh"

        # Primary: use importlib.resources (works for regular and editable installs)
        try:
            ref = importlib.resources.files("claude_mpm") / "scripts" / primary_script
            script_path = Path(str(ref))
            if script_path.exists():
                self.logger.info(
                    f"Found hook script via importlib.resources: {script_path}"
                )
                return script_path
        except (TypeError, FileNotFoundError, ModuleNotFoundError):
            self.logger.debug(
                "importlib.resources resolution failed, falling back to origin detection"
            )

        # Fallback: origin-based detection for non-standard installations
        origin, base_path = self._detect_package_origin()

        self.logger.debug(f"Package origin: {origin}, base_path: {base_path}")

        # Fallback script for backward compatibility
        fallback_script = "hook_wrapper.sh"

        if origin == "local":
            # Development environment - script is in src/claude_mpm/scripts
            script_path = base_path / "src" / "claude_mpm" / "scripts" / primary_script
            if not script_path.exists():
                # Try hooks directory as fallback
                fallback_path = (
                    base_path
                    / "src"
                    / "claude_mpm"
                    / "hooks"
                    / "claude_hooks"
                    / fallback_script
                )
                if fallback_path.exists():
                    script_path = fallback_path
            self.logger.info("Package origin: Local development")
        elif origin == "pipx":
            # pipx installation - script should be in package/scripts
            script_path = base_path / "scripts" / primary_script
            if not script_path.exists():
                # Try hooks directory as fallback
                fallback_path = base_path / "hooks" / "claude_hooks" / fallback_script
                if fallback_path.exists():
                    script_path = fallback_path
            self.logger.info("Package origin: pipx")
        elif origin == "pypi":
            # PyPI installation
            script_path = base_path / "scripts" / primary_script
            if not script_path.exists():
                # Try hooks directory as fallback
                fallback_path = base_path / "hooks" / "claude_hooks" / fallback_script
                if fallback_path.exists():
                    script_path = fallback_path
            self.logger.info("Package origin: PyPI")
        elif origin == "npm":
            # npm installation
            script_path = base_path / "dist" / "claude_mpm" / "scripts" / primary_script
            if not script_path.exists():
                # Try alternative npm structure
                script_path = (
                    base_path / "src" / "claude_mpm" / "scripts" / primary_script
                )
            if not script_path.exists():
                # Try hooks directory as fallback
                fallback_path = (
                    base_path
                    / "dist"
                    / "claude_mpm"
                    / "hooks"
                    / "claude_hooks"
                    / fallback_script
                )
                if fallback_path.exists():
                    script_path = fallback_path
            self.logger.info("Package origin: npm")
        else:
            # Unknown, try to find it
            self.logger.info("Package origin: Unknown, searching...")
            possible_locations = [
                Path(sys.prefix)
                / "lib"
                / f"python{sys.version_info.major}.{sys.version_info.minor}"
                / "site-packages"
                / "claude_mpm"
                / "scripts"
                / primary_script,
                Path(sys.prefix) / "claude_mpm" / "scripts" / primary_script,
                # For pipx environments
                Path(sys.executable).parent.parent
                / "lib"
                / f"python{sys.version_info.major}.{sys.version_info.minor}"
                / "site-packages"
                / "claude_mpm"
                / "scripts"
                / primary_script,
                # Fallback to hooks directory
                Path(sys.prefix)
                / "lib"
                / f"python{sys.version_info.major}.{sys.version_info.minor}"
                / "site-packages"
                / "claude_mpm"
                / "hooks"
                / "claude_hooks"
                / fallback_script,
            ]
            for loc in possible_locations:
                self.logger.debug(f"Checking location: {loc}")
                if loc.exists():
                    script_path = loc
                    break
            else:
                return None

        # Verify the script exists
        if script_path and script_path.exists():
            self.logger.info(f"Found hook script at: {script_path}")
            return script_path

        self.logger.warning(f"Hook script not found: {script_path}")
        return None

    def install_hooks(self, force: bool = False) -> bool:
        """Install hooks for Claude Code integration.

        Args:
            force: If True, reinstall even if already configured.

        Returns:
            True if hooks were installed successfully, False otherwise.

        :spec: SPEC-HOOKS-04~1
        """
        try:
            # Check if already configured
            if not force and self.is_hooks_configured():
                self.logger.info("Hooks are already configured")
                return True

            self.logger.info("Installing Claude Code hooks...")

            # Resolve hook command: always prefer the PATH-based ``claude-hook``
            # entry point so that the installed command never becomes stale after
            # a package reinstall or Python version upgrade (issue #552).
            hook_command_str = shutil.which("claude-hook")
            if hook_command_str:
                hook_command_str = "claude-hook"
                self.logger.info("Using claude-hook entry point (PATH-based, portable)")
            else:
                # Fall back to the local script path only when the entry point is
                # not on PATH (e.g. plain ``uv run`` in a local dev environment).
                hook_script = self._find_hook_script()
                if not hook_script:
                    self.logger.error("Could not find claude-mpm hook script!")
                    self.logger.error("Make sure claude-mpm is properly installed.")
                    return False

                # Make sure the script is executable
                st = Path(hook_script).stat()
                Path(hook_script).chmod(st.st_mode | stat.S_IEXEC)
                hook_command_str = str(hook_script.absolute())
                self.logger.info(
                    "claude-hook not on PATH; falling back to absolute path: %s",
                    hook_command_str,
                )

            self.logger.info("Hook command: %s", hook_command_str)

            # Create claude directory if it doesn't exist
            self.claude_dir.mkdir(exist_ok=True)

            # Load existing settings or create new
            if self.settings_file.exists():
                with self.settings_file.open() as f:
                    settings = json.load(f)
                self.logger.debug("Found existing Claude settings")
            else:
                settings = {}
                self.logger.debug("Creating new Claude settings")

            # The "_mpm": True marker is the authoritative signal that this
            # hook belongs to claude-mpm (used by the v6_3_19 migration to
            # identify MPM hooks; substring matching is only a legacy fallback).
            # NOTE: new_hook_command is a base template; each event type gets
            # its own canonical timeout via _canonical_timeout(event_type).
            new_hook_command_base = {
                "type": "command",
                "command": hook_command_str,
                "_mpm": True,
            }

            # Update settings
            if "hooks" not in settings:
                settings["hooks"] = {}

            def _make_hook_command(event_type: str) -> dict[str, Any]:
                """Build a canonical hook command dict for the given event type."""
                cmd = dict(new_hook_command_base)
                cmd["timeout"] = _canonical_timeout(event_type)
                return cmd

            # Add hooks for all event types - MERGE instead of overwrite
            # Stop/SubagentStop are simple events with no tool subtype — no matcher needed.
            # PreToolUse/PostToolUse/UserPromptSubmit use matcher="*" to catch all tools.
            _EVENTS_WITH_MATCHER = {"UserPromptSubmit", "PreToolUse", "PostToolUse"}
            for event_type in [
                "UserPromptSubmit",
                "PreToolUse",
                "PostToolUse",
                "Stop",
                "SubagentStop",
            ]:
                existing = settings["hooks"].get(event_type, [])
                settings["hooks"][event_type] = _merge_hooks_for_event(
                    existing,
                    _make_hook_command(event_type),
                    _is_our_hook,
                    self.logger,
                    use_matcher=event_type in _EVENTS_WITH_MATCHER,
                )

            # Write settings
            with self.settings_file.open("w") as f:
                json.dump(settings, f, indent=2)

            self.logger.info(f"Updated Claude settings at: {self.settings_file}")

            # Copy commands if they exist (for local development)
            origin, base_path = self._detect_package_origin()
            if origin == "local" and base_path:
                commands_src = base_path / "tools" / "dev" / ".claude" / "commands"
                if commands_src.exists():
                    commands_dst = self.claude_dir / "commands"
                    commands_dst.mkdir(exist_ok=True)

                    for cmd_file in commands_src.glob("*.md"):
                        shutil.copy2(cmd_file, commands_dst / cmd_file.name)
                        self.logger.debug(f"Copied command: {cmd_file.name}")

            self.logger.info("Hook installation complete!")
            return True

        except Exception as e:
            self.logger.error(f"Error installing hooks: {e}")
            return False

    def uninstall_hooks(self) -> bool:
        """Remove Claude MPM hooks from Claude settings.

        WHY: Uses the shared ``is_our_hook`` predicate (which checks the
        authoritative ``_mpm: True`` marker first, then all legacy script-name
        substrings) instead of the now-removed ``_is_claude_mpm_hook`` helper
        that missed the marker, missed ``claude-hook-fast.sh``, and triggered
        false positives on any path containing the substring ``"claude-mpm"``.
        Filtering is applied at the inner-hook level so user hooks that share a
        group with an MPM hook are preserved rather than dropped with the group.

        Returns:
            True if hooks were removed successfully, False otherwise.
        """
        try:
            if not self.settings_file.exists():
                self.logger.info("No Claude settings file found, nothing to uninstall")
                return True

            self.logger.info("Removing Claude Code hooks...")

            with self.settings_file.open() as f:
                settings = json.load(f)

            hooks_removed = 0
            events_cleaned: list[str] = []

            if "hooks" in settings:
                # Iterate ALL event types present in the file (not a fixed list)
                # so that hooks in WorktreeCreate, SessionStart, etc. are also removed.
                for event_type in list(settings["hooks"].keys()):
                    groups = settings["hooks"][event_type]
                    if not isinstance(groups, list):
                        continue

                    new_groups: list[Any] = []
                    event_removed = 0

                    for group in groups:
                        if not isinstance(group, dict):
                            new_groups.append(group)
                            continue

                        inner = group.get("hooks", [])
                        if not isinstance(inner, list):
                            new_groups.append(group)
                            continue

                        # Filter at the inner-hook level: remove MPM hooks, keep user hooks.
                        filtered_inner = [h for h in inner if not _is_our_hook(h)]
                        removed_in_group = len(inner) - len(filtered_inner)
                        event_removed += removed_in_group

                        if filtered_inner:
                            # Group still has non-MPM hooks — preserve it.
                            updated_group = dict(group)
                            updated_group["hooks"] = filtered_inner
                            new_groups.append(updated_group)
                        # else: group is empty after filtering — drop it entirely.

                    if event_removed > 0:
                        hooks_removed += event_removed
                        events_cleaned.append(f"{event_type}:{event_removed}")
                        self.logger.debug(
                            f"Removed {event_removed} MPM hook(s) from {event_type}"
                        )

                    if new_groups:
                        settings["hooks"][event_type] = new_groups
                    else:
                        del settings["hooks"][event_type]

                # If no hooks remain, remove the hooks section.
                if not settings["hooks"]:
                    del settings["hooks"]

            # Write updated settings.
            with self.settings_file.open("w") as f:
                json.dump(settings, f, indent=2)

            if hooks_removed > 0:
                self.logger.info(
                    "Successfully removed %d Claude MPM hook(s) (%s)",
                    hooks_removed,
                    ", ".join(events_cleaned),
                )
            else:
                self.logger.info("No Claude MPM hooks found to remove")

            # Optionally remove commands directory if it only contains our commands.
            commands_dir = self.claude_dir / "commands"
            if commands_dir.exists():
                our_commands = [
                    "mpm.md",
                    "mpm-status.md",
                ]
                all_files = list(commands_dir.glob("*.md"))

                if all(f.name in our_commands for f in all_files):
                    shutil.rmtree(commands_dir)
                    self.logger.debug("Removed commands directory")

            return True

        except Exception as e:
            self.logger.error(f"Error uninstalling hooks: {e}")
            return False

    def get_hook_status(self) -> dict[str, Any]:
        """Get detailed status of hook configuration.

        Returns:
            Dictionary with hook status information.
        """
        status = {
            "configured": False,
            "settings_file": str(self.settings_file),
            "settings_exists": self.settings_file.exists(),
            "hook_types": {},
            "hook_script_path": None,
            "hook_wrapper_path": None,  # Keep for backward compatibility
        }

        try:
            if self.settings_file.exists():
                with self.settings_file.open() as f:
                    settings = json.load(f)

                if "hooks" in settings:
                    for hook_type in [
                        "UserPromptSubmit",
                        "PreToolUse",
                        "PostToolUse",
                        "Stop",
                        "SubagentStop",
                    ]:
                        if hook_type in settings["hooks"]:
                            hooks = settings["hooks"][hook_type]
                            # Find our hook wrapper path
                            for hook_config in hooks:
                                if "hooks" in hook_config:
                                    for hook in hook_config["hooks"]:
                                        if hook.get("type") == "command":
                                            command = hook.get("command", "")
                                            if (
                                                "hook_wrapper.sh" in command
                                                or "claude-hook-handler.sh" in command
                                            ):
                                                status["hook_script_path"] = command
                                                status["hook_wrapper_path"] = (
                                                    command  # For backward compatibility
                                                )
                                                status["hook_types"][hook_type] = True
                                                break

            status["configured"] = self.is_hooks_configured()

        except Exception as e:
            self.logger.error(f"Error getting hook status: {e}")

        return status
