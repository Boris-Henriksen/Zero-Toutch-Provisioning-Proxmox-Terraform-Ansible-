# Infrastruktur Portal

FastAPI-backend + Vite-frontend til zero-touch bare-metal provisioning (PXE/dnsmasq)
af Proxmox-noder, samt Terraform-styring af VM'er med kode-/planpreview og godkendelse.

Kun kildekoden ligger i dette repository. ISO'er og genererede boot-images ligger
ikke i Git - se `.gitignore`. De skal tilføjes eller genereres på hver ny maskine.

## Installation på en ny maskine (Debian/Ubuntu, arm64 eller amd64)

```bash
git clone <repo-url> portal
cd portal
sudo ./install.sh
```

`install.sh` gør følgende:

1. Installerer systempakker: `python3`, `nodejs`/`npm`, `dnsmasq`, `ipxe`, `nginx`, `xorriso`
   samt `proxmox-auto-install-assistant` (hentes fra Proxmox' pakkearkiv og SHA256-verificeres).
   Terraform CLI installeres også fra HashiCorps officielle udgivelse med SHA256-kontrol.
2. Opretter et Python virtualenv (`venv/`) og installerer `backend/requirements.txt`.
3. Bygger frontend (`npm ci && npm run build` i `frontend/`).
4. Opretter `storage/{isos/proxmox,isos/ubuntu,cloudimg,extracted,discovery,tftpboot}` og kopierer `ipxe.efi`
   (UEFI) og `undionly.kpxe` (legacy BIOS) fra apt-pakken `ipxe`. dnsmasq vælger
   automatisk den rigtige ud fra klientens arkitektur (DHCP option 93).
5. Deaktiverer systemets `dnsmasq.service` (portalen starter sin egen dnsmasq-proces
   pr. PXE-session).
6. Installerer og starter en systemd-service (`portal-backend.service`) der kører
   `uvicorn main:app` på port 8000.
7. Konfigurerer nginx til at servere frontend'en på port 80 og proxy'e
   `/api/`, `/proxmox/` og `/auto-installer.ipxe` videre til backend'en (uden
   størrelsesgrænse på uploads, så ISO-filer kan uploades fra setup-siden).

Efter installation er portalen tilgængelig på `http://<server-ip>/`.

## Efter installation

Åbn portalen. Mangler der ISO-filer, starter den på en **setup-side** (kan senere åbnes
via knappen *Setup / ISO-filer*). For hver fil kan man trække den ind / vælge den, eller
indsætte et download-link, så serveren selv henter den. En progress bar viser fremskridtet.

- **Proxmox VE ISO** gemmes i `storage/isos/proxmox/` - kun ISO'er herfra vises i
  portalens dropdown.
- **Ubuntu Server amd64 live ISO** gemmes i `storage/isos/ubuntu/`, hvorefter serveren
  automatisk kører `scripts/prepare-discovery-image.sh` (udpakker kernel/initrd og
  hardlinker ISO'en til `storage/discovery/ubuntu-live.iso`, som live-systemet henter sit
  rootfs fra over HTTP - kræver ~4 GB RAM på noden). ARM64 ISO'er afvises.

