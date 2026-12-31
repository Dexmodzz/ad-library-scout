# ad-library-scout

Skill per [Claude Code](https://claude.com/claude-code) che cerca nella [Meta Ad Library](https://www.facebook.com/ads/library/) i 5 migliori prodotti per una keyword, **fisici o digitali**. Tiene solo piccoli e medi store o creator con un'offerta reale e un'inserzione attiva da più di 14 giorni, poi prepara un brief per creare sito e checkout Stripe.

## Come funziona

1. **Raccolta:** lo script salva fino a 15 candidati, uno per inserzionista, con testi e screenshot di inserzione e landing.
2. **Lettura:** Claude legge ogni candidato e ne valuta coerenza con la keyword, dimensione dello store, tipo di prodotto e offerta.
3. **Selezione:** lo script applica le soglie e crea il report con i 5 migliori.

Non serve un account Facebook.

## Requisiti

- Claude Code
- Python 3.9 o superiore
- Linux o macOS (su Windows, usa WSL)

## Installazione

```bash
git clone https://github.com/Dexmodzz/ad-library-scout.git
cd ad-library-scout
./install.sh
```

Lo script:

1. crea `.venv` e installa Playwright e Chromium;
2. copia la skill in `~/.claude/skills/ad-library-scout/`;
3. crea `~/.config/ad-library-scout/config.json`, se non esiste già.

Non spostare la cartella clonata: contiene il `.venv` usato dalla skill. Se la sposti, riesegui `./install.sh`.

Se su Linux Chromium non parte per librerie mancanti, su Debian e Ubuntu esegui `.venv/bin/python -m playwright install-deps chromium`. Sulle altre distribuzioni installa i pacchetti indicati nell'errore.

## Uso

Apri Claude Code in qualsiasi cartella e scrivi:

```text
/ad-library-scout
```

- **Primo avvio:** ti chiede solo come vuoi essere chiamato.
- **Avvii successivi:** ti saluta e apre un menu: `SEARCH BY KEYWORD` se hai già la keyword, `SEARCH BY PROJECT IDEA` per descrivere il progetto in una frase con tipo, prodotto e nicchia ("digitale, un planner per studenti universitari") e farti proporre la keyword.
- **Prima di ogni ricerca:** mostra un riepilogo e un menu da usare con frecce e Invio: `PROCEED IN BACKGROUND` (browser invisibile), `PROCEED WITH LIVE PREVIEW` (con anteprima dal vivo), `CHANGE KEYWORD`, `CANCEL`. Se sei partito da una descrizione, al posto di `CANCEL` c'è `CHANGE PROJECT IDEA` e si annulla con Esc.
- **Durante la ricerca:** una barra fissa sopra il prompt mostra passo, percentuale e tempo (`[3/8] Apro la libreria ███▌░░░  14%  00m28s`) e avanza da sola, senza altre domande fino al resoconto.

Se Claude Code era già aperto durante l'installazione e non trova la skill, riavvialo.

### Barra di avanzamento

La barra è il mod `ad-library-progress` (cartella `mod/`), installato da `./install.sh` come plugin di Claude Code. Compare solo durante una ricerca. Per installarlo da solo, in Claude Code:

```text
/plugin install ad-library-progress --marketplace Dexmodzz/ad-library-scout
```

Per toglierlo: `claude plugin uninstall ad-library-progress@ad-library-scout`.

## Test rapido

`--dry-run` prova raccolta, classificazione, filtri ed export con dati e giudizi fittizi, senza aprire il browser. Funziona anche prima dell'installazione:

```bash
python3 skill/scripts/scout_ad_library.py --dry-run --query "digital planner"
```

## Da terminale

```bash
~/.claude/skills/ad-library-scout/run.sh --query "digital planner"
```

| Opzione | Effetto |
|---|---|
| `--query` | Keyword o nicchia |
| `--finalize` | Crea il report da una raccolta `-raw.json` già classificata |
| `--import-ads` | Solo `real_browser`: crea i candidati dalle inserzioni trascritte in `ads.json` |
| `--dry-run` | Dati fittizi, nessun browser |
| `--visual true` (o `--virt true`) | Mostra il display virtuale in una finestra di anteprima. Predefinito: `false` |
| `--check-only` | Con `--query`: elenca browser, display, strumenti e pacchetti mancanti, senza aprire nulla. Con `playwright` fa invece una richiesta alla Ad Library e stampa lo status HTTP |
| `--config` | Usa un'altra config al posto di quella predefinita |
| `--headless` | Solo `playwright`: browser senza finestra (automatico su Linux senza display) |
| `--set-name` | Salva il nome utente nella config |

Codici di uscita: `0` completato, `1` errore, `2` config, dipendenze o classificazione, `3` blocco di Meta, `130` interruzione.

La raccolta si ferma al file `-raw.json`: la classificazione la fa Claude tramite la skill. Il report si crea poi con `--finalize`.

## Aggiornamento

```bash
git pull
./install.sh
```

La config esistente, compreso il nome, non viene modificata. Le nuove chiavi usano i valori predefiniti finché non le aggiungi.

## Configurazione

Modifica `~/.config/ad-library-scout/config.json`.

| Chiave | Predefinito | Significato |
|---|---|---|
| `user_name` | `""` | Nome usato nel saluto |
| `country`, `language` | `US`, `en` | Paese e lingua |
| `active_status` | `active` | Solo inserzioni attive |
| `platforms` | Facebook, Instagram | Piattaforme |
| `lookback_days` | `90` | Data minima usata nella ricerca |
| `target_ads` | `5` | Prodotti nel report finale |
| `max_candidates` | `15` | Candidati grezzi da raccogliere |
| `min_keyword_relevance` | `65` | Coerenza minima con la keyword (0-100) |
| `min_age_days` | `14` | L'inserzione più vecchia deve superare questo valore |
| `min_comments` | `10` | Soglia per il controllo manuale dei commenti |
| `delay_*_sec` | 5–14 | Pausa tra le azioni |
| `pause_between_ads_*_sec` | 18–35 | Pausa tra gli inserzionisti |
| `output_dir` | `~/.local/share/ad-library-scout/output` | Cartella dei report |
| `browser_mode` | `real_browser` | `real_browser` (vedi sotto) o `playwright` (automatico, più soggetto a blocchi; l'unico su macOS) |
| `preferred_browser` | `firefox` | `firefox`, `brave`, `chromium`, `chrome`, `edge` o un comando. Se manca, si usa il primo presente in quest'ordine |
| `auto_install_deps` | `true` | Installa i pacchetti mancanti con `pkexec` |
| `user_data_dir` | `~/.local/share/ad-library-scout/browser-profile` | Solo `playwright`: profilo Chromium dedicato, conserva i cookie tra le ricerche. `""` = profilo temporaneo. Non usare quello del tuo browser personale |

## Modalità `real_browser`

Un browser normale, con un profilo separato e vuoto, lavora su un display virtuale: puoi continuare a usare il PC e i tuoi account non sono coinvolti.

1. Lo script scorre i risultati e li fotografa.
2. Claude trascrive le inserzioni leggibili in `screens/<run>/ads.json`.
3. `--import-ads` crea i candidati e fotografa le landing.

| | X11 | Wayland |
|---|---|---|
| Invisibile (predefinito) | `Xvfb` | `cage` senza schermo |
| `--visual true` | `Xephyr` in finestra | `cage` in finestra |
| Screenshot | `scrot`, `maim` o `import` | `grim` |
| Scorrimento | `xdotool` | `wtype` |

- **Pacchetti mancanti:** lo script li elenca, spiega il motivo e li installa tutti insieme con `pkexec` (`pacman`, `apt` o `dnf`). Se annulli, si ferma e salva lo stato nel JSON.
- **Anteprima:** su X11 è un riquadro in basso a destra che non prende il focus e lascia passare i clic; si chiude da solo alla fine. Su Wayland è una finestra normale: può prendere il focus all'apertura e non va cliccata.
- **Strumenti esclusi su Wayland:** `ydotool`, `gnome-screenshot` e `spectacle` agirebbero sul desktop reale; `weston` e `kwin_wayland` non offrono i protocolli usati da `grim` e `wtype`.
- **Avanzamento:** lo script stampa ogni passo e un segnale ogni 5 secondi circa; lo stato è anche in `screens/<run>/progress.json`.
- **Profili:** stanno in `~/.local/share/ad-library-scout/<browser>-profile`. La schermata di benvenuto viene saltata; con Brave Origin si usa la versione gratuita per Linux.
- **Limiti:** lo script non vede lo status HTTP né il testo delle pagine. Le date sono solo quelle viste nella ricerca (`solo_ricerca`) e la landing può essere la home del sito, se la scheda mostra solo il dominio. Firefox in versione snap potrebbe non poter usare il profilo separato.

## Report

In `output_dir` trovi:

- `<data>-<keyword>.json` e `.md`: report finale con la tabella dei prodotti idonei e quella degli scartati, ognuno con motivo e link, poi tipo di prodotto, coerenza, link, giorni attivi, landing, stato dei commenti e brief;
- `<data>-<keyword>-raw.json`: raccolta grezza;
- `candidates/<id>/`: `ad_card.png`, `meta.json`, `landing_top.png`, `landing_text.txt` e `classification.json`.

`verification_scope` indica dove è stata cercata l'inserzione più vecchia: `inserzionista` (tra le inserzioni attive della pagina) o `solo_ricerca` (solo nei risultati).

## Prodotti sempre nuovi

Prima di scegliere, lo script legge i report precedenti in `output_dir` ed esclude le inserzioni e le pagine prodotto già mostrate. Se un venditore è già comparso, Claude confronta i prodotti e scarta quelli uguali. Una keyword ripetuta fa scorrere più risultati. Per ripartire da zero, sposta altrove i vecchi report `.json`.

## Limiti

- **Commenti:** la Ad Library non li mostra. Il report indica sempre `da_verificare_commenti` con il link all'inserzione: la soglia `min_comments` va controllata a mano.
- **Inserzione più vecchia:** è la più vecchia tra quelle caricate. Per inserzionisti con molte inserzioni la data reale può essere precedente.
- **Selezione:** la classificazione è un giudizio di Claude su ciò che è visibile. La dimensione dello store è una stima. La Ad Library non fornisce vendite né, per la maggior parte delle inserzioni, dati sulla spesa.
- **Età:** riguarda l'inserzionista, non il singolo prodotto, che può essere più recente.
- **Landing:** si legge solo la parte alta. Se il sito blocca l'accesso o mostra il prezzo più in basso, un'offerta valida può essere scartata. Prezzi e valuta possono cambiare in base al paese da cui ti colleghi.
- **Risultati:** possono essere meno di 5 se pochi prodotti superano i controlli.
- **Pagina di Meta:** se cambia struttura, lo script può richiedere un aggiornamento.

## Pause e blocchi

Lo script usa un solo browser e una sola tab, con pause casuali. Una raccolta con 15 candidati richiede di solito 5-12 minuti, oppure 25-35 con `playwright`. Le pause riducono il carico, ma non garantiscono di evitare blocchi.

Se compare un captcha, un blocco temporaneo o un rate limit, lo script salva i risultati parziali e si ferma. Non tenta di aggirarlo: aspetta alcune ore prima di riprovare e non abbassare le pause.

Con un HTTP 403, un captcha o una pagina di blocco, il file `-raw.json` riporta `status: "blocked_403"`, il motivo in `stop_reason` e la pagina rifiutata in `attempted_url`. I rate limit (HTTP 429) restano `interrotto_blocco`.

I termini di Meta limitano la raccolta automatica di dati senza autorizzazione. Verifica i [termini](https://www.facebook.com/terms.php) prima dell'uso, che resta sotto la tua responsabilità. Usa i risultati come ricerca di mercato: non copiare testi, immagini o marchi altrui.

## Disinstallazione

```bash
rm -rf ~/.claude/skills/ad-library-scout
rm -rf ~/.config/ad-library-scout          # config
rm -rf ~/.local/share/ad-library-scout     # report e profili del browser
```

## Licenza

[MIT](LICENSE)
