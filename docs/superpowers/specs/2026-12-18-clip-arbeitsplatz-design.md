# Clip-Arbeitsplatz: Bedienkonzept und Entwurf

Stand: 2026-12-18. Betrifft die Weboberfläche (`src/templates/`, `src/web.py`). Kein Eingriff in Pipeline, Render-Code oder die `/api/post/...`-Schnittstellen.

## 1. Anlass

Das Bearbeiten eines Clips ist heute ein Panel, das in der Clip-Karte auf der Video-Seite aufklappt (`clips_vod.html`, `loadPanel`). Sieben Schritte stehen untereinander auf einer Scroll-Strecke. Folge, vom Nutzer benannt:

- Man muss scrollen.
- Man stellt etwas ein, ohne das Video zu sehen. Beispiel Overlay: die Regler stehen weit unter dem Monitor, der Monitor ist dann aus dem Bild.

Wunsch des Nutzers: Video immer sichtbar, Bedienung darunter als Tabs, kein Scrollen. Aus drei gezeigten Anordnungen hat er Variante A gewählt (Video oben, Zeitleiste, Tabs darunter).

## 2. Ziele, Nicht-Ziele, Anti-Ziele

**Ziele**

- Beim Bearbeiten eines Clips scrollt die Seite nie. Monitore und Zeitleiste stehen fest.
- Jede Einstellung zeigt ihre Wirkung im selben Blick.
- Man sieht ohne Suchen, in welchem Zustand der Clip ist und was als Nächstes dran ist.
- Alle heutigen Funktionen des Panels bleiben erhalten.

**Nicht-Ziele**

- Start, Aufträge, Einstellungen, Editor (`/edit`), Bildbereiche (`/facecam`): unverändert. Der Nutzer hat dort nichts beanstandet.
- Keine neuen Bearbeitungsfunktionen.
- Kein Umbau auf Vue, kein Build-Schritt.
- Keine Bedienung auf dem Handy. Unter 900 px Breite darf die Seite scrollen.

**Anti-Ziele**

- Eine Funktion geht beim Umzug verloren oder verhält sich anders.
- Ein Regler, dessen Wirkung nur in einem anderen Tab oder nach Scrollen zu sehen ist.
- Ungespeicherte Arbeit geht beim Tab-Wechsel verloren.

## 3. Bedienkonzept

### 3.1 Wer macht wann was

| Wo | Wozu | Was man dort tut |
|---|---|---|
| Start | Video hineingeben | Hochladen oder Twitch-VOD wählen |
| Aufträge | Warten | Fortschritt ansehen |
| Clips → Video-Seite | **Ansehen und auswählen** | Clips durchsehen, filtern, herunterladen, einen zum Bearbeiten öffnen |
| **Clip-Arbeitsplatz (neu)** | **Bearbeiten und senden** | Schnitt, Bild, Autocut, Ton, Overlays, Text, Senden |

Regel: Auf der Video-Seite wird nichts bearbeitet. Bearbeitet wird nur im Arbeitsplatz, und der zeigt genau einen Clip.

### 3.2 Aufbau des Arbeitsplatzes

```
┌ ‹ Zurück zum Video   ‹ 2/7 ›   Titel des Clips      Zustand in Worten   [Zurücksetzen] [Rendern] ┐
├──────────────────────────────────────────────────────────────────────────────────────────────────┤
│                    ┌──────── Quelle 16:9 ────────┐   ┌ Ergebnis ┐                                │
│                    │  Rahmen Facecam / Inhalt    │   │  9:16    │      fest, höchstens rund      │
│                    └─────────────────────────────┘   └──────────┘      halbe Fensterhöhe         │
│ ▶ In→Out   0:19,40          Zoom − + In–Out In Out Alles                    an Sätzen einrasten  │
│ ══════╪═══════════════ Zeitleiste mit Griffen, Marken, Abspielposition ═══════╪═════════         │
│ ▁▂▅▂▁▁▃▆▃▁  Ton / Chat                                                                           │
├──────────────────────────────────────────────────────────────────────────────────────────────────┤
│ Schnitt │ Bild │ Autocut 3 │ Ton │ Overlays 1 │ Text │ Senden                                    │
├──────────────────────────────────────────────────────────────────────────────────────────────────┤
│ Inhalt des gewählten Tabs. Füllt den Rest der Höhe. Lange Listen scrollen nur hier drin.         │
└──────────────────────────────────────────────────────────────────────────────────────────────────┘
```

