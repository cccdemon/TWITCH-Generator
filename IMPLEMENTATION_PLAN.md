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
| ☐ | Qwen3-VL-4B über llama.cpp (mmproj) an echten Kandidatenbildern | erst in Phase 5 nötig |

## Phase 2: Audio-first-MVP

Ziel: Aus einem Video entsteht `highlights.json` im Format der Spezifikation, das Total wird
von der Anwendung berechnet, Clips werden geschnitten. Nur Sprache, Akustik wie heute
(Lautheit).

| | Schritt | Dateien |
|---|---|---|
| ✅ | Wort-Zeitstempel im Transkript | `src/transcribe.py`, `src/models.py` |
| ✅ | Bewertungskern 0..100, Renormierung, Highlight-Format, Auswahl | `src/scoring.py` |
| ✅ | Konfigurationsschichten (`config/*.yaml`, UI-Override) | `src/config.py` |
| ☐ | VAD in der Anwendung (Silero, `onnxruntime`), Sprachblöcke einzeln an Whisper, Versatz addieren | `src/vad.py`, `src/transcribe.py` |
| ☐ | Whisper-Server auf Large V3 Q8_0 umstellen (Compose, Entrypoint baut Q8_0) | `deploy/local/` |
| ☐ | Provider `llamacpp` in `llm.py` (Router-Modus, `json_schema`) | `src/llm.py` |
| ☐ | Analyse in Fenstern 180 s / 60 s mit Kategorie-Scores, Pydantic-Prüfung, Verwerfen fremder Zeitstempel | `src/analyze.py` |
| ☐ | Kandidaten zusammenführen (überlappende Fenster), Mindestlänge | `src/select.py` |
| ☐ | Refine vergibt die endgültigen Kategorie-Scores auf gemeinsamer Skala | `src/refine.py` |
| ☐ | Grenzen an Wortkanten statt Segmentkanten, Vor-/Nachlauf, 15 bis 180 s | `src/refine.py` |
| ☐ | `highlights.json` schreiben, `moments.json` daraus ableiten (Post-Panel bleibt lauffähig) | `src/main.py` |
| ☐ | Eingabe: Upload und lokale Datei neben Twitch | `src/ingest.py`, `src/web.py` |
| ☐ | Einzelstufen aufrufbar: `python -m src.main stage <name>` | `src/main.py` |
| ☐ | Messlauf: 3 VODs, Ergebnis gegen heutige Pipeline legen | `docs/` |

Abnahme: Ein 3-Stunden-VOD läuft ohne Cloud durch; jedes Total in `highlights.json` lässt
sich aus den gespeicherten Teil-Scores und Gewichten nachrechnen; ein Abbruch nach der
Transkription setzt bei der Analyse fort.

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
| ☐ | GPU Resource Manager: Phasen, Entladen, VRAM-Spitze je Stufe, OOM-Behandlung, CPU-Fallback |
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
