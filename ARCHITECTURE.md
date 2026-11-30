# Architektur: AI Highlight Engine auf Basis von ClipBox

Stand: 2026-11-30. Grundlage: Spezifikation „AI Highlight Engine" und die Entscheidung,
kein neues Projekt anzulegen, sondern das bestehende ClipBox (dieses Repo, Deployment
`deploy/local/`) auf die Spezifikation zu heben.

Dieses Dokument beschreibt das Zielbild, was davon schon existiert, und wo bewusst von der
Spezifikation abgewichen wird. Messwerte und Modellfragen stehen in
[MODEL_COMPATIBILITY.md](MODEL_COMPATIBILITY.md), die Reihenfolge der Arbeit in
[IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md).

## 1. Ausgangslage

ClipBox ist bereits eine lokale Audio-first-Pipeline ohne Cloud-Token: whisper.cpp (Vulkan)
transkribiert, ein lokales Sprachmodell sucht Kandidaten im Transkript, eine deterministische
Fusion gewichtet die Signale, ein zweiter Modelllauf wählt aus und setzt die Schnittgrenzen,
FFmpeg schneidet. Jede Stufe cacht ihr Ergebnis als JSON unter `data/<id>/` und wird beim
Wiederanlauf übersprungen.

Was der Spezifikation fehlt oder anders ist:

| Thema | Spezifikation | ClipBox heute |
|---|---|---|
| Eingabe | Upload, lokale Dateien, Twitch | nur Twitch-VODs |
| Sprachanalyse | Fenster 180 s / 60 s Überlappung, Scores je Kategorie | Fenster 600 s / 30 s, ein Score 0..1 |
| Bewertung | Sprache / Audio / Bild, 0..100, feste Formel | Chat / Audio / Text / Bild, 0..1 |
| Akustik | YAMNet-Ereignisse, Prosodie (openSMILE) | nur Lautheits-Ausbrüche (ebur128) |
| Transkript | Wort-Zeitstempel, VAD, mehrere Tonspuren | Segmente, eine Tonspur (Wörter seit heute) |
| Ausgabe | Highlight-JSON mit neun Scores, Schema-validiert | `moments.json` mit vier Teil-Scores |
| Export | H.264/H.265, 16:9, 9:16, 1:1, SRT/VTT, VA-API | H.264 (libx264), 9:16, SRT |
| GPU | zentraler Resource Manager | Ollama lädt/entlädt selbst |
| Zustand | SQLite (WAL), Redis | JSON-Dateien, ein Worker-Thread |
| Oberfläche | Vue 3 + TypeScript | Jinja2-Seiten mit Inline-JS |
| Auswertung | Precision/Recall aus manuellen Bewertungen | keine |

## 2. Zielbild der Pipeline

```text
Quelle (Twitch | Upload | lokale Datei)
   │
   ▼
ingest      ffprobe: Dauer, Tonspuren, Auflösung          → info.json
   │        Twitch: Download + make_seekable
   ▼
extract     ein FFmpeg-Lauf: 16-kHz-Mono-WAV je Tonspur,  → audio_chunks/, loudness.json
   │        Lautheit (ebur128)
   ▼
vad         Silero (CPU): Sprachblöcke                     → vad.json
   ▼
transcribe  whisper.cpp-Server, ein Aufruf je Sprachblock, → transcript.json
   │        Wort- und Segment-Zeitstempel                    (Segmente + words[])
   ▼
audio       CPU, parallel zu GPU-Stufen:                  → audio_events.json
   │        YAMNet-Ereignisse, Prosodie, Sprechtempo,        prosody.json
   │        Pausen (aus VAD/Wörtern)
   ▼
timeline    Signale auf gemeinsames Raster, relativ zur   → timeline.json
   │        rollierenden Baseline (signals.py)
   ▼
analyze     Qwen3-14B, Fenster 180 s / 60 s Überlappung,  → semantic.json
   │        Scores je Kategorie, JSON-Schema erzwungen
   ▼
select      Kandidaten bilden, zusammenführen,            → candidates.json
   │        Vorauswahl nach Speech-Score
   ▼
vision      optional, nur an Kandidaten (≤ 1 Bild/s)       → vision_candidates.json
   ▼
score       deterministisch: Gewichte, Renormierung,      → (in highlights.json)
   │        Total, Mindest-Score
   ▼
refine      ein Modelllauf über alle Kandidaten:          → highlights.json
   │        gemeinsame Skala, Grenzen an Wort-/Satzkanten
   ▼
render      FFmpeg, VA-API wenn vorhanden                 → clips/*.mp4, .srt, .vtt, .json
```

