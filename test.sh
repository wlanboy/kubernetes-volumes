#!/usr/bin/env bash
# Builds a set of good- and bad-case PVCs/PVs/ConfigMaps/Secrets/Pods on a kind
# cluster so main.py's detection logic can be exercised end-to-end.
#
# Every case is something actually reproduced against rancher.io/local-path
# (the kind default provisioner) — see testdelete.sh for teardown.
set -euo pipefail

NAMESPACE="${NAMESPACE:-volumes-test}"
KUBECTL="kubectl"
if [ -n "${KUBE_CONTEXT:-}" ]; then
    KUBECTL="kubectl --context $KUBE_CONTEXT"
fi

echo "==> Namespace: $NAMESPACE"
$KUBECTL create namespace "$NAMESPACE" --dry-run=client -o yaml | $KUBECTL apply -f -

echo "==> StorageClasses"
# wfc-expandable / wfc-retain use WaitForFirstConsumer because local-path-provisioner
# needs a scheduled Pod to know which node to place the hostPath volume on — Immediate
# binding mode fails with "no node was specified" (see broken-immediate below).
$KUBECTL apply -f - <<'EOF'
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: wfc-expandable
provisioner: rancher.io/local-path
reclaimPolicy: Delete
volumeBindingMode: WaitForFirstConsumer
allowVolumeExpansion: true
---
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: wfc-retain
provisioner: rancher.io/local-path
reclaimPolicy: Retain
volumeBindingMode: WaitForFirstConsumer
allowVolumeExpansion: false
---
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: broken-immediate
provisioner: rancher.io/local-path
reclaimPolicy: Delete
volumeBindingMode: Immediate
allowVolumeExpansion: false
EOF

echo "==> Good cases: bound PVC (WaitForFirstConsumer, standard SC) + Pod"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: pvc-good-bound
spec:
  storageClassName: standard
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 20Mi
---
apiVersion: v1
kind: Pod
metadata:
  name: pod-good-bound
spec:
  containers:
    - name: c
      image: busybox
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - name: v
          mountPath: /data
  volumes:
    - name: v
      persistentVolumeClaim:
        claimName: pvc-good-bound
EOF

echo "==> Good case: ConfigMap volume that exists"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: ConfigMap
metadata:
  name: cm-good
data:
  hello: world
---
apiVersion: v1
kind: Pod
metadata:
  name: pod-cm-good
spec:
  containers:
    - name: c
      image: busybox
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - name: v
          mountPath: /cm
  volumes:
    - name: v
      configMap:
        name: cm-good
EOF

echo "==> Good case: Secret volume that exists"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: Secret
metadata:
  name: secret-good
stringData:
  password: hunter2
---
apiVersion: v1
kind: Pod
metadata:
  name: pod-secret-good
spec:
  containers:
    - name: c
      image: busybox
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - name: v
          mountPath: /secret
  volumes:
    - name: v
      secret:
        secretName: secret-good
EOF

echo "==> Good case: optional ConfigMap volume pointing at a missing ConfigMap (must NOT be flagged)"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: Pod
metadata:
  name: pod-good-optional-missing
spec:
  containers:
    - name: c
      image: busybox
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - name: v
          mountPath: /cm-optional
  volumes:
    - name: v
      configMap:
        name: cm-optional-does-not-exist
        optional: true
EOF

echo "==> Good case: PVC waiting for its first consumer (no Pod yet — must be an info note, not a problem)"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: pvc-good-waiting-for-consumer
spec:
  storageClassName: standard
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 10Mi
EOF

echo "==> Bad case: PVC referencing a StorageClass that does not exist -> stuck Pending"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: pvc-bad-missing-sc
spec:
  storageClassName: does-not-exist-sc
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 10Mi
EOF

echo "==> Bad case: PVC on a misconfigured Immediate-binding StorageClass -> ProvisioningFailed forever"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: pvc-bad-broken-sc
spec:
  storageClassName: broken-immediate
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 10Mi
EOF

