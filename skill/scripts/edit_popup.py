#!/usr/bin/env python3
"""Popup pre-compilato per modificare keyword, project idea o brief.

Il valore precedente arriva da stdin (o da --file); il nuovo testo esce su stdout.
Codici di uscita: 0 testo modificato, 10 annullato, 11 nessuna finestra disponibile, 2 argomenti non validi.
"""
from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys

EXIT_CANCELLED = 10
EXIT_NO_POPUP = 11
UNCHANGED = ("Non hai modificato nulla: il testo è uguale al precedente. Premi Cancella se ritieni che la keyword "
             "o la project idea sia giusta così com'è, oppure modificala e premi Invia.")


class PopupError(Exception):
    """La finestra non si è aperta: si passa allo strumento successivo."""


def run(command: list[str], stdin: str = "") -> str | None:
    """Testo scritto dall'utente, oppure None se ha annullato o chiuso la finestra."""
    done = subprocess.run(command, input=stdin, capture_output=True, text=True)
    if done.returncode == 0:
        return done.stdout
    if done.returncode == 1:
        return None
    raise PopupError(f"{command[0]}: codice {done.returncode} {done.stderr.strip()[:200]}")


def ask_zenity(title: str, text: str, mode: str, value: str) -> str | None:
    command = ["zenity", f"--title={title}", "--ok-label=Invia", "--cancel-label=Cancella"]
    if mode == "single":
        return run(command + ["--entry", "--width=520", f"--text={text}", f"--entry-text={value}"])
    return run(command + ["--text-info", "--editable", "--width=680", "--height=420"], value)


def ask_kdialog(title: str, text: str, mode: str, value: str) -> str | None:
    box = ["--inputbox", text, value] if mode == "single" else ["--textinputbox", text, value, "680", "420"]
    return run(["kdialog", f"--title={title}", "--ok-label", "Invia", "--cancel-label", "Cancella", *box])


def warn(tool: str, title: str) -> None:
    if tool == "zenity":
        run(["zenity", "--warning", "--no-markup", "--width=480", f"--title={title}", f"--text={UNCHANGED}"])
    else:
        run(["kdialog", f"--title={title}", "--sorry", UNCHANGED])


def edit(tool: str, title: str, text: str, mode: str, previous: str) -> str | None:
    """Riapre il popup finché il testo cambia davvero o l'utente annulla."""
    ask = ask_zenity if tool == "zenity" else ask_kdialog
    while True:
        answer = ask(title, text, mode, previous)
        if answer is None:
            return None
        if answer.strip() and answer.strip() != previous.strip():
            return answer.strip()
        warn(tool, title)


def copy_to_clipboard(value: str) -> bool:
    tools = [["wl-copy"]] if os.environ.get("WAYLAND_DISPLAY") else []
    if os.environ.get("DISPLAY"):
        tools += [["xclip", "-selection", "clipboard"], ["xsel", "-b", "-i"]]
    for command in tools:
        if shutil.which(command[0]):
            # Questi strumenti restano attivi in background: niente pipe da attendere.
            done = subprocess.run(command, input=value, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if done.returncode == 0:
                return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--title", required=True, help="titolo della finestra")
    parser.add_argument("--text", default="Modifica il testo e premi Invia.", help="istruzioni (non con zenity multi)")
    parser.add_argument("--mode", choices=("single", "multi"), default="single")
    parser.add_argument("--file", help="legge il valore precedente da un file invece che da stdin")
    args = parser.parse_args()
    try:
        if args.file:
            with open(args.file, encoding="utf-8") as handle:
                previous = handle.read()
        else:
            previous = "" if sys.stdin.isatty() else sys.stdin.read()
    except OSError as exc:
        parser.error(str(exc))
    previous = " ".join(previous.split()) if args.mode == "single" else previous.strip()

    # Se il comando viene fermato, subprocess.run chiude anche la finestra.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        for tool in ("zenity", "kdialog"):
            if not shutil.which(tool):
                continue
            try:
                answer = edit(tool, args.title, args.text, args.mode, previous)
            except (PopupError, OSError) as exc:
                print(f"Avviso: {exc}", file=sys.stderr)
                continue
            if answer is None:
                return EXIT_CANCELLED
            print(answer)
            return 0

    copied = copy_to_clipboard(previous)
    print("Popup non disponibile." + (" Testo precedente copiato negli appunti." if copied else ""), file=sys.stderr)
    print(previous)
    return EXIT_NO_POPUP


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
