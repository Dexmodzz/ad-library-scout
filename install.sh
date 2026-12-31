#!/usr/bin/env bash
# Installa ad-library-scout per l'utente corrente. Rieseguibile senza rischi.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$REPO_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
SKILL_DIR="$HOME/.claude/skills/ad-library-scout"
CONFIG_DIR="$HOME/.config/ad-library-scout"
CONFIG_FILE="$CONFIG_DIR/config.json"
PYTHON="${PYTHON:-python3}"

command -v "$PYTHON" >/dev/null || { echo "Errore: $PYTHON non trovato (serve Python 3.9+)." >&2; exit 1; }
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "Errore: serve Python 3.9 o superiore." >&2; exit 1; }

echo "[1/5] Ambiente virtuale: $VENV_DIR"
"$PYTHON" -m venv "$VENV_DIR"

echo "[2/5] Dipendenze e Chromium"
"$VENV_PY" -m pip install --quiet --upgrade pip
"$VENV_PY" -m pip install --quiet -r "$REPO_DIR/requirements.txt"
"$VENV_PY" -m playwright install chromium

echo "[3/5] Skill: $SKILL_DIR"
mkdir -p "$SKILL_DIR"
cp -R "$REPO_DIR/skill/." "$SKILL_DIR/"
# Launcher: usa il Python del .venv da qualsiasi cartella o istanza di Claude Code.
{
  echo '#!/usr/bin/env bash'
  printf 'exec %q "$(dirname "${BASH_SOURCE[0]}")/scripts/scout_ad_library.py" "$@"\n' "$VENV_PY"
} > "$SKILL_DIR/run.sh"
chmod +x "$SKILL_DIR/run.sh"

echo "[4/5] Configurazione: $CONFIG_FILE"
mkdir -p "$CONFIG_DIR"
if [ -e "$CONFIG_FILE" ]; then
  echo "      già presente, non modificata."
else
  cp "$REPO_DIR/skill/config.example.json" "$CONFIG_FILE"
  echo "      creata da config.example.json."
fi

echo "[5/5] Barra di avanzamento (mod ad-library-progress)"
if command -v claude >/dev/null \
  && claude plugin marketplace add "$REPO_DIR" >/dev/null \
  && claude plugin install ad-library-progress@ad-library-scout --scope user >/dev/null; then
  echo "      installata: visibile dalla prossima sessione di Claude Code."
else
  echo "      non installata: la skill funziona comunque, ma senza barra." >&2
fi

cat <<MSG

Installazione completata.
  Test rapido: "$SKILL_DIR/run.sh" --dry-run --query "digital planner"
  Uso:         apri Claude Code e scrivi /ad-library-scout

Non spostare o eliminare questa cartella: contiene il .venv usato dalla skill.
Se la sposti, riesegui ./install.sh.
MSG
