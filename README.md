# Stockbeheer

Eenvoudig lokaal stockbeheer (productgroepen, in/uit boeken, kwartaaloverzicht,
inventaris, lage stock, barcodes, import uit onFact). Draait volledig op de eigen pc;
gegevens staan in `data/stock.db` en worden nooit naar deze repository gestuurd.

## Updates
Het programma kijkt bij het opstarten naar `update.json` in deze repository.
Een update vervangt alleen `app.py`, `start.bat` en `static/index.html`.

Nieuwe versie publiceren:

    python publiceer.py 1.3.1 "Wat er nieuw is"

Dat zet het versienummer, maakt `stockbeheer-update.zip`, maakt een GitHub-release
met die zip en zet daarna `update.json` (met SHA-256-controle) op main.
