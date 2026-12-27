"""Picks the module for the current operating system."""
import sys

if sys.platform == "win32":
    from system_windows import (CONFIG_DIR, Mic, discord_endpoints, list_sources, lock_file,
                                open_discord, set_spotify_mute, start_spotify)
else:
    from system_linux import (CONFIG_DIR, Mic, discord_endpoints, list_sources, lock_file,
                              open_discord, set_spotify_mute, start_spotify)

__all__ = ["CONFIG_DIR", "Mic", "discord_endpoints", "list_sources", "lock_file",
           "open_discord", "set_spotify_mute", "start_spotify"]