Regeln, die für jede Stufe gelten (bestehen schon, bleiben):

- Eine Stufe = ein Modul mit einer öffentlichen Funktion. Sie schreibt genau eine Cache-Datei
  mit den Parametern, aus denen sie entstand, und baut neu, wenn die Parameter abweichen.
- Eine fehlgeschlagene Stufe bricht nur sich selbst ab. Akustik und Bild degradieren zu
  „nicht verfügbar"; nur Transkription und Sprachanalyse sind Pflicht.
- Ein Wiederanlauf beginnt bei der ersten Stufe ohne gültigen Cache.

VAD läuft in der Anwendung, nicht im Whisper-Server: Gemessen verschiebt dessen eingebautes
VAD die Wort-Zeitstempel auf eine gekürzte Zeitachse, und ohne VAD halluziniert Large V3 in
Stille (MODEL_COMPATIBILITY.md, Abschnitt 3).

Neu dazu: jede Stufe ist einzeln aufrufbar (`python -m src.main stage <name> --id <id>`),
damit ein Schritt wiederholt werden kann, ohne die Pipeline zu starten.

## 3. Bewertung

### 3.1 Teil-Scores

Alle Scores liegen in 0..100. Ein Score, der nicht berechnet werden konnte, ist `null`,
nie 0.

| Score | Herkunft |
|---|---|
| `humor`, `education`, `excitement` | Sprachmodell (refine), je Kandidat |
| `confidence`, `standalone_context` | Sprachmodell (refine) |
| `speech` | `max(humor, education, excitement)`, von der Anwendung berechnet |
| `audio` | deterministisch aus Ereignissen und Prosodie, siehe 3.3 |
| `visual` | Bildmodell an den Kandidaten, optional |
| `total` | Formel unten, von der Anwendung berechnet |

`speech = max(...)` ist aus dem Beispiel der Spezifikation abgeleitet (Humor 94, Bildung 12,
Spannung 72 → Speech 94) und reproduziert dessen Total von 90,59.

### 3.2 Total

```python
total = speech * w_speech + audio * w_audio + visual * w_visual
```

Standardgewichte aus der Spezifikation (0,8476 / 0,1048 / 0,0476). Fehlt eine Komponente
(deaktiviert, fehlgeschlagen, `null`), werden die übrigen Gewichte proportional auf Summe 1
gebracht. Das macht `score._norm_weights` heute schon für vier Signale.

Zwei Zusatzregeln, beide aus Sätzen der Spezifikation abgeleitet und beide deterministisch:

1. **Bild wertet nicht ab (Schalter, Standard aus).** Die Spezifikation widerspricht sich
   hier: Abschnitt 9 verlangt, dass ein unauffälliges Bild sprachlichen Inhalt nicht
   abwertet; das Rechenbeispiel in Abschnitt 10 zieht mit `visual: 40` das Total aber von
   93,12 auf 90,59. Standard ist deshalb die reine Formel (das Beispiel wird exakt
   reproduziert). Mit `scoring.visual_never_lowers: true` zählt `visual` nur, wenn es das
   Total nicht senkt; sonst gilt es für diesen Kandidaten als nicht verfügbar. ⚠ Entscheidung
   offen, bei 4,8 % Gewicht ist der Unterschied höchstens rund 4 Punkte.
2. **Lautstärke allein reicht nicht.** Siehe 3.3.

Auswahl: `total >= clips.minimum_score` (Standard 70). `confidence` und `standalone_context`
gehen nicht ins Total ein; sie sind Filter mit eigenen Schwellen in `config/scoring.yaml`.

### 3.3 Audio-Score

```text
events   = stärkstes Reaktions-Ereignis im Fenster (Lachen, Jubel, Schrei, Applaus), 0..100
dynamics = Abweichung von Lautheit, Tonhöhe, Sprechtempo von der rollierenden Baseline, 0..100
audio    = max(events, dynamics_cap * dynamics)        dynamics_cap = 0.6
```

- Nur Ereignisse, während VAD Sprache oder eine Reaktion meldet, zählen. Klassen wie
  Schüsse, Explosionen, Musik werden erfasst und angezeigt, gehen aber nicht in den Score.
  Damit bewerten laute Spielgeräusche kein Highlight.
- Dynamik ist relativ zur Baseline (bestehender Vertrag in `signals.py`): Streams sind
  lautheitsnormalisiert, absolute Pegel sagen nichts.

### 3.4 Kalibrierung des Sprachmodells

