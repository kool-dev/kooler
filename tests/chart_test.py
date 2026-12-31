"""Render both storage profiles and reject configurations that risk independent writers."""

import subprocess

import yaml

chart = "deploy/kooler"
subprocess.run(["helm", "lint", "--strict", chart], check=True)


def render(*args, version="1.32.0", reject=False, ha=False, cold=False):
    result = subprocess.run(
        ["helm", "template", "storage", chart, "--kube-version", version, *args],
        capture_output=True,
        check=False,
    )
    if reject:
        assert result.returncode, args
        return None
    assert result.returncode == 0, result.stderr
    subprocess.run(
        ["kubeconform", "-strict", "-summary", "-kubernetes-version", version],
        input=result.stdout,
        check=True,
    )
    resources = list(yaml.safe_load_all(result.stdout))
    docs = {obj["kind"]: obj["spec"] for obj in resources}
    workload = docs["StatefulSet"]
    assert workload["replicas"] == (3 if ha else 1)
    if ha:
        services = {
            obj["metadata"]["name"]: obj["spec"]
            for obj in resources
            if obj["kind"] == "Service"
        }
        headless = services[workload["serviceName"]]
        assert any(p["port"] == 9003 for p in headless["ports"]) == (
            "haChunks=true" in args
        )
        assert all(p["port"] != 9003 for p in services["storage"]["ports"])
        assert headless["clusterIP"] == "None" and headless["publishNotReadyAddresses"]
        assert workload["podManagementPolicy"] == "Parallel"
        assert docs["PodDisruptionBudget"]["minAvailable"] == 2
        docs["Service"] = services["storage"]
    assert docs["Service"]["selector"] == workload["selector"]["matchLabels"]
    assert docs["Service"]["type"] == "ClusterIP"
    pod = workload["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    claims = workload["volumeClaimTemplates"]
    names = ["data", "cold"] if cold else ["data"]
    assert [c["metadata"]["name"] for c in claims] == names
    assert all(v["name"] not in names for v in pod.get("volumes", []))
    for container in pod["containers"]:
        env = {v["name"]: v["value"] for v in container["env"]}
        assert env["KOOLER_DATA"] == "/data"
        assert env.get("KOOLER_COLD_DIR") == ("/cold" if cold else None)
        mounts = [m for m in container["volumeMounts"] if m["name"] in ("data", "cold")]
        assert [m["name"] for m in mounts] == names
        for mount in mounts:
            assert mount["mountPath"] == "/" + mount["name"]
            assert not mount.get("readOnly", False)
        assert (
            int(env["KOOLER_SHUTDOWN_SECONDS"]) < pod["terminationGracePeriodSeconds"]
        )
        assert container["securityContext"]["readOnlyRootFilesystem"]
    return docs, workload["volumeClaimTemplates"][0]["spec"], pod["containers"]


render()
small = ["-f", f"{chart}/values-small.yaml"]
replicated = ["-f", f"{chart}/values-replicated.yaml"]
docs, pvc, containers = render(*small)
assert pvc["accessModes"] == ["ReadWriteOnce"] and len(containers) == 1
assert "PodDisruptionBudget" not in docs
docs, pvc, containers = render(
    *replicated,
    "--set",
    "storageClass=block,maintenance=true,replication=true,encryptionSecret=test-key",
)
assert pvc["accessModes"] == ["ReadWriteOncePod"] and pvc["storageClassName"] == "block"
assert docs["PodDisruptionBudget"]["minAvailable"] == 1
assert {c["name"] for c in containers} == {"serve", "replicate", "maintain"}
render(*replicated, reject=True)
render(*replicated, "--set", "storageClass=block", version="1.28.0", reject=True)
ha_args = ["-f", f"{chart}/values-ha.yaml"]
for profile, settings, count, cold_class in [
    (small, [], 2, None),
    (
        replicated,
        ["--set", "storageClass=block,maintenance=true,replication=true"],
        2,
        "block",
    ),
    (ha_args, ["--set", "storageClass=fast"], 6, "archive"),
]:
    ha = profile == ha_args
    _, original, _ = render(*profile, *settings, ha=ha)
    docs, hot, containers = render(
        *profile,
        *settings,
        "--set",
        "coldStorage=500Gi,coldStorageClass=archive" if ha else "coldStorage=500Gi",
        ha=ha,
        cold=True,
    )
    assert hot == original
    workload = docs["StatefulSet"]
    claims = workload["volumeClaimTemplates"]
    assert workload["replicas"] * len(claims) == count
    cold = claims[1]["spec"]
    assert cold["accessModes"] == hot["accessModes"]
    assert cold["volumeMode"] == "Filesystem"
    assert cold["resources"]["requests"]["storage"] == "500Gi"
    assert cold.get("storageClassName") == cold_class
    if profile == replicated:
        assert {c["name"] for c in containers} == {"serve", "replicate", "maintain"}
for invalid in [
    "coldStorageClass=archive",
    "coldStorage=0Gi",
    "coldStorage=shared",
    "coldClaim=vault",
]:
    render("--set", invalid, reject=True)
render(*ha_args, "--set", "coldStorage=1Gi,backupClaim=cold-storage-2", reject=True)
render("--set", "objectKeysSecret=keys", reject=True)
for profile in [small, ha_args]:
    _, _, keyed = render(
        *profile,
        "--set",
        "encryptionSecret=master,objectKeysSecret=keys",
        ha=profile == ha_args,
    )
    for container in keyed:
        assert {"name": "KOOLER_KMS_KEY_DIR", "value": "/run/kooler-keys"} in container[
            "env"
        ]
        assert {
            "name": "object-keys",
            "mountPath": "/run/kooler-keys",
            "readOnly": True,
        } in container["volumeMounts"]
docs, pvc, containers = render(*ha_args, ha=True)
assert containers[0]["args"] == ["cluster"]
assert len(containers) == 1
render(*ha_args, "--set", "replicas=3", ha=True)  # Older values files.
render("--set", "mode=multi", reject=True)
render("--set", "mode=raft", reject=True)
assert {"name": "KOOLER_HA_EXPIRY_SECONDS", "value": "0"} in containers[0]["env"]
for args in ([], ha_args):
    _, _, jobs = render(*args, "--set", "restoreSeconds=5", ha=bool(args))
    assert {"name": "KOOLER_RESTORE_SECONDS", "value": "5"} in jobs[0]["env"]
render("--set", "restoreSeconds=86401", reject=True)
_, _, enabled = render(*ha_args, "--set", "haExpirySeconds=900", ha=True)
assert {"name": "KOOLER_HA_EXPIRY_SECONDS", "value": "900"} in enabled[0]["env"]
render("--set", "haExpirySeconds=1", reject=True)
_, _, scrub = render(*ha_args, "--set", "haScrubSeconds=86400", ha=True)
assert {"name": "KOOLER_HA_SCRUB_SECONDS", "value": "86400"} in scrub[0]["env"]
render("--set", "haScrubSeconds=1", reject=True)
render(*ha_args, "--set", "haScrubSeconds=31536001", reject=True)
render("--set", "haChunks=true", reject=True)
_, _, staged = render(*ha_args, "--set", "haChunks=true", ha=True)
assert {"name": "KOOLER_HA_CHUNKS", "value": "1"} in staged[0]["env"]
assert {"name": "chunks", "containerPort": 9003} in staged[0]["ports"]
render(*ha_args, "--set", "haExpirySeconds=86401", reject=True)
assert docs["StatefulSet"]["template"]["spec"]["affinity"]["podAntiAffinity"]
plan = "replacement=2-" + "a" * 32 + ":initial"
render(*ha_args, "--set-string", plan, ha=True)
render(*ha_args, "--set-string", plan, "--set", "bootstrap=true", reject=True)
render("--set-string", plan, reject=True)
render(*ha_args, "--set-string", "replacement=3-unknown:initial", reject=True)
restore = "restore=nightly:" + "b" * 64
render(*ha_args, "--set", restore, reject=True)
render(*ha_args, "--set", "bootstrap=true," + restore, reject=True)
render(*ha_args, "--set", "backupClaim=vault," + restore, reject=True)
render("--set", "backupClaim=vault", reject=True)
_, _, containers = render(
    *ha_args, "--set", "bootstrap=true,backupClaim=vault," + restore, ha=True
)
assert next(v for v in containers[0]["volumeMounts"] if v["name"] == "backup")[
    "readOnly"
]
for invalid in ["peerSecret=", "replicas=1", "replication=true", "maintenance=true"]:
    render(*ha_args, "--set", invalid, reject=True)
for invalid in ["replicas=3", "workers=0", "workers=129", "storageMode=multiwriter"]:
    render("--set", invalid, reject=True)
print("Helm profiles and configuration rejection passed")
