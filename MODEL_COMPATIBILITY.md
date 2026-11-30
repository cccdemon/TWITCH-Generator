# Modell- und Laufzeit-Kompatibilität

Stand: 2026-11-30. Zwei Arten von Aussagen, jeweils gekennzeichnet:

- **Quelle:** an der offiziellen Stelle nachgelesen (Hugging Face API, GitHub, PyPI, Projektdoku).
- **Gemessen:** auf der ClipBox ausgeführt, mit echtem Stream-Material.

Testsystem (gemessen): AMD Ryzen 5 5600X (6 Kerne, die Spezifikation nennt den 5800X),
32 GB RAM, Radeon RX 9070 XT 16 GB (`gfx1201`), Ubuntu 24.04, Kernel 7.0.0-44, Docker.
Mesa im Container: 25.2.8. Der Whisper-Server von ClipBox (Turbo, 1,9 GB VRAM) lief während
aller Messungen weiter; VRAM-Angaben nennen deshalb Gesamtwert und Anteil des Modells.

## 1. Modelle der Spezifikation

| Modell | Vorgabe | Offiziell verfügbar? | Lizenz | Datei, Größe |
|---|---|---|---|---|
| Whisper Large V3 | Q8_0 | **nein**, nur F16 und Q5_0 | MIT | `ggml-large-v3.bin`, 3,10 GB |
| Qwen3-14B | Q4_K_M | ja | Apache-2.0 | `Qwen3-14B-Q4_K_M.gguf`, 9,00 GB |
| Qwen3-VL-4B | Q4_K_M | ja (Instruct und Thinking) | Apache-2.0 | `Qwen3VL-4B-Instruct-Q4_K_M.gguf`, 2,50 GB, plus Projektor 0,45 GB |
| YAMNet | FP32 | ja, als TFLite | Apache-2.0 | `yamnet.tflite`, 4,1 MB |
| Silero VAD | FP32 | ja, auch als ggml für whisper.cpp | MIT | `ggml-silero-v6.2.0.bin`, 0,9 MB |
| openSMILE | CPU | ja | **nur nicht-kommerziell** | pip `opensmile` 2.6.0 |

Quellen: `huggingface.co/ggerganov/whisper.cpp`, `Qwen/Qwen3-14B-GGUF`,
`Qwen/Qwen3-VL-4B-Instruct-GGUF`, `ggml-org/whisper-vad`,
`github.com/audeering/opensmile/blob/master/LICENSE`. Alle Dateien wurden geladen und ihre
SHA-256 gegen die von Hugging Face veröffentlichte geprüft (gemessen). Prüfsummen stehen in
`config/models.yaml`.

Einzelheiten:

- **Whisper Large V3 Q8_0** gibt es nur für Large V2 und für Large V3 Turbo. Für Large V3
  wurde die Datei mit `whisper-quantize` aus der offiziellen F16-Datei gebaut: 13 s,
  1,66 GB (gemessen).
- **Qwen3-VL-4B:** Es gibt keinen Q4_K_M-Projektor, nur Q8_0 und F16. Dateinamen ohne
  Bindestrich (`Qwen3VL-…`). In llama.cpp seit PR #16780 unterstützt; die Doku führt
  Multimodal weiter als experimentell (Quelle). Gemessen: läuft über `llama-server` mit
  Projektor, ein 768 px breites Bild kostet 376 Prompt-Token, 66 Tok/s, 4,4 GiB VRAM.