Fest (immer sichtbar): Kopfzeile, beide Monitore, Wiedergabe-Zeile, Zeitleiste, Signalstreifen, Tab-Leiste.
Wechselnd: nur der Tab-Inhalt.

Die Zeitleiste gehört zum festen Teil, weil Overlay, Tonspur und Bildwechsel alle an der Abspielposition gesetzt werden.

### 3.3 Kopfzeile

- **Zurück zum Video**: Link auf `/clips/{vod}`.
- **Vorheriger / nächster Clip** desselben Videos mit Zähler („2/7"), Reihenfolge wie auf der Video-Seite.
- **Titel** des Clips.
- **Zustand**, immer als Wort, Farbe nur zusätzlich:

| Zustand | Wann | Text |
|---|---|---|
| Rohstück | noch nie gerendert | „Rohstück, noch nicht gerendert" |
| geändert | Einstellungen weichen vom letzten Render ab | „Änderungen seit dem letzten Rendern" |
| fertig | Render ist aktuell | „Fertig gerendert" |
| läuft | Render läuft | „rendert …" |
| gesperrt | Post geplant oder läuft | „Geplant, gesperrt. Zum Ändern erst den Post abbrechen" |

- **Rendern**: der eine Kupfer-Knopf der Seite (`.primary`). Aktiv nur im Zustand Rohstück oder geändert. Entscheidung des Entwurfs: „An Handy senden" ist deshalb ein gewöhnlicher Knopf, kein zweiter Kupfer-Knopf (`tests/test_brand.py` erlaubt einen je Seite).
- **Zurücksetzen**: daneben, unauffällig, mit Rückfrage.

### 3.4 Tabs

Frei anwählbar. Die Reihenfolge von links nach rechts ist die empfohlene Arbeitsfolge, erzwungen wird nichts. Ein Tab trägt eine Marke, wenn dort etwas gesetzt ist.

| Tab | Inhalt (alles aus dem heutigen Panel) | Marke | Wirkung sichtbar in |
|---|---|---|---|
| Schnitt | In, Out, Länge als Zahlen; Hinweis auf die Griffe | – | Zeitleiste, Quelle |
| Bild | Format 9:16 / 16:9, Layout, „Standard des Videos", „Ab hier anderer Ausschnitt", Liste der Bildwechsel | Zahl der Bildwechsel | Rahmen in Quelle, Ergebnis |
| Autocut | Analysieren, Schwelle, Arten, Vorher / Nachher, alle an / aus, Fundliste | Zahl aktiver Schnitte | Marken auf der Zeitleiste |
| Ton | Lautstärke Originalton, Filter, Hörproben, Tonspuren aus der Mediathek, Liste der Tonspuren | Zahl der Tonspuren | Spuren unter der Zeitleiste, Ohr |
| Overlays | Overlay aus der Mediathek, Liste der Overlays mit Lage und Größe | Zahl der Overlays | Ergebnis-Monitor (greifen, schieben) |
| Text | Beschriftung, Zähler, „KI-Tags neu" | – | – |
| Senden | Post / Story, Plattformen, Probelauf, sofort / geplant, Senden-Knopf, Liste der Posts mit Screenshots | Zustand des letzten Posts als Wort | – |

Abweichungen vom heutigen Panel:

- Schritt „Ton und Overlays" wird zu zwei Tabs. Die Mediathek (Auswahl, Hochladen, Löschen) steht in beiden, gefiltert: im Tab Ton alles, was Ton hat (Ton-Dateien und Videos mit Tonspur, wie heute bei „+ Tonspur"), im Tab Overlays Bild und Video. Ein Video mit Ton erscheint also in beiden.
- Schritt „Rendern" ist kein Tab mehr, sondern die Kopfzeile. „In Teile teilen" wandert in den Tab Senden, über den Senden-Block, sichtbar nur im Quell-Modus und aktiv nur bei aktuellem Render.
- Zoom-Knöpfe und „an Sätzen einrasten" stehen an der Zeitleiste, nicht in einem Tab.
- Die Spuren-Ansicht (`.lanes`) steht direkt unter dem Signalstreifen im festen Teil, sobald es Tonspuren oder Overlays gibt.

