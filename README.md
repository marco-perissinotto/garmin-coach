# garmin-coach

Un coach sportivo personale basato su Claude, che conosce i tuoi dati Garmin senza che tu debba incollare
screenshot.

`garmin-coach` è un programma che gira **solo sul tuo computer**. Scarica i tuoi dati da Garmin Connect
(attività, sonno, HRV, frequenza cardiaca, Body Battery, stress, peso, zone cardiache), li tiene in una cache
locale e li mette a disposizione di Claude Desktop e Claude Code tramite un server MCP. Tu chiedi a Claude
"come mi alleno oggi?" e Claude risponde conoscendo la notte appena passata, le ultime settimane di carico, la tua
storia atletica e le regole di coaching che avete concordato.

## Come funziona

```
 Claude Desktop / Claude Code ──► server MCP (garmin-coach mcp) ──┐
 riga di comando (garmin-coach context ...) ──────────────────────┤
                                                                  ▼
                                                      "i dati sono abbastanza freschi?"
                                                         │ no                 │ sì
                                                         ▼                    │
 Garmin Connect  ◄── sola lettura ──  sincronizzazione ──► cache SQLite ◄──────┘
                                                                  │
                                                                  ▼
                                                    metriche + "context pack" per il coach
```

Tre idee alla base:

1. **La cache si aggiorna da sola, quando serve.** Non c'è nessun programma in esecuzione in background, nessuna
   pianificazione da installare. Ogni volta che Claude chiede un dato, il programma controlla quanto è vecchia la
   cache e, se ha superato la sua scadenza, la aggiorna prima di rispondere. Al primo avvio su un computer vuoto il
   caricamento dello storico parte da solo.
2. **I dati restano tuoi.** Tutto vive in cartelle locali non sincronizzate con OneDrive o iCloud. Il programma fa
   solo letture verso Garmin, mai scritture. Nessun servizio esterno, nessuna telemetria.
3. **Il coach è Claude, non il programma.** Il programma prepara i numeri in modo deterministico; l'interpretazione e
   i consigli li dà Claude, che riceve anche la tua storia (`history.md`) e le regole concordate (`coach-notes.md`).

## Stato del progetto

| Fase | Contenuto | Stato |
|---|---|---|
| 0 | Sicurezza, struttura del progetto, comando `doctor` | fatta |
| 1 | Sincronizzazione, cache, caricamento dello storico, aggiornamento su richiesta, lavori in background | fatta |
| 2 | Metriche (carico, forma, prontezza) e "context pack" per il coach | fatta |
| 3 | Server MCP completo (tool, risorse, prompt), integrazione con Claude Desktop e Claude Code | fatta |
| 4 | Secondo computer (Mac): profilo in una cartella condivisa, avviso di scadenza della chiave | fatta, prova sul Mac in corso |
| 5a | File FIT: giri, ripetute, tempo nelle zone, dinamiche di corsa e pedalata, deriva cardiaca ([docs/FIT.md](docs/FIT.md)) | fatta, verifiche dal vivo in corso |
| 6 | Dashboard locale: una pagina con forma, obiettivo, discipline, salute e cosa cambiare ([docs/DASHBOARD.md](docs/DASHBOARD.md)) | fatta |
| 7 | Peso e composizione corporea: registro delle pesate in un file del profilo, metriche e pack, registrazione dalla chat, scheda nella dashboard ([docs/BODY.md](docs/BODY.md)) | fatta, prove dal vivo sul Mac in corso; export FIT verso Garmin Connect rimandato (D-103) |
| 5 | Opzionale: idratazione e SpO2 nei pack. Scartati: nutrizione, flusso per ChatGPT, tunnel per usare il coach dal browser (D-092) | da fare |

Il piano completo è in [docs/PLAN.md](docs/PLAN.md); le decisioni prese durante l'implementazione, con le
motivazioni, in [docs/DECISIONS.md](docs/DECISIONS.md).

## Requisiti

- Un account Garmin Connect con una **chiave Personal API** (Garmin Connect → Impostazioni → Personal API). La chiave
  è di sola lettura e dura fino a un anno.