- **Ubuntu cloud image** (golden image til VM'er) hentes automatisk i samme version som
  live-ISO'en fra cloud-images.ubuntu.com og SHA256-tjekkes (`storage/cloudimg/`). I Step 2
  bygger knappen *Byg template* en minimal cloud-init template (`ubuntu-<version>-cloudinit`,
  VM 9000). Vælg node og storage i *Template-placering*: listen hentes fra nodernes aktive
  VM-storage og viser de faktiske navne (lokal storage pr. node og delt storage som Ceph-poolen
  fra Step 1). Som standard vælges første node og Ceph-poolen, ellers lokal storage.
  Efter bygning vises placeringen i en låst dropdown; en eksisterende template flyttes ikke.
  Template-status hentes ved sideindlæsning; byggeknappen er låst, indtil status og placering
  er kendt, og låses straks igen ved start af en bygning.
  Terraform kloner fra templaten. Lokal storage er nodebundet; kloning til andre noder kan
  kræve flytning af diske eller delt storage.

Filer kan stadig lægges ind manuelt (Proxmox i `storage/isos/proxmox/`, Ubuntu via
`sudo ./scripts/prepare-discovery-image.sh /sti/til/ubuntu-live-server-amd64.iso`).
ISO'er fra det gamle layout (direkte i `storage/isos/`) flyttes automatisk.

## Sådan virker provisioneringen (Step 1)

1. **Discovery:** Indtast nodernes MAC-adresser og tryk *Start Discovery*. Noderne PXE-booter
   Ubuntu live, rapporterer deres diske og venter (status vises på nodens skærm).
2. **Udfyld** hostname, statisk IP og OS-disk pr. node, samt de fælles felter (gateway, DNS,
   root password, domæne, e-mail, filsystem, samt tastatur/land/tidszone via søgbare dropdowns).
   Sæt evt. flueben i **Opret Cluster?** og vælg under hver node om den skal bruges i Ceph og
   hvilke OSD-diske (de slettes). *Start Proxmox Auto-Installation* er låst indtil alle noder
   har rapporteret klar, og manglende felter markeres med rødt når der trykkes.
3. **Start Proxmox Auto-Installation:** Portalen bygger en PXE-version af Proxmox ISO'en med
   `proxmox-auto-install-assistant prepare-iso --pxe` (ca. 2 min første gang, caches i
   `storage/extracted/<iso>-auto/`). Formularen låses (åbnes igen hvis en node fejler).
   Noder i discovery gør den valgte OS-disk ikke-bootbar, sætter næste boot til netværk
   (`efibootmgr`) og genstarter ind i installeren; slukkede noder skal blot tændes og
   PXE-bootes. Installeren henter sin svarfil fra `POST /api/baremetal/answer` (matcher på MAC).
   Fremskridt for hver node vises i boksen *Installationsstatus*.
4. Efter installationen melder noden sig via Proxmox' post-installation webhook og kører et
   **first-boot script** (`backend/templates/first-boot.sh`), der skifter til
   no-subscription repo, kører `apt full-upgrade` (så f.eks. `libpve-storage-perl` kan læse
   Ceph 20's nøgler) og installerer Ceph-pakkerne på Ceph-noder. Noderne PXE-booter
   ikke ind i installeren igen. PXE/DHCP stoppes automatisk når alle noder er installeret.
5. **Cluster & Ceph** oprettes automatisk via Proxmox' REST API (`backend/proxmox_cluster.py`)
   når alle noder er klar: cluster, join (venter på quorum og prøver igen ved fejl), Ceph init
   (public network beregnes ud fra nodernes IP/netmaske), monitorer/managers, OSD'er, pool og
   RBD-storage - som til sidst tjekkes aktiv på alle noder, og at alle placement groups er aktive.
   De valgte OSD-diske slettes helt (inkl. gamle OSD'er/LVM fra et tidligere cluster), medmindre
   disken allerede er en OSD i det nuværende cluster. Midlertidige fejl (f.eks. en pve-ssl.pem der
   ikke er synkroniseret endnu) prøves automatisk igen op til 4 gange med 30 sek. pause. Fejler
   det stadig, kan det køres igen fra UI'et (allerede oprettede dele springes over).

**Slet konfiguration og start forfra** starter helt fra begyndelsen: PXE/DHCP stoppes, al
konfiguration slettes (session, root password, dnsmasq-filer, browserens gemte formular og
Terraform-filer, planer og state fra Step 2), og alle filer fra setup-siden slettes (Proxmox-
og Ubuntu-ISO'er, discovery-image, cloud image og forberedte installere) - portalen åbner derefter
på setup-siden, hvor ISO'erne skal uploades igen. Kørende cluster-/template-jobs stoppes ved
deres næste trin. Reset afvises mens Terraform, en upload/download eller klargøring af installer kører.
Reset udfører ikke `terraform destroy`: eksisterende VM'er bliver på Proxmox, men portalens
Terraform-state glemmes. Brug serviceplanen til at slette VM'er før reset, hvis de ikke skal beholdes.
Igangværende installationer
afbrydes: noder i discovery venter på en ny discovery, og noder der allerede
har skrevet Proxmox til disken sletter det igen ved første opstart (registreres i
`storage/aborted-nodes.json`). Færdige noder glemmes og kan rediscoveres ved at PXE-boote dem.

Session-data ligger i `/tmp/portal_pxe/` (`nodes.json`, `dnsmasq.log`); root password
gemmes separat i `secrets.json` med mode 0600.

**Frontend-ændringer:** nginx serverer en kopi i `/var/www/portal`, så efter
`npm run build` i `frontend/` skal den kopieres fra projektets rodmappe:
`sudo cp -a frontend/dist/. /var/www/portal/`
(eller kør `sudo ./install.sh` igen). Backend-ændringer kræver
`sudo systemctl restart portal-backend`.

## VM'er og services via Terraform (Step 2)

1. Byg templaten. Node, storage og netværksbro pr. service hentes derefter fra de faktiske
   noder. API-adresse, subnet/netmaske, gateway, DNS og domæne kommer fra Step 1.
2. Øverste tabel viser de **forberedte service-VM'er**, som er mål for senere Ansible-playbooks
   og integration med hinanden. Markér de services, der skal eksistere.
   **Tilføj ekstra VM** tilføjer en række i en separat tabel nedenunder, også når portalen
   åbnes via almindelig HTTP på serverens LAN-adresse. Vælg navn, node, storage, bro, CPU, RAM og disk.
   Vælg SSH-bruger (standard `ubuntu`). **Giv portalserveren SSH-adgang til VM'erne (anbefalet)**
   opretter en Ed25519-nøgle på portalserveren ved generering af planen og genbruger den ved senere planer.
   Kun den offentlige nøgle sættes på VM'ernes valgte SSH-bruger via cloud-init ved oprettelse.
   Du kan indsætte dine egne offentlige nøgler nedenunder som ekstra adgang; uden portaladgang
   skal du angive mindst én egen nøgle til de valgte VM'er. Feltet vokser automatisk med indholdet
   og kan ikke trækkes større manuelt.
   Portaladgang er tilvalgt for nye formularer; tidligere gemte valg får ikke automatisk ny adgang.
   IP kan vælges pr. service eller tildeles fra Start-IP; kendte infrastrukturadresser springes over.
   Kontrollér selv, at adresserne ikke bruges af andre maskiner på netværket.
   Som standard skal der vælges en node for hver markeret VM, før en plan kan genereres.
   Slå **Fordel valgte VM'er ligeligt på noder** til for løbende at fordele markerede VM'er
   fra begge tabeller på de hentede noder, så antallet højst varierer med én VM.
   Fordelingen tager ikke højde for CPU/RAM-belastning. Når den slås fra, skal der vælges
   noder igen for de markerede VM'er. Storage og bro forbliver synlige, men er låst indtil
   en node vælges. Valgene bevares, hvis de findes på målnoden; ellers vælges nodens første
   mulighed. Ingen VM'er ændres før plan og godkendelse.
   Som standard udføres VM-ændringer én ad gangen. Med **Udfør VM-ændringer parallelt**
   udfører Terraform op til 4 uafhængige ændringer samtidigt, også sletninger; det kan belaste
   netværk og storage. Grænsen findes, fordi Proxmox kun opretter én disk ad gangen på en delt
   storage (cluster-lås), så mange samtidige kloner på Ceph fejler med
   `cfs-lock 'storage-...' error: got lock request timeout`. Nye kloner prøves desuden op til
   3 gange af Proxmox (`clone.retries`). Før hver udførelse sletter portalen efterladte
   cloud-init-drev (`vm-<id>-cloudinit`) uden tilhørende VM på de valgte storages; en fejlet klon
   kan efterlade dem, så næste klon med samme VM-id fejler med `rbd create ... File exists`.
   Datadiske uden VM slettes ikke. Valget gemmes i planen, så en ændring kræver en ny plan.
   Terraform-kørsler har stadig en timeout på 30 minutter, også når parallel udførelse er valgt.
3. **Generér Terraform-kode og plan** viser `main.tf` samt `vm-<VM-navn>.tf` for hver markeret
   service. Backend kører `terraform init`, `validate` og `plan` i baggrunden. Intet ændres i
   Proxmox endnu. Log og planens oprettelser, ændringer og sletninger vises i portalen.
   Navne kontrolleres mod de markerede VM'er og eksisterende VM'er/containere i Proxmox;
   en portaladministreret VM må beholde sit eget navn. Et optaget navn skal ændres, før
   planen genereres; kontrollen gentages ved godkendelse. De interne Terraform-id'er bevares,
   også når et fil- eller VM-navn ændres.
4. Gennemse kode og plan, og tryk **Godkend og opret / opdater VM'er**. Hvis planen sletter eller
   erstatter VM'er, skal sletning af VM'er og deres diske også bekræftes med et særskilt flueben.
   Kun den gemte, viste plan kan udføres; ændrede formularvalg kræver en ny plan.
   En statuslinje tæller VM-oprettelser, efterhånden som Terraform melder dem færdige; den
   omfatter ikke eksisterende VM'er eller rene ændringer/sletninger og viser ikke, om
   Ubuntu eller tjenesterne er færdigkonfigureret. Fejl vises i en rød boks.
5. Senere kan en service tilføjes, redigeres eller fravælges/fjernes og en ny plan genereres.
   Terraform-state genbruges, og eksisterende services beholder deres tildelte IP-adresser.
   En fravalgt service slettes først efter godkendelse af en plan, der viser sletningen.
   VM'er, som ikke er oprettet i portalens Terraform-state, administreres ikke af dette flow.

Der bruges `bpg/proxmox` (fast version i `backend/terraform_runner.py`), som understøtter Proxmox 9
og fuld kloning mellem noder. Provider-login gives via miljøvariabler fra det gemte Step 1-login;
root-password skrives ikke i Terraform-filer, preview eller kommandolinjer.
Filer, plan og state gemmes i en privat mappe under `storage/terraform/<id>/` og skal bevares
mellem kørsler. Samtidige Terraform-kørsler/reset afvises. Kloner oprettes sekventielt, eller op til 4 ad gangen
med parallel udførelse.

Portalens private SSH-nøgle ligger i `storage/terraform/ssh/id_ed25519` (mode 0600,
mappe 0700), uden adgangskode til senere automatisering. Den sendes aldrig til browseren,
Terraform-filerne eller VM'erne og er ignoreret af Git. Tag en sikker backup, hvis adgangen skal
bevares; en manglende nøgle fra en tidligere plan giver en fejl i stedet for automatisk rotation.
**Slet konfiguration og start forfra** sletter også dette nøglepar, men ikke de fjernoprettede VM'er.
Fravalg af portaladgang ændrer de næste genererede cloud-init-data; det er ikke en garanti for
at tilbagekalde en nøgle i en allerede kørende VM. Fjern den dér fra brugerens `authorized_keys`.
Nøglen forbereder senere Ansible-adgang; dette trin udfører ikke et SSH-login eller Ansible.

Step 2 opretter Ubuntu-VM'er med cloud-init; navne som Zabbix/Passbolt er servicevalg, ikke
installation af applikationerne. Ansible køres ikke i dette trin.
Ekstra VM'er har ingen applikations-playbook: deres særlige applikation skal installeres og
konfigureres manuelt. Fælles registrering i IPAM og installation/konfiguration af SNMP til
Zabbix er mulige senere integrationer, men er ikke implementeret i dette trin.
Eksisterende ekstra VM-rækker flyttes automatisk til den separate tabel uden at ændre deres
Terraform-id'er, IP-adresser eller storagevalg.

På en eksisterende portal installeres Terraform én gang med:
```bash
sudo bash scripts/install-terraform.sh
```

Tests:
```bash
venv/bin/python -m unittest discover -s backend -p 'test_*.py'
npm test --prefix frontend
```

## Nyttige kommandoer

```bash
journalctl -u portal-backend -f   # backend-logs
sudo cat /tmp/portal_pxe/dnsmasq.log   # DHCP/TFTP-log for PXE
systemctl status portal-backend
systemctl status nginx
```

## Sikkerhedsnote

`portal-backend.service` kører som `root`, fordi backend'en selv udfører
privilegerede operationer (mount af ISO-filer, samt DHCP/TFTP via `dnsmasq`
på port 67/69). Portalen bør derfor kun eksponeres på et internt/administrativt
netværk.
