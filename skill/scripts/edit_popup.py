#!/usr/bin/env python3
"""Popup pre-compilato per modificare keyword, project idea o brief.

I testi stanno in una cartella temporanea per sessione: --new-session la crea, --save vi scrive un testo da stdin,
--file lo apre nel popup e lo aggiorna se l'utente lo modifica, --clean la elimina.
Codici di uscita: 0 fatto (con --file: testo modificato, su stdout), 10 annullato, 11 nessuna finestra disponibile,
2 argomenti o file non validi.
"""
from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

EXIT_CANCELLED = 10
EXIT_NO_POPUP = 11
PREFIX = "ad-library-scout."
NAMES = ("keyword.txt", "project_idea.txt", "brief.txt")
STALE_SEC = 24 * 3600
UNCHANGED = ('Guarda, vuoi cambiare il testo? Vedo che non hai modificato "{0}". Vuoi usare "{0}" oppure vuoi cambiarlo? '
             'Se vuoi tenere "{0}", premi Cancella; altrimenti modificalo e premi Invia.')
WARN_MAX = 80  # il valore compare tre volte: un brief lungo viene accorciato, solo nell'avviso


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


def same_text(first: str, second: str) -> bool:
    """Spazi e ritorni a capo in più non sono una modifica."""
    return first.split() == second.split()


def unchanged_message(previous: str) -> str:
    value = " ".join(previous.split())
    return UNCHANGED.format(value if len(value) <= WARN_MAX else value[:WARN_MAX].rstrip() + "…")


def warn(tool: str, title: str, previous: str) -> None:
    message = unchanged_message(previous)
    if tool == "zenity":
        run(["zenity", "--warning", "--no-markup", "--width=480", "--ok-label=Torna al testo", f"--title={title}",
             f"--text={message}"])
    else:
        run(["kdialog", f"--title={title}", "--ok-label", "Torna al testo", "--sorry", message])


def edit(tool: str, title: str, text: str, mode: str, previous: str) -> str | None:
    """Riapre il popup finché il testo cambia davvero o l'utente annulla."""
    ask = ask_zenity if tool == "zenity" else ask_kdialog
    while True:
        answer = ask(title, text, mode, previous)
        if answer is None:
            return None
        if answer.strip() and not same_text(answer, previous):
            return answer.strip()
        warn(tool, title, previous)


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


def check_session(folder: Path) -> Path:
    """Accetta solo una cartella creata da --new-session, mai altri percorsi."""
    folder = folder.absolute()
    if (folder.parent != Path(tempfile.gettempdir()).absolute() or not folder.name.startswith(PREFIX)
            or folder.is_symlink() or not folder.is_dir() or folder.stat().st_uid != os.getuid()):
        raise ValueError(f"{folder} non è una cartella di sessione di ad-library-scout")
    return folder


def check_file(path: Path) -> Path:
    if path.name not in NAMES:
        raise ValueError(f"{path.name}: nome non valido, usa {', '.join(NAMES)}")
    return check_session(path.parent) / path.name


def write_text(path: Path, value: str) -> None:
    draft = path.with_suffix(".tmp")
    draft.write_text(value, encoding="utf-8")
    draft.replace(path)


def clean(folder: Path) -> None:
    """Elimina solo i file di questo script, poi la cartella se è rimasta vuota."""
    for name in NAMES:
        (folder / name).unlink(missing_ok=True)
        (folder / name).with_suffix(".tmp").unlink(missing_ok=True)
    folder.rmdir()


def new_session() -> Path:
    # Sessioni chiuse di colpo: le loro cartelle vengono eliminate dopo un giorno.
    for old in Path(tempfile.gettempdir()).glob(PREFIX + "*"):
        try:
            if time.time() - max(f.stat().st_mtime for f in (old, *old.iterdir())) > STALE_SEC:
                clean(check_session(old))
        except (OSError, ValueError):
            continue
    return Path(tempfile.mkdtemp(prefix=PREFIX))  # permessi 0700


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--new-session", action="store_true", help="crea la cartella temporanea e ne stampa il percorso")
    action.add_argument("--save", metavar="FILE", type=Path, help="salva in FILE il testo letto da stdin")
    action.add_argument("--file", metavar="FILE", type=Path, help="apre il popup con il testo di FILE")
    action.add_argument("--clean", metavar="CARTELLA", type=Path, help="elimina la cartella temporanea")
    parser.add_argument("--title", default="ad-library-scout", help="titolo della finestra")
    parser.add_argument("--text", default="Modifica il testo e premi Invia.", help="istruzioni (non con zenity multi)")
    parser.add_argument("--mode", choices=("single", "multi"), default="single")
    args = parser.parse_args()
    try:
        if args.new_session:
            print(new_session())
            return 0
        if args.clean:
            if args.clean.exists():
                clean(check_session(args.clean))
            return 0
        if args.save:
            value = sys.stdin.read().strip()
            if not value:
                raise ValueError("testo vuoto, file non modificato")
            write_text(check_file(args.save), value)
            return 0
        path = check_file(args.file)
        previous = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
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
            write_text(path, answer)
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
