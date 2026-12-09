"""Cross-platform launcher (used on Windows; works on Linux too).
Starts the CRM server if it is not answering, then opens the CRM with a fresh one-time key.
  python start_crm.py            start if needed, then open the browser
  python start_crm.py --silent   start if needed, no browser (used by the scheduled watchdog)
  python start_crm.py --stop     stop the server
"""
import subprocess, sys, time, urllib.error, urllib.request
from pathlib import Path
import platform_utils as plat

DIR = Path(__file__).resolve().parent
URL = "http://127.0.0.1:8765/"
LOG = DIR / "crm.log"


def alive():
    try:
        urllib.request.urlopen(URL, timeout=4)
        return True
    except urllib.error.HTTPError:
        return True  # the lock screen answers with an error code: the server is up
    except Exception:
        return False


def log(msg):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("%F %T ") + msg + "\n")


def trim_log():
    try:
        if LOG.exists() and LOG.stat().st_size > 5_000_000:
            LOG.write_text("".join(LOG.read_text(encoding="utf-8", errors="ignore").splitlines(True)[-2000:]), encoding="utf-8")
    except Exception:
        pass


def stop():
    if plat.IS_WIN:
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'server\\.py' -and $_.Name -match 'python' } "
              "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
        plat.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)
    else:
        subprocess.run(["pkill", "-f", "[Pp]ython.* server.py"])


def start():
    py = sys.executable
    if plat.IS_WIN and py.lower().endswith("python.exe"):
        pyw = py[:-10] + "pythonw.exe"  # no console window
        if Path(pyw).exists():
            py = pyw
    out = open(LOG, "a", encoding="utf-8")
    kw = {"creationflags": 0x00000008 | 0x08000000} if plat.IS_WIN else {"start_new_session": True}  # DETACHED_PROCESS | NO_WINDOW
    subprocess.Popen([py, str(DIR / "server.py")], cwd=DIR, stdout=out, stderr=out, **kw)
    for _ in range(40):
        time.sleep(0.5)
        if alive():
            return True
    return False


def main():
    if "--stop" in sys.argv:
        stop(); print("Nudge CRM stopped."); return
    trim_log()
    if not alive() and not (time.sleep(3) or alive()):
        stop(); time.sleep(1)
        log("server was down - restarted")
        if not start():
            log("server did not start"); print("השרת לא עלה, ראה crm.log"); sys.exit(1)
    if "--silent" in sys.argv:
        return
    key = subprocess.run([sys.executable, str(DIR / "crm_auth.py"), "mint"], capture_output=True, text=True, cwd=DIR).stdout.strip()
    if not key:
        log("could not create a sign-in key"); sys.exit(1)
    plat.open_url(f"{URL}?k={key}")


if __name__ == "__main__":
    main()
