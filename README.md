# kubernetes-volumes

CLI, die PersistentVolumeClaims (und die zugehörigen gebundenen
PersistentVolumes) für einen Namespace anzeigt — oder für alle Namespaces, auf
die Zugriff besteht — und dabei auffällige/ungesunde Ressourcen markiert.

## Was geprüft wird

- **PVC-Status**: hängender `Pending`-Zustand (auch bei fehlender
  StorageClass), `Lost`, oder hängendes `Terminating`.
- **PV-Status**: `Released`-Volumes (Claim gelöscht, Daten bleiben erhalten —
  erfordert manuelle Bereinigung) und `Failed`-Volumes.
- **Inkonsistenzen**: PVC/PV-Access-Mode-Mismatches sowie Resize-Anfragen, die
  von einer StorageClass nicht unterstützt werden (`allowVolumeExpansion:
  false`).
- **Pod-Volume-Referenzen**: Pods, die eine ConfigMap, ein Secret oder eine
  PVC mounten, die im Namespace nicht mehr existiert.
- **Events**: Warning-Events wie `FailedMount`, `FailedAttachVolume`,
  `ProvisioningFailed`, `VolumeFailedDelete`.

Funktioniert sowohl mit reinem Kubernetes als auch mit OpenShift — PVCs/PVs
sind auf beiden Plattformen Core-API-Objekte.

## Verwendung

```sh
uv run main.py                          # alle erreichbaren Namespaces scannen
uv run main.py -n my-namespace          # einen einzelnen Namespace scannen
uv run main.py --problems-only          # nur PVCs/Events/Pods mit Problemen anzeigen
uv run main.py --no-events --no-pod-checks  # Prüfungen überspringen, die zusätzliche RBAC-Rechte benötigen
uv run main.py --insecure-skip-tls-verify   # bei selbstsignierten Cluster-Zertifikaten
```

Mit `uv run main.py --help` werden alle Optionen angezeigt.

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