echo "==> Bad case: PVC requesting ReadWriteMany (unsupported by local-path) -> ProvisioningFailed"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: pvc-bad-rwx-unsupported
spec:
  storageClassName: wfc-expandable
  accessModes: ["ReadWriteMany"]
  resources:
    requests:
      storage: 10Mi
---
apiVersion: v1
kind: Pod
metadata:
  name: pod-bad-rwx-unsupported
spec:
  containers:
    - name: c
      image: busybox
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - name: v
          mountPath: /data
  volumes:
    - name: v
      persistentVolumeClaim:
        claimName: pvc-bad-rwx-unsupported
EOF

echo "==> Bad case: Pod referencing a missing ConfigMap -> ContainerCreating + FailedMount"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: Pod
metadata:
  name: pod-bad-missing-cm
spec:
  containers:
    - name: c
      image: busybox
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - name: v
          mountPath: /cm
  volumes:
    - name: v
      configMap:
        name: cm-does-not-exist
EOF

echo "==> Bad case: Pod referencing a missing Secret -> ContainerCreating + FailedMount"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: Pod
metadata:
  name: pod-bad-missing-secret
spec:
  containers:
    - name: c
      image: busybox
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - name: v
          mountPath: /secret
  volumes:
    - name: v
      secret:
        secretName: secret-does-not-exist
EOF

echo "==> Bad case: Pod referencing a missing PVC -> ContainerCreating + FailedMount"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: Pod
metadata:
  name: pod-bad-missing-pvc
spec:
  containers:
    - name: c
      image: busybox
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - name: v
          mountPath: /data
  volumes:
    - name: v
      persistentVolumeClaim:
        claimName: pvc-does-not-exist
EOF

echo "==> Bad case: statically-bound PV/PVC pair, PV force-deleted while Bound -> PVC goes Lost"
$KUBECTL apply -n "$NAMESPACE" -f - <<EOF
apiVersion: v1
kind: PersistentVolume
metadata:
  name: pv-static-for-lost
spec:
  capacity:
    storage: 5Mi
  accessModes: ["ReadWriteOnce"]
  persistentVolumeReclaimPolicy: Retain
  storageClassName: manual-lost
  hostPath:
    path: /tmp/pv-static-for-lost
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: pvc-bad-lost
  namespace: $NAMESPACE
spec:
  storageClassName: manual-lost
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 5Mi
EOF

echo "    waiting for pvc-bad-lost to bind..."
$KUBECTL wait --for=jsonpath='{.status.phase}'=Bound "pvc/pvc-bad-lost" -n "$NAMESPACE" --timeout=60s
echo "    force-deleting pv-static-for-lost while still Bound..."
$KUBECTL patch pv pv-static-for-lost --type=merge -p '{"metadata":{"finalizers":[]}}'
$KUBECTL delete pv pv-static-for-lost --wait=false
sleep 2
$KUBECTL patch pv pv-static-for-lost --type=merge -p '{"metadata":{"finalizers":[]}}' 2>/dev/null || true

echo "==> Bad case: Retain-policy PVC deleted after binding -> Released PV (data kept, needs manual cleanup)"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: pvc-src-for-released
spec:
  storageClassName: wfc-retain
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 10Mi
---
apiVersion: v1
kind: Pod
metadata:
  name: pod-src-for-released
spec:
  containers:
    - name: c
      image: busybox
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - name: v
          mountPath: /data
  volumes:
    - name: v
      persistentVolumeClaim:
        claimName: pvc-src-for-released
EOF
echo "    waiting for pvc-src-for-released to bind..."
$KUBECTL wait --for=jsonpath='{.status.phase}'=Bound "pvc/pvc-src-for-released" -n "$NAMESPACE" --timeout=60s
echo "    deleting only the PVC (pod removed first so nothing blocks it)..."
$KUBECTL delete pod pod-src-for-released -n "$NAMESPACE" --wait=true --timeout=60s
$KUBECTL delete pvc pvc-src-for-released -n "$NAMESPACE" --wait=true --timeout=60s