Tab Senden, solange nicht fertig gerendert: Felder bleiben bedienbar, der Senden-Knopf ist gesperrt und nennt den Grund („Erst rendern: gesendet wird nur, was die Vorschau zeigt").

Tabs, die im aktuellen Modus nichts können (Bild, Autocut, Ton, Overlays im Modus `clip`, also ohne Quellmaterial): bleiben sichtbar, sind gesperrt und zeigen im Inhalt einen Satz, warum („Ohne Quellvideo lässt sich dieser Clip nur noch kürzen").

Solange ein Post geplant ist oder läuft (Zustand gesperrt): Schnitt, Bild, Autocut, Ton und Overlays sind gesperrt und nennen den Grund. Text und Senden bleiben bedienbar, weil dort „Abbrechen", „Zeit ändern" und „Text übernehmen" liegen. Rendern, Zurücksetzen, Senden und Teilen sind wie heute aus. Die Griffe der Zeitleiste und die Rahmen im Monitor bekommen keine neue Sperre; sie verhalten sich wie heute.

Der zuletzt gewählte Tab wird je Browser gemerkt (`localStorage`), beim Öffnen eines Clips steht derselbe Tab.

### 3.5 Verhalten

- **Tab-Wechsel verliert nichts.** Alle Tab-Inhalte stehen von Anfang an im Dokument, umgeschaltet wird nur die Sichtbarkeit. Der Zustand `S` lebt für die ganze Seite.
- **Seite verlassen mit ungerenderten Änderungen** (Zurück, anderer Clip, Tab schließen): Rückfrage des Browsers (`beforeunload`). Entwurf der Beschriftung wird wie heute laufend gespeichert und löst keine Rückfrage aus.
- **Höhe**: Die Seite ist genau so hoch wie das Fenster. Der feste Teil nimmt, was er braucht, die Monitore höchstens rund 45 % der Fensterhöhe; der Tab-Inhalt bekommt den Rest und scrollt in sich. Mindesthöhe des Tab-Inhalts etwa 180 px; reicht das Fenster dafür nicht, schrumpfen die Monitore.
- **Schmal** (unter 900 px): Monitore untereinander, die Seite scrollt normal. Kein Feinschliff dafür.
- **Tastatur**: wie heute (Griffe mit Pfeiltasten). Neu: Leertaste startet und hält die Vorschau, wenn kein Eingabefeld den Fokus hat.

### 3.6 Video-Seite danach

- Karte: Video, Titel, Kategorie, Zustand (Rohstück / gerendert / Post-Zustand), **ein** Hauptknopf „Bearbeiten" (mit Handy-Dienst: „Bearbeiten und posten") als Link zum Arbeitsplatz. Daneben als gewöhnliche Knöpfe, was die Karte heute schon hat: Download, „Rohstück" (wenn gerendert und Rohstück vorhanden), TikTok-Direktupload (wenn TikTok verbunden).
- Die Bewertungszahlen (Humor, Wissen, …) und die Begründung bleiben, klappen aber hinter „Bewertung" zu (`<details>`). Gesamtwert bleibt als Badge sichtbar.
- Das Aufklapp-Panel und sein gesamter Code verschwinden aus `clips_vod.html`.
- Filter, laufendes Nachladen neuer Clips, „Video verwalten", Handy-Status: unverändert.

## 4. Wege, das zu bauen

| Weg | Was | Für | Gegen |
|---|---|---|---|
| **1. Eigene Seite** (gewählt) | Neue Route, neue Vorlage `clip_work.html`; das Panel-JavaScript zieht um, die Anordnung wird neu gesetzt | Adresse je Clip, Zurück-Knopf des Browsers stimmt, `clips_vod.html` wird klein, feste Höhe einfach, weil die Seite nur diesen Zweck hat | Größter Umzug von Code |
| 2. Vollbild-Ebene auf der Video-Seite | Panel bleibt in `clips_vod.html`, legt sich als Ebene über das Raster | Wenig Code bewegt | Datei wächst weiter über 1500 Zeilen, keine Adresse je Clip, Zurück-Knopf verlässt die Seite, Raster lädt im Hintergrund weiter Videos |
| 3. Neu in Vue | Zielbild aus `ARCHITECTURE.md` | Saubere Komponenten | Zieh- und Zeitleisten-Logik (rund 1000 Zeilen, gerade erst stabil) müsste neu geschrieben werden; Build-Schritt; weit über den Anlass hinaus |

Der Nutzer hat die Anordnung (A) gewählt und das Wie dem Entwurf überlassen. Gewählt ist Weg 1: Er löst das eigentliche Problem (feste Höhe, ein Zweck je Seite) und behält die bewährte Logik.

## 5. Umsetzung

### 5.1 Route

`GET /clips/{vod_id}/{filename}/edit` in `src/web.py`, Vorlage `clip_work.html`. Drei Pfadteile, kollidiert nicht mit der Datei-Route `/clips/{vod_id}/{filename}`. 404 bei unbekanntem Video oder Clip (gleiche Prüfungen wie `clips_vod` und die Datei-Route). Kontext: `base`, `vod`, `name`, `title`, `label` (Name des Videos), `prev`, `next`, `index`, `count` (aus `_clips_detail(vod_id)`), `posting`, `cat_labels`.

Daten des Clips kommen weiter über `GET /api/post/{vod}/{clip}` und die übrigen bestehenden Endpunkte. Keine Änderung an `posting_web.py`, außer es fehlt dem Arbeitsplatz ein Feld; dann additiv.

### 5.2 Vorlage `clip_work.html`

- Gleiche Kopf-Makros wie alle Seiten (`brand.head`, `brand.bar(base, "clips")`), Regeln aus `tests/test_brand.py`.
- Das Markup aus `loadPanel` wird statisches HTML in der Vorlage, gegliedert in festen Teil und sieben Tab-Bereiche. Die `data-a` / `data-…`-Namen der Bedienelemente bleiben, damit die vorhandenen Funktionen ohne Umschreiben greifen.
- Das JavaScript des Panels (alles ab „phone posting" bis `renderPosts`, dazu `api`, `tfmt`, `esc`, `lsGet`, `lsSet`, `clock`) zieht nach `clip_work.html` um, inline wie in allen Vorlagen. Funktionen behalten Namen und Signatur (`S` als Zustand).
- Was sich ändert:
  - `S.card` entfällt. `runTrim`, `setCardState`, `markRaw` schreiben stattdessen in die Kopfzeile (Zustand).
  - `S.p` ist das Wurzelelement des Arbeitsplatzes.
  - `update(S)` setzt zusätzlich: Zustandstext, Tab-Marken, Sperre der Tabs je Modus.
  - Neu: `tabShow(S, name)`, `tabMarks(S)`, Zustandsanzeige, `beforeunload`, Leertaste.
  - Nach `tabShow` einmal `layoutCrop(S)` / `drawMini(S)` / `drawTl(S)` aufrufen, weil sich die Höhe des festen Teils nicht ändert, aber Listen in Tabs erst beim Einblenden Maße haben.
- Größe der Monitore: Die Rechnungen in `layoutCrop`, `contentRect`, `drawMini`, `initOvDrag` gehen von den tatsächlichen Maßen der Elemente aus. Die neue Anordnung gibt beiden Monitoren dieselbe Höhe über CSS; die Funktionen müssen das ohne feste Annahmen über Breite tragen. Prüfen, anpassen wo nötig.
- Anordnung über CSS-Grid: `body` als Spalte mit `height:100dvh`, Arbeitsplatz `grid-template-rows: auto auto auto minmax(180px, 1fr)`, Tab-Inhalt `overflow:auto`.

### 5.3 `clips_vod.html`

Panel-Code und zugehöriges CSS entfernen. Karten-Knopf wird ein Link auf den Arbeitsplatz. `markRaw` und die Post-Marke bleiben in kleiner Form für die Karte. Bewertung hinter `<details>`.

### 5.4 Tests

- `tests/test_brand.py` gilt automatisch für die neue Vorlage.
- Neu in `tests/test_posting_web.py` oder eigener Datei: Arbeitsplatz-Seite liefert 200 für einen vorhandenen Clip, 404 für unbekannten Clip und unbekanntes Video, enthält die sieben Tab-Namen und Links auf vorherigen / nächsten Clip; Video-Seite enthält je Clip den Link auf den Arbeitsplatz und kein Panel-Markup mehr.
- Verhalten im Browser lässt sich mit der Testsuite nicht prüfen. Abnahme deshalb von Hand anhand der Liste in Abschnitt 6.

### 5.5 Doku

`CLAUDE.md`: Abschnitte „Posting through the phone" und „Operating concept" auf Arbeitsplatz und Tabs umstellen (heute steht dort „Panel steps are now 1 Schnitt … 7 Senden").

## 6. Abnahme von Hand

Auf einem Fenster 1920 × 1080 und einem mit 1366 × 768:

1. Clip öffnen: Seite scrollt nicht, beide Monitore und Zeitleiste sichtbar.
2. Jeden Tab anwählen: Monitore und Zeitleiste bewegen sich nicht.
3. Overlay hinzufügen, im Ergebnis-Monitor verschieben, Größe ändern: alles ohne Scrollen, Zahlen im Tab laufen mit.
4. Tonspur hinzufügen, Hörprobe.
5. Bildwechsel setzen, Rahmen ziehen, Ergebnis ändert sich.
6. Autocut analysieren, Vorher / Nachher, Fundliste scrollt nur im Tab.
7. Tab wechseln und zurück: nichts verloren.
8. Rendern: Zustand wechselt geändert → rendert → fertig; Senden wird frei.
9. Senden (Probelauf): Zustand gesperrt, die fünf Bearbeitungs-Tabs gesperrt, Text und Senden bedienbar, Abbrechen gibt frei.
10. Zurücksetzen. Nächster Clip. Zurück zum Video: Karte zeigt den neuen Zustand.
11. Clip ohne Quellmaterial (Modus `clip`): nur Schnitt, Text, Senden bedienbar, Grund steht da.
12. Geteilte Teile erscheinen auf der Video-Seite.

## 7. Dem Bauenden überlassen

- Genaue Maße, Abstände, Umbruch der Tab-Leiste bei schmalem Fenster.
- Ob das JavaScript in einem Zug oder funktionsgruppenweise umzieht.
- Wortlaut von Hinweisen, soweit hier nicht festgelegt.
- Ob Tab-Marken Zahl oder Wort tragen, wo hier „Zahl" nicht ausdrücklich steht.

## 8. Festlegungen des Entwurfs (nicht vom Nutzer entschieden)

Vom Nutzer: kein Scrollen, Video immer sichtbar, Tabs darunter, Anordnung A, „passt alles" zum Konzept aus 3.1 bis 3.5 in Kurzform.

Vom Entwurf, zum Gegenlesen:

- Ton und Overlays als zwei Tabs.
- „In Teile teilen" im Tab Senden.
- Bewertungszahlen auf der Karte eingeklappt.
- Kupfer-Knopf ist Rendern, nicht Senden.
- Leertaste für Wiedergabe.
- Gesperrte Tabs bleiben sichtbar.
- Bei geplantem Post: fünf Bearbeitungs-Tabs gesperrt, Text und Senden offen.
- Videos mit Ton stehen in der Mediathek beider Tabs.
- Karte behält Download, Rohstück-Download und TikTok-Direktupload als Nebenknöpfe.
- Umfang nur Clip-Arbeitsplatz und Karte, übrige Seiten bleiben.
