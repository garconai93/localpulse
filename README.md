# LocalEvent

[localevent.ro](https://localevent.ro): evenimente din toate cele 320 de orașe ale României, actualizate zilnic. Site static (GitHub Pages), fără server.

## Cum funcționează

`.github/workflows/daily-events.yml` rulează zilnic:

1. `scripts/update_events.py` citește sursele, recunoaște orașul, stabilește categoria, elimină dublurile și scrie `events.json`.
2. `scripts/update_images.py` face miniaturi WebP pentru evenimentele viitoare și șterge pozele nefolosite.
3. `scripts/check_events.py` verifică rezultatul. Dacă e ceva greșit, nu se publică nimic și rămân datele de ieri.
4. `scripts/update_sitemap.py` scrie `sitemap.xml` pentru Google.

Dacă o sursă nu răspunde, se păstrează evenimentele ei viitoare din rularea anterioară.

## Surse

| Sursă | Ce afișăm |
|---|---|
| ticketstore.ro, startickets.ro, bilet.ro, eventbook.ro, iticket.ro | tot, cu miniatură și scurt fragment din descriere |
| teatrultandarica.ro, teatrul-odeon.ro, filarmonicabanatul.ro, teatruldramaturgilor.ro, filarmonicabotosani.ro | tot |

O sursă se oprește din `SOURCES`, în `scripts/update_events.py`, cu `"enabled": False`.
iabilet.ro, zilesinopti.ro și stiudelasorina.ro nu sunt folosite: termenii lor interzic preluarea conținutului fără acord scris. Pentru ultimele două codul există și se pornește cu `"enabled": True` după ce primim acordul.

## Dubluri și categorii

- Două evenimente sunt același dacă au același oraș, aceeași zi, oră apropiată și titluri care se potrivesc (sau aceeași sală și oră). Câștigă casa de bilete, nu agregatorul.
- Orele diferite ale aceluiași spectacol, în aceeași zi și în același loc, stau pe un singur card (`times`).
- Categoria vine din categoria oficială a sursei; titlul o corectează doar când spune clar altceva (copii, stand-up, sport).

## Rulare locală

```
pip install -r scripts/requirements.txt
python scripts/update_events.py --only bilet.ro --limit 20
python scripts/update_images.py && python scripts/check_events.py
python -m http.server
```

Link direct către un oraș: `https://localevent.ro/?oras=cluj-napoca`

Coordonate: [baza-de-date-localitati-romania](https://github.com/catalin87/baza-de-date-localitati-romania), corectate cu [GeoNames](https://www.geonames.org) (CC BY 4.0).
