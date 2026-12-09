"""Small cross-platform layer for the few things the CRM asks the operating system to do.

macOS keeps working exactly as before (open, pbcopy, osascript, afconvert, pgrep). On Windows and Linux the same
jobs go through the native tools of each system. Every function fails quietly or raises a clear error: nothing here
ever touches WhatsApp.

Windows note: WhatsApp Desktop on Windows keeps its data in a different, encrypted format, so the CRM does not read it.
On Windows the CRM reads WhatsApp through the linked device (QR), see wa_source.py.
"""
import os, platform, shutil, subprocess, sys, webbrowser
from pathlib import Path

SYSTEM = platform.system()  # Darwin | Windows | Linux
IS_MAC = SYSTEM == "Darwin"
IS_WIN = SYSTEM == "Windows"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # keeps a console window from flashing on Windows


def run(cmd, **kw):
    if IS_WIN:
        kw.setdefault("creationflags", NO_WINDOW)
    return subprocess.run(cmd, **kw)


def open_url(url):
    """Open a web or whatsapp:// address in the default app."""
    if IS_MAC:
        subprocess.run(["open", url])
    elif IS_WIN:
        os.startfile(url)  # noqa: S606  (a URL the CRM built itself)
    elif shutil.which("xdg-open"):
        subprocess.run(["xdg-open", url])
    else:
        webbrowser.open(url)


def copy_text(text):
    """Put text on the clipboard. Returns True if it worked."""
    try:
        if IS_MAC:
            subprocess.run(["pbcopy"], input=text, text=True, check=True)
        elif IS_WIN:
            # clip.exe reads UTF-16 when told so, which keeps Hebrew intact
            subprocess.run(["clip"], input=text.encode("utf-16-le"), check=True, creationflags=NO_WINDOW)
        elif shutil.which("wl-copy"):
            subprocess.run(["wl-copy"], input=text, text=True, check=True)
        elif shutil.which("xclip"):
            subprocess.run(["xclip", "-selection", "clipboard"], input=text, text=True, check=True)
        else:
            return False
        return True
    except Exception:
        return False


def notify(title, text):
    """A desktop notification. Never raises."""
    try:
        if IS_MAC:
            import json
            subprocess.run(["osascript", "-e", f"display notification {json.dumps(text, ensure_ascii=False)} with title {json.dumps(title, ensure_ascii=False)}"],
                           capture_output=True, timeout=15)
        elif IS_WIN:
            ps = ("Add-Type -AssemblyName System.Windows.Forms; $n = New-Object System.Windows.Forms.NotifyIcon; "
                  "$n.Icon = [System.Drawing.SystemIcons]::Information; $n.Visible = $true; "
                  "$n.ShowBalloonTip(8000, $env:CRM_N_TITLE, $env:CRM_N_TEXT, 'Info'); Start-Sleep -Seconds 9; $n.Dispose()")
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                             env={**os.environ, "CRM_N_TITLE": title, "CRM_N_TEXT": text}, creationflags=NO_WINDOW)
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", title, text], capture_output=True, timeout=15)
    except Exception:
        pass


def whatsapp_running():
    """Is the WhatsApp Desktop app running right now (display only)."""
    try:
        if IS_WIN:
            r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq WhatsApp.exe", "/NH"], capture_output=True, text=True,
                               timeout=8, creationflags=NO_WINDOW)
            return "whatsapp.exe" in r.stdout.lower()
        return subprocess.run(["pgrep", "-x", "WhatsApp"], capture_output=True, timeout=5).returncode == 0
    except Exception:
        return False


def whisper_bin():
    return shutil.which("whisper-cli") or shutil.which("whisper-cli.exe") or ("/opt/homebrew/bin/whisper-cli" if IS_MAC else "whisper-cli")


def to_wav16k(src, wav):
    """Convert an audio file to 16 kHz mono WAV for whisper.cpp. afconvert on macOS, ffmpeg elsewhere."""
    if IS_MAC and shutil.which("afconvert"):
        cmd = ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", str(src), str(wav)]
    elif shutil.which("ffmpeg"):
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)]
    else:
        raise RuntimeError("לתמלול צריך ffmpeg (ב-Windows: winget install ffmpeg)")
    run(cmd, check=True, capture_output=True, timeout=60)


def extra_path():
    """Folders where Claude Code and Node usually live, added to PATH for child processes."""
    home = Path.home()
    if IS_WIN:
        parts = [home / ".local" / "bin", Path(os.environ.get("APPDATA", home)) / "npm", Path(os.environ.get("LOCALAPPDATA", home)) / "Programs" / "claude"]
    else:
        parts = [home / ".local" / "bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    return os.pathsep.join(str(p) for p in parts)


def claude_bin():
    found = shutil.which("claude") or shutil.which("claude.exe") or shutil.which("claude.cmd")
    if found:
        return found
    return str(Path.home() / ".local" / "bin" / ("claude.exe" if IS_WIN else "claude"))
