# Umsetzungsplan: AI Highlight Engine in ClipBox

Stand: 2026-11-30. Zielbild: [ARCHITECTURE.md](ARCHITECTURE.md). Messwerte:
[MODEL_COMPATIBILITY.md](MODEL_COMPATIBILITY.md).

Leitlinien:

- ClipBox bleibt während des Umbaus benutzbar. Jede Phase endet mit einem lauffähigen Stand
  auf der Box; neues Verhalten liegt hinter Konfiguration, bis es gemessen besser ist.
- Die Cloud-Variante (`config.yaml`, Provider `anthropic`) wird nicht verändert.
- Reihenfolge nach Nutzen für die sprachliche Erkennung, nicht nach Sichtbarkeit.
- Jede Stufe bekommt Tests ohne GPU (reine Logik, aufgezeichnete Modellantworten als
  Test-Doubles) und einen Messlauf auf der Box mit echtem Video.

Legende: ✅ erledigt · ▶ in Arbeit · ☐ offen · ⚠ braucht Entscheidung

## Phase 1: Technische Validierung

| | Schritt | Ergebnis |
|---|---|---|
| ✅ | Modelle laut Spezifikation an offiziellen Quellen prüfen | MODEL_COMPATIBILITY.md, Abschnitt 1 |
| ✅ | Modelle laden, Prüfsummen prüfen | `config/models.yaml`, `scripts/download-models.sh` |
| ✅ | llama.cpp Vulkan und ROCm, Ollama messen | MODEL_COMPATIBILITY.md, Abschnitt 2 |
| ✅ | whisper.cpp: Large V3 F16 / Q8_0 / Turbo, VAD, Wort-Zeitstempel | Abschnitt 3 |
| ✅ | CPU-Akustik unter Python 3.12: YAMNet, Silero, openSMILE | Abschnitt 4 |
| ✅ | VA-API-Encoding H.264 / H.265 / AV1 | Abschnitt 5 |
| ✅ | Hardware-Prüfskript | `scripts/check-hardware.sh` |
| ✅ | Qwen3-VL-4B über llama.cpp (mmproj), Router-Modus mit Modelltausch | Abschnitt 2 |

## Phase 2: Audio-first-MVP

Ziel: Aus einem Video entsteht `highlights.json` im Format der Spezifikation, das Total wird
von der Anwendung berechnet, Clips werden geschnitten. Nur Sprache, Akustik wie heute
(Lautheit). Die neue Strecke liegt hinter `pipeline.mode: engine`; Standard im Code ist
`legacy`. ClipBox lief am 2026-11-30 kurz auf `engine` mit `llamacpp` und steht nach dem
zweiten Messlauf (siehe unten) wieder auf `legacy` mit `ollama`.

