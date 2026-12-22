"""CLI commands for TrainingPeaks MCP Server."""

import getpass
import sys

from tp_mcp.auth import (
    AccountPinError,
    AuthStatus,
    clear_credential,
    clear_pinned_person_id,
    get_credential,
    get_pinned_person_id,
    get_storage_backend,
    is_keyring_available,
    pin_person_id,
    store_credential,
    validate_auth_sync,
)
from tp_mcp.auth.browser import extract_tp_cookie
from tp_mcp.write_switch import switch_value, turn_writes_off, turn_writes_on


def _remember_account(person_id: int | None) -> int:
    """Remember the validated login, so a refresh cannot switch to another one."""
    if person_id is None:
        print("Could not confirm which account this is, so it was not remembered. Please try again.")
        return 1
    try:
        pin_person_id(person_id)
    except OSError as e:
        print(f"Error: the login works, but the account could not be remembered ({type(e).__name__}).")
        print("Run 'tp-mcp auth' again once the config folder is writable.")
        return 1
    print("This account is remembered: a refresh will not switch to another one.")
    return 0


def _is_other_account(person_id: int) -> bool:
    """Whether ``person_id`` is not the remembered login. A damaged record counts as another one."""
    try:
        return get_pinned_person_id() != person_id
    except AccountPinError:
        return True


def cmd_auth(from_browser: str | None = None) -> int:
    """Interactive authentication flow.

    Args:
        from_browser: Browser to extract cookie from (chrome, firefox, etc.)
                      If None, prompts for manual cookie input.

    Returns:
        Exit code (0 for success, 1 for failure).
    """
    print("TrainingPeaks MCP Authentication")
    print("=" * 40)
    print()

    # Check if keyring is available
    if not is_keyring_available():
        print("Warning: No system keyring available.")
        print("Cookie will be stored in an encrypted file.")
        print()

    # Check for existing credential
    existing = get_credential()
    if existing.success and existing.cookie:
        print("Existing credential found. Validating...")
        result = validate_auth_sync(existing.cookie)
        if result.is_valid:
            print(f"Already authenticated as: {result.email}")
            print(f"Athlete ID: {result.athlete_id}")
            print()
            if not from_browser:
                response = input("Re-authenticate? [y/N]: ").strip().lower()
                if response != "y":
                    if get_storage_backend() == "environment":
                        print("This login comes from TP_AUTH_COOKIE, so there is no stored account to remember.")
                        return 0
                    return _remember_account(result.person_id)

    # Get cookie from browser or manual input
    if from_browser:
        print(f"Extracting cookie from {from_browser}...")
        browser_result = extract_tp_cookie(from_browser if from_browser != "auto" else None)
        if not browser_result.success:
            print(f"Error: {browser_result.message}")
            return 1
        cookie = browser_result.cookie
        print(f"Found cookie in {browser_result.browser}")
    else:
        print()
        print("To authenticate, you need the Production_tpAuth cookie from TrainingPeaks.")
        print()
        print("Steps:")
        print("1. Log into TrainingPeaks in your browser")
        print("2. Go to app.trainingpeaks.com")
        print("3. Open DevTools (F12) -> Application tab -> Cookies")
        print("4. Find 'Production_tpAuth' cookie")
        print("5. Copy the cookie value")
        print()
        print("Or use: tp-mcp auth --from-browser chrome")
        print()

        # Get cookie from user (use getpass to hide input)
        try:
            cookie = getpass.getpass("Paste cookie value (hidden): ")
        except (KeyboardInterrupt, EOFError):
            print("\nCancelled.")
            return 1

        if not cookie.strip():
            print("Error: No cookie provided.")
            return 1

    print()
    print("Validating...")

    # Validate the cookie
    result = validate_auth_sync(cookie)

    if not result.is_valid:
        print(f"Error: {result.message}")
        if result.status == AuthStatus.EXPIRED:
            print("The cookie may have expired. Please get a fresh cookie.")
        elif result.status == AuthStatus.INVALID:
            print("The cookie appears to be invalid. Check that you copied it correctly.")
        return 1

    if result.person_id is None:
        print("TrainingPeaks did not say which account this is, so nothing was changed. Please try again.")
        return 1

    # Forget the old account first: a failure below must never leave the new login
    # beside the old account, which a later refresh would silently switch back to.
    # Leave to write was given for the old account, so it ends with it.
    try:
        switched_off = _is_other_account(result.person_id) and switch_value() is not None
        if _is_other_account(result.person_id):
            turn_writes_off()
        clear_pinned_person_id()
    except OSError as e:
        print(f"Error: could not replace the remembered account ({type(e).__name__}). The login was not changed.")
        return 1

    # Store the credential
    store_result = store_credential(cookie)
    if not store_result.success:
        print(f"Error storing credential: {store_result.message}")
        return 1

    if switched_off:
        print("This is a different account, so the write tools are now OFF. Run 'tp-mcp writes on' to allow them.")
    if _remember_account(result.person_id) != 0:
        return 1
    print()
    print("Authentication successful!")
    print(f"  Email: {result.email}")
    print(f"  Athlete ID: {result.athlete_id}")
    print()
    print("You can now use 'tp-mcp serve' to start the MCP server.")
    print("Restart any TrainingPeaks server that is already running, so it uses this login.")

    return 0


def cmd_auth_status() -> int:
    """Check current authentication status.

    Returns:
        Exit code (0 for authenticated, 1 for not authenticated).
    """
    cred = get_credential()
    if not cred.success or not cred.cookie:
        print("Not authenticated.")
        print("Run 'tp-mcp auth' to authenticate.")
        return 1

    print("Checking authentication status...")
    result = validate_auth_sync(cred.cookie)

    if result.is_valid:
        print("Authenticated")
        print(f"  Email: {result.email}")
        print(f"  Athlete ID: {result.athlete_id}")
        print(f"  Storage: {get_storage_backend()}")
        return 0
    else:
        print(f"Authentication invalid: {result.message}")
        print("Run 'tp-mcp auth' to re-authenticate.")
        return 1


