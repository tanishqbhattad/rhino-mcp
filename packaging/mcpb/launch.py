"""Claude Desktop (.mcpb) entry point: tidy the settings, then start the server.

Claude Desktop substitutes user_config values into environment variables as text,
in its own spelling. server.py reads them strictly - RHINO_AUTO_THUMBNAIL only
accepts "1", RHINO_CONFIRM_DELETE_OVER must be an integer literal - and reads them
at import time, so they are normalised here, before the import.
"""
import os


def normalise(env) -> None:
    """Rewrite the three user settings in `env` into the forms server.py parses."""
    for name in ("RHINO_TOOLS", "RHINO_CONFIRM_DELETE_OVER", "RHINO_AUTO_THUMBNAIL"):
        value = env.get(name, "").strip()
        # An unfilled setting can arrive empty or as the literal placeholder.
        if not value or value.startswith("${"):
            env.pop(name, None)
        else:
            env[name] = value

    if "RHINO_AUTO_THUMBNAIL" in env:
        on = env["RHINO_AUTO_THUMBNAIL"].lower() in ("1", "true", "yes", "on")
        env["RHINO_AUTO_THUMBNAIL"] = "1" if on else "0"

    if "RHINO_CONFIRM_DELETE_OVER" in env:
        try:
            # "25.0" would otherwise make the server silently fall back to 25.
            env["RHINO_CONFIRM_DELETE_OVER"] = str(max(0, int(float(env["RHINO_CONFIRM_DELETE_OVER"]))))
        except (ValueError, OverflowError):
            env.pop("RHINO_CONFIRM_DELETE_OVER")  # server default


if __name__ == "__main__":
    normalise(os.environ)
    from rhino_architect.server import main

    main()
