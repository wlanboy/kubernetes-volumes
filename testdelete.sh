#!/usr/bin/env bash
# Tears down everything test.sh created: the stuck Terminating PVC (needs its
# finalizer cleared first, or the namespace delete would hang), the namespace
# itself, any leftover PersistentVolumes still pointing at it (the Released
# one in particular — Retain policy means it's never deleted automatically),
# and the StorageClasses.
set -euo pipefail

NAMESPACE="${NAMESPACE:-volumes-test}"
KUBECTL="kubectl"
if [ -n "${KUBE_CONTEXT:-}" ]; then
    KUBECTL="kubectl --context $KUBE_CONTEXT"
fi

echo "==> Releasing the Pod still holding pvc-bad-terminating (if present)..."
$KUBECTL delete pod pod-holds-terminating-pvc -n "$NAMESPACE" --wait=true --timeout=60s --ignore-not-found

echo "==> Clearing finalizers on any still-Terminating PVCs in $NAMESPACE..."
for pvc in $($KUBECTL get pvc -n "$NAMESPACE" -o jsonpath='{range .items[?(@.metadata.deletionTimestamp)]}{.metadata.name}{"\n"}{end}' 2>/dev/null || true); do
    echo "    $pvc"
    $KUBECTL patch pvc "$pvc" -n "$NAMESPACE" --type=merge -p '{"metadata":{"finalizers":null}}' || true
done

echo "==> Deleting namespace $NAMESPACE (cascades Pods/PVCs/ConfigMaps/Secrets)..."
$KUBECTL delete namespace "$NAMESPACE" --wait=true --timeout=120s --ignore-not-found

echo "==> Deleting leftover PersistentVolumes claimed from $NAMESPACE (e.g. the Released one)..."
for pv in $($KUBECTL get pv -o jsonpath="{range .items[?(@.spec.claimRef.namespace=='$NAMESPACE')]}{.metadata.name}{'\n'}{end}" 2>/dev/null || true); do
    echo "    $pv"
    $KUBECTL patch pv "$pv" --type=merge -p '{"metadata":{"finalizers":null}}' || true
    $KUBECTL delete pv "$pv" --wait=true --timeout=30s --ignore-not-found || true
done

echo "==> Deleting test StorageClasses..."
$KUBECTL delete storageclass wfc-expandable wfc-retain broken-immediate --ignore-not-found

echo "==> Done. Remaining cluster-scoped leftovers (should be empty):"
$KUBECTL get pv -o jsonpath="{range .items[?(@.spec.claimRef.namespace=='$NAMESPACE')]}{.metadata.name}{'\n'}{end}" 2>/dev/null
echo "(none above this line means clean)"
