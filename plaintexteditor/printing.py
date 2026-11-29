"""Send a document to a printer -- CUPS on Linux/macOS, guarded on Windows.

* **Linux / macOS (CUPS):** printers come from ``lpstat``; the document is
  rendered to PDF by :mod:`plaintexteditor.pdfprint` (fonts, wrap, paper,
  page range) and submitted with ``lp`` (``lpr`` as a fallback).  CUPS
  converts the PDF for the device, and ``lp`` copies the file into the
  spool before it returns, so the temp file is removed straight away.
* **Windows:** isolated in :func:`_windows_print` -- the text is written as
  a UTF-8 (BOM) temp file and handed to the shell's ``print`` / ``printto``
  verb (Notepad's print engine; always registered for ``.txt``), so no
  extra dependency is needed.  The editor's font/wrap settings apply to
  *Save as PDF…* there; the shell print uses Notepad's page setup.

Every expected failure raises :class:`PlainTextEditorError` with a
friendly, actionable line ("No printers are set up…").  Every external
command can be overridden with an env var (``PLAINTEXTEDITOR_LP``,
``PLAINTEXTEDITOR_LPR``, ``PLAINTEXTEDITOR_LPSTAT``) so tests can fake CUPS.

100% AI-built, open source, published on QuickOpen (quickopen.ai).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

from . import pdfprint
from .errors import PlainTextEditorError

IS_WINDOWS = os.name == "nt"
NO_PRINTER_HINT = ("No printers are set up — add one in Printers & Scanners "
                   "(or the system printer settings), or use Save as PDF…")


def _tool(name):
    override = os.environ.get("PLAINTEXTEDITOR_" + name.upper())
    if override:
        return override
    return shutil.which(name)


def _run(argv, timeout=20, data=None):
    env = dict(os.environ, LC_ALL="C", LANG="C")
    try:
        return subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout, env=env, input=data)
    except FileNotFoundError:
        raise PlainTextEditorError(
            f"{os.path.basename(argv[0])} is not installed") from None
    except subprocess.TimeoutExpired:
        raise PlainTextEditorError(
            "the print system did not answer in time — is CUPS running?") \
            from None
    except OSError as exc:
        raise PlainTextEditorError(
            f"cannot run {os.path.basename(argv[0])}: "
            f"{exc.strerror or exc}") from None


def _cups_error(text):
    t = (text or "").strip().splitlines()
    msg = t[-1] if t else "unknown error"
    low = msg.lower()
    if "scheduler is not running" in low or "connection refused" in low \
            or "unable to connect" in low:
        return ("the printing service (CUPS) is not running — start it, or "
                "use Save as PDF…")
    if "does not exist" in low or "unknown destination" in low \
            or "not found" in low:
        return "that printer no longer exists — pick another one"
    if "no default destination" in low:
        return "no default printer is set — pick a printer"
    return re.sub(r"^(lp|lpr|lpstat):\s*", "", msg)


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------
def parse_lpstat_printers(out):
    """Printer names from ``lpstat -e`` (one per line) or ``lpstat -p``."""
    names = []
    for line in (out or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^printer\s+(\S+)", line)
        name = m.group(1) if m else (line.split()[0] if " " not in line
                                     else None)
        if name and name not in names:
            names.append(name)
    return names


def parse_lpstat_default(out):
    m = re.search(r"system default destination:\s*(\S+)", out or "")
    return m.group(1) if m else None


def list_printers():
    """``(names, default)`` -- an empty list when nothing is set up.

    Raises :class:`PlainTextEditorError` only when the print system itself
    is missing or broken (no CUPS client, scheduler down).
    """
    if IS_WINDOWS:
        return _windows_printers()
    lpstat = _tool("lpstat")
    if not lpstat:
        raise PlainTextEditorError(
            "printing needs CUPS (the lp/lpstat commands) — install the "
            "cups-client package, or use Save as PDF…")
    res = _run([lpstat, "-e"], timeout=8)
    names = parse_lpstat_printers(res.stdout) if res.returncode == 0 else []
    if res.returncode != 0:
        err = (res.stderr or "").lower()
        if "scheduler is not running" in err or "unable to connect" in err:
            raise PlainTextEditorError(_cups_error(res.stderr))
        res = _run([lpstat, "-p"], timeout=8)      # very old CUPS: no -e
        names = parse_lpstat_printers(res.stdout)
        if res.returncode != 0 and not names and res.stderr.strip() and \
                "no destinations" not in res.stderr.lower():
            raise PlainTextEditorError(_cups_error(res.stderr))
    default = parse_lpstat_default(_run([lpstat, "-d"], timeout=8).stdout)
    if default and default not in names:
        names.insert(0, default)
    return names, default


# ---------------------------------------------------------------------------
# printing
# ---------------------------------------------------------------------------
def build_lp_command(lp, printer, pdf_path, opts):
    argv = [lp]
    if printer:
        argv += ["-d", printer]
    argv += ["-n", str(opts.copies), "-t", opts.title or "Untitled",
             "-o", "media=" + ("Letter" if opts.paper == "letter" else "A4"),
             "--", pdf_path]
    return argv


def build_lpr_command(lpr, printer, pdf_path, opts):
    argv = [lpr]
    if printer:
        argv += ["-P", printer]
    argv += ["-#", str(opts.copies), "-T", opts.title or "Untitled",
             pdf_path]
    return argv


def print_text(text, printer, opts):
    """Print *text* on *printer* (None = system default).

    Returns a short human status line ("Sent 2 pages to Office (job 12)").
    """
    opts = opts.validated()
    if IS_WINDOWS:
        return _windows_print(text, printer, opts)
    lp, lpr = _tool("lp"), _tool("lpr")
    if not lp and not lpr:
        raise PlainTextEditorError(
            "printing needs CUPS (the lp command) — install the cups-client "
            "package, or use Save as PDF…")
    result = pdfprint.render_pdf(text, opts)
    tmpdir = tempfile.mkdtemp(prefix="pte-print-")
    path = os.path.join(tmpdir, "document.pdf")
    try:
        with open(path, "wb") as fh:
            fh.write(result.data)
        if lp:
            res = _run(build_lp_command(lp, printer, path, opts), timeout=60)
        else:
            res = _run(build_lpr_command(lpr, printer, path, opts),
                       timeout=60)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if res.returncode != 0:
        raise PlainTextEditorError("printing failed: " +
                                   _cups_error(res.stderr or res.stdout))
    m = re.search(r"request id is (\S+)", res.stdout or "")
    job = f" (job {m.group(1)})" if m else ""
    where = printer or "the default printer"
    note = (f"; {result.missing} character(s) had no printable font"
            if result.missing else "")
    return (f"Sent {result.pages} page(s) × {opts.copies} to "
            f"{where}{job}{note}")


# ---------------------------------------------------------------------------
# Windows (guarded; nothing here runs on Linux)
# ---------------------------------------------------------------------------
def _windows_printers():
    """Installed printers via pywin32 when present, else PowerShell."""
    try:
        import win32print                         # optional dependency
        flags = (win32print.PRINTER_ENUM_LOCAL |
                 win32print.PRINTER_ENUM_CONNECTIONS)
        names = [p[2] for p in win32print.EnumPrinters(flags)]
        try:
            default = win32print.GetDefaultPrinter()
        except Exception:
            default = None
        return names, default
    except ImportError:
        pass
    except Exception as exc:
        raise PlainTextEditorError(f"cannot list printers: {exc}") from None
    ps = ("Get-CimInstance Win32_Printer | ForEach-Object { "
          "($(if ($_.Default) {'*'} else {' '})) + $_.Name }")
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return [], None        # unknown -> the default-printer path remains
    names, default = [], None
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        flag, name = line[:1], line[1:].strip()
        names.append(name)
        if flag == "*":
            default = name
    return names, default


def _windows_tempdir():
    base = os.path.join(tempfile.gettempdir(), "PlainTextEditor-print")
    os.makedirs(base, exist_ok=True)
    cutoff = time.time() - 86400                # tidy yesterday's jobs
    for f in os.listdir(base):
        p = os.path.join(base, f)
        try:
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass
    return base


def _windows_print(text, printer, opts):
    if not hasattr(os, "startfile"):
        raise PlainTextEditorError("Windows printing is unavailable here")
    safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", opts.title or "Untitled")
    stem = os.path.splitext(safe)[0][:60] or "Untitled"
    path = os.path.join(_windows_tempdir(),
                        f"{stem}-{int(time.time() * 1000)}.txt")
    try:
        with open(path, "w", encoding="utf-8-sig", newline="\r\n") as fh:
            fh.write(text)
    except OSError as exc:
        raise PlainTextEditorError(
            f"cannot prepare the print file: {exc.strerror or exc}") from None
    # The shell reads the file asynchronously, so it is left in the temp
    # folder and tidied a day later instead of being deleted right away.
    try:
        for _ in range(opts.copies):
            if printer:
                os.startfile(path, "printto", f'"{printer}"')
            else:
                os.startfile(path, "print")
    except OSError as exc:
        raise PlainTextEditorError(
            "Windows could not print the file "
            f"({exc.strerror or exc}) — use Save as PDF… instead") from None
    where = printer or "the default printer"
    return f"Sent to {where} ({opts.copies} cop{'y' if opts.copies == 1 else 'ies'})"