echo "==> Bad case: PVC deleted while its Pod is still running -> stuck Terminating"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: pvc-bad-terminating
spec:
  storageClassName: standard
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 10Mi
---
apiVersion: v1
kind: Pod
metadata:
  name: pod-holds-terminating-pvc
spec:
  containers:
    - name: c
      image: busybox
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - name: v
          mountPath: /data
  volumes:
    - name: v
      persistentVolumeClaim:
        claimName: pvc-bad-terminating
EOF
echo "    waiting for pod-holds-terminating-pvc to be Ready (must be mounted, not just Bound, or the"
echo "    pvc-protection finalizer's pod-informer cache may not have caught up yet and the delete races through)..."
$KUBECTL wait --for=condition=Ready "pod/pod-holds-terminating-pvc" -n "$NAMESPACE" --timeout=60s
echo "    deleting the PVC while the Pod still uses it (pvc-protection finalizer blocks it)..."
$KUBECTL delete pvc pvc-bad-terminating -n "$NAMESPACE" --wait=false

echo "==> Bad case: resize requested beyond StorageClass support -> stuck 'in progress' forever"
$KUBECTL apply -n "$NAMESPACE" -f - <<'EOF'
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: pvc-bad-resize-stuck
spec:
  storageClassName: wfc-expandable
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 20Mi
---
apiVersion: v1
kind: Pod
metadata:
  name: pod-bad-resize-stuck
spec:
  containers:
    - name: c
      image: busybox
      command: ["sh", "-c", "sleep 3600"]
      volumeMounts:
        - name: v
          mountPath: /data
  volumes:
    - name: v
      persistentVolumeClaim:
        claimName: pvc-bad-resize-stuck
EOF
echo "    waiting for pvc-bad-resize-stuck to bind..."
$KUBECTL wait --for=jsonpath='{.status.phase}'=Bound "pvc/pvc-bad-resize-stuck" -n "$NAMESPACE" --timeout=60s
echo "    patching PVC to request more storage than local-path-provisioner will ever fulfil..."
$KUBECTL patch pvc pvc-bad-resize-stuck -n "$NAMESPACE" --type=merge -p '{"spec":{"resources":{"requests":{"storage":"40Mi"}}}}'

echo "==> Waiting a few seconds for pods/events to settle..."
sleep 15

echo
echo "==> Done. Run the tool against the test namespace with:"
echo "    .venv/bin/python main.py -n $NAMESPACE"
echo "    .venv/bin/python main.py -n $NAMESPACE --problems-only"
echo
echo "Expected findings (problems, not counting the two info-only good cases):"
echo "  - pvc-bad-missing-sc:      Pending, StorageClass does not exist"
echo "  - pvc-bad-broken-sc:       Pending, ProvisioningFailed event(s) (Immediate binding misconfigured for local-path)"
echo "  - pvc-bad-rwx-unsupported: Pending, ProvisioningFailed event(s) (RWX unsupported by local-path)"
echo "  - pvc-bad-lost:            Lost"
echo "  - pv-static-for-lost:      gone (deleted to force the Lost state above)"
echo "  - a Released PersistentVolume (claim: $NAMESPACE/pvc-src-for-released)"
echo "  - pvc-bad-terminating:     stuck Terminating"
echo "  - pvc-bad-resize-stuck:    Resize requested (40Mi) but not reflected in capacity (20Mi)"
echo "  - pod-bad-missing-cm:      referenced ConfigMap not found (+ FailedMount event)"
echo "  - pod-bad-missing-secret:  referenced Secret not found (+ FailedMount event)"
echo "  - pod-bad-missing-pvc:     referenced PersistentVolumeClaim not found"
echo "Not flagged as problems (must stay clean):"
echo "  - pvc-good-bound, pod-cm-good, pod-secret-good, pod-good-optional-missing"
echo "  - pvc-good-waiting-for-consumer (shown as an info note only)"