Messung auf dieser Hardware (siehe MODEL_COMPATIBILITY.md): Qwen3-14B bewertet pro Fenster
nicht vergleichbar und vergibt gern hohe Werte. Deshalb bleibt der zweistufige Ablauf:
`analyze` sucht Kandidaten je Fenster, `refine` sieht alle Kandidaten nebeneinander und
vergibt die endgültigen Kategorie-Scores auf einer gemeinsamen Skala. Der Mindest-Score von
70 bezieht sich auf diese endgültigen Werte.

### 3.5 Chat-Signal

ClipBox kennt ein viertes Signal, das die Spezifikation nicht hat: die Chat-Geschwindigkeit
bei Twitch-VODs. Es bleibt als optionale vierte Komponente erhalten (`chat_weight`),
Standardwert 0. Mit dem Standard gilt exakt die Formel der Spezifikation; bei Uploads und
lokalen Dateien existiert kein Chat. Der Chat-Peak wird dem Sprachmodell weiterhin als
Hinweis mitgegeben.

## 4. Komponenten

Zuordnung der Dienste aus der Spezifikation zu Modulen. Neue Module sind markiert.

| Dienst (Spezifikation) | Modul | Status |
|---|---|---|
| transcription | `src/transcribe.py` | vorhanden; Wörter neu, VAD und Tonspuren offen |
| audio_analysis | `src/audio.py`, `src/audio_events.py`, `src/prosody.py` | Lautheit vorhanden, Rest neu |
| semantic_analysis | `src/analyze.py`, `src/refine.py` | vorhanden; Fenster, Kategorien, Schema neu |
| visual_analysis | `src/vision.py` (`mode: candidates`) | vorhanden |
| scoring | `src/score.py`, `src/scoring.py` | Fusion vorhanden, 0..100-Modell neu |
| gpu_manager | `src/gpu.py` | neu |
| rendering | `src/clip.py` | vorhanden; Formate und VA-API neu |
| api | `src/web.py`, `src/api.py` | Seiten vorhanden, dokumentierte REST-API neu |
| workers | `src/jobs.py` | vorhanden (Subprozess je Job) |
| pipelines | `src/main.py` | vorhanden |
| Modellzugriff | `src/llm.py` | vorhanden; Provider `llamacpp` neu |
| Persistenz | `src/db.py` | neu (SQLite, WAL) |
| Auswertung | `src/evaluation.py` | neu |

### 4.1 Modellzugriff (`src/llm.py`)

Alle strukturierten Modellaufrufe laufen über `llm.structured(...)`. Heute zwei Provider:
`anthropic` (Cloud, Prod-Standard, bleibt unverändert) und `ollama`. Neu kommt `llamacpp`
dazu: `llama-server` im Router-Modus, OpenAI-kompatible API, `response_format: json_schema`
für erzwungenes JSON, `chat_template_kwargs: {"enable_thinking": false}`.

Jede Modellausgabe wird zusätzlich mit Pydantic gegen das Schema geprüft. Ein Verstoß führt
zu einem neuen Versuch (bis 3×), danach zum Überspringen des Fensters, nie zu erfundenen
Standardwerten. Zeitstempel außerhalb des gesendeten Fensters werden verworfen.

### 4.2 GPU Resource Manager (`src/gpu.py`)

Die Karte hat 16 GB. Der Whisper-Server bleibt geladen (1,6 bis 3,1 GB); daneben passt genau
ein großes Modell.

- **Phasen statt Wechsel:** alle Fenster eines Videos laufen durch ein Modell, bevor das
  nächste geladen wird (Transkription → Analyse → Bild → Refine). So lädt jedes Modell
  einmal pro Video.
- **Ein großes Modell:** `acquire(role)` entlädt das bisherige Modell (Ollama
  `keep_alive: 0`, llama-server `POST /models/unload`) und wartet, bis der VRAM frei ist.
- **Überwachung:** `mem_info_vram_used/total` aus sysfs, Spitzenwert je Stufe in
  `metrics.json`.
- **OOM:** erkannter Speicherfehler → einmal mit halbem Kontext wiederholen, dann
  CPU-Fallback (`-ngl 0`), dann Stufe als fehlgeschlagen melden.
- **Konfigurierbar:** Kontextgröße und Batchgröße je Rolle, Backend je Dienst.
- Die CPU-Akustik läuft in einem Thread-Pool parallel zur GPU-Phase.

### 4.3 Persistenz

- **Pro Video:** die JSON-Caches unter `data/<id>/` bleiben die Wahrheit der Pipeline. Sie
  sind von Hand lesbar und machen Stufen wiederholbar.
- **Übergreifend:** eine SQLite-Datei `data/clipbox.db` im WAL-Modus für Jobs, Highlights
  (Index für Filter und Sortierung), manuelle Bewertungen und Messwerte. `jobs.json` wird
  dorthin migriert.
