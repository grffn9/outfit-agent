"""The command that runs `outfit today` every morning, for the OS you're on.

Printed, not installed: you run it once yourself.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from xml.sax.saxutils import escape


def _time(text: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text.strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError(f"time should look like 06:30, got '{text}'")
    return int(m.group(1)), int(m.group(2))


def instructions(
    project: Path,
    at: str = "06:30",
    platform: str | None = None,
    home: Path | None = None,
    path_env: str | None = None,
    data: Path | None = None,
) -> str:
    """project: the repo uv runs from. home: the folder with .env and data/ when it isn't
    the repo (OUTFIT_HOME). path_env: PATH for the job, so cron/launchd find the LLM CLIs.
    data: the data folder (OUTFIT_DATA), where cron/launchd jobs write schedule.log."""
    hour, minute = _time(at)
    platform = platform or sys.platform
    uv = shutil.which("uv") or "uv"
    path_env = os.environ.get("PATH", "") if path_env is None else path_env
    args = ["run", "--project", str(project), "outfit"]
    if home:
        args += ["--home", str(home)]
    args += ["today", "--notify"]
    data = data or (home or project) / "data"

    if platform.startswith("win"):
        argument = " ".join(f'"{a}"' if " " in a or not a else a for a in args)
        argument = argument.replace("'", "''")  # inside a single-quoted PowerShell string
        ps_uv, ps_dir = uv.replace("'", "''"), str(project).replace("'", "''")
        return f"""Run this once in PowerShell. It runs daily at {at}, or as soon as the PC is
on again if it was off or asleep then (also on battery):

$action = New-ScheduledTaskAction -Execute '{ps_uv}' -Argument '{argument}' `
    -WorkingDirectory '{ps_dir}'
$trigger = New-ScheduledTaskTrigger -Daily -At {hour:02d}:{minute:02d}
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "outfit-agent" -Action $action -Trigger $trigger `
    -Settings $settings

Remove it with: Unregister-ScheduledTask -TaskName "outfit-agent" -Confirm:$false"""

    # Neither cron's redirect nor launchd's StandardOutPath creates a missing folder: the job
    # would never start. So the job makes the data folder itself before opening the log.
    command = " ".join(shlex.quote(a) for a in [uv, *args])
    log = shlex.quote(str(data / "schedule.log"))
    command = f"mkdir -p {shlex.quote(str(data))} && {command} >> {log} 2>&1"

    if platform == "darwin":
        plist = "~/Library/LaunchAgents/com.outfit-agent.today.plist"
        program = "".join(f"<string>{escape(a)}</string>" for a in ["/bin/sh", "-c", command])
        return f"""Save this as {plist} (launchd also runs a missed job when the Mac wakes):

<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.outfit-agent.today</string>
  <key>ProgramArguments</key><array>{program}</array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>{escape(path_env)}</string>
  </dict>
  <key>StartCalendarInterval</key><dict>
    <key>Hour</key><integer>{hour}</integer><key>Minute</key><integer>{minute}</integer>
  </dict>
</dict></plist>

Then run: launchctl load {plist}"""

    line = f"{minute} {hour} * * * {command}"
    return f"""Add these two lines with `crontab -e` (runs daily at {at}; the PATH line lets the
job find the LLM CLIs):

PATH={path_env}
{line.replace("%", chr(92) + "%")}"""
