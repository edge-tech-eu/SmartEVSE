[English](../en/firmware-update.md) · Nederlands

# Firmware-update

De firmware van de laadcontroller wordt bijgewerkt via Modbus, over dezelfde RS485-bus waarmee je hem aanstuurt. Je hoeft de print niet te openen en hebt geen programmer nodig. De flasher staat bij de [releases](https://github.com/edge-tech-eu/SmartEVSE/releases) van deze repository als `EdgeModBusFlasher.jar`. De firmware die hij installeert, zit in de jar als `data/main.hex`.

## Wat je nodig hebt

- Java (versie 11 of nieuwer) op een pc: Windows, macOS of Linux.
- Een USB-naar-RS485-adapter op de Modbus-bus van de lader, aangesloten op GND, A en B. Of een RS485-netwerkgateway, zie [hieronder](#via-een-rs485-netwerkgateway).
- Geen andere Modbus-master actief tijdens de update. Stop eerst evcc, Home Assistant of je eigen controller: een Modbus-bus heeft één master.

## Flashen

```sh
java -jar EdgeModBusFlasher.jar            # macOS / Linux: gebruikt de eerste tty.usbserial-* / ttyUSB*-poort
java -jar EdgeModBusFlasher.jar COM5       # Windows, of om een poort te kiezen: het argument wordt vergeleken met de poortnamen
```

De flasher:

1. zoekt de lader en leest de firmwareversie;
2. zet hem in de **bootloader**, die altijd antwoordt op adres **240** (0xF0) op **9600 baud**;
3. schrijft de firmware in 224 pagina's van 128 bytes (ongeveer 40 s) en controleert die;
4. start de nieuwe firmware.

Daarna toont register `0x0005` de nieuwe versie. Het Modbus-adres en de instellingen (`0x0204`) blijven behouden.

De flasher werkt op 9600 baud. Laders op de bus van een EdgeTech-sitecontroller (EVSE-SC-02, 19200 baud) krijgen hun updates van de sitecontroller.

**Een andere firmwareversie.** Om een andere `.hex` te installeren, vervang je `data/main.hex` in de jar (een jar is een zipbestand): hernoem je bestand naar `main.hex` en zet het in de map `data/` van de jar, bijvoorbeeld met `zip EdgeModBusFlasher.jar data/main.hex`.

**Als een update wordt onderbroken** (stroom, kabel, netwerk), blijft de lader in de bootloader staan: hij laadt niet en antwoordt alleen op adres 240. Start de flasher opnieuw. Die vindt geen applicatie, neemt het pad "already in bootloader mode?" en maakt de update af. Op onze testopstelling hebben we een update halverwege afgebroken; de tweede poging verliep normaal.

## Python-flasher

[tools/python-flasher](../../tools/python-flasher/) doet hetzelfde in Python (pymodbus), neemt elk `.hex`-bestand direct, en kan ook via TCP verbinden: met een Modbus TCP-gateway, of met `--rtu-over-tcp` met een gateway in transparante modus, zonder virtuele COM-poort.

```sh
python3 -m evse_flasher firmware.hex --serial COM5
python3 -m evse_flasher firmware.hex --tcp 192.168.1.50:8899 --rtu-over-tcp
```

## Via een RS485-netwerkgateway

Je kunt ook een lader bijwerken die alleen bereikbaar is via een RS485-naar-Ethernet-gateway (bijvoorbeeld een Elfin EW11), zonder het laadpunt te openen. We hebben dit op onze testopstelling getest, en een gebruiker heeft zijn wallbox zo bijgewerkt via een EW11.

- Zet de gateway in **transparante modus** (raw TCP-server, ook "transparent transmission"), **niet** in Modbus TCP-gatewaymodus. Zet de seriële kant op **9600 8N1**.
- Maak op de pc een virtuele COM-poort die met de gateway verbindt: op Windows bijvoorbeeld met het programma van de maker (USR-VCOM voor de EW11). Start de flasher met de naam van die poort: `java -jar EdgeModBusFlasher.jar COM7`.
- Stop alle andere software die met de gateway praat. Veel gateways accepteren maar één TCP-client.

Resultaten op de testopstelling (de eigen code van de flasher, via een TCP-naar-RS485-brug):

| Toegevoegde netwerkvertraging | Tijd voor een volledige update | Resultaat |
|---|---|---|
| geen | 39 s | OK |
| 50 ms per richting | 76 s | OK |
| 300 ms per richting (600 ms heen en terug) | 244 s | OK, geen time-outs |
| verbinding halverwege verbroken | | lader wacht in de bootloader; opnieuw starten OK |

**Voor controllers die via een gateway pollen:** laat een korte pauze (ongeveer 50 ms) tussen een antwoord en het volgende verzoek. Op onze testopstelling gingen verzoeken die direct na het vorige antwoord werden verstuurd soms verloren; met de pauze geen enkele. Voor normale aansturing blijft een bedrade RS485-bus de betere keuze, zie [Modbus-registerkaart](modbus-registers.md).