| | Schritt | Dateien |
|---|---|---|
| ✅ | Wort-Zeitstempel im Transkript | `src/transcribe.py`, `src/models.py` |
| ✅ | Bewertungskern 0..100, Renormierung, Highlight-Format, Auswahl | `src/scoring.py` |
| ✅ | Konfigurationsschichten (`config/*.yaml`, UI-Override) | `src/config.py` |
| ✅ | VAD in der Anwendung (Silero aus faster-whisper, ohne PyTorch), Sprachblöcke einzeln an Whisper | `src/vad.py`, `src/transcribe.py` |
| ✅ | Whisper-Server auf Large V3 Q8_0, Entrypoint baut die Datei | `deploy/local/` |
| ✅ | Provider `llamacpp` (Router-Modus, `json_schema`, fester Seed), Dienst `llama` | `src/llm.py`, `deploy/local/llama/` |
| ✅ | Analyse in Fenstern 180 s / 60 s mit Kategorie-Scores, Pydantic-Prüfung, Verwerfen fremder Zeitstempel, Cache je Fenster | `src/semantic.py` |
| ✅ | Kandidaten zusammenführen, globale Bewertung auf gemeinsamer Skala, Grenzen an Satzkanten | `src/semantic.py` |
| ✅ | `highlights.json` schreiben, `moments.json` daraus ableiten (Clips-Seite und Post-Panel laufen weiter) | `src/semantic.py`, `src/main.py` |
| ✅ | Erster voller Lauf auf der Box (3-h-VOD) | siehe unten |
| ✅ | Grenzen an Wortkanten, Vor-/Nachlauf aus `clips.pre_roll/post_roll` (endet an der Nachbar-Sprache; alte Polsterung `clip.pad_*` entfällt für diese Clips) | `src/semantic.py`, `src/clip.py` |
| ✅ | Eingabe: Upload (Startseite, `PUT /api/upload`) und lokale Datei neben Twitch; ohne Chat-Signal | `src/ingest.py`, `src/web.py` |
| ✅ | Einzelstufen: `python -m src.main stage transcribe\|analyze\|rate\|score\|cut --vod <id>`; `score` rechnet ohne Modell neu | `src/main.py` |
| ⚠ | `engine` + `llamacpp` als Standard für ClipBox: eingeschaltet und nach dem zweiten Messlauf zurückgenommen | `deploy/local/config.yaml` |
| ☐ | Vorauswahl je Kategorie getrennt, Anzahl der Kandidaten nach Videolänge | `src/semantic.py` |
| ☐ | Bewertung in mehreren Durchgängen statt einem Aufruf über alle Kandidaten | `src/semantic.py` |
| ☐ | Chat- und Lautheits-Spitzen als eigene Kandidaten-Quelle; Chat-Gewicht > 0 für Twitch (Entscheidung 5) | `src/semantic.py`, `config/scoring.yaml` |
| ☐ | Messlauf mit mehreren VODs und Urteil über die Auswahl; danach erneut über den Standard entscheiden | `docs/` |

### Erster voller Lauf (2026-11-30, VOD 3 h 1 min, alles neu berechnet)

| Stufe | Zeit | Ergebnis |
|---|---|---|
| Transkription (VAD + Large V3 Q8_0) | 13 min 16 s (13,6× Echtzeit) | 2 585 Segmente, alle Wort-Zeitstempel innerhalb ihres Segments, keine Wiederholungsschleifen |
| Fenster-Analyse (76 Fenster) | 8 min 14 s | 186 Abschnitte, 2 verworfen |
| Zusammenführen und Bewertung | 2 min 3 s | 40 Kandidaten, 34 bewertet |
| Schnitt (Rohstücke) | 22 s | |
| **Gesamt** | **24 min 17 s** | 57 Tok/s im Mittel, VRAM nach dem Lauf frei |

Ein Abbruch nach der Analyse setzt bei der Bewertung fort (geprüft: zweiter Lauf 2 min 9 s).

Befunde zur Qualität, alle offen:

- **Die Bewertung trennt schlecht.** Erster Lauf: 31 von 34 Kandidaten bekamen 80 oder 90
  und lagen damit über dem Mindest-Score von 70. Nach schärferer Vorgabe im Prompt streuen
  die Werte zwischen 60 und 85, weiterhin in Fünferschritten. Deshalb gibt es
  `clips.max_count` (12), das die Spezifikation nicht kennt. Ob die besten zwölf wirklich
  die besten sind, hat noch niemand angesehen.
- **Schlagseite zu „education".** In einem Stream mit viel Gespräch über KI waren 11 von 12
  Highlights Erklärungen, eines Humor. Ob das den Stream trifft oder das Modell Erklärungen
  bevorzugt, ist offen.
- **Spielton wird als Sprache transkribiert.** Im ersten Lauf lag eine Stelle mit Sätzen
  einer Spielfigur ganz oben. Der Prompt weist jetzt darauf hin; sicher trennen lässt sich
  das erst mit getrennten Tonspuren oder Sprecher-Erkennung (Phase 3).