- Python 3.12 o superiore e [uv](https://docs.astral.sh/uv/).
- Windows 11 o macOS. Claude Desktop o Claude Code per usare il coach.

## Installazione

```sh
# 1. clona il repo in una cartella NON sincronizzata con OneDrive/iCloud (niente Desktop o Documenti sincronizzati)
git clone <url-del-repo> garmin-coach
cd garmin-coach
git config core.hooksPath .githooks      # blocca i commit che contengono una chiave o un token

# 2. installa le dipendenze
uv sync

# 3. salva la chiave Personal API nel file previsto dal client ufficiale Garmin
#    Windows: %USERPROFILE%\.config\garmin\connect-personal-api-key
#    macOS:   ~/.config/garmin/connect-personal-api-key   (poi: chmod 600 su quel file)

# 4. verifica
uv run garmin-coach doctor
```

`doctor` controlla la chiave, prova lo scambio del token con Garmin, apre il database, verifica i file personali e
stampa il comando successivo da lanciare (per esempio quello per collegare Claude Desktop, se lo trova installato).

## Collegare Claude

| Dove | Come |
|---|---|
| Claude Desktop | `uv run garmin-coach install claude-desktop`, poi chiudi Claude Desktop del tutto (anche dall'icona nell'area di notifica) e riaprilo. Il comando aggiunge la voce `garmin-coach` a `claude_desktop_config.json` con percorsi assoluti, lascia intatte le altre voci e salva una copia `.bak`. Con `--dry-run` mostra solo cosa scriverebbe. Funziona anche con la versione di Claude Desktop installata dal Microsoft Store e su macOS. Claude Desktop non ha il comando `/coach`: le stesse regole (stato di coaching, analisi FIT, cosa registrare) le legge da sé con `get_context_pack("instructions")`, oppure le metti come istruzioni di un Project (riga sotto). In Claude Desktop i prompt del server (check-in, revisione, piano...) sono nel menu «+» della chat |
| Claude Code, in questa cartella | Niente da fare: il file `.mcp.json` del repo registra il server (Claude Code chiede conferma la prima volta). Il comando `/coach` fa il check-in del giorno; `/coach week` la revisione della settimana, `/coach plan` il piano dei prossimi 7 giorni, `/coach status` lo stato dei dati, `/coach weigh` registra le pesate |
| Claude Code, in qualsiasi cartella | `uv run garmin-coach install claude-code --scope user` |
| Project di Claude (consigliato con Claude Desktop) | Crea un Project "Garmin coach" e incolla come istruzioni il testo di `garmin-coach context show instructions --offline` (su macOS: `... \| pbcopy` lo copia negli appunti). Sono le stesse regole della skill `/coach`, nella lingua del profilo; non contengono dati personali, tutto il resto arriva dal server MCP. Dopo un aggiornamento del programma che cambia le regole, incollale di nuovo |

Al primo avvio su una cache vuota il server fa partire da solo il caricamento dello storico; nel frattempo puoi
chiedere a Claude "i miei dati sono caricati?" e ti risponde con l'avanzamento.

Cosa trova Claude nel server:

- **Strumenti:** `get_daily_brief`, `get_athlete_profile`, `get_events`, `get_context_pack`, `get_range_summary`,
  `get_training_load`, `list_activities`, `get_activity`, `get_sleep`, `get_hrv`, `get_body_battery`,
  `get_heart_rate`, `get_weight`, `get_hr_zones`, `get_sync_status`, `refresh` ("ho appena sincronizzato
  l'orologio"), `cancel_job`, `append_coach_note`, che aggiunge una regola concordata a `coach-notes.md`,
  `log_weigh_ins`, che registra le pesate lette dalla bilancia o dettate dall'atleta, e
  `get_coaching_state` / `update_coaching_state`, che leggono e aggiornano per sezioni `coaching-state.yaml`.
  `append_coach_note`, `log_weigh_ins` e `update_coaching_state` sono gli unici che scrivono, e solo nei tuoi file
  locali: nessuno scrive verso Garmin. Ogni risposta con dati Garmin contiene un oggetto `freshness` con l'età dei
  dati.
- **Prompt:** `daily_checkin`, `weekly_review`, `plan_week`, `race_readiness`, `explain_metric`. Ognuno include già i
  pack che servono.
- **Risorse:** i pack (`garmin-coach://context/daily-brief`, `last-7d`, `last-28d`, `athlete`, `events`), la storia,
  le regole e lo stato di coaching (`garmin-coach://knowledge/history`, `.../coach-notes`, `.../coaching-state`), il
  registro delle pesate (`.../body-log`) e lo stato della cache (`garmin-coach://status`).
- **Peso:** `get_weight` e il brief leggono il peso da una fonte sola: il registro delle pesate (`body-log.csv`, vedi
  [docs/BODY.md](docs/BODY.md)) se ha almeno una riga valida, altrimenti le pesate di Garmin, altrimenti il peso scritto in
  `athlete.yaml`. Dal registro non parte nessuna chiamata a Garmin.

## Dove stanno i dati

| Cosa | Windows | macOS |
|---|---|---|
| Chiave API e token | `%USERPROFILE%\.config\garmin\` | `~/.config/garmin/` |
| Cache, log, configurazione personale | `%LOCALAPPDATA%\garmin-coach\` | `~/Library/Application Support/garmin-coach/` |

La variabile d'ambiente `GARMIN_COACH_HOME` sposta la cartella dati dove preferisci. Nessuno di questi percorsi è
sincronizzato dal cloud, e niente di tutto questo finisce nel repo. L'unica eccezione, se la vuoi, sono i tuoi file
personali: vedi [Usare due computer](#usare-due-computer).

I file FIT originali delle attività stanno in `<dati>/fit/` (uno zip per attività, da pochi kB a circa 1 MB): per un
archivio di circa 1 300 attività contate 0,3–1 GB. Servono a ricalcolare le analisi senza riscaricare nulla se il
programma migliora; `status` e `doctor` mostrano quanto spazio occupano. Se preferite non tenerli, in `settings.yaml`:

```yaml
fit:
  keep_files: false        # tiene solo i riepiloghi nel database
  skip_types: [walking]    # tipi di attività di cui non scaricare il FIT
  # download: false        # nessun file FIT
```

## I tuoi file personali

Vanno nella cartella `<dati>/config/`. I modelli sono in [config/](config/):

| File | Contenuto |
|---|---|
| `athlete.yaml` | Profilo: età, altezza, peso, sport, FC massima, soglia, FTP, vincoli, disponibilità settimanale |
| `events.yaml` | Le gare in programma: data, sport, distanza, obiettivo, priorità |
| `history.md` | La storia atletica che Garmin non può sapere: infortuni, cosa ha funzionato, gare passate |
| `coach-notes.md` | Le regole di coaching concordate, una riga per regola con la data |
| `coaching-state.yaml` | Opzionale, lo scrive il coach: lo stato attuale (sintomi riferiti, piano dei prossimi giorni con le condizioni che lo cambiano, decisioni aperte e prese). Si sovrascrive, non è un diario; si può correggere a mano |
| `body-log.csv` | Opzionale: il registro delle pesate (peso, grasso, muscoli, ossa, acqua e le altre misure della bilancia), una riga per pesata. Lo riempie il coach in chat («registra la pesata»), oppure `garmin-coach body add` o `body import` (per esempio l'export di Withings); si apre e si corregge anche con un foglio di calcolo. Ogni versione scritta viene copiata in `<dati>/backups/` |
| `settings.yaml` | Opzionale: scadenze della cache, ritmo delle chiamate, giorni di storico da caricare, file FIT (blocco `fit:`, vedi [config/settings.example.yaml](config/settings.example.yaml)) |

Questa cartella è l'unica cosa da tenere allineata tra un computer e l'altro: ogni computer tiene la propria cache
e la aggiorna per conto suo.

## Usare due computer

Per avere lo stesso profilo, la stessa storia e lo stesso stato di coaching su due computer, metti i file personali
in una cartella che un client di sincronizzazione tiene allineata (Google Drive, iCloud Drive, Dropbox...). Database,
file FIT e chiave API restano su ogni computer e non vanno mai in quella cartella.

Sul primo computer, quello che ha già i file:

```sh
uv run garmin-coach profile link "G:\My Drive\garmin-coach"     # la cartella viene creata e riempita con i tuoi file
```

Sul secondo (qui un Mac), dopo aver installato il client di sincronizzazione e aspettato che la cartella sia arrivata:

```sh
git clone <url-del-repo> garmin-coach && cd garmin-coach && uv sync
# copia a mano la chiave in ~/.config/garmin/connect-personal-api-key, poi: chmod 600 su quel file
uv run garmin-coach profile link ~/Library/CloudStorage/GoogleDrive-<account>/"My Drive"/garmin-coach
uv run garmin-coach doctor
uv run garmin-coach install claude-desktop                      # poi chiudi e riapri Claude Desktop
```

Il nome della cartella di Drive sul Mac può essere tradotto (per esempio `Il mio Drive`): controlla nel Finder.
Al primo avvio il secondo computer carica da solo lo storico da Garmin; i file FIT del passato si caricano con
`garmin-coach fit backfill`.

Cosa sapere:

- Imposta la cartella come **disponibile offline** nel client di sincronizzazione. Se la cartella non c'è (client
  spento, file solo online senza rete) il coach lo dice e non scrive nulla: non parte con un profilo vuoto.
- Prima di cambiare computer lascia al client il tempo di sincronizzare. Se due computer scrivono lo stesso file
  prima che la sincronizzazione sia finita, il client ne tiene due copie (per esempio `coaching-state (1).yaml`):
  `doctor`, `status` e il brief lo segnalano; tieni la versione giusta e cancella l'altra.
- I file che avevi in `<dati>/config/` restano dove sono come copia di sicurezza e non vengono più letti.
  `garmin-coach profile show` dice quale cartella è in uso; `garmin-coach profile unlink` torna ai file locali,
  riportandoci prima quelli condivisi.
- Dopo `profile link` riavvia Claude: il server MCP legge la posizione della cartella all'avvio.
- Nel browser (claude.ai) il coach non funziona: lì Claude raggiunge solo server remoti, non quello sul tuo computer.
  Usa l'app Claude Desktop o Claude Code.

## Peso e composizione

Il peso e la composizione corporea (grasso, muscoli, ossa, acqua) stanno in `body-log.csv`, una riga per pesata, nella
cartella dei file personali: con `profile link` li trovi su entrambi i computer. garmin-coach non contatta mai
Withings e non scrive su Garmin: il registro si riempie in uno di questi modi.

| Come | Cosa fare |
|---|---|
| In chat, dettando | «Stamattina 70,4 kg, grasso 15,5%»: il coach registra la pesata (strumento `log_weigh_ins`) e conferma in una riga |
| In chat, dal sito Withings | In un Claude che ha un browser e la tua sessione Withings aperta (per esempio sul Mac): `/coach weigh` in Claude Code, «registra la pesata» in Claude Desktop. Il coach legge sul sito le pesate successive all'ultima registrata e le scrive nel registro; lo fa anche dopo `/coach sync` |
| Dal terminale | `garmin-coach body add 2026-12-08 72.4 --time 07:12 --fat-pct 12.1` |
| Dall'export di Withings | Scarica i tuoi dati dal sito Withings (è gratuito) e lancia `garmin-coach body import weight.csv`; con `--dry-run` vedi prima cosa cambierebbe |

- **La prima pesata.** Se finora il peso viene da Garmin, prima di registrare la prima pesata esegui
  `garmin-coach body import --from-garmin` (copia nel registro le pesate di Garmin): altrimenti tutte le tendenze
  ripartono da quella sola riga.
- **Ripetere è sicuro.** Una pesata già presente resta com'è; una che completa o corregge quella registrata la
  aggiorna, e il coach ti dice quale valore ha sostituito. Se anche una sola pesata di un gruppo non è valida (un
  peso fuori dai limiti, una data futura) non viene scritto nulla e il coach rilegge i numeri.
- **Ricostruire il registro e tornare indietro.** Ogni scrittura salva prima una copia di sicurezza in
  `<dati>/backups/` (in locale, mai nella cartella condivisa): restano le ultime 20 (`body.backups`), più l'ultima di
  ciascuno dei 30 giorni precedenti. `garmin-coach body restore` senza nome rimette lo stato prima dell'ultima scrittura
  (la copia più recente diversa dal registro attuale) e, se serve, un secondo `restore` annulla il primo; `restore --list`
  elenca le copie e `restore NOME` ne rimette una precisa. Anche `body remove` e `body import` stampano il comando per
  annullarli. Se il file si perde: `restore`; oppure reimporta l'export di Withings; oppure chiedi al coach «ricarica
  tutte le pesate» e le rilegge dal sito. Il coach non esegue mai `body remove` né `body restore`: se una registrazione
  non fa quello che ti aspettavi, ti dice cosa ha scritto e che `restore` rimette a posto il registro.
- **Importare una copia del registro** (una copia di conflitto del sincronizzatore, una copia di sicurezza, il file
  dell'altro computer): `garmin-coach body import "body-log (1).csv"` aggiunge le pesate che mancano e completa i valori
  vuoti, ma non tocca quelli già presenti: dove il file dice un'altra cosa lo elenca e tiene il registro com'è, così
  una correzione fatta dopo non viene cancellata. Con `--overwrite` si applicano invece i valori del file (non vale per
  l'export di Withings né per `--from-garmin`). Se hai tolto apposta una pesata, importando una copia vecchia
  ricompare: l'output lo ricorda.
- **Correggere.** Un numero letto da una pagina può essere sbagliato: il file si apre e si corregge con un editor o
  un foglio di calcolo, e `garmin-coach body remove DATA [ORA]` toglie una pesata. Le pesate lontane più del 3% dalla
  mediana recente restano nel registro ma sono escluse dalle medie e segnalate nel brief.
- **Note.** Ogni pesata può avere una nota di 120 caratteri al massimo, per quello che quel giorno era diverso dal
  solito: «pizza ieri sera», «vestito», «prima del bagno», «dopo il volo». Basta dirlo mentre registri la pesata, o
  dopo («la pesata di stamattina era dopo una cena salata»); vale per le pesate del registro, non per quelle
  lette da Garmin. Se la pesata di stamattina è insolitamente lontana
  da quelle delle ultime mattine (almeno l'1,2% del peso, e più delle tue oscillazioni abituali) e non ha una nota,
  il brief lo segnala e il coach ti chiede cosa c'era di diverso, una volta nella conversazione; se non lo sai, non
  insiste. Le tue condizioni abituali (mattino, dopo il bagno, senza vestiti) si dicono al coach una volta e restano
  tra le sue note. Una nota spiega una pesata e non la toglie dalle medie: per quello ci sono la tendenza, che
  smorza le oscillazioni di un giorno, e l'esclusione automatica oltre il 3%.
- **Dove si vede.** Nel brief del giorno (ultima pesata, tendenza, medie a 7 e 28 giorni, pendenza, W/kg, confronto
  della composizione a 28 giorni dalle pesate del mattino), nel pack delle 4 settimane, nel profilo, in
  `get_weight` e nella scheda «Peso e composizione» della [dashboard](#la-dashboard). I dettagli sono in
  [docs/BODY.md](docs/BODY.md), le formule in [docs/METRICS.md](docs/METRICS.md).

## Comandi

| Comando | Cosa fa |
|---|---|
| `garmin-coach doctor [--offline]` | Verifica chiave, connessione a Garmin, database e file personali |
| `garmin-coach backfill [--days N] [--fit] [--background]` | Carica lo storico. Riprende da dove si era fermato, non scarica due volte la stessa cosa. Con `--fit`, finito lo storico, scarica anche i file FIT del passato |
| `garmin-coach fit backfill [--days N] [--background]` | Scarica e analizza i file FIT delle attività passate, dalle più recenti, a blocchi di 100 chiamate che si mettono in pausa quando Claude ha bisogno di Garmin. Si può interrompere e riprendere |
| `garmin-coach fit reparse [--all] [ID ...]` | Ricalcola le analisi FIT dagli zip salvati, senza contattare Garmin (dopo un aggiornamento del programma) |
| `garmin-coach fit show ID [--json]` | Mostra l'analisi FIT di un'attività |
| `garmin-coach sync [--tier A,B] [--force] [--background]` | Aggiorna la cache. Senza `--force` rispetta le scadenze: se tutto è fresco non fa chiamate |
| `garmin-coach normalize --all` | Ricostruisce le tabelle dai dati grezzi salvati, senza contattare Garmin |
| `garmin-coach status [--watch] [--json]` | Età della cache per livello, storico caricato?, lavoro in corso con avanzamento e stima di fine, quante attività hanno il FIT |
| `garmin-coach jobs list \| show <id> \| cancel <id> \| prune` | Storico e controllo dei lavori di sincronizzazione |
| `garmin-coach body show \| add \| import \| remove \| restore` | Il registro delle pesate (`body-log.csv`): mostrarlo, aggiungere una pesata, importare un file (l'export di Withings `weight.csv`, una copia del registro, che per default aggiunge e completa senza sovrascrivere, oppure `--from-garmin` per le pesate già nella cache), togliere una pesata (`remove DATA [ORA] [--all]`), rimettere una copia di sicurezza (`restore` annulla l'ultima scrittura). Ripetere un import non crea doppioni; `--dry-run` mostra cosa cambierebbe |
| `garmin-coach profile show \| link <cartella> \| unlink` | Dove stanno i file personali; `link` li sposta in una cartella condivisa tra i tuoi computer, `unlink` torna a quelli locali ([Usare due computer](#usare-due-computer)) |
| `garmin-coach context show [daily\|weekly\|events\|athlete\|recent\|instructions] [--offline]` | Stampa un pack pronto da incollare in una chat; senza `--offline` aggiorna prima i dati che servono |
| `garmin-coach context build [--offline]` | Ricalcola le metriche e riscrive tutti i pack in `<dati>/context/` |
| `garmin-coach context export --zip [--offline]` | Aggiorna tutto e impacchetta i pack in uno zip (per esempio per caricarli a mano in un'altra chat) |
| `garmin-coach dashboard [--open] [--refresh]` | Rigenera la dashboard dalla cache e, con `--open`, la apre nel browser; `--refresh` aggiorna prima i dati di oggi ([La dashboard](#la-dashboard)) |
| `garmin-coach mcp [--http --port 8765]` | Avvia il server MCP per Claude. Se la cache è vuota, fa partire da solo il caricamento dello storico. `--http` lo espone solo su `127.0.0.1` con un token casuale stampato all'avvio |
| `garmin-coach install claude-desktop \| claude-code [--dry-run]` | Registra il server in Claude Desktop o in Claude Code |

Codici di uscita di `backfill`, `fit backfill` e `sync`: 0 completato, 2 parziale (riprende al prossimo avvio), 1 fallito.

## La dashboard

Una pagina sola, nel browser, che legge la tua forma e ti dice cosa sta cambiando: dove vai forte, dove stai calando,
su cosa concentrarti verso la gara obiettivo, cosa tenere d'occhio, e qualche regolarità che emerge dalla tua storia
(per esempio quanto ti costa un giorno duro in HRV). Ogni frase cita i numeri e quante sedute o notti li sostengono.
Sotto ci sono i grafici: la forma verso la gara confrontata con le stagioni passate, carico e freschezza, ore e
intensità per settimana, l'efficienza di corsa, bici e nuoto, HRV, FC a riposo e sonno, il piano concordato e le
ultime attività.

Se registri le pesate ([Peso e composizione](#peso-e-composizione)), in «Salute e recupero» c'è la scheda «Peso e
composizione»: la pesata di ogni giorno con la linea di tendenza, le medie a 28 giorni di grasso e muscoli dalle pesate del
mattino, e una tabella che confronta oggi con 28 giorni, 90 giorni e un anno fa (peso, composizione e watt per chilo
calcolati con l'FTP di oggi). Tra le frasi compaiono anche quelle sul peso: un calo troppo rapido, un calo in cui se
ne va massa magra, una pesata vecchia a ridosso della gara, più watt per chilo, meno grasso a massa magra stabile.
Una pesata appena registrata compare quando la pagina viene rigenerata.

- Dalla chat: `/coach dashboard` in Claude Code, oppure «aprimi la dashboard» in Claude Desktop. Il coach la
  rigenera, la apre e ne commenta i punti principali.
- Dal terminale: `garmin-coach dashboard --open`.
- Si aggiorna da sola dopo ogni sincronizzazione, una volta creata la prima volta (`dashboard.auto_update` in
  `settings.yaml`).
- Il pulsante «Chiedi al coach» accanto a ogni frase e a ogni attività copia una domanda da incollare nella chat.

Il file è `<dati>/dashboard/index.html`: resta su questo computer come la cache, non va nella cartella condivisa e si
apre anche senza connessione. Come sono calcolati i numeri: [docs/DASHBOARD.md](docs/DASHBOARD.md).

## Cosa legge il coach

Dopo ogni sincronizzazione il programma ricalcola le metriche e scrive in `<dati>/context/` dei "context pack" in
Markdown (più `context.json` con gli stessi dati strutturati):

| Pack | Contenuto |
|---|---|
| `daily-brief.md` | Oggi: segnali di attenzione, stato di coaching (sintomi riferiti, piano concordato, decisioni aperte, con la data dell'ultimo aggiornamento; segnalato da confermare se ha più di 7 giorni), prontezza (euristica) con motivazioni, sonno, HRV, FC a riposo, Body Battery, attività di oggi e ieri, carico (ATL/CTL/TSB/ACWR), peso e composizione corporea (ultima pesata, tendenza, confronto a 28 giorni), prossime gare |
| `athlete.md` | Profilo, soglie e zone, disponibilità, vincoli, più `history.md` e `coach-notes.md` per intero |
| `events.md` | Gare in programma con giorni mancanti e fase di preparazione |
| `last-7d.md`, `last-28d.md` | Tabelle giorno per giorno, settimane per sport, tempo in zona, indicatori di efficienza, potenze di picco, peso |
| `activities-recent.md` | Le ultime attività con i numeri principali |
| `coach-instructions.md` | Le regole di coaching complete (circa 2 700 token), senza dati personali, da usare come istruzioni di un Project di Claude |

Le formule e i loro limiti sono in [docs/METRICS.md](docs/METRICS.md). Il VO2max non è disponibile con la Personal
API: al suo posto ci sono indicatori di efficienza (metri per battito in corsa, watt per battito in bici).

Per la singola seduta il coach legge anche il file FIT originale (tool `get_activity`, sezione `fit`): tempo nelle
zone di frequenza cardiaca e di potenza, i giri e le ripetute con il calo dalla prima all'ultima, le dinamiche di
corsa (cadenza, contatto col suolo, oscillazione) e di pedalata (bilanciamento sinistra/destra), la deriva cardiaca
(disaccoppiamento potenza o passo / frequenza cardiaca) e, su richiesta, l'andamento della seduta. Il FIT delle
attività nuove si scarica da solo; per quelle passate c'è `fit backfill` (oppure chiedere a Claude `/coach fit`). Lo
schema completo è in [docs/FIT.md](docs/FIT.md). I pack Markdown non usano ancora i dati FIT.

## Come si aggiorna la cache

I dati sono divisi in livelli, ognuno con la propria scadenza. Una richiesta aggiorna solo i livelli di cui ha
bisogno:

| Livello | Dati | Scadenza | Modo |
|---|---|---|---|
| A | Elenco attività, dettaglio delle attività recenti | 60 min | immediato, prima di rispondere |
| B | Oggi e ieri: riepilogo, sonno, HRV, frequenza cardiaca, Body Battery | 60 min | immediato |
| C | Ultimi 7 giorni di tutte le serie giornaliere (riallineamento) | 24 h | in background |
| D | Dati giornalieri opzionali (SpO2, nutrizione) | 24 h | in background |
| E | Profilo, zone cardiache, fitness age, obiettivo peso | 7 giorni | in background |
| H | Storico completo | una volta | automatico al primo avvio |
| F | File FIT delle attività | una volta per attività | dopo il livello A per le attività nuove; il passato con `fit backfill` |

Protezioni verso Garmin: pausa minima tra le chiamate, nuovi tentativi con attesa crescente su errori temporanei,
e un interruttore che sospende le chiamate per un po' se Garmin segnala troppe richieste. In quel caso Claude riceve
i dati in cache con l'avviso che potrebbero non essere aggiornati.

## Sicurezza

- La chiave API non viene mai stampata, registrata nei log o salvata nel repo. I log mascherano automaticamente
  chiavi e token.
- Il programma usa il client Python ufficiale di Garmin per l'autenticazione e fa solo richieste di lettura.
- Il server MCP comunica solo con il processo di Claude sulla stessa macchina (stdio); non apre porte di rete.
  L'opzione `--http` ascolta solo su `127.0.0.1` e richiede un token casuale generato a ogni avvio.
- Le configurazioni generate per Claude contengono solo il percorso di `uv` e del repo: nessuna chiave.
- Se usi una cartella condivisa per i file personali, lì finiscono dati di salute (sintomi, infortuni, peso e composizione corporea): usa un account
  personale, non uno aziendale. La chiave API, il database e i file FIT non ci vanno mai. Il registro delle pesate
  (`body-log.csv`) ci va con il resto dei file personali: peso e composizione corporea sono dati di salute; le sue
  copie di sicurezza restano invece su ogni computer.
- Il gancio pre-commit e un test rifiutano qualsiasi file che contenga una stringa simile a una chiave o a un token.

## Sviluppo

```sh
uv run pytest                                            # test offline: nessuna chiamata a Garmin
GARMIN_COACH_LIVE=1 uv run pytest tests/test_live.py     # unico test dal vivo (3 chiamate)
uv run ruff check src tests && uv run mypy               # stile e tipi
```

Per contribuire: [CONTRIBUTING.md](CONTRIBUTING.md); per segnalare un problema di sicurezza: [SECURITY.md](SECURITY.md).

Il progetto è a uso personale: la Personal API di Garmin è pensata per un solo utente e non per applicazioni
multiutente.
