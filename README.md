# EW Rothrist Smart Meter — Home Assistant Integration

[![hacs][hacs-badge]][hacs-url]
[![validate][validate-badge]][validate-url]

Holt den Stromverbrauch pro Stunde und den abgerechneten Wasserverbrauch aus dem
[Kundenportal der EW Rothrist AG](https://kundenportal.ewrothrist.ch)
und speist beides als Langzeit-Statistik in das **Energie-Dashboard** von
Home Assistant ein, auch rückwirkend.

> Inoffizielle Integration. Weder von der EW Rothrist AG entwickelt noch
> unterstützt.

## Neues Kundenportal seit Dezember 2026

Die EW Rothrist hat ihr Kundenportal im Dezember 2026 ersetzt. Ältere Versionen
dieser Integration bekommen seither keine Daten mehr. **Ab Version 0.3.1**
arbeitet sie mit dem neuen Portal.

Beim Umstieg einmal nötig:

1. Auf [kundenportal.ewrothrist.ch](https://kundenportal.ewrothrist.ch) über
   **«Passwort vergessen?»** ein neues Passwort setzen. Das Portal verlangt das
   von allen bisherigen Kunden.
2. Die Integration aktualisieren und Home Assistant neu starten.
3. Home Assistant bittet unter *Einstellungen* um eine neue Anmeldung. Dort das
   neue Passwort eingeben und danach den Code, den das Portal per E-Mail
   schickt.

Die bisherige Statistik bleibt erhalten. Fehlende Tage werden nachgeholt,
sobald das neue Portal sie zeigt.

## Einmal im Monat ein Code

Das neue Portal schickt bei jeder Anmeldung einen Code per E-Mail und beendet
sie nach zehn Stunden. Ganz von selbst kann Home Assistant deshalb keine Werte
mehr holen. So ist es gelöst:

- Nach jeder Anmeldung holt die Integration alle Werte seit dem letzten Mal. Es
  geht nichts verloren, denn das Portal behält sie.
- 30 Tage nach der letzten Anmeldung bittet Home Assistant um die nächste.
- Früher geht es jederzeit: Einstellungen → Geräte & Dienste → EW Rothrist
  Smart Meter → ⋮ → **Neu konfigurieren**.
- Dazwischen zeigen die Sensoren, was zuletzt bekannt war.

Von sich aus fordert die Integration nie einen Code an.

## Wichtig vorweg: keine Echtzeitdaten

Das Portal zeigt den Stromverbrauch **frühestens am Folgetag**. Diese
Integration kann daher **keine Live-Leistung** liefern.

Weil die Daten nachträglich eintreffen, wären normale Sensor-Zustände
falsch. Die Integration importiert die Werte deshalb als **externe
Langzeit-Statistik** (`ewrothrist:<messpunkt>_energy`), rückwirkend und
stundengenau, damit sie im Energie-Dashboard korrekt einsortiert werden.

Für **Wasser** kennt das Portal nur die abgerechnete Menge, also einen Wert pro
Abrechnung (normalerweise pro Quartal). Er steht in der Statistik
`ewrothrist:<messpunkt>_water` am letzten Tag der Abrechnungsperiode.

Wer Sekundenwerte braucht: Die Smart Meter haben eine lokale
**Kundenschnittstelle (CII)**, die standardmässig gesperrt ist und bei der
EW Rothrist freigeschaltet werden kann. Daran lässt sich ein lokaler Leser
(z. B. ESPHome) anschliessen. Diese Integration bleibt daneben für die
abrechnungsgenauen Werte nützlich.

## Installation

### Über HACS (empfohlen)

1. HACS → Integrationen → ⋮ → **Benutzerdefinierte Repositories**
2. Repository `https://github.com/gyshey/ha-ewrothrist`, Kategorie
   **Integration** → Hinzufügen
3. „EW Rothrist Smart Meter" installieren, Home Assistant neu starten

### Manuell

Den Ordner `custom_components/ewrothrist/` nach `/config/custom_components/`
kopieren und Home Assistant neu starten.

## Einrichtung

Einstellungen → Geräte & Dienste → **Integration hinzufügen** → „EW Rothrist
Smart Meter" → E-Mail-Adresse und Passwort des Kundenportals eingeben, danach
den Code aus der E-Mail. Benötigt Home Assistant 2025.11 oder neuer.

Der Messpunkt wird automatisch aus dem Portal gelesen. Beim ersten Lauf
importiert die Integration die eingestellte Historie. Das dauert für ein Jahr
etwa eine halbe Minute.

### Optionen

| Option | Standard | Bedeutung |
|---|---|---|
| Abrufintervall | 60 min | 15 bis 240 Minuten, solange die Anmeldung gilt. Öfter bringt keine neueren Werte. |
| Historie | 365 Tage | So weit zurück werden Stromwerte geholt. Nach jeder Anmeldung wird die ganze Zeit nochmals verglichen, falls das Portal Werte nachgeliefert hat. |

## Energie-Dashboard

Einstellungen → Dashboards → **Energie** → *Stromnetz → Netzbezug
hinzufügen* → Statistik `EW Rothrist Verbrauch CH…` auswählen. Sie erscheint
dort als **Statistik**, nicht als Sensor-Entität.

> ⚠️ **Doppelzählung vermeiden:** Home Assistant *summiert* alle
> eingetragenen Netzbezugs-Quellen. Wer den Netzbezug bereits lokal misst
> (Shelly 3EM, Shelly EM, P1-Leser …), darf den EWR-Zähler **nicht
> zusätzlich** eintragen — sonst wird derselbe Strom doppelt gezählt.
> Entweder die lokale Messung ersetzen, oder den EWR-Wert nur zum Vergleich
> in einer `statistics-graph`-Karte nutzen.

Für das Wasser: *Wasserverbrauch → Wasserquelle hinzufügen* → Statistik
`EW Rothrist Wasser CH…`. In der Jahresansicht erscheint ein Balken pro
Abrechnung.

## Entitäten

Ergänzend zur Statistik:

| Entität | Bedeutung |
|---|---|
| Letzte Leistung | Durchschnittliche Leistung in der letzten gelieferten Stunde |
| Daten aktuell bis | Ende der letzten gelieferten Stunde |
| Verbrauch gestern | Tagessumme des Vortags, leer, solange sie fehlt |
| Verbrauch heute (Teildaten) | Bleibt leer, weil das neue Portal den laufenden Tag nicht zeigt |
| Wasserverbrauch letzte Abrechnung | Kubikmeter, mit Beginn und Ende der Abrechnungsperiode als Attribute |

## Wie es funktioniert

Die Integration verwendet dieselbe JSON-Schnittstelle wie die Webseite des
Portals.

- **Anmeldung:** Die Integration erneuert sie bei jedem Abruf, bis das Portal sie
  nach zehn Stunden beendet. Sie speichert die Anmeldung, damit ein Neustart von
  Home Assistant keinen neuen Code braucht.
- **Passwort:** Home Assistant speichert es wie bei anderen Integrationen
  unverschlüsselt in seiner Konfiguration. Verwende deshalb ein eigenes Passwort
  für das Portal.
- **Strom:** Bei jedem Abruf holt sie die letzten 14 Tage vor dem neusten Wert
  nochmals, weil das Portal vorläufige Werte später ersetzt. Beim zweiten Abruf
  nach der Anmeldung vergleicht sie die ganze eingestellte Historie.
- **Lücken:** Für Stunden, zu denen das Portal keinen Wert hat, bleibt stehen,
  was Home Assistant schon kennt. Die laufende Summe nimmt darum nie ab.
- **Zeitumstellung:** Das Portal liefert die Zeiten mit ihrem Abstand zur
  Weltzeit. Tage mit 23 oder 25 Stunden stimmen deshalb.
- **Zertifikat:** Dem Portal fehlt in der Antwort ein Zwischenzertifikat. Die
  Integration bringt es mit, damit die Verbindung geprüft werden kann.

## Mitwirken

Fehlerberichte und Pull Requests sind willkommen. Da die Integration am
Portal hängt, kann eine Änderung seitens der EW Rothrist das Auslesen
brechen. Eine (anonymisierte) Antwort des Portals hilft dann sehr.

Die Tests laufen ohne Home Assistant, ohne Netzwerk und ohne Abhängigkeiten
(Python 3.12 oder neuer):

```bash
python3 -m unittest discover tests
```

## Lizenz

MIT — siehe [LICENSE](LICENSE).

[hacs-badge]: https://img.shields.io/badge/HACS-Custom-41BDF5.svg
[hacs-url]: https://github.com/hacs/integration
[validate-badge]: https://github.com/gyshey/ha-ewrothrist/actions/workflows/validate.yml/badge.svg
[validate-url]: https://github.com/gyshey/ha-ewrothrist/actions/workflows/validate.yml
