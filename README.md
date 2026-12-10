# TeslaMate–Spritmonitor

Experimentele, zelfstandige Docker-dienst voor het vergelijken van TeslaMateApi-laadsessies met Spritmonitor. De webpagina groepeert sessies met dezelfde afgeronde kilometerstand en telt de aan de accu toegevoegde energie op.

**Status: preview, niet getest met een echte Spritmonitor-account of Docker.** Controleer resultaten zorgvuldig voordat je iets schrijft. Dit is geen Home Assistant-add-on en heeft geen automatische achtergrondimport: iedere toegestane laadbeurt moet afzonderlijk worden bevestigd.

## Veiligheid en beperkingen

- De laatste bestaande Spritmonitor-registratie en mogelijke duplicaten worden niet automatisch aangepast. Controleer deze handmatig; een later toegevoegde sessie bij dezelfde kilometerstand vereist eveneens handmatige controle.
- De dienst vraagt voor iedere dag tussen registraties expliciet of met een aanhanger is gereden; onbekend is niet hetzelfde als nee. Registreer ook het bandtype met ingangsdatum. Onvolledige of onzekere gegevens blokkeren schrijven.
- Kosten worden niet overgenomen. Energie is `charge_energy_added` (accu), niet noodzakelijk de energie gemeten door de laadpaal. Meerdere dagen of andere twijfelgevallen kunnen handmatige afhandeling vereisen.
- Een onzekere schrijfpoging wordt vergrendeld tegen opnieuw proberen. Controleer Spritmonitor zelf; een foutmelding betekent niet altijd dat er niets is opgeslagen.
- De lokale SQLite-database bevat gebruiksgegevens en een schrijflogboek. Maak hiervan een veilige back-up; verwijderen kan duplicaatbeveiliging aantasten. Verplaats of publiceer geen `.env` of database.
- De webinterface en leesroutes hebben geen eigen toegangsbeveiliging. Compose bindt daarom uitsluitend aan localhost en valideert de Host-header. Gebruik een SSH-tunnel of een goed beveiligde HTTPS-reverse-proxy met authenticatie; stel de dienst niet direct bloot aan het netwerk of internet. Ook het lokale beheertoken beschermt alleen wijzigingen, niet de leesroutes. Stel bij een proxy `SYNC_ALLOWED_HOSTS` expliciet in op de gebruikte hostnaam.
- TeslaMateApi is een externe integratie; wijzigingen in de API kunnen de koppeling breken. Controleer resultaten na updates.

## Installatie

Vereist: Docker Compose, een bereikbare [TeslaMateApi](https://github.com/tobiasehlert/teslamateapi), een [Spritmonitor-applicatietoken](https://spritmonitor.de/en/request_apptoken.html) en persoonlijk toegangstoken. Deel tokens nooit in issues of chat.

1. Kopieer `.env.example` naar `.env`, beperk de leesrechten (`chmod 600 .env`) en vul je eigen gegevens in. Genereer een lokaal beheertoken met `openssl rand -hex 32`. De auto-, tank- en brandstofsoort-ID's zijn via de betreffende API's op te vragen; controleer ze voordat je schrijft. Stel de lokale tijdzone in, bijvoorbeeld `Europe/Amsterdam`.
2. Start met `docker compose up -d --build`. De service gebruikt een persistent Docker-volume `sync-data`.
3. Open de lokale poort op de Docker-host, bijvoorbeeld via een SSH-tunnel vanaf je eigen computer: `ssh -L 8079:127.0.0.1:8079 <gebruiker>@<docker-host>`. Ga vervolgens naar `http://127.0.0.1:8079/` op je eigen computer. Pas de poort aan als je `SYNC_PORT` wijzigt.
4. Vul het lokale beheertoken in de pagina in, registreer bandtype en aanhangerdagen en controleer het overzicht. Schrijf uitsluitend na verificatie van de gegevens en van bestaande Spritmonitor-invoer.

Home Assistant kan eventueel een link naar een afgeschermde HTTPS-proxy tonen; dat is niet vooraf ingesteld. De toepassing bevat zelf geen TLS of gebruikerslogin.

## Ontwikkeling en SBOM

`requirements.txt` is een gehashte Python 3.12-lock. Tests: `python -m pip install -r requirements-dev.txt` en `python -m pytest -q`. `sbom.cdx.json` is een reproduceerbare CycloneDX 1.6-SBOM van de Python-applicatieafhankelijkheden; genereer opnieuw met `scripts/generate_sbom.sh`. De basisimage is vermeld, maar OS-pakketten, Python-stdlib en vooraf geïnstalleerde tools staan niet in deze SBOM. Maak voor een volledige inventaris een aanvullende scan van de daadwerkelijk gebouwde image.