- **Kein Redis.** Es gibt eine GPU und Jobs laufen nacheinander; die Warteschlange ist eine
  Tabelle. Redis wäre ein zusätzlicher Dienst ohne Aufgabe.

### 4.4 Oberfläche

Die bestehenden Jinja-Seiten (Post-Panel, Bildbereiche, Editor, Einstellungen) funktionieren
und bleiben. Die neuen Ansichten der Spezifikation (Highlight-Übersicht mit Filter, Timeline,
Gewichte, Bewertung, Auswertung) entstehen als Vue-3-/TypeScript-Anwendung in `frontend/`,
die auf die dokumentierte REST-API zugreift und von FastAPI als statisches Bundle
ausgeliefert wird. Bestehende Seiten werden nur portiert, wenn sie ohnehin angefasst werden.

### 4.5 Konfiguration

- `config.yaml` (Prod, Cloud) und `deploy/local/config.yaml` (ClipBox) bleiben.
- Neu, für die Engine: `config/scoring.yaml` (Gewichte, Schwellen), `config/pipeline.yaml`
  (Fenster, Cliplängen, Akustik), `config/models.yaml` (Modell-Dateien mit Prüfsummen,
  Rollen, Laufzeiten). `load_config()` legt sie über die Basisdatei.
- Änderungen aus der Oberfläche landen in `data/config_override.json`, weil die
  Konfiguration im Container nur lesbar eingebunden ist.

## 5. Abweichungen von der Spezifikation

Jede Abweichung mit Grund. Punkte mit ⚠ brauchen eine Entscheidung, bevor die betroffene
Phase beginnt; bis dahin gilt die genannte Empfehlung.

| # | Spezifikation | Umsetzung | Grund |
|---|---|---|---|
| 1 | Whisper Large V3 **Q8_0** | selbst quantisiert aus der offiziellen F16-Datei | wird offiziell nicht veröffentlicht (nur F16 und Q5_0) |
| 2 | openSMILE | wird eingesetzt, abschaltbar (`audio_analysis.prosody`) | Lizenz erlaubt nur nicht-kommerzielle Nutzung; die Nutzung hier ist nicht-kommerziell (entschieden 2026-11-30) |
| 3 | Redis | entfällt | eine GPU, serielle Jobs; die Spezifikation verlangt selbst, unnötige Dienste zu vermeiden |
| 4 | Projektstruktur `backend/` … | Module bleiben vorerst in `src/`, Zuordnung siehe Abschnitt 4 | Umbenennung trifft Docker, Tests, Deploy und den laufenden Betrieb; als eigener, rein mechanischer Schritt geplant |
| 5 | Vue für die gesamte Oberfläche | Vue für neue Ansichten, Jinja-Seiten bleiben (entschieden) | funktionierendes Post-Panel nicht neu schreiben |
| 6 | Python 3.12 | Umstieg mit dem Wechsel des Basis-Images | heutiges Image ist Python 3.11 auf Debian; VA-API braucht ohnehin ein Image mit aktuellem Mesa |
| 7 | drei Gewichte | drei plus optionales `chat_weight` (Standard 0) | vorhandenes Signal nicht wegwerfen |
| 8 | Total nur aus der Formel | Formel; „Bild wertet nicht ab" als Schalter, Standard aus ⚠ | Abschnitt 9 und das Rechenbeispiel in Abschnitt 10 der Spezifikation widersprechen sich |
| 9 | Ryzen 7 5800X | Ryzen 5 5600X (6 Kerne) | tatsächlich verbaute CPU; Messwerte gelten für sie |
| 10 | llama.cpp und whisper.cpp bevorzugt | llama.cpp mit Vulkan (entschieden); Ollama bleibt als zweiter Provider | gemessen etwas schneller, Image 1,2 GB |
| 11 | Speaker Diarization | vorgesehen, nicht in den ersten Phasen | pyannote-Modelle sind zugangsbeschränkt (Token), sherpa-onnx-Modelle mit unklarer Lizenz |

## 6. Datenmodell der Ausgabe

`data/<id>/highlights.json` enthält eine Liste von Objekten im Format der Spezifikation
(Abschnitt 10). Ergänzungen: `scores.chat` (nur bei Twitch), `weights` (die tatsächlich
angewendeten, renormierten Gewichte) und `source` (`{"window": ..., "candidate": ...}`), damit
jedes Total nachrechenbar ist. Zeiten in Millisekunden ab Videoanfang.

Das Pydantic-Modell dazu liegt in `src/scoring.py` und ist die einzige Definition des Formats:
Die REST-API, die Datei und das JSON-Schema für die Oberfläche werden daraus erzeugt.