- **Transkription langsamer als gemessen.** 13,6× statt 31× Echtzeit aus dem Einzeltest,
  weil jeder Sprachblock ein eigener Aufruf ist. Für 3 Stunden sind das 13 Minuten.
- **Fensterweise Scores unbrauchbar als Rangfolge.** Bestätigt: nach dem Zusammenführen
  lagen alle 40 Kandidaten zwischen 75 und 95.

### Zweiter Messlauf (2026-11-30, Gaming-VOD 11 h 50 min, VOD 2943166143)

1 h 20 min gesamt, 352 Fenster, 355 Modell-Aufrufe. 596 Abschnitte → 40 Kandidaten → 38
bewertet → 8 Highlights, alle „education" (Lore, Spielmechanik, Gespräch über Star Citizen).

Die alte Strecke hatte für dasselbe VOD 6 Momente gewählt (Tode, Angriffe, ein Zitat). Keiner
davon ist unter den 8:

- drei wurden gefunden und bekamen in der Bewertung genau 70; mit dem Audio-Anteil liegt das
  Total knapp unter dem Mindest-Score;
- drei wurden im Fenster erkannt (60 bis 75), kamen aber nicht unter die 40 Kandidaten.

Ursachen:

- **Die Vorauswahl sortiert nach Fenster-Scores**, obwohl diese nicht vergleichbar sind. Von
  596 Abschnitten waren 298 Erklärung, 167 Humor, 131 Spannung; unter den 40 Kandidaten
  32 Erklärung, 5 Spannung, 3 Humor.
- **Die Grenze von 40 Kandidaten ist fest**, unabhängig von der Videolänge.
- **Die Bewertung trennt nicht:** 25 von 38 Kandidaten bekamen genau 70, Humor steht fast
  überall auf 30.
- **Spiel-Momente tragen über Reaktion und Bild**, nicht über den Satzinhalt. Die alte
  Strecke nutzt dafür Chat, Lautheit und Bild; die neue hat nur den Text und einen gedeckelten
  Lautheits-Anteil.

## Phase 3: Akustische Analyse