def cmd_auth_clear() -> int:
    """Clear stored credentials, and turn the write tools off with them.

    Returns:
        Exit code (0 for success, 1 for failure).
    """
    try:
        turn_writes_off()
    except OSError as e:
        print(f"Error: could not turn the write tools off ({type(e).__name__}). Nothing was cleared.")
        return 1
    result = clear_credential()
    if result.success:
        print("Credentials cleared.")
    else:
        print(f"Note: {result.message}")
    return 0


def _confirm_writes_on() -> bool:
    """Ask the person at the terminal, so an assistant running commands cannot do it for them."""
    if get_storage_backend() == "environment":
        print("The write tools need a login stored by 'tp-mcp auth'. Unset TP_AUTH_COOKIE first.")
        return False
    try:
        remembered = get_pinned_person_id() is not None
    except AccountPinError:
        remembered = False
    if not remembered:
        print("Run 'tp-mcp auth' first, so the write tools are tied to one account.")
        return False
    if not sys.stdin.isatty():
        print("Run this yourself in a terminal: it asks you to confirm. Nothing was changed.")
        return False
    print("An AI assistant connected here will be able to create, change and delete items on TrainingPeaks,")
    print("on the calendar of every athlete this account coaches.")
    try:
        answer = input('Type "on" to confirm: ')
    except (KeyboardInterrupt, EOFError):
        answer = ""
    if answer.strip().lower() != "on":
        print("Nothing was changed.")
        return False
    return True


def cmd_writes(action: str = "status") -> int:
    """Show or change whether the MCP server offers write tools on this machine.

    Args:
        action: "on", "off" or "status".

    Returns:
        Exit code (0 for success, 1 for failure).
    """
    if action not in ("on", "off", "status"):
        print("Usage: tp-mcp writes [on|off|status]")
        return 1
    if action == "on" and not _confirm_writes_on():
        return 1
    if action != "status":
        try:
            turn_writes_on() if action == "on" else turn_writes_off()
        except (OSError, AccountPinError) as e:
            print(f"Error: could not change the switch ({type(e).__name__}).")
            return 1
    if switch_value() is not None:
        print("Write tools are ON for this machine.")
    else:
        print("Write tools are OFF for this machine. The MCP server only reads.")
    if action == "on":
        print("Restart any TrainingPeaks server that is already running to use them.")
    elif action == "off":
        print("Servers that were started with the switch on take no new writes from now.")
    return 0


def cmd_serve() -> int:
    """Start the MCP server.

    Returns:
        Exit code.
    """
    from tp_mcp.server import run_server

    return run_server()


def cmd_config() -> int:
    """Output Claude Desktop config snippet.

    Returns:
        Exit code (0).
    """
    import json
    import shutil

    # Find the tp-mcp binary path
    tp_mcp_path = shutil.which("tp-mcp")
    if not tp_mcp_path:
        # Fall back to sys.executable directory
        from pathlib import Path
        tp_mcp_path = str(Path(sys.executable).parent / "tp-mcp")

    config = {
        "trainingpeaks": {
            "command": tp_mcp_path,
            "args": ["serve"]
        }
    }

    print("Add this to your Claude Desktop config inside \"mcpServers\": {}")
    print()
    print(json.dumps(config, indent=2))
    return 0


def cmd_help() -> int:
    """Show help message.

    Returns:
        Exit code (0).
    """
    print("TrainingPeaks MCP Server")
    print()
    print("Usage: tp-mcp <command> [options]")
    print()
    print("Commands:")
    print("  auth                  Authenticate with TrainingPeaks")
    print("    --from-browser X    Extract cookie from browser (chrome, firefox, safari, edge, auto)")
    print("  auth-status           Check authentication status")
    print("  auth-clear            Clear stored cookie")
    print("  writes [on|off]       Let the MCP server write to TrainingPeaks on this machine (off by default)")
    print("  config                Output Claude Desktop config snippet")
    print("  serve                 Start the MCP server")
    print("  help                  Show this help message")
    print()
    print("Examples:")
    print("  tp-mcp auth                      # Manual cookie entry")
    print("  tp-mcp auth --from-browser auto  # Auto-detect browser")
    print("  tp-mcp auth --from-browser chrome")
    print()
    return 0


def main() -> int:
    """Main CLI entry point.

    Returns:
        Exit code.
    """
    if len(sys.argv) < 2:
        return cmd_help()

    command = sys.argv[1].lower()

    # Handle auth command with optional --from-browser flag
    if command == "auth":
        from_browser = None
        args = sys.argv[2:]
        if "--from-browser" in args:
            idx = args.index("--from-browser")
            if idx + 1 < len(args):
                from_browser = args[idx + 1]
            else:
                print("Error: --from-browser requires a browser name (chrome, firefox, auto, etc.)")
                return 1
        return cmd_auth(from_browser=from_browser)

    if command == "writes":
        if len(sys.argv) > 3:
            return cmd_writes("invalid")
        return cmd_writes(sys.argv[2].lower() if len(sys.argv) == 3 else "status")

    commands = {
        "auth-status": cmd_auth_status,
        "auth-clear": cmd_auth_clear,
        "config": cmd_config,
        "serve": cmd_serve,
        "help": cmd_help,
        "--help": cmd_help,
        "-h": cmd_help,
    }

    if command in commands:
        return commands[command]()
    else:
        print(f"Unknown command: {command}")
        print("Run 'tp-mcp help' for usage.")
        return 1
