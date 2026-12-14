# JabaSoft.ImageFunn (beeldservice) — regels voor lokale AI (Goose, Hermes)

Dit project hoort bij Jabasoft. De volledige regels staan in `C:\Repos\Jabasoft.Brug\AGENTS.md`; lees die
eerst. Ze gelden hier ook, met deze verschillen:

- Hoofdtak is `feature/een-applicatie`: maak je eigen tak daarvandaan
  (`git switch feature/een-applicatie`, dan `git switch -c model/JJJJ-MM-DD-korte-omschrijving`).
  Nooit rechtstreeks op `feature/een-applicatie`, `main` of `master` werken.
- Bouwen/controleren: Python: `ImageFunn.Image\.venv\Scripts\python.exe -m py_compile <gewijzigde bestanden>`. De Brug start de service zelf; start hem niet los op poort 5330.
- Versie: gaat vanzelf (de tijd van de laatste wijziging aan de .py-bestanden).
- Werklog: `WERKLOG.md` in deze map, in dezelfde vorm als in de Brug.
- Niets in `ImageFunn.Image\modellen` of `.venv` verwijderen of downloaden zonder dat de opdracht erom vraagt.

De tag `terugzetpunt-2026-12-10` is het vaste terugzetpunt. Raak hem nooit aan.