| | Schritt | Dateien |
|---|---|---|
| ☐ | YAMNet-Ereignisse je 0,49 s, Klassen-Zuordnung, Cache | `src/audio_events.py` |
| ☐ | Prosodie: Lautheit, Tonhöhe, Sprechtempo (aus Wörtern), Pausen (aus VAD); openSMILE eGeMAPSv02 | `src/prosody.py` |
| ☐ | Gleichzeitiges Sprechen: nur bei getrennten Tonspuren messbar; sonst als „nicht verfügbar" | `src/prosody.py` |
| ☐ | Timeline: alle Signale auf einem Raster, relativ zur Baseline | `src/timeline.py`, `src/signals.py` |
| ☐ | Audio-Score nach ARCHITECTURE 3.3, Ereignisliste je Highlight | `src/scoring.py` |
| ☐ | Mehrere Tonspuren: je Spur transkribieren, Spur = Sprecher | `src/extract.py`, `src/transcribe.py` |
| ☐ | Akustik-Hinweise im Analyse-Prompt („Lachen bei 5071 s") | `src/analyze.py` |

Abnahme: Ein Abschnitt mit lauten Spielgeräuschen ohne Sprache erhält keinen Audio-Score
über der Dynamik-Kappe; ein Abschnitt mit Lachen erhält einen sichtbar höheren.

## Phase 4: Weboberfläche

Vue nur für die neuen Ansichten (entschieden), siehe ARCHITECTURE 4.4.

| | Schritt |
|---|---|
| ☐ | SQLite (WAL): Jobs, Highlights, Bewertungen; `jobs.json` migrieren |
| ☐ | REST-API unter `/api/v1` mit OpenAPI-Dokumentation |
| ☐ | Vue 3 + TypeScript in `frontend/`, Build im Docker-Image |
| ☐ | Jobs: Upload, Import, Fortschritt, aktueller Schritt, Abbruch, Wiederaufnahme |
| ☐ | Highlight-Übersicht: Filter nach Kategorie und Score, Vorschau, Transkript |
| ☐ | Timeline mit Highlights und Signalen, Schnittpunkte ziehen |
| ☐ | Gewichte und Schwellen ändern (schreibt `config_override.json`), Total neu berechnen ohne neue Analyse |
| ☐ | Bewertung „relevant / nicht relevant", eigene Markierungen |
| ☐ | Export einzeln und gesammelt |
| ☐ | GPU- und RAM-Auslastung (Daten existieren: `sysmon.py`, `metrics.py`) |

## Phase 5: Optionale visuelle Analyse

| | Schritt |
|---|---|
| ☐ | Qwen3-VL-4B über den gewählten LLM-Provider, Bilder nur an Kandidaten (vorhanden: `vision.mode: candidates`) |
| ☐ | Bis zu 1 Bild/s im Kandidatenfenster, Szenenwechsel über FFmpeg `scdet` |
| ☐ | Visual-Score 0..100, `null` wenn abgeschaltet oder fehlgeschlagen |
| ☐ | Vergleich 4B gegen das heute genutzte 8B-Modell |

## Phase 6: Optimierung und Auswertung

| | Schritt |
|---|---|
| ▶ | GPU Resource Manager: Entladen zwischen und nach den Stufen ist da (`llm.unload`, `--models-max 1`); offen: VRAM-Spitze je Stufe, OOM-Behandlung, CPU-Fallback |
| ☐ | Auswertung: Precision, Recall, F1, Precision@K, zeitliche Überlappung (IoU) gegen manuelle Markierungen |
| ☐ | Messwerte je Lauf: Minuten pro Videostunde, maximaler VRAM und RAM |
| ☐ | Export: H.265, 16:9, 1:1, Original, VTT, JSON-Metadaten, VA-API |
| ☐ | Basis-Image mit Python 3.12 und aktuellem Mesa |
| ☐ | `scripts/benchmark.sh` aus den Messläufen der Phase 1 |
| ☐ | Strukturierte Logs (JSON), Log-Level, Healthchecks aller Dienste |
| ☐ | Verschieben von `src/` nach `backend/` als eigener mechanischer Schritt |
| ☐ | Speaker Diarization für gemischte Tonspuren (optional) |

## Entscheidungen

Getroffen am 2026-11-30:

| # | Frage | Entscheidung |
|---|---|---|
| 1 | LLM-Laufzeit | **llama.cpp mit Vulkan.** Ollama bleibt als zweiter Provider, bis die neue Strecke einen vollen VOD-Lauf bestanden hat. |
| 2 | openSMILE | **wird eingesetzt.** Die Nutzung ist nicht-kommerziell; damit gilt die audEERING Research License. Ändert sich das, muss die Prosodie ersetzt werden. |
| 3 | Oberfläche | **Vue für die neuen Ansichten**, bestehende Jinja-Seiten bleiben und werden nur portiert, wenn sie ohnehin angefasst werden. |
| 6 | Whisper | **Large V3 Q8_0**, lokal gebaut (97 % gleicher Text wie F16, 1,4 GB weniger VRAM). |

Offen:

| # | Frage | Empfehlung | blockiert |
|---|---|---|---|
| 4 | „Bild wertet nicht ab" einschalten? | aus, bis Phase 5 Messwerte liefert | Phase 5 |
| 5 | Chat-Signal mit Gewicht > 0 für Twitch-VODs? | nach Auswertung in Phase 6 entscheiden | nichts |
| 7 | Refine-Modell: Qwen3-14B laut Spezifikation oder weiter `gpt-oss:20b` | Qwen3-14B als Standard, Vergleich in Phase 6 | nichts |
