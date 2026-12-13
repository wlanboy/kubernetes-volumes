# kubernetes-volumes

CLI, die PersistentVolumeClaims (und die zugehörigen gebundenen
PersistentVolumes) für einen Namespace anzeigt — oder für alle Namespaces, auf
die Zugriff besteht — und dabei auffällige/ungesunde Ressourcen markiert.

## Was geprüft wird

- **PVC-Status**: hängender `Pending`-Zustand (auch bei fehlender
  StorageClass, fehlender Default-StorageClass oder `storageClassName: ""` ohne
  passendes PV), `Lost`, oder hängendes `Terminating`.
- **PV-Status**: `Released`-Volumes (Claim gelöscht, Daten bleiben erhalten —
  erfordert manuelle Bereinigung) und `Failed`-Volumes.
- **Inkonsistenzen**: PVC/PV-Access-Mode-Mismatches.
- **Resize**: fehlgeschlagene Vergrößerungen (`status.allocatedResourceStatuses`,
  `ControllerResizeError`/`NodeResizeError`), Resize-Anfragen auf StorageClasses mit
  `allowVolumeExpansion: false` und Anfragen, die kein Resizer bearbeitet. Ein laufender
  oder auf den nächsten Mount wartender Resize erscheint nur als Hinweis.
- **Pod-Volume-Referenzen**: laufende Pods, die eine ConfigMap, ein Secret oder
  eine PVC mounten, die im Namespace nicht existiert, auch über `projected`-Volumes.
  Pods in `Succeeded`/`Failed` werden nicht geprüft.
- **Events**: Warning-Events wie `FailedMount`, `FailedAttachVolume`,
  `ProvisioningFailed`. `VolumeFailedDelete`-Events hängen am PersistentVolume
  und erscheinen deshalb bei den PV-Problemen.

Funktioniert sowohl mit reinem Kubernetes als auch mit OpenShift — PVCs/PVs
sind auf beiden Plattformen Core-API-Objekte.

## Verwendung

```sh
uv run main.py                          # alle erreichbaren Namespaces scannen
uv run main.py -n my-namespace          # einen einzelnen Namespace scannen
uv run main.py --problems-only          # nur PVCs/Events/Pods mit Problemen anzeigen
uv run main.py --no-events --no-pod-checks  # Prüfungen überspringen, die zusätzliche RBAC-Rechte benötigen
uv run main.py --insecure-skip-tls-verify   # bei selbstsignierten Cluster-Zertifikaten
uv run main.py -o json                  # Ergebnis als JSON
```

Mit `uv run main.py --help` werden alle Optionen angezeigt. Nach `uv tool install .`
steht das Tool auch als `kubernetes-volumes` zur Verfügung.

### Exit-Codes

| Code | Bedeutung |
|------|-----------|
| 0 | alles in Ordnung |
| 1 | mindestens ein Problem gefunden |
| 2 | Fehler, z. B. keine Kubernetes-Konfiguration oder keine Namespaces ermittelbar |
| 3 | keine Probleme gefunden, aber nicht alle Daten abrufbar (siehe „Fetch errors“) |

### Rechte

Ohne `-n` listet das Tool jede Ressourcenart mit einem clusterweiten Aufruf
(seitenweise, 500 Objekte pro Seite). Ist das nicht erlaubt, fragt es pro
Namespace parallel ab. Fehlen Rechte auf Cluster-Ebene (StorageClasses,
PersistentVolumes), überspringt das Tool die davon abhängigen Prüfungen und
nennt sie unter „Fetch errors“, statt jede PVC als fehlerhaft zu melden.
Von Secrets und ConfigMaps werden nur die Metadaten abgerufen, nie die Inhalte.

## Testen gegen einen echten Cluster

`test.sh` baut im aktuellen kube-Context einen Namespace `volumes-test` mit
mehreren StorageClasses sowie sämtlichen guten/schlechten Fällen auf, die
oben beschrieben sind (fehlende StorageClass, nicht unterstützter Access
Mode, eine Lost-PVC durch ein force-gelöschtes PV, ein Released-PV, eine
hängende Terminating-PVC, ein hängender Resize, verwaiste
ConfigMap-/Secret-/PVC-Referenzen sowie die passenden „eigentlich alles
in Ordnung"-Gegenstücke). `testdelete.sh` baut alles wieder ab, einschließlich
der cluster-weiten PVs und StorageClasses.

```sh
./test.sh                               # Szenario aufbauen (benötigt einen echten Cluster, z. B. kind)
uv run main.py -n volumes-test          # prüfen — erwartete Ergebnisse siehe Ausgabe von test.sh
./testdelete.sh                         # aufräumen
```

Beide Skripte berücksichtigen die Umgebungsvariablen `KUBE_CONTEXT`
(zu verwendender kubectl-Context) und `NAMESPACE` (Standard: `volumes-test`).
Entwickelt und getestet gegen einen lokalen `kind`-Cluster, dessen
Standard-StorageClass den `rancher.io/local-path`-Provisioner verwendet.

## Entwicklung

Der Code liegt im Paket `kubernetes_volumes/`:

| Modul | Inhalt |
|-------|--------|
| `kube.py` | Konfiguration, gemeinsamer API-Client, Paginierung, Abfrage nur der Metadaten |
| `collect.py` | Abruf der Rohdaten, clusterweit mit Rückfall auf einzelne Namespaces |
| `detection.py` | Erkennungsregeln ohne API-Zugriffe |
| `models.py` | Datenklassen |
| `output.py` | Text- und JSON-Ausgabe, Zählung, Exit-Code |
| `cli.py` | Argumente und Ablauf |

```sh
uv run pytest
uv run ruff check
uv run pyright
```