- **Qwen3-14B:** nativer Kontext 32 768 Token. Zur Qualität auf Deutsch macht die
  Modellkarte keine Aussage („100+ Sprachen"); siehe Messung in Abschnitt 2.
- **openSMILE:** audEERING Research License. Erlaubt ist nicht-kommerzielle Nutzung
  (Lehre, Forschung, privat). „You may NOT use or distribute this Software … for commercial
  purposes." Das Paket auf PyPI trägt den Klassifikator MIT; der gilt für die Python-Hülle,
  nicht für das enthaltene openSMILE. Ob Clips für einen Streaming-Kanal kommerziell sind,
  ist eine rechtliche Einschätzung, die ich nicht treffen kann.
- **YAMNet:** Der Weg über das offizielle Repo braucht TensorFlow mit Keras 2. Ohne
  TensorFlow läuft die TFLite-Datei mit `ai-edge-litert` (Wheel für Python 3.12
  vorhanden). Ein offizielles ONNX gibt es nicht.
- **Silero VAD:** Das pip-Paket `silero-vad` zieht immer PyTorch nach, auch für ONNX.
  Ohne PyTorch: die ONNX-Datei direkt mit `onnxruntime`.

## 2. Sprachmodell: llama.cpp und Ollama

Gemessen mit `Qwen3-14B-Q4_K_M`, Kontext 16 384, Thinking aus, Ausgabe per JSON-Schema
erzwungen, deutsches Transkriptfenster von 180 s (1 247 Prompt-Token).

| Laufzeit | Image | Laden | Prompt | Ausgabe | VRAM gesamt (Modell) | JSON gültig |
|---|---|---|---|---|---|---|
| llama.cpp `server-vulkan` | 1,2 GB | 27 s | 1 240 bis 2 040 Tok/s | **54 bis 59 Tok/s** | 13,4 GB (11,4) | 3 von 4 Läufen |
| llama.cpp `server-rocm` | **30,9 GB** | 112 s | 2 130 Tok/s | 49 bis 54 Tok/s | 13,7 GB (11,7) | 4 von 4 |
| Ollama `rocm` (heute in Betrieb) | 4,7 GB | n. g. | 1 860 Tok/s | 49,7 Tok/s | 13,0 GB (11,0) | 2 von 2 |

- Alle drei laufen vollständig auf der GPU. Keine CUDA-Abhängigkeit.
- Der eine ungültige Lauf (Vulkan) lief in die Token-Grenze: Das Modell listete einzelne
  Sätze auf, bis `max_tokens` erreicht war, das JSON brach ab. Das ist ein Prompt-Problem,
  kein Backend-Problem, und trat bei Ollama nur deshalb nicht auf, weil dort acht Einträge
  in die Grenze passten.
- `server-rocm` meldet beim Start, dass Flash Attention auf die CPU fällt
  („usually due to missing support").
- `--reasoning-budget 0` plus `chat_template_kwargs: {"enable_thinking": false}` schaltet
  das Denken ab; keine Antwort enthielt Reasoning (gemessen).
- Modelle zur Laufzeit laden und entladen kann `llama-server` selbst (Router-Modus mit
  `--models-preset`, `--models-max 1`). Gemessen: Laden beim ersten Aufruf (4 s, Datei im
  Seitencache), automatischer Tausch 14B ↔ VL-4B (immer nur ein Modell geladen),
  `POST /models/unload` gibt den VRAM vollständig frei, gleicher Seed liefert dieselbe
  Antwort. Ein Zusatzwerkzeug ist nicht nötig.
- Ein zweites Preset derselben Gewichte mit 32 768 Kontext und KV-Cache in `q8_0` dient dem
  Refine-Lauf (alle Kandidaten nebeneinander, rund 25 000 Token).
- Die llama.cpp-Doku sagt: GPU-Images werden gebaut, aber von der CI nicht getestet (Quelle).

**Empfehlung:** llama.cpp mit Vulkan. Schnellste Ausgabe, kleinstes Image, kürzeste
Ladezeit, gleicher Treiber-Stack wie der Whisper-Server (Mesa RADV), und es ist die von der
Spezifikation bevorzugte Laufzeit. Ollama bleibt als zweiter Provider erhalten, bis die neue
Strecke einen vollen VOD-Lauf bestanden hat. Der Unterschied in der Geschwindigkeit ist mit
rund 15 % klein; den Ausschlag geben Image-Größe und die direkte Kontrolle über Laden und
Entladen.

### Qualität der Antworten

An denselben 180 s lieferte Qwen3-14B Einträge wie `"Geil!"` mit 0,4 s Dauer, identische
Begründungen für mehrere Einträge und `confidence: 0`. Bei Temperatur 0,1 schwankte die
Zahl der Einträge zwischen Läufen (1 bis 6). Bei einem 600-s-Fenster kamen zusammenhängende
Abschnitte mit plausiblen Scores (Erklärung von „Lurken": Bildung 95, Standalone 90).

Folgen für Phase 2:

- Mindestdauer und höchstens drei Kandidaten pro Fenster in den Prompt und ins Schema.
- Fester Seed, damit ein Lauf wiederholbar ist.
- Fensterweise Scores sind nicht vergleichbar; die endgültigen Scores vergibt der
  Refine-Lauf über alle Kandidaten (ARCHITECTURE.md, 3.4).
- Ob 180 s für Qwen3-14B zu kurz sind, um Zusammenhang zu erkennen, muss der Messlauf mit
  mehreren VODs zeigen. Ein einzelnes Fenster belegt das nicht.

ClipBox nutzt für Refine bisher `gpt-oss:20b`, weil es am 2026-11-02 dieselben 30 Kandidaten
klar besser beurteilte als Qwen3-14B. Die Spezifikation verlangt Qwen3-14B. Das Modell je
Rolle bleibt konfigurierbar; der Vergleich gehört in die Auswertung (Phase 6).

### Voller Lauf der bestehenden Pipeline

Gemessen am 2026-11-30: ein VOD von 11 h 50 min (Transkript aus dem Cache), Provider
`llamacpp`, sonst unveränderte ClipBox-Pipeline. 84 Modellaufrufe (75 Analyse, 8 Bild,
1 Refine), 377 000 Token Eingabe, 30 800 Ausgabe, im Mittel 60,5 Tok/s, 12 min 40 s
Gesamtzeit, kein Fehler. Auswahl: 4 Highlights; mit Ollama und `gpt-oss:20b` als
Refine-Modell waren es 6, zwei davon dieselben Stellen. Welche Auswahl besser ist, ist nicht
bewertet.

## 3. Transkription: whisper.cpp (Vulkan)

Gemessen an 10 Minuten Stream-Ton, davon laut Silero 115 s Sprache. `whisper-server`,
`-l de`, Flash Attention an, `response_format=verbose_json`.

| Modell | VAD | Tempo | VRAM Modell | Wörter | Bemerkung |
|---|---|---|---|---|---|
| Large V3 F16 | aus | 9× Echtzeit | 3,1 GB | 825 | **halluziniert:** ein Satz 179-mal wiederholt |
| Large V3 F16 | an | 29× | 3,1 GB | 386 | |
| Large V3 Q8_0 | aus | 12× | 2,0 GB | 263 | |
| Large V3 Q8_0 | an | 31× | 1,7 GB | 385 | 97 % Wortübereinstimmung mit F16 + VAD |
| Large V3 Turbo F16 | aus | 58× | 1,6 GB | 421 | 63 % Übereinstimmung mit Large V3 + VAD |

- **GPU erkannt:** `ggml_vulkan: 0 = AMD Radeon RX 9070 XT (RADV GFX1201)`.
- **Wort-Zeitstempel:** `verbose_json` liefert `segments[].words[]` mit `start`, `end`,
  `probability`, ohne Zusatzoption. `timestamp_granularities` kennt der Server nicht.
- **VAD ist Pflicht für Large V3.** Ohne VAD entstand in Stille und Musik eine
  Wiederholungsschleife. Mit VAD ist es zudem dreimal so schnell.
- **Server-VAD verschiebt die Wort-Zeitstempel.** Mit `--vad` stimmen die Segmentzeiten,
  die Wortzeiten liegen aber auf der um die Pausen gekürzten Zeitachse: In allen 72
  Segmenten lagen die Wörter außerhalb ihres Segments, das letzte Wort endete bei 126 s
  statt bei 600 s. Für wortgenaue Schnitte ist das unbrauchbar.
  **Folge:** VAD läuft in der Anwendung (Silero über `onnxruntime`); die Sprachblöcke
  gehen einzeln und ohne Server-VAD an Whisper, der Versatz jedes Blocks wird addiert.
- **Q8_0 gegen F16:** praktisch gleicher Text, gleiche Geschwindigkeit, 1,4 GB weniger
  VRAM. Die Vorgabe Q8_0 ist damit sinnvoll, obwohl die Datei selbst gebaut werden muss.
- **Turbo gegen Large V3:** Die Texte weichen deutlich ab. Welches näher an der Wahrheit
  liegt, ist nicht gemessen; dafür fehlt ein von Hand geprüftes Referenztranskript.

## 4. Akustik auf der CPU

Gemessen im Container `python:3.12-slim` (Python 3.12.16, numpy 2.5.5), dieselben
10 Minuten, 4 Threads.

| Baustein | Paket | Tempo | Ergebnis |
|---|---|---|---|
| YAMNet | `ai-edge-litert` 2.4.1 | 600× Echtzeit | 1 229 Fenster, 521 Klassen; „Speech" und „Music" plausibel erkannt |
| Silero VAD | `silero-vad` 6.3, ONNX | 272× | 54 Sprachabschnitte, 115 s Sprache |
| openSMILE | `opensmile` 2.6.0, eGeMAPSv02 | 94× | 59 996 Frames × 25 Merkmale (Lautheit, Tonhöhe, Jitter, MFCC …) |

Alle drei laufen unter Python 3.12 und kosten für ein 3-Stunden-Video zusammen rund zwei
Minuten CPU. Sie können neben der GPU-Analyse laufen.

Im Testausschnitt kam kein Lachen und kein Jubel vor (höchster Wert „Laughter" 0,03). Ob
YAMNet Lachen in Stream-Ton zuverlässig erkennt, ist damit **nicht** gezeigt; das braucht
Material mit bekannten Stellen (Phase 3).

## 5. Video: VA-API

Gemessen im Container `ubuntu:24.04` mit `mesa-va-drivers` 25.2.8, FFmpeg 6.1.1, 60 s
Quelle 1080p60 → 1080×1920.

| Encoder | Zeit | Datei |
|---|---|---|
| `h264_vaapi` | 9,5 s | 21 MB |
| `hevc_vaapi` | 6,9 s | 24 MB |
| `av1_vaapi` | 11,2 s | 51 MB |
| `libx264 -preset veryfast -crf 20` (CPU) | 13,4 s | n. g. |

- `vainfo` meldet Encode-Einstiegspunkte für H.264, HEVC (Main, Main10) und AV1.
- Der Gewinn gegenüber `veryfast` ist klein, weil Dekodieren und Skalieren auf der CPU
  liegen. Gegenüber dem heutigen ClipBox-Standard (`slow`, CRF 17) ist er groß; die
  Bildqualität der beiden Wege wurde nicht verglichen.
- **Das heutige App-Image kann kein VA-API:** Es basiert auf Debian mit Python 3.11 und
  enthält keinen Mesa-VA-Treiber (`Failed to set value '/dev/dri/renderD128'`). Nötig ist
  ein Basis-Image mit aktuellem Mesa, Durchreichen von `/dev/dri` und die Gruppen `render`
  und `video`. Das fällt mit dem Wechsel auf Python 3.12 zusammen.
- Ein Low-Power-Einstiegspunkt existiert auf dieser Karte nicht; `-low_power 1` nicht
  setzen (Quelle: Nutzerberichte, nicht offiziell).

## 6. Nicht geprüft

- Die Qualität von Qwen3-VL-4B gegenüber dem bisher genutzten 8B-Modell (Phase 5).
- Speaker Diarization. pyannote-Pipelines sind zugangsbeschränkt (Hugging-Face-Konto und
  Token), sherpa-onnx läuft ohne Token, die Lizenzen seiner Sprecher-Modelle sind unklar.
- Ein vollständiger VOD-Lauf mit der neuen Strecke. Alle Zahlen stammen aus Einzelmessungen
  an einem Ausschnitt und sind keine Mittelwerte.
- Maximaler RAM-Verbrauch.

## 7. Wiederholen

```bash
scripts/check-hardware.sh              # GPU, Vulkan, VA-API, Modelle
scripts/download-models.sh --verify    # Prüfsummen der vorhandenen Dateien
scripts/download-models.sh             # Standardmodelle laden
```

Die Messläufe dieses Dokuments waren Einmal-Skripte. Sie werden in Phase 6 zu
`scripts/benchmark.sh`.
